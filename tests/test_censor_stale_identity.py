"""找出"文件已经被替换、记录还是旧版本"的路径。

典型场景：先用 Lada 破解或下载无码版覆盖了原文件，检测页里却还挂着当时
手动打的「有码」。人工标记按文件版本（size + mtime_ns + 采样哈希）绑定，
重新检测一次旧标记就会自然失效，所以只需要把人找出来。
"""

import os

from censor.identity import (
    CHANGED,
    MISSING,
    SAME,
    UNKNOWN,
    compare_recorded,
    identify_file,
)
from censor.fusion import fuse
from censor.models import (CensorState, Evidence, EvidenceSource, ProcessingStatus,
                           VideoVerdict)
from censor.store import VerdictStore


def test_same_file_compares_same(tmp_path):
    path = tmp_path / "a.mp4"
    path.write_bytes(b"x" * 4096)
    assert compare_recorded(path, identify_file(path).serialize()) == SAME


def test_different_size_is_changed_without_reading_content(tmp_path):
    path = tmp_path / "a.mp4"
    path.write_bytes(b"x" * 4096)
    recorded = identify_file(path).serialize()
    path.write_bytes(b"x" * 8192)  # 换成更大的破解版
    assert compare_recorded(path, recorded) == CHANGED


def test_same_size_same_mtime_is_caught_by_sample_hash(tmp_path):
    """长度和时间戳都被保留时，只能靠采样哈希发现内容变了。"""
    path = tmp_path / "a.mp4"
    path.write_bytes(b"a" * 200000)
    recorded = identify_file(path).serialize()
    stat = path.stat()
    path.write_bytes(b"b" * 200000)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert compare_recorded(path, recorded) == CHANGED


def test_missing_file_and_broken_record(tmp_path):
    path = tmp_path / "gone.mp4"
    assert compare_recorded(path, '{"size":1}') == MISSING

    real = tmp_path / "a.mp4"
    real.write_bytes(b"x")
    assert compare_recorded(real, "not json") == UNKNOWN
    assert compare_recorded(real, '{"size":1}') == UNKNOWN


def test_stale_probes_lists_replaced_files_only(tmp_path):
    kept = tmp_path / "kept.mp4"
    replaced = tmp_path / "replaced.mp4"
    kept.write_bytes(b"k" * 4096)
    replaced.write_bytes(b"r" * 4096)

    store = VerdictStore(tmp_path / "results.db")
    for path in (kept, replaced):
        result = VideoVerdict(path=str(path), file_identity=identify_file(path).serialize())
        result.verdict = fuse([Evidence(EvidenceSource.MANUAL, CensorState.CENSORED, 1., "人工")])
        store.put(result)

    # 模拟「Lada 破解后覆盖原路径」
    replaced.write_bytes(b"r" * 8192)

    found = store.stale_probes()
    assert [item["path"] for item in found["changed"]] == [str(replaced)]
    assert found["changed"][0]["state"] == CensorState.CENSORED.value
    assert found["missing"] == 0
    assert found["scanned"] == 2


def test_deleted_file_counted_as_missing_not_changed(tmp_path):
    gone = tmp_path / "gone.mp4"
    gone.write_bytes(b"g" * 1024)
    store = VerdictStore(tmp_path / "results.db")
    store.put(VideoVerdict(path=str(gone), file_identity=identify_file(gone).serialize()))
    gone.unlink()

    found = store.stale_probes()
    assert found["changed"] == []
    assert found["missing"] == 1


def test_rescan_after_replacement_does_not_inherit_old_censored_mark(tmp_path):
    """重检一次，旧的「有码」就不会再挂在新文件上 —— 这是整个功能的落点。

    人工标记绑定 (路径, 文件版本)。文件换了以后 identity 变了，重扫时按新
    identity 查不到旧标记，于是结论回到算法判断，而不是继续显示"有码"。
    """
    path = tmp_path / "ABC-123.mp4"
    path.write_bytes(b"old-censored-version" * 100)

    store = VerdictStore(tmp_path / "results.db")
    old_identity = identify_file(path).serialize()
    old = VideoVerdict(path=str(path), file_identity=old_identity)
    old.verdict = fuse([Evidence(EvidenceSource.VISUAL, CensorState.CENSORED, 0.9, "画面")])
    store.put(old)
    store.set_label(str(path), CensorState.CENSORED, "人工确认", file_identity=old_identity)
    assert store.history()[0].state is CensorState.CENSORED

    # 换成破解版（长度也不同）
    path.write_bytes(b"decensored-version" * 200)
    assert [item["path"] for item in store.stale_probes()["changed"]] == [str(path)]

    fresh = VideoVerdict(path=str(path), file_identity=identify_file(path).serialize(),
                         status=ProcessingStatus.COMPLETED)
    fresh.verdict = fuse([Evidence(EvidenceSource.VISUAL, CensorState.UNCENSORED, 0.9, "画面")])
    store.put(fresh)

    latest = store.history()[0]
    # 关键断言不是"结论必须等于什么"（那取决于检测算法与阈值），而是：
    # 记录已经换成新文件版本，且旧的人工「有码」不再挂上来。
    assert latest.file_identity == identify_file(path).serialize()
    assert latest.verdict.of(EvidenceSource.MANUAL) is None, "旧标记不该继承到新文件"
    assert latest.state is not CensorState.CENSORED, "重检后不该继续显示旧的有码"
