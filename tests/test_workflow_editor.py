"""Offline workflow editor. Exercise Qt dispatch, actual template storage and task handoffs."""

from copy import deepcopy

import pytest
from PySide6.QtCore import Qt, QTimer, QPoint, QAbstractAnimation
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QScrollArea, QCheckBox

from automation.intake import Store
from automation.intake_workflow import Templates
from main import _register_pages
from tests.test_input_workflows_followup import drop_urls
from tests.test_intake_flow import setup_flow as setup_flow
from tests.test_intake_library import case as library_case, media as media, sql  # noqa: F401
from tests.test_intake_ui import host as host, wait
from tests.test_round2_shell import click, nav
from ui.main_window import MainWindow
from ui.services import TaskManager


def _section(page, index):
    bar = page.sections
    QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(index).center())
    QApplication.processEvents()
    assert bar.currentIndex() == index and page.modes.currentIndex() == index


def _open(w):
    page = nav(w, 16)
    _section(page, 2)
    assert (
        page.editor.isVisible() and not page.intake.isVisible() and not page.btn_audit.isVisible()
    )
    return page


def _toggle(editor, key, value=True):
    box = editor.boxes[key]
    if box.isChecked() != value:
        scroll = editor.findChild(QScrollArea)
        scroll.ensureWidgetVisible(box, 0, 4)
        click(box)
    assert box.isChecked() == value


def _empty(editor):
    # Explicit selections keep this independent of the initial recipe.
    for key in ("cleanup", "generate", "subtitles", "compress", "apply", "pair", "verify"):
        _toggle(editor, key, False)


def _choose(combo, data):
    i = combo.findData(data)
    assert i >= 0 and combo.isEnabled()
    QTest.mouseClick(combo, Qt.LeftButton, pos=QPoint(combo.width() - 10, combo.height() // 2))
    view = combo.view()
    assert view.isVisible()
    QTest.keyClick(view, Qt.Key_Home)
    for _ in range(i):
        QTest.keyClick(view, Qt.Key_Down)
    QTest.keyClick(view, Qt.Key_Return)
    QApplication.processEvents()
    assert combo.currentData() == data


def _answer(button, prompt, agree):
    """macOS sheets may ignore a window title. Check the action and template in the body."""
    seen = []

    def answer():
        dialog = QApplication.activeModalWidget()
        if isinstance(dialog, QMessageBox):
            timer.stop()
            seen.append(
                (
                    dialog.text(),
                    dialog.standardButtons(),
                    dialog.standardButton(dialog.defaultButton()),
                )
            )
            control = dialog.button(QMessageBox.Yes if agree else QMessageBox.No)
            if control:
                QTest.mouseClick(control, Qt.LeftButton)
            else:
                dialog.reject()

    timer = QTimer()
    timer.timeout.connect(answer)
    timer.start(10)
    try:
        click(button)
    finally:
        timer.stop()
    [(body, controls, default)] = seen
    assert prompt in body
    assert controls == QMessageBox.Yes | QMessageBox.No
    assert default == QMessageBox.No


def _search(w, text):
    QTest.keyClick(w, Qt.Key_K, Qt.ControlModifier)
    assert w.nav_search.hasFocus()
    event = QInputMethodEvent()
    event.setCommitString(text)
    QApplication.sendEvent(w.nav_search, event)
    assert w.nav_search.text() == text
    QTest.keyClick(w.nav_search, Qt.Key_Return)
    QApplication.processEvents()
    assert w.stack.currentIndex() == 16 and not w.nav_search.text()
    return w._pages[16]


def _pin_pair(editor):
    _empty(editor)
    _toggle(editor, "pair")
    editor.name.setText("只看配对")
    if not editor.default.isChecked():
        click(editor.default)
    click(editor.save_button)
    assert editor.store.get()["steps"] == ["pair"]
    return editor.store.get()


def test_required_checks_follow_explicit_writes_and_remove_dependents(host):
    w, src, dst = host
    page = _open(w)
    e = page.editor
    _empty(e)
    e.name.setText("山海纪行")
    assert not e.files.isEnabled() and not e.save_button.isEnabled()
    assert not e.boxes["generate"].isEnabled() and not e.boxes["cleanup"].isEnabled()
    _toggle(e, "apply")
    assert e.current()["steps"] == ["pair", "apply", "verify"]
    assert not e.boxes["verify"].isEnabled()
    _toggle(e, "subtitles")
    _toggle(e, "generate")
    assert not e.boxes["cleanup"].isEnabled() and not e.backend.isEnabled()
    _toggle(e, "compress")
    _choose(e.backend, "yingjian")
    _toggle(e, "cleanup")
    assert e.current()["steps"] == [
        "pair",
        "apply",
        "compress",
        "verify",
        "subtitles",
        "generate",
        "cleanup",
    ]
    assert e.current()["backend"] == "yingjian"
    _toggle(e, "pair", False)
    assert not e.boxes["apply"].isChecked()
    assert not e.boxes["generate"].isChecked() and not e.boxes["cleanup"].isChecked()
    assert e.current()["steps"] == ["compress", "verify", "subtitles"]
    _toggle(e, "compress", False)
    assert not e.backend.isEnabled() and e.current()["backend"] == "local"
    _toggle(e, "subtitles", False)
    assert e.boxes["verify"].isEnabled()
    assert not TaskManager.instance().running() and not Store().recent()
    assert src.read_bytes() == b"a" * 18000 and dst.read_bytes() == b"b" * 5000


def test_template_switch_reopen_confirm_update_and_delete(host, qtbot, tmp_path):
    w, src, dst = host
    e = _open(w).editor
    assert e.store.path.is_relative_to(tmp_path) and e.store.get() is None
    original = _pin_pair(e)
    _choose(e.saved, "")
    _empty(e)
    _toggle(e, "compress")
    _choose(e.backend, "yingjian")
    e.name.setText("测试压缩")
    if e.default.isChecked():
        click(e.default)
    click(e.save_button)
    second = e.current()
    assert second["steps"] == ["compress", "verify"] and e.store.get() == original
    _choose(e.saved, original["name"])
    assert e.current() == original and e.default.isChecked()
    w.close()
    reopened = MainWindow(deepcopy(w.cfg))
    qtbot.addWidget(reopened)
    _register_pages(reopened, reopened.cfg)
    reopened.resize(900, 600)
    reopened.show()
    reopened.activateWindow()
    QApplication.processEvents()
    ed = _open(reopened).editor
    assert ed.current() == original and ed.default.isChecked()
    _choose(ed.saved, second["name"])
    assert ed.current() == second and ed.backend.currentData() == "yingjian"
    assert not ed.default.isChecked()
    _toggle(ed, "subtitles")
    _answer(ed.save_button, "更新「测试压缩」", False)
    assert Templates().get(second["name"]) == second
    click(ed.default)
    _answer(ed.save_button, "更新「测试压缩」", True)
    assert Templates().get() == ed.current() and ed.current()["steps"] == [
        "compress",
        "verify",
        "subtitles",
    ]
    _answer(ed.remove_button, "删除「测试压缩」", False)
    assert Templates().get() == ed.current()
    _answer(ed.remove_button, "删除「测试压缩」", True)
    assert Templates().get() is None and Templates().list() == [original["name"]]
    assert src.exists() and dst.exists() and not Store().recent()


def test_saved_sidebar_default_distinct_from_unsaved_editor_and_library_transfer(host, qtbot):
    w, src, dst = host
    page = _open(w)
    recipe = _pin_pair(page.editor)
    _toggle(page.editor, "apply")
    assert page.editor.current() != recipe
    before = (src.read_bytes(), dst.read_bytes(), sql(w.cfg, "SELECT * FROM BaseItems"))
    assert w.open_queue("自动化工作台", [str(src), str(src)])
    p = page.intake
    wait(p, qtbot, "paired")
    saved = deepcopy(p.batch)
    assert p.isVisible() and saved["workflow"] == recipe
    assert saved["inputs"] == [str(src)] and saved["route"] == "pair"
    assert p.next_action == "export" and not p.review_route.isVisible()
    assert w.open_intake([str(src)])
    wait(p, qtbot, "paired")
    assert p.batch["id"] != saved["id"] and not p.batch.get("workflow")
    assert p.batch["route"] == "full" and p.next_action == "apply"
    assert p.batch["rows"][0]["dst"] == str(dst)
    assert Store().load(saved["id"]) == saved
    assert before == (src.read_bytes(), dst.read_bytes(), sql(w.cfg, "SELECT * FROM BaseItems"))


def test_sidebar_native_drop_and_editor_drop_have_separate_workflows(host, qtbot):
    w, src, dst = host
    page = _open(w)
    original = _pin_pair(page.editor)
    _toggle(page.editor, "apply")
    draft = page.editor.current()
    assert all(drop_urls(page.editor, [src]))
    qtbot.waitUntil(lambda: page.intake.batch is not None)
    wait(page.intake, qtbot, "paired")
    key = page.intake.batch["id"]
    assert page.intake.batch["workflow"] == draft and page.intake.next_action == "apply"
    assert all(drop_urls(w._nav_buttons[16], [src]))
    qtbot.waitUntil(lambda: page.intake.batch["id"] != key)
    wait(page.intake, qtbot, "paired")
    assert page.intake.batch["workflow"] == original and page.intake.next_action == "export"
    assert dst.read_bytes() == b"b" * 5000


def test_ctrl_k_template_query_and_file_picker_use_current_draft(host, qtbot, monkeypatch):
    w, src, dst = host
    page = _search(w, "我的流程")
    assert page.editor.isVisible() and not w.scope_bar._dialog
    editor = page.editor
    _empty(editor)
    _toggle(editor, "apply")
    _toggle(editor, "subtitles")
    editor.name.setText("不保存的草稿")
    recipe = editor.current()
    nav(w, 0)
    assert _search(w, "流程模板").editor.current() == recipe
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *args: ([str(src)], ""))
    click(editor.files)
    wait(page.intake, qtbot, "paired")
    assert page.intake.batch["workflow"] == recipe
    assert page.intake.isVisible() and page.sections.currentIndex() == 1
    assert page.intake.batch["route"] == "original" and page.intake.next_action == "apply"
    assert not Templates().list() and dst.read_bytes() == b"b" * 5000


def test_workflow_search_alias_starts_in_editor_from_fresh_window(host):
    w, _, _ = host
    page = _search(w, "工作流")
    assert page.sections.currentIndex() == 2 and page.editor.isVisible()
    assert not page.intake.running and not Store().recent()


def test_step_row_hit_area_keyboard_and_retargeting_match_checked_state(host):
    w, _, _ = host
    e = _open(w).editor
    _empty(e)
    step = e.boxes["apply"]
    assert isinstance(step, QCheckBox) and step.accessibleName() == step.text()
    geometry = step.geometry()
    far_right = QPoint(step.width() - 4, step.height() // 2)
    assert far_right.x() > step.fontMetrics().horizontalAdvance(step.text()) + 40
    QTest.mouseClick(step, Qt.LeftButton, pos=far_right)
    assert (
        step.isChecked() and step._level == 1 and step._fade.state() == QAbstractAnimation.Stopped
    )
    assert e.boxes["pair"].isChecked() and e.boxes["verify"].isChecked()
    assert not e.boxes["verify"].isEnabled() and e.boxes["verify"]._level == 1
    w.setProperty("reduceMotion", False)
    step.setFocus()
    QTest.keyClick(step, Qt.Key_Space)
    assert step.hasFocus() and not step.isChecked()
    step._fade.setCurrentTime(44)
    level = step._level
    assert 0 < level < 1
    QTest.keyClick(step, Qt.Key_Space)
    assert step.isChecked() and step._level == pytest.approx(level)
    step._fade.setCurrentTime(step._fade.duration())
    assert step._level == 1 and step.geometry() == geometry
    assert not Store().recent() and not Templates().list()


def test_invalid_draft_never_falls_back_to_pinned_workflow(host):
    w, src, dst = host
    page = _open(w)
    editor = page.editor
    pinned = _pin_pair(editor)
    _toggle(editor, "verify")
    assert not editor.files.isEnabled() and not editor.save_button.isEnabled()
    assert "入库" in editor.notice.text()
    drop_urls(editor, [src])
    QTest.qWait(75)
    assert not page.intake.running and not page.intake.batch
    assert not Store().recent() and editor.store.get() == pinned
    assert editor.isVisible() and dst.read_bytes() == b"b" * 5000
    _toggle(editor, "verify", False)
    editor.name.setText("草稿/带路径")
    assert not editor.save_button.isEnabled() and not editor.files.isEnabled()
    assert Templates().list() == [pinned["name"]]


def test_unpin_restores_sidebar_pairing_without_changing_prior_batches(host, qtbot):
    w, src, dst = host
    page = _open(w)
    original = _pin_pair(page.editor)
    assert w.open_queue("自动化工作台", [str(src)])
    wait(page.intake, qtbot, "paired")
    saved = deepcopy(page.intake.batch)
    _section(page, 2)
    click(page.editor.default)
    _answer(page.editor.save_button, "更新「只看配对」", True)
    assert Templates().get() is None and Templates().get(original["name"]) == original
    assert w.open_queue("自动化工作台", [str(src)])
    wait(page.intake, qtbot, "paired")
    assert page.intake.batch["id"] != saved["id"] and not page.intake.batch.get("workflow")
    assert page.intake.next_action == "apply" and page.intake.batch["route"] == "full"
    assert Store().load(saved["id"]) == saved and dst.read_bytes() == b"b" * 5000


@pytest.mark.parametrize("size", [(900, 600), (1100, 720), (1280, 820)])
def test_tabs_do_not_move_and_saved_default_remains_visible(host, size):
    w, _, _ = host
    w.resize(*size)
    page = _open(w)
    e = page.editor
    original = _pin_pair(e)
    for step in ("apply", "compress", "subtitles", "generate", "cleanup"):
        _toggle(e, step)
    QApplication.processEvents()
    assert original["name"] in e.pinned.text()
    assert e.pinned.width() >= e.pinned.fontMetrics().horizontalAdvance(e.pinned.text())
    origin = page.sections.mapTo(w, QPoint())
    for index, control in ((0, page.btn_audit), (1, page.intake.files_button), (2, e.files)):
        _section(page, index)
        QTest.qWait(40)
        assert page.sections.mapTo(w, QPoint()) == origin
        assert control.isVisible() and control.isEnabled()
        center = control.mapTo(w, control.rect().center())
        assert w.rect().contains(center) and w.childAt(center) is control
        assert all(
            not scroll.horizontalScrollBar().maximum()
            for scroll in page.findChildren(QScrollArea)
            if scroll.isVisible()
        )
