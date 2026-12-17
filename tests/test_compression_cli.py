"""Тесты CLI-инструмента сжатия треда `gateway.compression_cli`."""
from __future__ import annotations

import io
import json
from datetime import datetime, timedelta

import pytest

from common.cli_base import EXIT_OK, EXIT_USAGE
from gateway import compression, compression_cli
from gateway.repos import ArchiveRepo, SessionMetaRepo, SessionRepo
from gateway.storage import create_sqlite_bundle

T0 = datetime(2026, 12, 10, 12, 0)


def _repos(mongo_db):
    archive = ArchiveRepo(mongo_db)
    archive.ensure_indexes()
    return {
        "session_repo": SessionRepo(mongo_db),
        "archive_repo": archive,
        "meta_repo": SessionMetaRepo(mongo_db),
    }


def _seed(db, sid: str = "s1") -> None:
    db.sessions.insert_many([
        {
            "_id": "sum-1",
            "session_id": sid,
            "msg_id": "aaaa1111-sum",
            "role": "summary",
            "is_summary": True,
            "compression_level": 1,
            "content": "Ранняя сводка B1",
            "time_range": "2026-12-10 10:00 - 10:30",
            "source_msgs": 4,
            "timestamp": T0 - timedelta(hours=2),
        },
        {
            "_id": "raw-1",
            "session_id": sid,
            "msg_id": "bbbb1111-raw",
            "role": "user",
            "content": "Шумный блок 0\n\nШумный блок 1\n\nВажный блок 2 с решением",
            "timestamp": T0 + timedelta(minutes=1),
        },
        {
            "_id": "raw-2",
            "session_id": sid,
            "msg_id": "cccc2222-raw",
            "role": "assistant",
            "content": "Принято, фиксирую решение",
            "timestamp": T0 + timedelta(minutes=2),
        },
        {
            "_id": "raw-3",
            "session_id": sid,
            "msg_id": "dddd3333-offtop",
            "role": "user",
            "content": "ага",
            "timestamp": T0 + timedelta(minutes=3),
        },
    ])


def _run(argv: list[str], repos, *, stdin_text: str = "") -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    rc = compression_cli.main(
        argv,
        repos=repos,
        stdout=out,
        stderr=err,
        stdin=io.StringIO(stdin_text),
    )
    return rc, out.getvalue().strip(), err.getvalue().strip()


@pytest.mark.parametrize("json_pos", ["before", "after"])
def test_cli_status_returns_bucket_matrix_and_slot_cap(mongo_db, json_pos):
    _seed(mongo_db)
    repos = _repos(mongo_db)

    rc_txt, txt, err_txt = _run(["status", "--session", "s1"], repos)
    assert rc_txt == EXIT_OK and err_txt == ""
    assert "B0:" in txt and "B1:" in txt and "slot_cap=" in txt

    argv = ["--json", "status", "--session", "s1"] if json_pos == "before" else ["status", "--session", "s1", "--json"]
    rc, out, err = _run(argv, repos)
    assert rc == EXIT_OK and err == ""
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["total_msgs"] == 4
    assert len(payload["buckets"]) == 4
    b1 = next(b for b in payload["buckets"] if b["level"] == 1)
    assert b1["msgs"] == 1 and b1["slot_cap"] >= 300


def test_cli_show_lists_subblocks_and_filters_bucket(mongo_db):
    _seed(mongo_db)
    repos = _repos(mongo_db)

    rc, out, err = _run(
        ["show", "--session", "s1", "--bucket", "0", "--block-lines", "5", "--block-chars", "40"],
        repos,
    )
    assert rc == EXIT_OK and err == ""
    assert "=== B0 (3 зап.) ===" in out
    assert "[0.0]" in out and "[0.1]" in out and "[0.2]" in out
    assert "=== B1" not in out

    rc_j, out_j, _ = _run(
        ["show", "--session", "s1", "--bucket", "0", "--block-chars", "40", "--json"],
        repos,
    )
    assert rc_j == EXIT_OK
    data = json.loads(out_j)
    assert len(data["items"]) == 3
    assert data["items"][0]["blocks"] == ["Шумный блок 0", "Шумный блок 1", "Важный блок 2 с решением"]


def test_cli_ignore_and_cut_blocks_with_archive_and_prefix(mongo_db):
    _seed(mongo_db)
    repos = _repos(mongo_db)
    repos["meta_repo"].upsert_summary_cache("s1", "кэш", 4)

    # По уникальному префиксу >= 4 символов
    rc_ign, out_ign, _ = _run(["ignore", "--session", "s1", "--ids", "dddd3333", "--json"], repos)
    assert rc_ign == EXIT_OK
    assert json.loads(out_ign)["hidden"] == 1
    assert repos["meta_repo"].get("s1") is None
    assert len(repos["session_repo"].get_all_for_compression("s1")) == 3

    # Точечно вырезаем 0-1 у bbbb1111
    rc_cut, out_cut, _ = _run(
        ["cut-blocks", "--session", "s1", "--id", "bbbb1111", "--blocks", "0-1", "--block-chars", "40", "--json"],
        repos,
    )
    assert rc_cut == EXIT_OK
    cut_data = json.loads(out_cut)
    assert cut_data["action"] == "cut"
    assert cut_data["dropped_blocks"] == [0, 1]
    assert compression.BLOCK_OMITTED_MANY.format(n=2) in cut_data["content"]
    assert "Важный блок 2 с решением" in cut_data["content"]
    assert mongo_db.sessions_archive.count_documents({"_orig_id": "raw-1", "archive_reason": "block_ignored"}) == 1

    # Вырезка всех блоков переводит запись в ignore целиком
    rc_all, out_all, _ = _run(
        ["cut-blocks", "--session", "s1", "--id", "cccc2222", "--blocks", "0", "--json"],
        repos,
    )
    assert rc_all == EXIT_OK
    assert json.loads(out_all)["action"] == "ignored"
    assert len(repos["session_repo"].get_all_for_compression("s1")) == 2


def test_cli_merge_reads_stdin_and_works_on_sqlite(tmp_path):
    bundle = create_sqlite_bundle(tmp_path / "sam.db")
    try:
        sid = "sq1"
        bundle.session_repo.insert_raw({
            "session_id": sid, "role": "user", "content": "Первый вопрос",
            "timestamp": T0, "msg_id": "sq-msg-1",
        })
        bundle.session_repo.insert_raw({
            "session_id": sid, "role": "assistant", "content": "Первый ответ",
            "timestamp": T0 + timedelta(minutes=2), "msg_id": "sq-msg-2",
        })
        msgs = bundle.session_repo.get_all_for_compression(sid)
        ids_arg = ",".join(m["msg_id"] for m in msgs)

        rc, out, err = _run(
            ["merge", "--session", sid, "--ids", ids_arg, "--level", "1", "--text", "-", "--json"],
            bundle,
            stdin_text="Содержательная сводка из stdin",
        )
        assert rc == EXIT_OK and err == ""
        data = json.loads(out)
        assert data["level"] == 1 and data["source_msgs"] == 2
        after = bundle.session_repo.get_all_for_compression(sid)
        assert len(after) == 1 and after[0]["role"] == "summary"
        assert after[0]["content"] == "Содержательная сводка из stdin"
    finally:
        bundle.close()


@pytest.mark.parametrize(
    "argv, stdin_text",
    [
        (["ignore", "--session", "s1", "--ids", "missing-id"], ""),
        (["cut-blocks", "--session", "s1", "--id", "bbbb1111", "--blocks", "99"], ""),
        (["cut-blocks", "--session", "s1", "--id", "bbbb1111", "--blocks", "2-0"], ""),
        (["merge", "--session", "s1", "--ids", "bbbb1111", "--level", "1", "--text", "одна"], ""),
        (["merge", "--session", "s1", "--ids", "bbbb1111,cccc2222", "--level", "5", "--text", "неверный уровень"], ""),
        (["merge", "--session", "s1", "--ids", "bbbb1111,cccc2222", "--level", "1", "--text", "-"], "   "),
        (["show", "--session", "s1", "--bucket", "9"], ""),
    ],
    ids=["missing-id", "oob-block", "reversed-blocks", "merge-single", "merge-bad-level", "merge-empty-stdin", "bad-bucket"],
)
def test_cli_returns_exit_usage_on_invalid_inputs(mongo_db, argv, stdin_text):
    _seed(mongo_db)
    repos = _repos(mongo_db)
    rc, _, err = _run(argv, repos, stdin_text=stdin_text)
    assert rc == EXIT_USAGE and err
