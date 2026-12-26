"""Jellyfin Toolkit — 影视库管理工具箱。

统一整合所有 Jellyfin 管理工具的现代桌面应用。
支持深色/浅色主题切换、无窗口启动。

用法:
    python main.py               # 启动图形界面
    python main.py --doctor      # 环境自检（不启动界面）
    python main.py --version     # 打印版本
    python main.py --portable    # 强制便携模式（数据写在程序目录）
"""

from __future__ import annotations

import argparse
import os
import sys
import traceback
from datetime import datetime

# 关键：让 PySide6 槽内异常不直接 abort 进程（qFatal），而是回落到 excepthook 记录。
# 必须在创建 QApplication / import 交互前设置。
os.environ.setdefault("PYSIDE_ABORT_ON_EXCEPTION", "0")

from version import APP_NAME_CN, __version__

from ui.routes import PAGE_SPECS


def _install_excepthook() -> None:
    """把未捕获异常写入 app-error.log，避免 PySide6 静默崩溃且便于诊断。

    日志写到用户数据目录（冻结模式下为 %APPDATA%/<APP_ID>），
    保证打包后仍可写且不会污染只读的 _internal 目录。
    """
    from config import DATA_DIR

    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    log_path = DATA_DIR / "app-error.log"

    def hook(exc_type, exc_value, exc_tb):
        tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {tb}\n")
        except Exception:
            pass
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    sys.excepthook = hook


def _goto(window, label: str) -> None:
    """按页面标题跳转（供新手引导使用）。

    走 ``MainWindow.goto_label``：范围未定时会直接打开范围选择框，
    避免把用户送进一个"主按钮全灰"的页面。
    """
    goto = getattr(window, "goto_label", None)
    if callable(goto):
        goto(label)
        return
    from ui.routes import NAV_LABELS

    if label in NAV_LABELS:
        window._navigate(NAV_LABELS.index(label))


def _connect_transfer(window, signal, label, method, page=None):
    """Resolve the same instance as navigation, even on the first handoff."""
    from ui.routes import NAV_LABELS
    from ui.services import busy
    from PySide6.QtWidgets import QWidget

    idx = NAV_LABELS.index(label)

    def deliver(*args):
        if getattr(window, "_closing", False):
            return
        if page is None and callable(getattr(window, "transfer", None)):
            return window.transfer(label, method, *args)
        target = page if page is not None else window.ensure_page(idx)
        if target is None:
            window.statusBar().showMessage(f"「{label}」加载失败，本次未接收文件。请打开该页重试。")
            return
        if method != "receive_requests" and isinstance(target, QWidget) and busy(target):
            window.statusBar().showMessage(f"「{label}」正在处理任务，文件未加入。请等待结束后重试。", 12000)
            return
        if getattr(target, method)(*args) is False:
            window.statusBar().showMessage(f"「{label}」未接收本次清单，原有队列保留。", 12000)
            return
        _goto(window, label)

    connection = signal.connect(deliver)
    if hasattr(window, "destroyed"):
        from PySide6.QtCore import QObject

        # The signal's QObject can already be gone during QApplication teardown.
        # Disconnect by handle rather than dereferencing the deleted sender.
        window.destroyed.connect(lambda *_: QObject.disconnect(connection))
    return deliver


def _wire_media_upgrades(window, replace_page=None):
    from ui.services import events

    return _connect_transfer(window, events.media_upgrade_requested, "视频版本管理",
                             "receive_originals", replace_page)


def _register_pages(window, cfg):
    """Keep passive listeners alive, defer other page imports and UI construction."""
    from importlib import import_module
    from functools import partial
    from ui.services import events
    from utils.tools import resolve_tool

    def create(module, class_name):
        page = getattr(import_module(module), class_name)(cfg)
        if module == "ui.pages.onboarding":
            page.navigate_requested.connect(window.open_guide_target)
        elif module == "ui.pages.settings":
            page.theme_changed.connect(window.apply_theme)
        elif module == "ui.pages.lada":
            page.set_ffprobe(resolve_tool("ffprobe") or "ffprobe")
        return page

    if len(PAGE_SPECS) != len(window.NAV_ITEMS):
        raise RuntimeError("导航项和页面数量不匹配")
    indices = {
        module: window.register_factory(partial(create, module, class_name))
        for module, class_name in PAGE_SPECS
    }
    _connect_transfer(window, events.subtitle_ready, "批量生成字幕", "_add_paths")
    _connect_transfer(window, events.lada_ready, "画面修复（Lada）", "_add_paths")
    _connect_transfer(window, events.restored_ready, "视频版本管理", "receive_outputs")
    _connect_transfer(window, events.replacement_ready, "视频版本管理", "receive_candidates")
    _connect_transfer(window, events.release_lookup_requested, "替换版本检索", "receive_requests")
    _wire_media_upgrades(window)
    # These pages own automatic metadata retry, changed-file verification and
    # release queueing. They must receive events even before the first visit.
    for module in ("ui.pages.censor_replace", "ui.pages.censorship"):
        window.ensure_page(indices[module])
    window._navigate(indices["ui.pages.insight" if cfg.onboarding_done else "ui.pages.onboarding"])


def _force_utf8_when_piped() -> None:
    """输出被管道/重定向时改用 UTF-8（实现在 utils.console，供各入口脚本共用）。

    冻结的 exe 在中文 Windows 上默认按 GBK 输出，``--doctor > out.txt`` 会得到
    一份在 GitHub 上显示成乱码的文件 —— 而 Issue 模板恰好要求粘贴这段输出。
    """
    from utils.console import force_utf8_stdout

    force_utf8_stdout()


def print_doctor() -> int:
    """打印环境自检结果（发布前/用户报障时收集环境用），不启动界面。"""
    from config import doctor

    info = doctor()
    print(f"{APP_NAME_CN} v{__version__}")
    print("-" * 52)
    print(f"{'data_dir':<12}: {info.get('data_dir', '')}")
    print(f"{'config_file':<12}: {info.get('config_file', '')}")
    if info.get("config_error"):
        print(f"{'config_error':<12}: {info['config_error']}")
    print(
        f"{'mode':<12}: {'frozen/exe' if info.get('frozen') else 'source'}"
        f"{' (portable)' if info.get('portable') else ''}"
    )
    print(f"{'python':<12}: {info.get('python', '')}")
    print(f"{'ffmpeg':<12}: {info.get('ffmpeg') or 'NOT FOUND'}")
    print(f"{'ffprobe':<12}: {info.get('ffprobe') or 'NOT FOUND'}")
    if info.get("encoders") is not None:
        print(f"{'encoders':<12}: {', '.join(info['encoders']) or '(none verified)'}")
        print(
            f"{'hwaccels':<12}: {', '.join(a for a in info['hwaccels'] if a != 'none') or '(none)'}"
        )
        print(
            f"{'recommend':<12}: {info.get('recommended_encoder') or '(none)'} / "
            f"{info.get('recommended_hwaccel') or '(none)'}"
        )
    if info.get("error"):
        print(f"{'probe_error':<12}: {info['error']}")
    print("-" * 52)
    print("说明：编码器用合成帧测试，硬解用 H.264 样本验证，结果可来自缓存。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=APP_NAME_CN, description="Jellyfin 影视库管理工具箱")
    parser.add_argument("--version", action="version", version=f"{APP_NAME_CN} {__version__}")
    parser.add_argument(
        "--doctor", action="store_true", help="打印环境自检结果后退出（不启动界面）"
    )
    parser.add_argument(
        "--portable", action="store_true", help="便携模式（默认）：配置与 data 保存在程序文件夹内"
    )
    parser.add_argument(
        "--data-dir", default="", help="已有资料库根目录（包含 config.json 和 data 子目录）"
    )
    parser.add_argument('--init-profile', action='store_true', help='明确初始化新资料库；已有身份文件的缺失库不会重建')
    parser.add_argument('--profile-info', action='store_true', help='只读显示实际资料库位置和状态后退出')
    parser.add_argument('--intake', nargs='*', metavar='PATH',
                        help='打开新片入库，可附带只读扫描的本地文件或目录，不自动应用')
    parser.add_argument('--offline', action='store_true', help='关闭外部版本检索')
    commands = parser.add_subparsers(dest='command')
    upgrade = commands.add_parser('media-upgrade', help='无界面准备、执行和核对视频版本替换')
    phases = upgrade.add_subparsers(dest='upgrade_phase', required=True)
    prepare = phases.add_parser('prepare', help='生成审阅清单并保存快照')
    prepare.add_argument('--candidate', action='append', required=True, help='本地新版本文件或目录，可重复')
    prepare.add_argument('--original', action='append', required=True, help='原文件或目录，可重复')
    for phase, help_text in (
        ('execute', '执行已审阅的快照'),
        ('verify', '核对已经替换的版本和继承状态'),
    ):
        action = phases.add_parser(phase, help=help_text)
        action.add_argument('--snapshot', required=True, help='prepare 返回的 snapshot_id')
        action.add_argument('--sha256', required=True, help='审阅通过的 snapshot_sha256')
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv if argv is not None else sys.argv[1:])

    # 数据目录必须在导入 config 之前定好
    if args.portable:
        os.environ["JELLYFIN_TOOLKIT_PORTABLE"] = "1"
    if args.data_dir:
        os.environ["JELLYFIN_TOOLKIT_DATA_DIR"] = args.data_dir
    if args.offline:
        os.environ["JELLYFIN_TOOLKIT_OFFLINE"] = "1"

    if args.command == 'media-upgrade':
        from utils.media_upgrade_cli import run

        _force_utf8_when_piped()
        return run(args)

    if args.profile_info:
        _force_utf8_when_piped()
        import config
        from utils.data_profile import format_profile_diagnostics, profile_diagnostics, ProfileError
        try:
            print(format_profile_diagnostics(profile_diagnostics(config.BASE_DIR, config.program_dir() / 'data-profile.json')))
            return 0
        except (ProfileError, OSError) as exc:
            print(str(exc))
            return 1

    if args.doctor:
        _force_utf8_when_piped()
        return print_doctor()

    # Profile selection and locking must precede all page and service creation.
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import Qt

    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app = QApplication(sys.argv[:1])
    from ui.data_profiles import prepare_startup_profile, release_startup_profile
    if not prepare_startup_profile(create=args.init_profile):
        return 1
    app.aboutToQuit.connect(release_startup_profile)
    _install_excepthook()

    from config import ToolkitConfig
    from utils.fonts import ui_font
    from utils.tools import configure_tools
    from ui.main_window import MainWindow

    app.setStyle("Fusion")
    font = ui_font(10)
    if font is not None:
        app.setFont(font)

    cfg = ToolkitConfig.load()
    if cfg.release_enabled and 'supjav' in cfg.release_sources and cfg.release_supjav_mode != 'index':
        from censor.releases.transport import offline
        if not offline():
            from ui.supjav_browser import prepare_supjav_session
            prepare_supjav_session()
    # 用户配置里的 ffmpeg 路径要在任何页面构造前注入
    configure_tools(cfg.merge_ffmpeg_path, force=True)

    window = MainWindow(cfg)
    _register_pages(window, cfg)
    window.show()
    if args.intake is not None:
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, window, lambda: window.open_intake(args.intake))
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
