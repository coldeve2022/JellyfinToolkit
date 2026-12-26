"""Bounded transfers between external media tools, worker threads and Qt."""
from __future__ import annotations

import threading
from time import monotonic


class ToolLogBuffer:
    """Send an initial line, then bounded batches. Flush quiet tails on a timer."""

    def __init__(self, emit):
        self._emit = emit
        self._lock = threading.Lock()
        self._lines = []
        self._size = 0
        self._last = None
        self._timer = None

    def append(self, line):
        if not line:
            return
        with self._lock:
            self._lines.append(line)
            self._size += len(line)
            if (self._last is None or monotonic() - self._last >= .15
                    or len(self._lines) >= 160 or self._size >= 32768):
                self._send()
            elif self._timer is None:
                self._timer = threading.Timer(.15, self._expired)
                self._timer.daemon = True
                self._timer.start()

    def _send(self):
        if self._lines:
            self._emit("\n".join(self._lines))
            self._lines.clear()
            self._size = 0
            self._last = monotonic()

    def _expired(self):
        with self._lock:
            if self._timer is threading.current_thread():
                self._timer = None
                self._send()

    def flush(self):
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            self._send()


def probe_output(cmd, timeout, should_stop):
    """Preserve whole help pages irrespective of the console's rolling log limit."""
    from utils.proc import run_streaming

    if should_stop():
        return -1, "已取消"
    lines = []
    size = 0

    def receive(line):
        nonlocal size
        size += len(line) + 1
        if size <= 2_000_000:
            lines.append(line)

    result = run_streaming(cmd, on_line=receive, timeout=timeout,
                           should_stop=lambda: should_stop() or size > 2_000_000)
    if size > 2_000_000:
        return -1, "探测输出异常过长，无法确认参数"
    if should_stop() or result.get("stopped"):
        return -1, "已取消"
    if result.get("error") or result.get("timed_out"):
        return -1, result.get("error") or "探测超时"
    return result["code"], "\n".join(lines)
