"""Exercise source checks through the Qt task manager, using mock transports only."""

from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QWidget

from censor.releases import sources, transport
from config import ToolkitConfig
from ui.censor_release import ConnectionCheck
from ui.services import TaskManager


@pytest.fixture
def check(qtbot, monkeypatch):
    owner = QWidget()
    qtbot.addWidget(owner)
    manager = TaskManager.instance()
    calls, built = [], []
    fake_transport = object()

    def build(cfg):
        built.append(cfg["release_sources"])
        return fake_transport

    monkeypatch.setattr(transport, "build_transport", build)
    monkeypatch.setattr(transport, "probe_bypass", lambda *_: pytest.fail("extra request"))

    def run(names, *, offline=False, failed=(), empty=(), cancel=False):
        monkeypatch.setattr(transport, "offline", lambda: offline)
        cfg = ToolkitConfig(release_sources=names, release_cf_bypass_url="local-fixture")
        worker = ConnectionCheck(cfg)
        finished, lines = [], []
        worker.passed.connect(lambda ok, total: finished.append((ok, total)))
        worker.line.connect(lines.append)

        def get(name):
            def search(query, *, limit, should_stop):
                calls.append(name)
                if cancel:
                    worker.stop()
                    assert should_stop()
                if name in failed:
                    raise RuntimeError("simulated failure")
                return [] if name in empty else [object()]

            def create(client, options):
                assert client is fake_transport
                return SimpleNamespace(search=search)

            return SimpleNamespace(title=name, create=create)

        monkeypatch.setattr(sources, "get", get)
        assert manager.submit(worker, owner, "模拟连接验证")
        qtbot.waitUntil(lambda: not manager.running(owner), timeout=5000)
        assert finished == [(worker.stats["ok"], worker.stats["total"])]
        assert lines
        return worker.stats, manager.records[-1], calls, built

    return run


@pytest.mark.parametrize(
    "names", [["javbus"], ["supjav"], ["javdb"], ["javbus", "javdb", "javbus"]]
)
def test_selected_sources_only(check, names):
    stats, record, calls, built = check(names)
    expected = list(dict.fromkeys(names))
    assert calls == expected and built == [expected]
    assert stats["ok"] == len(expected) == stats["completed"]
    assert record["status"] == "succeeded"


@pytest.mark.parametrize("selection,offline", [([], False), (["javbus"], True)])
def test_empty_or_offline_never_builds_a_transport(check, selection, offline):
    stats, record, calls, built = check(selection, offline=offline)
    assert not calls and not built
    assert stats["error"] and stats["completed"] == 0
    assert record["status"] == "failed"


@pytest.mark.parametrize("empty", [(), ("javbus",)])
def test_partial_or_complete_failure_has_a_failed_task(check, empty):
    stats, record, calls, _ = check(["javdb", "javbus"], failed=("javdb",), empty=empty)
    assert calls == ["javdb", "javbus"]
    assert stats["failed"] == 1 + len(empty)
    assert stats["ok"] == 1 - len(empty)
    assert "simulated failure" in record["error"]
    assert record["status"] == "failed"


def test_mid_query_cancellation_skips_the_next_source(check):
    stats, record, calls, _ = check(["javbus", "supjav"], cancel=True)
    assert calls == ["javbus"]
    assert stats["cancelled"] and stats["completed"] == 0
    assert record["status"] == "cancelled"
