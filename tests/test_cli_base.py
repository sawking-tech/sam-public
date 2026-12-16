"""Параметризованные тесты единого базового CLI-контракта `common/cli_base.py` (#44)."""
from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from common import cli_base


@pytest.mark.parametrize("as_json", [False, True])
def test_run_cli_output_and_node_from_env_or_flag(monkeypatch, as_json: bool) -> None:
    monkeypatch.setenv("SAM_NODE", "nas-01")
    parser = cli_base.make_parser("sam-test", "test")
    parser.add_argument("item")

    stdout = io.StringIO()
    stderr = io.StringIO()

    def handler(args, ctx):
        cli_base.emit_output(ctx, compact=f"ok:{ctx.node}:{args.item}", data={"item": args.item}, stdout=stdout)
        return cli_base.EXIT_OK

    argv = (["--json"] if as_json else ["--compact"]) + ["hello"]
    code = cli_base.run_cli(parser, argv, handler, stderr=stderr)
    assert code == cli_base.EXIT_OK
    assert stderr.getvalue() == ""

    out = stdout.getvalue().strip()
    if as_json:
        parsed = json.loads(out)
        assert parsed == {"ok": True, "node": "nas-01", "item": "hello"}
    else:
        assert out == "ok:nas-01:hello"


@pytest.mark.parametrize(
    "exc, expected_code",
    [
        (cli_base.CliError("bad arg", code=cli_base.EXIT_USAGE), cli_base.EXIT_USAGE),
        (cli_base.CliError("denied", code=cli_base.EXIT_DENIED), cli_base.EXIT_DENIED),
        (cli_base.CliError("node offline", code=cli_base.EXIT_UNAVAILABLE), cli_base.EXIT_UNAVAILABLE),
        (RuntimeError("unexpected boom"), cli_base.EXIT_ERROR),
    ],
)
def test_run_cli_errors_go_to_stderr_single_line_without_traceback(exc: Exception, expected_code: int) -> None:
    parser = cli_base.make_parser("sam-test", "test")
    stderr = io.StringIO()

    def failing(args, ctx):
        raise exc

    code = cli_base.run_cli(parser, ["--json"], failing, stderr=stderr)
    assert code == expected_code
    err_text = stderr.getvalue().strip()
    assert "Traceback" not in err_text
    parsed = json.loads(err_text)
    assert parsed["ok"] is False and parsed["code"] == expected_code


def test_read_text_arg_prefers_explicit_and_reads_stdin_on_none_or_dash() -> None:
    assert cli_base.read_text_arg("direct", stdin=io.StringIO("ignored")) == "direct"
    assert cli_base.read_text_arg(None, stdin=io.StringIO("from stdin\nline2")) == "from stdin\nline2"
    assert cli_base.read_text_arg("-", stdin=io.StringIO("from dash")) == "from dash"


def test_working_board_cli_supports_global_json_compact_and_node(tmp_path: Path) -> None:
    board_file = tmp_path / "b.json"
    r_json = subprocess.run(
        [
            sys.executable,
            "-m",
            "cortex.core.working_board",
            "--json",
            "--node",
            "home-pc",
            "--file",
            str(board_file),
            "put",
            "s1",
            "--content",
            "hello",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert r_json.returncode == cli_base.EXIT_OK
    doc = json.loads(r_json.stdout)
    assert doc["ok"] is True and doc["node"] == "home-pc" and doc["slot"]["id"] == "s1"

    # Ошибка валидации -> exit code 2 + JSON в stderr без traceback
    r_err = subprocess.run(
        [
            sys.executable,
            "-m",
            "cortex.core.working_board",
            "--json",
            "--file",
            str(board_file),
            "move",
            "missing",
            "top",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert r_err.returncode == cli_base.EXIT_USAGE
    assert "Traceback" not in r_err.stderr
    err_doc = json.loads(r_err.stderr)
    assert err_doc["ok"] is False and err_doc["code"] == cli_base.EXIT_USAGE
