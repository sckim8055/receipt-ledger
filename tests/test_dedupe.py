"""처리 이력(멱등성) 테스트."""

import json

import pytest

from receipt_ledger.dedupe import ProcessedStore


def test_mark_and_seen(tmp_path):
    store = ProcessedStore(tmp_path / "processed.json")
    assert not store.seen("abc")
    store.mark("abc", "abc123456789", "1팀_김지훈_20260821_1431_abc123456789.jpg")
    assert store.seen("abc")


def test_persists_across_instances(tmp_path):
    path = tmp_path / "processed.json"
    store = ProcessedStore(path)
    store.mark("hash1", "id1", "file1.jpg")
    store.save()

    reloaded = ProcessedStore(path)
    assert reloaded.seen("hash1")
    assert reloaded.archive_name_of("id1") == "file1.jpg"


def test_v1_format_migration(tmp_path):
    path = tmp_path / "processed.json"
    path.write_text(json.dumps({"version": 1, "hashes": ["oldhash123456"]}), encoding="utf-8")
    store = ProcessedStore(path)
    assert store.seen("oldhash123456")


def test_corrupt_file_raises_actionable_error(tmp_path):
    path = tmp_path / "processed.json"
    path.write_text("{깨진 JSON", encoding="utf-8")
    with pytest.raises(RuntimeError, match="손상"):
        ProcessedStore(path)
