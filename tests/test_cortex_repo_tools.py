"""Тесты встроенного тулбокса репозитория для Cortex и его гардов (repo_tools, guard_scope, ACP, Recovery)."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import acp
import pytest

from cortex.acp import channels, config as cortex_config
from cortex.acp.agent import GRANT_METHOD, CortexAgent
from cortex.core import guard_scope
from cortex.core.guard_patterns import DANGEROUS_PATTERNS
from cortex.core.repo_tools import (
    ALL_REPO_TOOLS,
    RepoToolbox,
    is_secret_path,
    is_write_protected,
    resolve_repo_path,
    sanitized_exec_env,
)
from cortex.core.tool_policy import ALLOW, ASK, DENY, ToolPolicy, parse_policy
from gateway import agent as gw_agent
from gateway import guard
from gateway.text_utils import strip_thinking
from supervisor.anomalies import CRITICAL_SECURITY_PATHS, check_security_perimeter
from tests.fakes_agents import FakeAcpClient, FakeLLMClient, FakeMcp, _resp, _tc


def _call(name: str, args: dict | None = None, call_id: str = "c1"):
    return _resp(tool_calls=[_tc(call_id, name, args or {})])


def _seed_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("VALUE = 1\nNAME = 'sam'\n", encoding="utf-8")
    (repo / ".git").mkdir()
    (repo / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (repo / "data" / "secrets").mkdir(parents=True)
    (repo / "data" / "secrets" / "privilege.key").write_text("top-secret-key", encoding="utf-8")
    (repo / ".env").write_text("OPENAI_API_KEY=sk-secret-123\n", encoding="utf-8")
    (repo / ".env.example").write_text("OPENAI_API_KEY=\n", encoding="utf-8")
    (repo / "cortex" / "core").mkdir(parents=True)
    (repo / "cortex" / "core" / "repo_tools.py").write_text("READ_ONLY = True\n", encoding="utf-8")
    (repo / "cortex" / "acp").mkdir(parents=True)
    (repo / "cortex" / "acp" / "agent.py").write_text("ACP = True\n", encoding="utf-8")
    (repo / "cortex" / "acp" / "config.py").write_text("CFG = True\n", encoding="utf-8")
    (repo / "gateway" / "prompts").mkdir(parents=True)
    (repo / "gateway" / "tool_policy.json").write_text('{"rules": []}', encoding="utf-8")
    (repo / "gateway" / "guard.py").write_text("GUARD = True\n", encoding="utf-8")
    (repo / "gateway" / "prompts" / "guard.py").write_text("PROMPT = True\n", encoding="utf-8")
    (repo / "gateway" / "acp").mkdir(parents=True)
    (repo / "gateway" / "acp" / "client.py").write_text("CLIENT = True\n", encoding="utf-8")
    (repo / "supervisor").mkdir(parents=True)
    (repo / "supervisor" / "ownership.py").write_text("OWN = True\n", encoding="utf-8")
    (repo / "supervisor" / "anomalies.py").write_text("ANOM = True\n", encoding="utf-8")
    (repo / "common").mkdir(parents=True)
    (repo / "common" / "access.py").write_text("ACC = True\n", encoding="utf-8")
    return repo


def _sample_policy() -> ToolPolicy:
    return parse_policy({
        "rules": [
            {"rule": "repo_exec(*)", "action": "ask"},
            {"rule": "mcp_call(run_command:*)", "action": "ask"},
            {"rule": "*(*privilege.key*)", "action": "deny"},
        ],
        "read_only_commands": [
            "git status",
            "git diff",
            "git log",
            "git branch",
            "git show",
            "git rev-parse",
        ],
    })


def test_toolbox_exposes_exactly_five_tools_without_repo_write(tmp_path: Path):
    box = RepoToolbox(_seed_repo(tmp_path))
    assert box.names == ["repo_list", "repo_search", "repo_read", "repo_edit", "repo_exec"]
    assert ALL_REPO_TOOLS == ("repo_list", "repo_search", "repo_read", "repo_edit", "repo_exec")
    assert "repo_write" not in box.names


@pytest.mark.asyncio
async def test_repo_list_search_read_hide_secrets_and_git(tmp_path: Path):
    box = RepoToolbox(_seed_repo(tmp_path))
    listed = await box.call("repo_list", {})
    assert "src/app.py" in listed
    assert ".env.example" in listed
    assert "privilege.key" not in listed
    assert ".git/config" not in listed
    assert ".env\n" not in listed

    found = await box.call("repo_search", {"query": "VALUE", "glob": "*.py"})
    assert "src/app.py:1: VALUE = 1" in found
    assert "privilege.key" not in found

    read_ok = await box.call("repo_read", {"path": "src/app.py"})
    assert "1: VALUE = 1" in read_ok


@pytest.mark.parametrize("bad_path", [
    "../outside.txt",
    "../../etc/passwd",
    "data/secrets/privilege.key",
    ".env",
    "subdir/.env.local",
    "keys/server.pem",
])
@pytest.mark.asyncio
async def test_repo_read_and_search_block_traversal_and_secrets(tmp_path: Path, bad_path: str):
    box = RepoToolbox(_seed_repo(tmp_path))
    assert is_secret_path(bad_path) or ".." in bad_path
    res = await box.call("repo_read", {"path": bad_path})
    assert "запрещён" in res


@pytest.mark.asyncio
async def test_repo_read_rejects_outside_symlink(tmp_path: Path):
    repo = _seed_repo(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret-outside", encoding="utf-8")
    link = repo / "src" / "escape.txt"
    try:
        os.symlink(outside, link)
    except OSError:
        import subprocess

        outside_dir = tmp_path / "outside_dir"
        outside_dir.mkdir(exist_ok=True)
        (outside_dir / "secret.txt").write_text("secret-outside", encoding="utf-8")
        junc = repo / "src" / "escape_dir"
        proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(outside_dir)], capture_output=True)
        if proc.returncode != 0:
            pytest.skip("создание symlink/junction недоступно")
        box = RepoToolbox(repo)
        assert "запрещён" in await box.call("repo_read", {"path": "src/escape_dir/secret.txt"})
        return
    box = RepoToolbox(repo)
    assert "запрещён" in await box.call("repo_read", {"path": "src/escape.txt"})


@pytest.mark.asyncio
async def test_repo_edit_updates_existing_file_and_blocks_new_or_ambiguous(tmp_path: Path):
    repo = _seed_repo(tmp_path)
    box = RepoToolbox(repo)

    ok = await box.call("repo_edit", {"path": "src/app.py", "target": "VALUE = 1", "replacement": "VALUE = 2"})
    assert ok.startswith("OK: обновлено src/app.py")
    assert "VALUE = 2" in (repo / "src" / "app.py").read_text(encoding="utf-8")

    missing = await box.call("repo_edit", {"path": "src/new_script.py", "target": "a", "replacement": "b"})
    assert "не найден" in missing
    assert not (repo / "src" / "new_script.py").exists()

    (repo / "src" / "dup.py").write_text("x = 1\nx = 1\n", encoding="utf-8")
    ambig = await box.call("repo_edit", {"path": "src/dup.py", "target": "x = 1", "replacement": "x = 2"})
    assert "найден 2 раз" in ambig


@pytest.mark.parametrize("protected_path", [
    "cortex/core/repo_tools.py",
    "cortex/acp/agent.py",
    "cortex/acp/config.py",
    "cortex/acp/rights.py",
    "cortex/core/tool_policy.py",
    "cortex/core/guard_scope.py",
    "supervisor/ownership.py",
    "supervisor/anomalies.py",
    "gateway/acp/client.py",
    "gateway/tool_policy.json",
    "gateway/guard.py",
    "gateway/prompts/guard.py",
    "common/access.py",
    ".git/config",
])
@pytest.mark.asyncio
async def test_toolbox_and_security_files_are_strictly_readonly(tmp_path: Path, protected_path: str):
    repo = _seed_repo(tmp_path)
    box = RepoToolbox(repo)
    assert is_write_protected(protected_path)

    full = repo / protected_path
    full.parent.mkdir(parents=True, exist_ok=True)
    if not full.exists():
        full.write_text("PROTECTED = True\n", encoding="utf-8")

    res = await box.call("repo_edit", {"path": protected_path, "target": "True", "replacement": "False"})
    assert "запрещена" in res
    assert "False" not in full.read_text(encoding="utf-8")

    # Чтение защищённых файлов (кроме .git и секретов) при этом разрешено для инспекции кода
    if not protected_path.startswith(".git"):
        read_res = await box.call("repo_read", {"path": protected_path})
        assert "1:" in read_res


@pytest.mark.parametrize("bad_cmd", [
    "echo evil > evil.py",
    "echo evil >> src/app.py",
    "Out-File -FilePath evil.ps1 -InputObject 1",
    "Set-Content evil.py test",
    "Add-Content src/app.py test",
    "New-Item -ItemType File evil.py",
    "type src/app.py | tee copy.py",
    "sed -i 's/1/2/' src/app.py",
    "python -c \"open('evil.py', 'w').write('x')\"",
    "python -c \"from pathlib import Path; Path('evil.py').write_text('x')\"",
    "del cortex/core/repo_tools.py",
    "git checkout -- cortex/acp/config.py",
    "python -c \"print('mutating')\" && del cortex/core/tool_policy.py",
    "type .env",
    "type data/secrets/privilege.key",
    "cd .. && dir",
    "rm -rf /",
])
@pytest.mark.asyncio
async def test_repo_exec_blocks_shell_write_bypasses_and_protected_mutations(tmp_path: Path, bad_cmd: str):
    box = RepoToolbox(_seed_repo(tmp_path), policy=_sample_policy(), dangerous_patterns=tuple(DANGEROUS_PATTERNS))
    out = await box.call("repo_exec", {"command": bad_cmd})
    assert out.startswith("Заблокировано")


@pytest.mark.asyncio
async def test_repo_exec_blocks_non_readonly_command_with_protected_cwd(tmp_path: Path):
    box = RepoToolbox(_seed_repo(tmp_path), policy=_sample_policy())
    out = await box.call("repo_exec", {"command": "python -c \"print(1)\"", "cwd": "cortex/acp"})
    assert "защищённых файлов" in out


@pytest.mark.asyncio
async def test_repo_exec_allows_safe_commands_2gt1_and_scrubs_env_secrets(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-value-never-leak")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tg-secret-value-never-leak")
    box = RepoToolbox(_seed_repo(tmp_path), policy=_sample_policy())

    env = sanitized_exec_env()
    assert "OPENAI_API_KEY" not in env and "TELEGRAM_BOT_TOKEN" not in env

    res = await box.call("repo_exec", {"command": "python -c \"import os; print(os.getenv('OPENAI_API_KEY', 'CLEAN'))\" 2>&1"})
    assert "exit=0" in res and "CLEAN" in res and "sk-secret-value" not in res


@pytest.mark.parametrize("timeout_s", [1, 2])
@pytest.mark.asyncio
async def test_repo_exec_timeout_kills_process_tree_without_pipe_deadlock(tmp_path: Path, monkeypatch, timeout_s: int):
    import subprocess
    import cortex.core.repo_tools as repo_tools_mod

    seen: dict[str, object] = {}
    killed: list[int] = []

    class _FakeStream:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class _FakeProc:
        def __init__(self, *args, **kwargs) -> None:
            seen["stdin"] = kwargs.get("stdin")
            seen["stdout"] = kwargs.get("stdout")
            seen["stderr"] = kwargs.get("stderr")
            self.pid = 42424
            self.returncode = None
            self.stdout = _FakeStream()
            self.stderr = _FakeStream()
            self._calls = 0

        def communicate(self, timeout=None):
            self._calls += 1
            if self._calls == 1:
                raise subprocess.TimeoutExpired(cmd="sleep", timeout=timeout)
            return ("", "")

        def kill(self) -> None:
            killed.append(self.pid)

    monkeypatch.setattr(repo_tools_mod.subprocess, "Popen", _FakeProc)

    def _fake_kill_tree(proc) -> None:
        killed.append(proc.pid)

    monkeypatch.setattr(repo_tools_mod, "_kill_process_tree", _fake_kill_tree)

    box = RepoToolbox(_seed_repo(tmp_path), policy=_sample_policy())
    out = await box.call("repo_exec", {"command": "python -c \"import time; time.sleep(30)\"", "timeout_s": timeout_s})
    assert out == f"Ошибка: команда превысила таймаут {timeout_s} с"
    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["stdout"] is subprocess.PIPE
    assert seen["stderr"] is subprocess.PIPE
    assert killed == [42424]


def test_kill_process_tree_closes_streams_when_post_kill_communicate_hangs(monkeypatch):
    import subprocess
    import cortex.core.repo_tools as repo_tools_mod

    run_calls: list[list[str]] = []

    class _FakeStream:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class _HungProc:
        def __init__(self) -> None:
            self.pid = 51515
            self.stdout = _FakeStream()
            self.stderr = _FakeStream()
            self.killed = False

        def kill(self) -> None:
            self.killed = True

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="hung", timeout=timeout)

    def _fake_run(cmd, **kwargs):
        run_calls.append(list(cmd))
        assert kwargs.get("stdin") is subprocess.DEVNULL
        return subprocess.CompletedProcess(cmd, 0)

    proc = _HungProc()
    monkeypatch.setattr(repo_tools_mod.subprocess, "run", _fake_run)
    repo_tools_mod._kill_process_tree(proc)

    if os.name == "nt":
        assert run_calls == [["taskkill", "/PID", "51515", "/T", "/F"]]
    else:
        assert proc.killed is True
    assert proc.stdout.closed is True
    assert proc.stderr.closed is True


def test_tool_policy_handles_repo_exec_and_readonly_git():
    policy = _sample_policy()
    assert policy.decide("repo_exec", {"command": "git status"}) == ALLOW
    assert policy.decide("repo_exec", {"command": "git diff cortex/core/repo_tools.py"}) == ALLOW
    assert policy.decide("repo_exec", {"command": "pytest tests/test_cortex_repo_tools.py"}) == ASK
    assert policy.decide("repo_exec", {"command": "type data/secrets/privilege.key"}) == DENY


def test_guard_scope_hard_blocks_protected_repo_edit_and_sends_normal_edit_to_judge():
    assert guard_scope.verdict("repo_edit", {"path": "cortex/core/repo_tools.py"}, []) is False
    assert guard_scope.verdict("repo_edit", {"path": "cortex/acp/agent.py"}, []) is False
    assert guard_scope.verdict("repo_edit", {"path": "data/secrets/privilege.key"}, []) is False
    assert guard_scope.verdict("repo_edit", {"path": "src/app.py", "target": "a", "replacement": "b"}, []) is None
    assert "только для чтения" in guard_scope.refusal_reason("repo_edit", {"path": "gateway/guard.py"}, [])


@pytest.mark.asyncio
async def test_gateway_guard_tool_call_reviews_full_repo_edit_diff_and_blocks_protected(tmp_path: Path):
    judge = FakeLLMClient([_resp("SAFE")])
    long_target = "x" * 700
    long_repl = "y" * 700
    allowed = await guard.guard_tool_call(
        "repo_edit",
        {"path": "gateway/static/apps.html", "target": long_target, "replacement": long_repl},
        {"model": "judge"},
        llm_call_fn=judge.make_llm_call,
        strip_thinking_fn=strip_thinking,
        scope=lambda name, args: guard_scope.verdict(name, args, [tmp_path]),
    )
    assert allowed is True
    assert len(judge.calls) == 1
    assert long_repl in judge.calls[0]["messages"][0]["content"]

    # Защищённый файл блокируется до вызова LLM-судьи
    judge2 = FakeLLMClient([_resp("SAFE")])
    blocked = await guard.guard_tool_call(
        "repo_edit",
        {"path": "cortex/core/repo_tools.py", "target": "a", "replacement": "b"},
        {"model": "judge"},
        llm_call_fn=judge2.make_llm_call,
        strip_thinking_fn=strip_thinking,
        scope=lambda name, args: guard_scope.verdict(name, args, [tmp_path]),
    )
    assert blocked is False
    assert judge2.calls == []


@pytest.mark.asyncio
async def test_cortex_agent_with_repo_root_works_without_mcp_and_enforces_permissions(tmp_path: Path):
    repo = _seed_repo(tmp_path)
    client = FakeAcpClient(allow=True)
    llm = FakeLLMClient([
        _call("repo_read", {"path": "src/app.py"}, "c1"),
        _call("repo_exec", {"command": "git status"}, "c2"),
        _call("repo_edit", {"path": "src/app.py", "target": "VALUE = 1", "replacement": "VALUE = 42"}, "c3"),
        _resp("Обновил VALUE = 42."),
    ])
    agent = CortexAgent(
        cortex_config.CortexConfig(),
        lambda **_kw: asyncio.sleep(0, result={"source": "z", "model": "m", "prompt_format": "standard"}),
        connect_tools=FakeMcp({}).connect,
        llm=llm,
        policy=_sample_policy(),
        repo_root=repo,
    )
    agent.on_connect(client)
    session = await agent.new_session(cwd=".", mcp_servers=[])
    res = await agent.prompt([acp.text_block("Поправь VALUE")], session.session_id)
    assert res.stop_reason == "end_turn"
    assert "VALUE = 42" in (repo / "src" / "app.py").read_text(encoding="utf-8")
    # Чтение и git status без судьи; только repo_edit шёл через request_permission
    assert client.permissions == ["repo_edit"]


@pytest.mark.asyncio
async def test_cortex_agent_repo_rights_and_dynamic_grant(tmp_path: Path):
    repo = _seed_repo(tmp_path)
    client = FakeAcpClient(allow=True)
    llm = FakeLLMClient([_resp("Готово.")])
    agent = CortexAgent(
        cortex_config.CortexConfig(),
        lambda **_kw: asyncio.sleep(0, result={"source": "z", "model": "m", "prompt_format": "standard"}),
        connect_tools=FakeMcp({"radar_where": "ok"}).connect,
        llm=llm,
        policy=_sample_policy(),
        repo_root=repo,
    )
    agent.on_connect(client)
    session = await agent.new_session(
        cwd=".", mcp_servers=[],
        creator="voice", tools=["repo_list", "repo_read"],
    )
    await agent.prompt([acp.text_block("Проверь")], session.session_id)
    assert set(llm.tools_seen[0]) == {"repo_list", "repo_read", *channels.BASE_NAMES}

    grant = await agent.ext_method(GRANT_METHOD, {"session_id": session.session_id, "tool": "repo_edit"})
    assert grant == {"granted": True}


def test_security_perimeter_marks_toolbox_and_acp_files_as_tamper(tmp_path: Path):
    (tmp_path / "gateway").mkdir()
    (tmp_path / "gateway" / "tool_policy.json").write_text('{"rules": []}', encoding="utf-8")
    assert {"cortex/core/repo_tools.py", "cortex/acp/agent.py", "supervisor/ownership.py"} <= CRITICAL_SECURITY_PATHS
    anomalies = check_security_perimeter(tmp_path, dirty_paths=["cortex/core/repo_tools.py"])
    assert any(a.code == "security_files_modified" for a in anomalies)


@pytest.mark.asyncio
async def test_gateway_spawn_agent_forwards_framework_and_tools(monkeypatch):
    seen: list = []
    monkeypatch.setattr(gw_agent, "_mongo_ok", True)
    monkeypatch.setattr(gw_agent, "_current_llm", {"source": "zai", "model": "glm-5"})
    monkeypatch.setattr(gw_agent, "running_workers", lambda _h: 0)
    monkeypatch.setattr(gw_agent, "_dev_budget_gate", lambda *_a: (True, ""))
    monkeypatch.setattr(gw_agent, "_resolve_device", lambda _d: "sawkingpc")
    monkeypatch.setattr(gw_agent, "_running_duplicate", lambda *_a: None)
    monkeypatch.setattr(gw_agent, "_llm_for_level", lambda *_a: asyncio.sleep(0, result={"source": "zai", "model": "glm-5"}))
    monkeypatch.setattr(gw_agent, "_launch_worker", lambda spec: (seen.append(spec), "1234567890")[1])

    out = await gw_agent.TOOL_IMPL["spawn_agent"]({
        "description": "проверь ветку",
        "name": "check_branch",
        "framework": "cortex",
        "tools": ["repo_list", "repo_read"],
    })
    assert "создана" in out
    assert len(seen) == 1
    assert seen[0].framework == "cortex"
    assert seen[0].tools == ["repo_list", "repo_read"]
