"""Qt bridge to the same task manager, history and cancellation controls as other tools."""
from copy import deepcopy
from queue import Empty, SimpleQueue

from PySide6.QtCore import QThread, Signal

from automation.intake import Pipeline, Store, ACTIONS


class IntakeWorker(QThread):
    task_status = Signal(object)
    result = Signal(object)
    log = Signal(str)

    def __init__(self, cfg, action, batch_id, **args):
        super().__init__()
        self.cfg = deepcopy(cfg)
        self.intake_id = batch_id
        self.action, self.args = action, args
        self.private_inputs = ("cfg",)
        self._stopped = False
        self._commands = SimpleQueue()
        self.monitoring_stopped = False

    def stop(self):
        self._stopped = True
        self.requestInterruption()

    def command(self, value):
        self._commands.put(value)

    def _read_command(self):
        try:
            return self._commands.get_nowait()
        except Empty:
            return ""

    def run(self):
        pipe = Pipeline(self.cfg, cancel=lambda: self._stopped, log=self.log.emit,
                        notify=self.task_status.emit, command=self._read_command)
        outcome = dict(status="succeeded", error="", changed=False)
        try:
            self.task_status.emit(dict(phase=ACTIONS[self.action], progress=None, detail=""))
            pipe.execute(self.action, self.intake_id, **self.args)
            if pipe.problems:
                outcome.update(status="failed", error="；".join(dict.fromkeys(pipe.problems))[:900])
        except InterruptedError as exc:
            outcome.update(status="cancelled", cancelled=True, error=str(exc) or "任务已停止")
        except Exception as exc:
            outcome.update(status="failed", error=str(exc) or type(exc).__name__)
        finally:
            outcome["changed"] = pipe.changed
            if pipe.batch:
                try:
                    outcome["batch"] = Store().load(self.intake_id)
                except Exception as exc:
                    outcome.update(status="failed", error=f"无法复核保存结果，请检查批次目录。{exc}")
            if outcome.get("batch", {}).get("phase") == "monitor" and self.action != "load":
                self.monitoring_stopped = True
                outcome.update(status="interrupted", error="已停止监看，映简可能仍在运行。重连后核对。"
                               + outcome.get("error", ""))
            if outcome["error"]:
                self.log.emit(outcome["error"])
            self.stats = {k: v for k, v in outcome.items() if k != "batch"}
            if pipe.handoff and not self._stopped and outcome["status"] == "succeeded":
                outcome["handoff"] = pipe.handoff
            self.result.emit(outcome)
