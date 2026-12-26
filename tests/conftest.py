"""pytest 全局配置。

两个职责：
1. 让项目根目录可导入（main.py 与各包同级）；
2. **会话级**把配置/数据目录重定向到临时目录 —— 否则
   ``ToolkitConfig.save()`` / ``LabelStore()`` / ``DeleteJournal()``
   会往项目目录写 config.json、data/*.db，跑一次测试就在仓库里留下运行时产物。

注意：很多模块写的是 ``from config import DATA_DIR``（**导入期绑定**），
只改 ``config.DATA_DIR`` 对它们无效。``config.set_data_root()`` 会遍历
``sys.modules`` 把仍指向旧对象的同名属性一起换掉。
"""

import sys
import tempfile
from pathlib import Path

import pytest

# 诊断用：C 层崩溃（Qt 析构、访问违例）不会抛 Python 异常，只会让进程静默退出，
# 表现为"所有用例都通过、却没有汇总行、退出码非零"。faulthandler 能把栈打出来。
import faulthandler  # noqa: E402

faulthandler.enable()

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 测试期间强制离屏渲染，避免在无显示环境（CI）里弹窗或崩溃
import os  # noqa: E402

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# 测试期间禁止任何联网检索：无码版本检索走的是真实站点，
# 一旦某个用例触发它，CI 会卡在 20 秒超时上，且结果依赖外网。
# 需要验证网络逻辑的用例请自行 monkeypatch.delenv 后再跑（见 test_release_transport）。
os.environ.setdefault("JELLYFIN_TOOLKIT_OFFLINE", "1")
if sys.platform == "win32":
    # 离屏模式下 Qt 找不到系统字体，中文会渲染成方块 —— 显式指到系统字体目录
    os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")


@pytest.fixture(scope="session", autouse=True)
def _isolate_data_dir():
    """把数据目录挪到临时目录，测试绝不写仓库。"""
    import config

    tmp = Path(tempfile.mkdtemp(prefix="jellyfin-toolkit-tests-"))
    # 必须用 set_data_root 还原，不能直接给 config 的三个属性赋值 ——
    # 那样会把对象身份换掉，之后 set_data_root 的按身份重绑就再也匹配不上，
    # 其他模块会一直指向临时目录。
    original = config.BASE_DIR
    config.set_data_root(tmp, rebind_modules=True)
    try:
        yield tmp
    finally:
        config.set_data_root(original, rebind_modules=True)


@pytest.fixture(autouse=True)
def _restore_data_root(tmp_path):
    """Isolate persisted UI state and runtime redirection for every test."""
    import config

    original = config.BASE_DIR
    config.set_data_root(tmp_path / "runtime", rebind_modules=True)
    try:
        yield
    finally:
        config.set_data_root(original, rebind_modules=True)


@pytest.fixture(autouse=True)
def _clean_probe_cache():
    """每个用例前清掉 ffmpeg 能力探测缓存，避免用例间互相影响。"""
    from utils import tools

    tools.clear_probe_cache()
    yield


@pytest.fixture(scope="session")
def qapp():
    """离屏模式下的 QApplication 单例。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


# 归因给创建任务的用例。已退出、只等结果信号的任务单独统计。
_LEFTOVER_TASKS: list[str] = []
_DELIVERY_WAITS: list[str] = []


def _app():
    # 纯逻辑测试不需要导入 Qt，也不为清理工作创建 QApplication。
    widgets = sys.modules.get("PySide6.QtWidgets")
    return widgets.QApplication.instance() if widgets is not None else None


def _owned_windows(app):
    """只处理测试创建的独立窗口。Qt 自有的工具提示、子窗口由各自的父对象管理。"""
    from shiboken6 import isValid, ownedByPython

    return {widget for widget in app.topLevelWidgets()
            if isValid(widget) and widget.parent() is None and ownedByPython(widget)}


def _wait_for_workers(app, windows, nodeid) -> bool:
    """先投递已完成结果，再通过正常的 stop 和退出信号收尾，绝不摘除活线程。"""
    import time

    from PySide6.QtCore import QThread
    from shiboken6 import isValid

    services = sys.modules.get("ui.services")
    manager = services.TaskManager._instance if services is not None else None
    if manager is not None and not isValid(manager):
        manager = None

    def live_threads():
        threads = set()
        for widget in windows:
            if not isValid(widget):
                continue
            threads.update(widget.findChildren(QThread))
            threads.update(w for w in vars(widget).values() if isinstance(w, QThread))
        if manager is not None:
            threads.update(e["worker"] for e in manager._active.values()
                           if isinstance(e["worker"], QThread))
        return [w for w in threads if isValid(w) and w.isRunning()]

    def pending():
        return (manager is not None and manager.running()) or bool(live_threads())

    if not pending():
        return True
    running = live_threads()
    if running:
        names = ", ".join(type(w).__name__ for w in running)
        _LEFTOVER_TASKS.append(f"{nodeid}：等待 {len(running)} 个运行中的线程（{names}）")
    else:
        _DELIVERY_WAITS.append(nodeid)

    def wait(seconds):
        deadline = time.monotonic() + seconds
        while pending() and time.monotonic() < deadline:
            app.processEvents()
            if pending():
                time.sleep(0.005)
        return not pending()

    if wait(0.25):
        return True
    _LEFTOVER_TASKS.append(f"{nodeid}：仍有任务未结束，已请求停止")
    if manager is not None:
        manager.stop_all()
    for worker in live_threads():
        stop = getattr(worker, "stop", None)
        if callable(stop):
            stop()
        else:
            worker.requestInterruption()
    return wait(5)


@pytest.fixture(autouse=True)
def _drain_background_tasks(request, _restore_data_root):
    """每例独立收尾，再归还该例临时目录。仅调用 processEvents 不保证投递 DeferredDelete。

    未经 qtbot.addWidget 注册的旧页面也可能订阅全局信号。让它们留到会话结束会使
    一次人工确认触发之前每个版本检索页面的后台刷新。
    """
    app = _app()
    existing = _owned_windows(app) if app is not None else set()
    yield

    app = _app()
    if app is None:
        return
    from PySide6.QtCore import QEvent
    from shiboken6 import isValid

    windows = _owned_windows(app) - existing
    if not _wait_for_workers(app, windows, request.node.nodeid):
        pytest.fail("后台线程未在 5 秒内退出，不销毁其窗口和任务管理器")
    for widget in windows:
        if isValid(widget):
            widget.deleteLater()
    app.sendPostedEvents(None, QEvent.DeferredDelete)


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    """会话收尾时，趁 QApplication 还在，把残留的 Qt 对象先有序释放掉。
    为什么必须做：本套件里很多页面/窗口是**不带父部件**单独构造的
    （``DeletePage(cfg)``、``MainWindow()``…），它们彼此成环、又被若干闭包
    握着，因此不会被引用计数立即回收，只能等到**解释器退出阶段**才由
    PySide 析构。那时 QApplication 已经先被销毁，PySide6 6.12 起会直接触发
    访问违例（Linux/macOS 段错误、Windows 异常退出）；即便侥幸不崩，
    收尾期 GC 仍会在 Python 3.11 上撞到 ``bool_dealloc`` 引用计数断言。
    两者的共同表现都是「所有用例通过、进程却以非零状态码结束」，
    把 CI 的发布门禁卡红 —— 而且失败原因和被测代码毫无关系。

    真实程序的退出路径不受影响：页面挂在 ``MainWindow`` 下，随窗口一起
    有序析构（已验证）。所以这里只需要在测试收尾补一次有序清理。

    放在 hook 而不是 fixture 里：部分测试文件自带 module 级 ``qapp``，
    session 级 fixture 去依赖它会触发 pytest 的 ScopeMismatch。
    """
    import gc
    import sys

    if "PySide6.QtWidgets" not in sys.modules:
        return

    def _mark(text):
        """阶段标记：崩溃时用它定位死在哪一步（stderr 不会被 pytest 捕获）。"""
        print(f"[sessionfinish] {text}", file=sys.stderr, flush=True)

    _mark("start")
    app = _app()
    _mark(f"app={app is not None}")
    idle = app is None or _wait_for_workers(app, _owned_windows(app), "sessionfinish")

    if _DELIVERY_WAITS:
        _mark(f"已退出、在用例收尾时等待结果投递：{len(_DELIVERY_WAITS)} 例")
        for nodeid in _DELIVERY_WAITS:
            _mark(f"结果投递：{nodeid}")

    if _LEFTOVER_TASKS:
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        lines = ["", "⚠️ 以下用例结束时仍有后台任务："]
        lines += [f"   - {item}" for item in _LEFTOVER_TASKS]
        if reporter is not None:
            reporter.write_line("\n".join(lines))
        else:
            print("\n".join(lines))

    if not idle:
        _mark("后台线程未退出，不销毁窗口和任务管理器")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        return
    from PySide6.QtCore import QEvent

    # 1) 顶层部件：先真的销毁，别留给解释器收尾阶段
    if app is not None:
        widgets = list(app.topLevelWidgets())
        _mark(f"顶层部件 {len(widgets)} 个")
        for widget in widgets:
            try:
                widget.deleteLater()
            except RuntimeError:  # C++ 侧已先行销毁
                continue
        app.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()
        _mark("顶层部件已清理")

    # 2) 模块级 Qt 单例（TaskManager 还挂着运行中的 QTimer）
    services = sys.modules.get("ui.services")
    _mark("开始清理 TaskManager")
    if services is not None:
        manager = getattr(services.TaskManager, "_instance", None)
        services.TaskManager._instance = None
        if manager is not None:
            try:
                manager._timer.stop()
            except RuntimeError:
                pass
            manager.deleteLater()
        if app is not None:
            app.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()
    _mark("TaskManager 已清理")

    # 3) 在**运行时**（而不是解释器 finalizing 阶段）把循环垃圾收干净。
    #    PySide6 在 Py3.11 的退出期 GC 上会踩到 bool 引用计数断言，
    #    提前收集可以把这一步挪出收尾路径。
    for index in range(3):
        gc.collect()
        _mark(f"gc 第 {index + 1} 轮完成")
        if app is not None:
            app.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()
    _mark("finish")
