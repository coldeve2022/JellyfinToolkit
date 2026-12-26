"""Keep broad tool searches off the GUI thread and out of page construction."""

from pathlib import Path

from PySide6.QtCore import QObject, Slot

from ui.services import CallWorker, after_stopped, busy, start_task


class ToolDiscovery(QObject):
    """A manual path takes priority. A fallback is valid only for the same input."""

    def __init__(self, owner, filename, find):
        super().__init__(owner)
        self.page = owner
        self.filename = filename
        self.find = find
        self._found = None
        self._revision = 0
        self._version = None
        owner.input_tool.textChanged.connect(self._invalidate)
        owner.input_tool.editingFinished.connect(owner._refresh_tool_status)

    @Slot()
    def _invalidate(self):
        self._revision += 1
        self._found = None
        self._version = None
        self.page.tool_options = None
        self.page.lbl_tool.setText("路径已更改，工具能力尚未检测。")
        if hasattr(self.page, "btn_patch"):
            self.page.btn_patch.setEnabled(False)
            self.page.lbl_patch.clear()

    def current(self):
        """Only stat explicit candidates. Never enumerate drives here."""
        if self._found is not None:
            if Path(self._found).is_file():
                return self._found
            self._invalidate()
        value = self.page.input_tool.text().strip().strip('"')
        if value:
            path = Path(value)
            try:
                if path.is_file():
                    return path
                if (path / self.filename).is_file():
                    return path / self.filename
            except (OSError, ValueError):
                pass
        return None

    def for_action(self, resume):
        """Resume a requested action only after the search released its task slot."""
        if busy(self.page):
            return None
        tool = self.current()
        if not tool:
            if self.page.input_tool.text().strip():
                self.page.lbl_status.setText("指定的工具不存在，请重新浏览或使用自动查找。")
                self.page.btn_tool.setChecked(True)
                return None
            self._search(resume)
        else:
            try:
                detail = Path(tool).stat()
                version = (str(tool), detail.st_size, detail.st_mtime_ns)
            except OSError:
                version = None
            if self._version != version:
                self.page.tool_options = None
                self._version = version
                self.page._refresh_tool_status()
        return tool

    def autodetect(self):
        if not busy(self.page):
            self._search(None)

    def _search(self, resume):
        page = self.page
        value = page.input_tool.text().strip()
        find, filename = self.find, self.filename

        def discover(cancel):
            path = find(value, should_stop=cancel)
            return {"path": path, "error": "" if path else f"未找到 {filename}，请手动指定路径。"}

        worker = page._search_worker = CallWorker(discover)
        worker.tool_revision = self._revision
        worker.on_found = resume
        worker.result.connect(self._result)
        worker.error.connect(page.log_panel.log_error)
        start_task(page, worker, f"查找 {self.filename}")

    @Slot(object)
    def _result(self, info):
        worker = self.sender()
        page = self.page

        def finish():
            if (worker is not page._search_worker or worker._stopped
                    or worker.tool_revision != self._revision):
                return
            if not info["path"]:
                page.log_panel.log_warning(info["error"])
                page.lbl_tool.setText(info["error"])
                page.lbl_status.setText("未找到工具，请检查路径。")
                page.btn_tool.setChecked(True)
                return
            # Automatic fallback is session-local. Only the explicit “自动检测”
            # command writes the discovered path into the user's configuration.
            if worker.on_found is None:
                page._on_tool_search(info)
                return
            self._found = Path(info["path"])
            page._refresh_tool_status()
            worker.on_found()

        after_stopped(page, finish)
