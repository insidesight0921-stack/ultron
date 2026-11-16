from __future__ import annotations

import json

import pytest

import storage_paths as sp


def test_missing_config_keeps_legacy_layout(tmp_path):
    paths = sp.get_paths(tmp_path)
    assert paths.layout == sp.LEGACY_LAYOUT
    assert paths.paper_db == tmp_path / "data" / "paper.db"
    assert paths.schedule_db == tmp_path / "data" / "schedule.db"
    assert paths.watchlist_db == tmp_path / "data" / "private.db"
    assert paths.rag_dir == tmp_path / "data" / "lancedb"


def test_private_v1_layout_separates_private_and_shareable(tmp_path):
    config = tmp_path / "data" / sp.LAYOUT_FILE_NAME
    config.parent.mkdir()
    config.write_text(json.dumps({"layout": "private-v1"}), encoding="utf-8")

    paths = sp.get_paths(tmp_path)

    assert paths.paper_db == tmp_path / "data" / "private" / "paper.db"
    assert paths.schedule_db == tmp_path / "data" / "private" / "assistant.db"
    assert paths.watchlist_db == paths.schedule_db
    assert paths.rag_dir == tmp_path / "data" / "private" / "rag"
    assert paths.private_state_file("signal_last.json") == (
        tmp_path / "data" / "private" / "state" / "signal_last.json"
    )
    assert paths.shareable_cache_file("corp_codes.json") == (
        tmp_path / "data" / "shareable" / "cache" / "corp_codes.json"
    )
    assert paths.shareable_samples_dir == tmp_path / "data" / "shareable" / "samples"
    assert paths.dart_finance_validation.parent == paths.shareable_samples_dir
    assert paths.ipo_demand_validation.parent == paths.shareable_samples_dir


def test_environment_override_wins_over_config(tmp_path, monkeypatch):
    config = tmp_path / "data" / sp.LAYOUT_FILE_NAME
    config.parent.mkdir()
    config.write_text(json.dumps({"layout": "private-v1"}), encoding="utf-8")
    monkeypatch.setenv(sp.LAYOUT_ENV, "legacy")
    assert sp.get_paths(tmp_path).layout == "legacy"


@pytest.mark.parametrize("body", [
    '{"layout":"unknown"}',       # 모르는 값
    '{"layout": "private-v1"',    # 깨진 JSON
    '["private-v1"]',             # 객체가 아님
    "",                           # 빈 파일
])
def test_a_present_but_unreadable_config_is_an_error_not_legacy(tmp_path, body):
    """**2026-11-12.** 예전에는 이 경우 조용히 legacy를 골랐다("fail closed").

    전환 전에는 그게 안전한 쪽이었다. 전환이 끝난 지금은 반대다 — 설정 파일 하나가
    손상되면 모든 프로세스가 경고 없이 옛 `data/paper.db`(롤백용 원본)를 가리키고,
    없으면 빈 DB를 만들어 시드까지 넣는다. 파일이 **없을 때만** legacy다.
    """
    config = tmp_path / "data" / sp.LAYOUT_FILE_NAME
    config.parent.mkdir()
    config.write_text(body, encoding="utf-8")
    with pytest.raises(sp.StorageLayoutError):
        sp.get_paths(tmp_path)


def test_an_unknown_environment_override_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv(sp.LAYOUT_ENV, "privat-v1")          # 오타
    with pytest.raises(sp.StorageLayoutError):
        sp.get_paths(tmp_path)


def test_explicit_invalid_layout_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        sp.get_paths(tmp_path, layout="unknown")
