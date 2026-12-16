"""Проверка ключей метаданных в JSON-конфигах (scripts/check_json_metadata.py, gateway/json_io.py, ADR-028)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from gateway.json_io import dump_json_config, load_json_config, strip_metadata

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_json_metadata as meta  # noqa: E402


@pytest.mark.parametrize("payload, require_empty, expected_fragment", [
    ({"_comment": "объект", "host": "127.0.0.1", "_comment_host": "адрес"}, True, None),
    ({"_note": "общая заметка", "_note_Defaults": "значения по умолчанию", "x": 1}, True, None),
    ({"token": "", "_comment_token": "REQUIRED при включённом сервисе"}, True, None),
    ({"headline": ""}, False, None),
    ({"token": ""}, True, "пустое поле без пояснения '_comment_token'"),
    ({"_comment_removed": "старое поле", "host": "127.0.0.1"}, True, "поле 'removed' отсутствует"),
    ({"_unknown_field": "что-то", "field": 1}, True, "недопустимый ключ метаданных"),
    ({"_comment_": "нет имени поля"}, True, "недопустимый ключ метаданных"),
    ({"_comment_host": "   ", "host": "127.0.0.1"}, True, "непустой строкой"),
    ({"nested": [{"_comment_gone": "осиротело"}]}, True, "поле 'gone' отсутствует"),
])
def test_check_object_rules(payload, require_empty, expected_fragment):
    errors = meta.check_object(payload, rel_path="config/test.json", require_empty_comment=require_empty)
    if expected_fragment is None:
        assert errors == []
    else:
        assert any(expected_fragment in err for err in errors), errors


def test_check_repository_root_passes_on_valid_configs(tmp_path):
    cfg = tmp_path / "config" / "features.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({
        "_comment": "Реестр флагов",
        "enabled": True,
        "owner": "",
        "_comment_owner": "ответственный за флаг",
    }, ensure_ascii=False), encoding="utf-8")
    ver = tmp_path / "version.json"
    ver.write_text(json.dumps({"version": "0.9.0-alpha", "releaseNotes": {"0.9.0-alpha": {"headline": ""}}}),
                   encoding="utf-8")
    assert meta.check(tmp_path) == []


def test_strip_metadata_removes_underscore_keys_recursively():
    raw = {
        "_comment": "root",
        "host": "localhost",
        "_comment_host": "local only",
        "items": [{"name": "a", "_note_item": "drop"}, {"name": "b"}],
    }
    assert strip_metadata(raw) == {"host": "localhost", "items": [{"name": "a"}, {"name": "b"}]}


def test_dump_and_load_json_config_preserve_order_and_strip_meta(tmp_path):
    path = tmp_path / "sample.json"
    original = {"zeta": 1, "_comment_zeta": "последний по алфавиту", "alpha": 2, "_note_end": "финал"}
    dump_json_config(path, original)
    keys = list(json.loads(path.read_text(encoding="utf-8")).keys())
    assert keys == ["zeta", "_comment_zeta", "alpha", "_note_end"]
    assert load_json_config(path) == {"zeta": 1, "alpha": 2}
