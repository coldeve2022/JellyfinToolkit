"""Owned scan worker with throttled structured progress; no QWidget or GUI I/O."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import os
from pathlib import Path
from threading import BoundedSemaphore, RLock
import time
from copy import copy, deepcopy

from PySide6.QtCore import QThread, Signal
from censor.jobs import ScanJobs, scan_priority
from censor.models import VideoVerdict, ProcessingStatus
from censor.review_route import category
from censor.scan_plan import reusable_result, should_defer


class CensorScanWorker(QThread):
    item_done = Signal(object)
    progressed = Signal(int, int)  # Backwards compatible file counts.
    logged = Signal(str)
    discovered = Signal(list)
    error = Signal(str)
    all_done = Signal(int)
    task_status = Signal(object)

    def __init__(self, service, paths, options, workers=4, parent=None, *, manual_deferred=False,
                 evidence_bases=None):
        super().__init__(parent)
        self._service, self._paths, self._options = copy(service), list(paths), deepcopy(options)
        self._evidence_bases = deepcopy(evidence_bases or {})
        self._capture_only = bool(getattr(options, 'evidence_only', False))
        if hasattr(service, 'cfg'):
            self._service.cfg = deepcopy(service.cfg)
        self._workers = max(1, min(int(workers or 1), 16, max(1, (os.cpu_count() or 2) // 2)))
        if options.detect_visual or self._capture_only:
            pixels = int(service._cfg_get('censor_sample_width', 1280)) * int(service._cfg_get('censor_sample_height', 720))
            retained = min(60, int(getattr(options, 'evidence_frames', None)
                or service._cfg_get('censor_candidates', 18))) + 26
            per_file = max(1, pixels * retained)
            budget = int(service._cfg_get('censor_memory_mb', 512)) * 1024 * 1024
            self._workers = min(self._workers, max(1, budget // per_file))
        self._stopped = False
        self.jobs = ScanJobs(service.store.db_path)
        self._manual_deferred = manual_deferred
        self._lock = RLock()
        self._last_emit = 0.
        self._clock = time.monotonic
        self._active_files = {}
        self._completed = 0
        self._counts = dict(discovered=0,total=0,completed=0,cached=0,failed=0,
                            deferred=0,review=0,manual=0,low_risk=0,images_added=0)
        self._phase, self._preparation = '发现文件', ''
        self.stats = {}
        self.delivery_gate = None

    def limit_delivery(self, capacity=160):
        """Opt in only for consumers that acknowledge render and discard events."""
        self.delivery_gate = BoundedSemaphore(capacity)

    def _deliver(self, result):
        if self.delivery_gate is not None:
            while not self.delivery_gate.acquire(timeout=.05):
                if self._stopped:
                    return
        self.item_done.emit(result)

    def stop(self):
        self._stopped = True

    def _should_stop(self):
        return self._stopped

    def _publish(self, *, force=False):
        with self._lock:
            now = self._clock()
            if not force and now - self._last_emit < .25:
                return
            self._last_emit = now
            counts = dict(self._counts)
            active = [dict(path=p,stage=s,done=d,total=t) for p,(s,d,t) in self._active_files.items()]
            preparing = self._phase in ('发现文件','读取线索')
            percent = None if preparing else min(100, int(100 * counts['completed'] / max(1,counts['total'])))
            if self._phase == '完成':
                percent = 100
            detail = (f'{self._phase} · 已发现 {counts["discovered"]} · '
                      f'完成 {counts["completed"]}/{counts["total"]} · '
                      f'复用 {counts["cached"]} · 失败 {counts["failed"]} · 延后 {counts["deferred"]}')
            if self._preparation and preparing:
                detail += ' · ' + self._preparation
            if self._capture_only:
                detail += f' · 本次新增 {counts["images_added"]} 张参考图'
            if active:
                detail += '\n' + ' | '.join(f'{Path(a["path"]).name} · {a["stage"]}' +
                    (f' {a["done"]}/{a["total"]}' if a['total'] else '') for a in active)
            self.task_status.emit(dict(counts,phase=self._phase,progress=percent,detail=detail,active=active))

    def _file_progress(self, path, stage, done, total):
        with self._lock:
            self._active_files[path] = (stage, done, total)
            self._publish()

    def run(self):
        try:
            self._publish(force=True)
            self._run_scan()
        except Exception as exc:
            self.stats['error'] = str(exc)
            self.error.emit(str(exc))
        finally:
            self._phase = '已停止' if self._stopped else '部分失败' if self.stats.get('error') else '完成'
            self._publish(force=True)
            self.all_done.emit(self._completed)

    def _run_scan(self):
        from utils.file_scan import iter_media_files
        from utils.media_types import is_video
        if not self._capture_only:
            self.jobs.enqueue_sources(self._paths, manual=self._manual_deferred)
        errors = False
        def note(message):
            nonlocal errors
            errors = True
            self.logged.emit(message)
        files, batch = [], []
        for path in iter_media_files(self._paths,
                video_exts=self._service._cfg_get('video_extensions', None),
                exclude_keywords=self._service._cfg_get('exclude_path_keywords', []),
                should_stop=self._should_stop, log=note):
            files.append(path)
            batch.append(path)
            self._counts['discovered'] = len(files)
            self._preparation = path
            self._publish()
            if len(batch) >= 100:
                if not self._capture_only:
                    self.jobs.enqueue(batch)
                self.discovered.emit(list(batch))
                batch.clear()
        if not self._capture_only:
            self.jobs.enqueue(batch)
        if batch:
            self.discovered.emit(list(batch))
        if self._stopped:
            return
        for source in self._paths:
            if self._stopped:
                return
            if not os.path.exists(source) and is_video(source):
                missing = VideoVerdict(path=source,status=ProcessingStatus.FAILED,
                                      error='文件已不存在或不可访问')
                if not self._capture_only:
                    self.jobs.enqueue([source])
                else:
                    missing.detector_runs['review.frames'] = dict(status='failed', added=0,
                        sampled=0, requested=self._options.evidence_frames, error=missing.error)
                self._counts['total'] += 1
                self._complete_result(missing, "输入文件不可用")
                if not self._capture_only:
                    self.jobs.finish_sources([source])
        if not errors and not self._capture_only:
            self.jobs.finish_sources(self._paths)
        elif errors:
            self.stats['error'] = '部分来源不可访问，保留来源供续跑'
            self.error.emit(self.stats['error'])
        self._paths = files
        self._phase = '读取线索'
        self._counts['total'] = len(files) + self._completed
        self._publish(force=True)
        ordered = []
        for index,path in enumerate(files):
            if self._stopped:
                return
            priority,reason = ((0, '人工请求补抓证据图') if self._capture_only else scan_priority(path))
            if not self._capture_only:
                self.jobs.prioritize(path,priority,reason)
            if self._manual_deferred and not self._capture_only:
                self.jobs.authorize(path)
            cached = None if self._capture_only else reusable_result(self._service, path, self._options)
            if self._stopped:
                return
            if cached is not None:
                # A verdict may contain dozens of evidence records. It can be
                # delivered now instead of retaining all hits until discovery ends.
                self._complete_result(cached, reason)
            elif not self._capture_only and should_defer(priority, self._options, authorized=self.jobs.authorized(path),
                              manual_requested=self._manual_deferred):
                self.jobs.defer(path)
                self._counts['deferred'] += 1
            else:
                ordered.append((priority,path,reason))
            self._preparation = f'{index+1}/{len(files)} · {Path(path).name}'
            self._publish()
        self._counts['total'] = len(ordered) + self._completed
        self._phase = '补抓证据图' if self._capture_only else '分析视频'
        self._publish(force=True)
        paths = iter(sorted(ordered))
        with ThreadPoolExecutor(max_workers=self._workers) as pool:
            futures = {}
            def submit_next():
                item = next(paths,None)
                if item is None or self._stopped:
                    return
                _,path,reason = item
                if not self._capture_only:
                    self.jobs.started(path)
                self._file_progress(path,'校验文件与缓存',0,0)
                kwargs = dict(should_stop=self._should_stop, log=self.logged.emit,
                    progress=lambda stage,done,total,p=path:self._file_progress(p,stage,done,total))
                if self._capture_only:
                    future = pool.submit(self._service.refresh_evidence, path,
                        count=self._options.evidence_frames or 24,
                        base=self._evidence_bases.pop(path, None), **kwargs)
                else:
                    future = pool.submit(self._service.probe, path, self._options, **kwargs)
                futures[future] = (path,reason)
            for _ in range(self._workers):
                submit_next()
            while futures:
                ready,_ = wait(futures,timeout=.1,return_when=FIRST_COMPLETED)
                for future in ready:
                    path,reason = futures.pop(future)
                    try:
                        result = future.result()
                    except Exception as exc:
                        result = VideoVerdict(path=path,error=str(exc),status=ProcessingStatus.FAILED)
                        result.verdict.needs_review = True
                    with self._lock:
                        self._active_files.pop(path,None)
                    self._complete_result(result, reason)
                    if not self._stopped:
                        submit_next()
        if self._counts['failed']:
            self.stats['error'] = f'{self._counts["failed"]}个视频失败，可重试；其他结果已保存'

    def _complete_result(self, result, reason):
        result.scheduling_note = reason
        if not self._capture_only:
            self.jobs.finished(result)
        cancelled = (result.detector_runs.get('review.frames', {}).get('status') == 'cancelled'
                     if self._capture_only else result.status is ProcessingStatus.CANCELLED)
        if cancelled:
            # Pending files stay resumable. A cancelled attempt is neither a
            # completed file nor an error, and must not replace a valid display.
            self._stopped = True
            return
        with self._lock:
            self._completed += 1
            self._counts['completed'] = self._completed
            self._counts['cached'] += int(result.cache_hit)
            route = category(result)
            if self._capture_only:
                outcome = result.detector_runs.get('review.frames', {}).get('status', 'failed')
                self._counts['images_added'] += int(result.detector_runs.get('review.frames', {}).get('added', 0))
                key = ('failed' if outcome not in ('completed', 'cancelled') else
                       'review' if route == 'failed' else route)
            else:
                key = 'failed' if result.status not in (ProcessingStatus.COMPLETED, ProcessingStatus.CANCELLED) else route
            if key in ('review', 'manual', 'low_risk', 'failed'):
                self._counts[key] += 1
            self._publish()
        self._deliver(result)
        self.progressed.emit(self._completed, self._counts['total'])
