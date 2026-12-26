"""Headless entry point for the GUI's reviewed version upgrade service."""

import json
import os
import sqlite3
import sys

import config
from utils.media_upgrade import MediaUpgradeService
from utils.profile_lock import ProfileLock
from utils.profile_runtime import check_profile, startup_selection


def run(args):
    def log(message):
        print(message, file=sys.stderr)

    previous_root = config.BASE_DIR
    try:
        root, _ = startup_selection(
            config.program_dir(), explicit_root=os.environ.get(config.DATA_DIR_ENV),
        )
        with ProfileLock(root):
            check_profile(root)
            config.set_data_root(root)
            service = MediaUpgradeService(config.ToolkitConfig.load())
            result, exit_code = _run_phase(service, args, log)
    except (OSError, ValueError, sqlite3.Error) as exc:
        result, exit_code = {'status': 'failed', 'error': str(exc)}, 1
    except KeyboardInterrupt:
        result, exit_code = {'status': 'cancelled'}, 130
    finally:
        if config.BASE_DIR != previous_root:
            config.set_data_root(previous_root)
    print(json.dumps(result, ensure_ascii=False))
    return exit_code


def _run_phase(service, args, log):
    if args.upgrade_phase == 'prepare':
        plan = service.preview(args.candidate, args.original, hash_files=False)
        prepared = service.prepare(plan, log=log)
        fields = ('source', 'target', 'identifier', 'status', 'error', 'candidates',
                  'inheritance_summary', 'inheritance_note', 'convert_container')
        rows = [{key: row[key] for key in fields if key in row} for row in prepared['rows']]
        ready = rows and all(row['status'] in ('ready', 'container_convert') for row in rows)
        return dict(status='prepared' if ready else 'blocked', rows=rows,
                    snapshot_id=prepared['snapshot_id'], snapshot_sha256=prepared['snapshot_sha256'],
                    prepare_seconds=prepared['prepare_seconds']), 0 if ready else 1

    prepared = service.load_snapshot(args.snapshot, args.sha256)
    if args.upgrade_phase == 'execute':
        if not prepared['rows'] or any(row['status'] not in ('ready', 'container_convert')
                                       for row in prepared['rows']):
            return {'status': 'blocked', 'error': '快照存在未就绪项目，请重新准备'}, 1
        result = service.execute(prepared, log=log)
        if result['cancelled']:
            return dict(result, status='cancelled'), 130
        if result['fail']:
            return dict(result, status='failed'), 1
        status = 'needs_attention' if result['needs_attention'] else 'completed'
        return dict(result, status=status), 0

    result = service.verify(prepared, log=log)
    verified = result['rows'] and all(row['status'] == 'verified' for row in result['rows'])
    return dict(result, status='verified' if verified else 'needs_attention'), 0 if verified else 1
