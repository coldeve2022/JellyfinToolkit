"""Shared text filtering and numeric sorting without losing action identities."""
from PySide6.QtCore import Qt, QTimer, QItemSelection, QItemSelectionModel
from PySide6.QtWidgets import QWidget, QHBoxLayout, QLineEdit, QLabel, QTableWidgetItem


class PathNumberItem(QTableWidgetItem):
    """UserRole remains the action path; numeric comparison has its own role."""
    def __init__(self, text, number, path):
        super().__init__(str(text))
        self.setData(Qt.UserRole, path)
        self.setData(Qt.UserRole + 3, float(number or 0))

    def __lt__(self, other):
        return float(self.data(Qt.UserRole + 3) or 0) < float(other.data(Qt.UserRole + 3) or 0)


class TableSearch(QWidget):
    def __init__(self, tables, parent=None):
        super().__init__(parent)
        self.tables = list(tables)
        self._pending = QTimer(self)
        self._pending.setSingleShot(True)
        self._pending.timeout.connect(self.apply)
        self._search_rows = {}
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.input = QLineEdit()
        self.input.setPlaceholderText("搜索当前表格：名称、标签、理由或路径…")
        self.input.setClearButtonEnabled(True)
        self.count = QLabel()
        row.addWidget(self.input, 1)
        row.addWidget(self.count)
        self.input.textChanged.connect(self.apply)
        for table in self.tables:
            for signal in (table.model().rowsInserted, table.model().rowsRemoved,
                           table.model().modelReset, table.model().dataChanged,
                           table.model().layoutChanged):
                signal.connect(self.schedule)

    def schedule(self, *args):
        if self._search_rows:
            self._search_rows.clear()
        if not self._pending.isActive():
            self._pending.start(0)

    def ensure_current(self):
        """A plan may be requested synchronously after a sort or data change."""
        if self._pending.isActive():
            self.apply()

    def apply(self, *args):
        self._pending.stop()
        words = self.input.text().casefold().split()
        visible = total = 0
        for table in self.tables:
            if not words and not table.verticalHeader().hiddenSectionCount():
                visible += table.rowCount()
                total += table.rowCount()
                continue
            if words and table not in self._search_rows:
                rows = []
                for row in range(table.rowCount()):
                    values = []
                    for column in range(table.columnCount()):
                        item = table.item(row, column)
                        if item:
                            values.extend((item.text(), item.toolTip()))
                    rows.append(" ".join(values).casefold())
                self._search_rows[table] = rows
            corpus = self._search_rows.get(table)
            dropped = QItemSelection()
            selected = {index.row() for index in table.selectionModel().selectedRows()}
            model = table.model()
            for row in range(table.rowCount()):
                show = not words or all(word in corpus[row] for word in words)
                if table.isRowHidden(row) == show:
                    table.setRowHidden(row, not show)
                if not show and row in selected:
                    dropped.select(model.index(row, 0), model.index(row, table.columnCount() - 1))
                total += 1
                visible += int(show)
            if not dropped.isEmpty():
                table.selectionModel().select(dropped, QItemSelectionModel.Deselect)
        self.count.setText(f"显示 {visible} / {total} 行")
