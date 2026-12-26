"""No external AI or credentials: exercise the actual client on loopback only."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from PySide6.QtWidgets import QWidget
from ui.services import TaskManager, busy
from utils.ai_profile import AIProfileStore
from utils.ai_scoring import AIScoreStore
from workers.ai import AIReportWorker, AIRecheckWorker, AITasteWorker
from workers.ai_score import AIScoreWorker


@pytest.fixture
def api():
    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, request["model"]))
            status, content = replies.pop(0)
            data = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    replies, calls = [], []
    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield (f"http://127.0.0.1:{server.server_port}/v1", "", "fixture"), replies
        finally:
            server.shutdown()
            thread.join(2)
        assert all(call == ("/v1/chat/completions", "fixture") for call in calls)
        assert not replies


def run(qtbot, worker):
    owner = QWidget()
    qtbot.addWidget(owner)
    manager = TaskManager.instance()
    results = []
    worker.finished.connect(results.append)
    assert manager.submit(worker, owner, "模拟 AI")
    qtbot.waitUntil(lambda: not busy(owner), timeout=4000)
    (result,) = results
    return result, manager.records[-1]["status"]


@pytest.mark.parametrize(
    "code,content,expected",
    [
        (200, "两条样本不足以推断长期偏好。", "succeeded"),
        (200, "   ", "failed"),
        (200, None, "failed"),
        (503, "internal text", "failed"),
    ],
)
def test_report_status(api, qtbot, code, content, expected):
    connection, replies = api
    replies.append((code, content))
    worker = AIReportWorker({"n_pos": 2}, *connection)
    reports = []
    worker.result.connect(reports.append)
    result, status = run(qtbot, worker)
    assert result["status"] == status == expected
    assert reports == ([content] if code == 200 and content and content.strip() else [])
    assert "internal text" not in str(result)


def test_empty_taste_does_not_erase_prior_preference(api, qtbot, tmp_path):
    connection, replies = api
    replies.extend(
        [
            (200, '{"liked":[{"kind":"tag","value":"Travel"}],"disliked":[]}'),
            (200, '{"liked":[],"disliked":[]}'),
        ]
    )
    path = tmp_path / "ai.db"
    assert run(qtbot, AITasteWorker({}, path, *connection))[1] == "succeeded"
    assert run(qtbot, AITasteWorker({}, path, *connection))[1] == "failed"
    assert AIProfileStore(path).load()["liked_keys"] == {("tag", "Travel")}


def test_partial_score_is_not_complete_and_preserves_missing_entries(api, qtbot, tmp_path):
    connection, replies = api
    replies.extend(
        [
            (200, '[{"i":1,"score":0.5},{"i":2,"score":0.8}]'),
            (200, '[{"i":1,"score":0.2},{"i":99,"score":0.1}]'),
        ]
    )
    path = tmp_path / "scores.db"
    candidates = [{"item_id": i, "name": i, "num": i} for i in ("one", "two")]
    for expected in ("succeeded", "failed"):
        result, status = run(qtbot, AIScoreWorker(candidates, "fixture", "test", path, *connection))
        assert status == expected
    assert result["scored"] == 1
    assert AIScoreStore(path).get("one") == 0.2
    assert AIScoreStore(path).get("two") == 0.8


def test_recheck_complete_empty_and_partial(api, qtbot):
    connection, replies = api
    candidates = [{"item_id": "a"}, {"item_id": "b"}]
    for text, expected, count in [
        ('[{"i":1,"verdict":"KEEP"},{"i":2,"verdict":"UNSURE"}]', "succeeded", 2),
        ("[]", "failed", 0),
        ('[{"i":1,"verdict":"KEEP"}]', "failed", 1),
    ]:
        replies.append((200, text))
        worker = AIRecheckWorker(candidates, *connection)
        verdicts = []
        worker.verdict.connect(verdicts.append)
        result, status = run(qtbot, worker)
        assert status == expected
        assert len(verdicts) == result["ok"] == count


def test_report_page_ends_waiting_on_error_and_can_retry(api, qtbot):
    from config import ToolkitConfig
    from tests.test_round2_library import choose
    from ui.pages.profile import ProfilePage
    from ui.services import invalidate_snapshots
    from utils.library import Item

    connection, replies = api
    replies.extend([(200, " "), (200, "仅有一条收藏。")])
    cfg = ToolkitConfig(ai_enabled=True, ai_base_url=connection[0], ai_model=connection[2])
    page = ProfilePage(cfg)
    qtbot.addWidget(page)
    try:
        page._on_done(
            {"items": [Item("one", "fixture", "", "Movie", 2025, is_favorite=True)], "results": []}
        )
        page.resize(960, 720)
        page.show()
        for expected in ("报告生成失败", "仅有一条收藏。"):
            choose(page._action_footer.more, page.btn_ai)
            qtbot.waitUntil(lambda: not busy(page), timeout=4000)
            assert expected in page.ai_report.toPlainText()
            assert page.btn_ai.isEnabled() and page.ai_report.isVisible()
    finally:
        invalidate_snapshots()


def test_cancelled_review_does_not_start_next_batch(qtbot, monkeypatch):
    from config import ToolkitConfig
    from ui.pages.review import ReviewPage

    page = ReviewPage(ToolkitConfig())
    qtbot.addWidget(page)
    page._ai_review_pool = [[{}], [{}]]
    page.btn_ai_review.setEnabled(False)
    monkeypatch.setattr(page, "_run_review_batch", lambda: pytest.fail("unexpected continuation"))
    page._on_review_batch_done({"cancelled": True, "error": None})
    assert page.btn_ai_review.isEnabled() and not page._ai_review_pool
    assert "取消" in page.log.toPlainText()
