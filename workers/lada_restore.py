"""画面修复（Lada）的后台线程：能力探测 + 批量任务队列。

- :class:`LadaProbeWorker` —— 读这台机器上**真正可用**的预设/模型/设备。
  每次探测都要起 5 次 ``lada-cli.exe``（实测约 20 秒），所以必须放后台，
  否则界面会假死。
- :class:`LadaRestoreWorker` —— 逐个（或并发 N 个）调用 ``lada-cli.exe``。

两者的参数拼装都在 :mod:`utils.lada_tool` 里，线程只负责排队与汇报。
"""

from __future__ import annotations

import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QThread, Signal

from utils import cpu_affinity, gpu, lada_tool
from workers.media_source import MediaSource
from utils.engine_output import ToolLogBuffer


class LadaProbeWorker(QThread):
    """探测 Lada 的能力（预设 / 检测模型 / 修复模型 / 设备 / 支持的选项）。"""

    log = Signal(str)
    done = Signal(dict)

    def __init__(self, cli_path, parent=None):
        super().__init__(parent)
        self.cli_path = cli_path
        self._stopped = False

    def stop(self):
        self._stopped = True

    def run(self) -> None:
        self.log.emit("正在读取 Lada 的能力（约 10~30 秒，要起好几次它的 CLI）…")
        try:
            info = lada_tool.probe(self.cli_path, should_stop=lambda: self._stopped)
        except Exception as exc:
            info = {"ok": False, "error": str(exc) or type(exc).__name__}
        self.stats = info
        if self._stopped:
            self.stats["cancelled"] = True
            return
        if info.get("ok"):
            self.log.emit(
                f"读取完成：预设 {len(info['presets'])} 个、"
                f"检测模型 {len(info['detection_models'])} 个、"
                f"修复模型 {len(info['restoration_models'])} 个、"
                f"设备 {len(info['devices'])} 个"
            )
        else:
            self.log.emit(f"读取失败：{info.get('error') or '未知原因'}")
        self.done.emit(info)


#: 兼容旧名字（有调用方按这个名字引用过）
gpu_vram_used_gb = gpu.vram_used_gb


class LadaRestoreWorker(QThread):
    """批量破解队列。

    信号
    ----
    ``log(str)``            人类可读日志（含子进程原始输出）
    ``progress(int)``       总体进度 0~100（按完成个数算）
    ``file_progress(str,int)`` 单个文件的百分比（Lada 只在处理视频时输出进度）
    ``file_done(str,bool,str)`` 单个文件结束
    ``finished(dict)``      ``{"ok","fail","fails","cancelled","stopped_by_gate"}``

    并发：``cfg.lada_parallel_workers`` 个内部线程同时取任务。
    显存不够就保持 1 —— 每个实例都会各自占一份显存。
    """

    log = Signal(str)
    progress = Signal(int)
    task_status = Signal(object)
    file_progress = Signal(str, int)
    file_done = Signal(str, bool, str)
    finished = Signal(dict)

    def __init__(self, cfg, videos, cli_path, options=None, ffprobe: str = "ffprobe", parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.videos = [str(v) for v in (videos or [])]
        self.cli_path = cli_path
        self.options = options
        self.ffprobe = ffprobe
        self._stopped = False
        #: 绑核用的核心列表（run() 里按配置解析一次，避免每个文件都重算）
        self.affinity_info: dict = {}
        self.affinity_cores: list = []
        self._vram_gate = gpu.VramGate(cfg.lada_vram_high, cfg.lada_vram_low)
        self.auto_probe = False
        self.auto_device = False
        self.probe_result = None
        self._output = ToolLogBuffer(self.log.emit)
        self._condition = threading.Condition()
        self._paused = False
        self._update_slot = None

    def stop(self) -> None:
        with self._condition:
            self._stopped = True
            self._condition.notify_all()

    @property
    def is_paused(self):
        return self._paused

    def pause(self):
        with self._condition:
            self._paused = True
            self._condition.notify_all()

    def resume(self):
        with self._condition:
            self._paused = False
            self._condition.notify_all()

    # ── 运行 ──
    def run(self) -> None:
        self.stats = dict(ok=0, fail=0, fails=[], cancelled=False, stopped_by_gate=False)
        try:
            self._run_queue()
        except Exception as exc:
            self.stats["error"] = str(exc) or type(exc).__name__
            self.log.emit(f"画面修复任务中止：{self.stats['error']}")
        finally:
            self._update_slot = None
            self._output.flush()
            self.stats["cancelled"] = self._stopped
            self.finished.emit(self.stats)

    def _run_queue(self):
        cfg = self.cfg
        n = max(1, min(4, int(getattr(cfg, "lada_parallel_workers", 1) or 1)))
        total = len(self.videos)
        self.log.emit(f"开始修复：共 {total} 个文件，并发 {n}")
        self.log.emit(f"修复工具：{lada_tool.describe_cli(self.cli_path)}")
        if self.auto_probe and self.options is None and not self._stopped:
            self.task_status.emit(dict(phase="读取工具参数", completed=0, total=total, progress=None))
            self.probe_result = lada_tool.probe_for_run(
                self.cli_path, need_device=self.auto_device, should_stop=lambda: self._stopped,
            )
            if self.probe_result.get("ok"):
                self.options = self.probe_result["options"]
                self.log.emit(f"已验证 {len(self.options)} 项 Lada 参数。")
                devices = self.probe_result.get("devices", [])
                if self.auto_device and not cfg.lada_device and len(devices) == 1:
                    device = str(devices[0].get("name", "")).strip()
                    if device and not device.startswith("-"):
                        cfg.lada_device = device
                        self.log.emit(f"本次使用工具列出的唯一设备：{device}")
            else:
                self.log.emit(self.probe_result["error"])
        if self._stopped:
            return

        # 绑核：按配置解析一次，并把**判定来源**明确告诉用户 ——
        # 这项优化只对 Intel 混合架构有明显效果，别的 CPU 上会自动退回全部核心。
        self.affinity_info = cpu_affinity.detect_affinity(
            cfg.lada_cpu_affinity, cfg.lada_cpu_affinity_cores
        )
        self.affinity_cores = list(self.affinity_info.get("cores") or [])
        self.log.emit(f"CPU 绑定：{cpu_affinity.describe_affinity(self.affinity_info)}")
        if (
            self.affinity_info.get("mode") == "auto"
            and self.affinity_info.get("source") != cpu_affinity._SRC_API
        ):
            self.log.emit(
                "    （自动探测没拿到精确拓扑，已按说明退回；"
                "想让任务跑在特定核心上，可在设置里改成自定义）"
            )
        if cfg.lada_vram_gate and str(cfg.lada_device).startswith("cuda"):
            self.log.emit(
                f"显存门控已开启：占用超过 {cfg.lada_vram_high:.1f} GB 时暂停，"
                f"低于 {cfg.lada_vram_low:.1f} GB 时继续"
            )

        pending = deque(enumerate(self.videos, 1))
        lock = self._condition
        stats = self.stats
        active = {}
        held = False
        measured = 0.0

        def publish():
            # Called under lock. Concurrent jobs can complete out of order, so
            # keep their original indices and never infer a serial ETA.
            done = stats["ok"] + stats["fail"]
            slots = sorted(active.values(), key=lambda slot: slot["index"])
            paused = self._paused and not slots and bool(pending)
            waiting = held and not slots and bool(pending)
            current = slots[0] if len(slots) == 1 else None
            deadline = None
            if n == 1 and current and stats["ok"] and not self._paused and not held:
                deadline = current["started"] + measured / stats["ok"] * (total - done)
            self.task_status.emit(dict(
                phase="画面修复", indices=[s["index"] for s in slots],
                detail="、".join(s["name"] for s in slots), slots=[dict(s) for s in slots],
                item_started=current["started"] if current else None,
                eta_deadline=deadline, samples=stats["ok"] if n == 1 else 0,
                paused=paused, waiting_memory=waiting,
                completed=done, total=total, progress=int(100 * done / max(total, 1)),
                success=stats["ok"], failed=stats["fail"],
            ))

        def update_slot(wid, pct):
            with lock:
                slot = active.get(wid)
                if slot is None or self._stopped or pct <= slot.get("percent", -1):
                    return
                slot["percent"] = pct
                publish()

        self._update_slot = update_slot
        publish()

        def gate():
            """显存门控：占用过高时等待。返回是否因为停止而退出。"""
            nonlocal held
            while not self._stopped:
                with lock:
                    if not pending:
                        return True
                    if self._paused:
                        publish()
                        lock.wait_for(lambda: not self._paused or self._stopped or not pending)
                    if self._stopped or not pending:
                        return True
                if not cfg.lada_vram_gate or not str(cfg.lada_device).startswith("cuda"):
                    return False
                used = gpu.vram_used_gb(cfg.lada_device)
                with lock:
                    allowed = self._vram_gate.allow(used)
                    held = not allowed
                    if allowed:
                        return False
                    publish()
                    first = not stats["stopped_by_gate"]
                    stats["stopped_by_gate"] = True
                    if first:
                        self.log.emit(f"显存占用 {used:.1f} GB，超过阈值，暂缓启动新任务…")
                    lock.wait_for(lambda: self._stopped or self._paused or not pending, timeout=2)
            return True

        def body():
            nonlocal measured
            wid = threading.current_thread().name
            while not self._stopped:
                try:
                    if gate():
                        return
                except Exception as exc:
                    with lock:
                        stats["error"] = f"启动任务失败：{exc}"
                        pending.clear()
                        lock.notify_all()
                    return
                with lock:
                    if not pending or self._stopped:
                        return
                    if self._paused:
                        continue
                    index, path = pending.popleft()
                    active[wid] = dict(index=index, name=Path(path).name, started=monotonic())
                    if not pending:
                        lock.notify_all()
                    publish()
                self.log.emit("")
                self.log.emit(f"[{datetime.now():%H:%M:%S}] {wid} 开始：{Path(path).name}")
                try:
                    ok, note = self._one(path, wid)
                except Exception as exc:
                    ok, note = False, str(exc) or type(exc).__name__
                with lock:
                    slot = active.pop(wid)
                    if self._stopped and not ok:
                        publish()
                        return
                    if ok:
                        measured += max(0.0, monotonic() - slot["started"])
                        stats["ok"] += 1
                        if note:
                            stats.setdefault("outputs", {})[path] = note
                    else:
                        stats["fail"] += 1
                        stats["fails"].append((path, note))
                    publish()
                    self.progress.emit(int((stats["ok"] + stats["fail"]) / total * 100))
                self.file_done.emit(path, ok, note)

        threads = [
            threading.Thread(target=body, name=f"lada-{i + 1}", daemon=True) for i in range(n)
        ]
        started = []
        try:
            for t in threads:
                t.start()
                started.append(t)
        finally:
            for t in started:
                t.join()

        # Restore input order even if independent slots ended out of order.
        if stats.get("outputs"):
            outputs = stats["outputs"]
            stats["outputs"] = {p: outputs[p] for p in self.videos if p in outputs}
        cancelled = self._stopped
        if not cancelled and stats["ok"] + stats["fail"] != total:
            stats.setdefault("error", "后台处理提前退出，部分文件未处理")
            self.log.emit(stats["error"])
        elif cancelled:
            self.log.emit("已停止，队列中剩余文件未处理。")
        else:
            self.log.emit("")
            self.log.emit(f"全部完成：成功 {stats['ok']} / 失败 {stats['fail']}")

    def _one(self, path: str, wid: str) -> tuple:
        """处理单个视频，返回 ``(是否成功, 说明)``。"""
        cfg = self.cfg
        video = Path(path)
        original = MediaSource(video)
        from utils.file_ops import mapped_output_directory

        out_dir = mapped_output_directory(path, cfg.lada_output_dir, self.videos)
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return False, f"输出目录不可用：{e}"

        # 每个并发槽位用各自的临时目录：共用会让 Lada 的中间文件互相覆盖
        temp_dir = cfg.lada_temp_dir or out_dir / "_tmp"
        if n_slots(self.cfg) > 1:
            temp_dir = Path(temp_dir) / wid.replace("lada-", "w")

        pattern = cfg.lada_output_pattern or lada_tool.OUTPUT_PATTERN
        if self.options is not None and "--output-file-pattern" not in self.options:
            pattern = lada_tool.OUTPUT_PATTERN
        expected = Path(out_dir) / pattern.replace("{orig_file_name}", video.stem)
        from utils.file_ops import path_key

        if path_key(expected) == path_key(video):
            return False, "输出与原文件路径相同，已拒绝覆盖"
        if expected.exists():
            return False, "已有恢复产物，请先审阅或移走；本次没有生成新文件"

        import tempfile
        from utils.file_ops import safe_replace

        if self.options is not None and "--output" not in self.options:
            return False, "该工具不能指定隔离输出目录，已拒绝运行"
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            return False, "输出命名必须位于指定目录内"
        with tempfile.TemporaryDirectory(prefix=".toolkit-lada-", dir=out_dir) as staging_dir:
            staged = Path(staging_dir) / pattern.replace("{orig_file_name}", video.stem)
            last_pct, last_emit = -1, 0.0

            def progress(pct):
                nonlocal last_pct, last_emit
                now = monotonic()
                if self._stopped or pct <= last_pct:
                    return
                last_pct = pct
                if self._update_slot:
                    self._update_slot(wid, pct)
                # Preserve the latest observed percentage in the task record,
                # even if this legacy per-file signal is coalesced.
                if pct == 100 or now - last_emit >= .12:
                    last_emit = now
                    self.file_progress.emit(path, pct)

            result = lada_tool.run_one(
                self.cli_path,
                path,
                staging_dir,
                options=self.options,
                device=cfg.lada_device,
                encoding_preset=cfg.lada_encoding_preset,
                detection_model=cfg.lada_detection_model,
                restoration_model=cfg.lada_restoration_model,
                max_clip_length=cfg.lada_max_clip_length,
                fp16=cfg.lada_fp16,
                temporary_dir=str(temp_dir),
                detect_face_mosaics=cfg.lada_detect_face_mosaics,
                mp4_fast_start=cfg.lada_mp4_fast_start,
                output_pattern=pattern,
                on_line=lambda line: self._on_tool_line(line, wid),
                progress=progress,
                should_stop=lambda: self._stopped,
                cpu_affinity=self.affinity_cores or None,
            )
            self._output.flush()
            if result.get("error") or result.get("code") != 0 or self._stopped:
                return False, result.get("error") or "Lada失败或已停止"
            original.verify()
            if not staged.is_file() or not staged.stat().st_size:
                return False, "未生成有效的新产物"
            if staged.is_symlink() or not staged.resolve().is_relative_to(Path(staging_dir).resolve()):
                return False, "修复产物指向隔离目录以外，已拒绝安装"
            if cfg.lada_validate_output:
                ok, why = lada_tool.validate_output_timing(
                    path, staged, self.ffprobe, should_stop=lambda: self._stopped
                )
                if not ok:
                    return False, why + "（原视频已保留）"
            installed = safe_replace(
                staged,
                expected,
                validator=original.verify,
                allow_overwrite=False,
                should_stop=lambda: self._stopped,
                kind="lada_generate",
            )
            if not installed["ok"]:
                return False, installed["error"]
        self.log.emit(f"新产物已生成：{expected}")
        # Return the actual destination. It can have a custom pattern or a
        # collision-safe subdirectory even when the original names match.
        return True, str(expected)

    def _on_tool_line(self, line: str, slot="") -> None:
        text = (line or "").rstrip()
        if text:
            self._output.append(f"    │ {slot} {text}")


def n_slots(cfg) -> int:
    """并发槽位数（与 :meth:`LadaRestoreWorker.run` 里的一致）。"""
    return max(1, min(4, int(getattr(cfg, "lada_parallel_workers", 1) or 1)))


def p_core_threads() -> list:
    """兼容旧名字：等价于自动模式的绑核结果。

    真正的判定逻辑在 :mod:`utils.cpu_affinity` —— 那边会先走 Windows API 读
    真实拓扑，读不到才退回启发式。**这里原来的启发式在本机的混合架构 CPU 上
    算不出 P 核（逻辑核数 ≠ 物理核数 × 2），会静默退回"全部核心"，
    等于绑核没生效**，所以换成精确探测。
    """
    return cpu_affinity.detect_affinity("auto")["cores"]
