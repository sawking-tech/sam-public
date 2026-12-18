"""Единый расширяемый исполнитель детерминированного перезапуска служб."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

from common.access import auth_headers
from supervisor.logger import scrub_note
from supervisor.plugins import CheckPlugin, RestartSpec, expand_env_template

DEFAULT_RESTART_TIMEOUT_S = 60.0
DEFAULT_HTTP_RESTART_TIMEOUT_S = 5.0


def _build_detached_run_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def _default_run_shell_to_log(command: str, cwd: Path, log_path: Path, timeout_s: float) -> tuple[int | None, str]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("wb") as out:
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            **_build_detached_run_kwargs(),
        )
    try:
        code = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return None, ""
    raw = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    last = next((ln.strip() for ln in reversed(raw.splitlines()) if ln.strip()), "")
    return int(code), scrub_note(last)


def _default_run_argv(argv: list[str], cwd: Path, timeout_s: float) -> tuple[int | None, str]:
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
        return int(proc.returncode), scrub_note(proc.stderr or proc.stdout)
    except subprocess.TimeoutExpired:
        return None, f"таймаут команды {' '.join(argv)}"
    except OSError as exc:
        return 1, scrub_note(str(exc))


def _default_http_post(url: str, body: dict[str, Any], timeout_s: float) -> tuple[int, str]:
    raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw_body,
        method="POST",
        headers={"Content-Type": "application/json", **auth_headers()},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            text = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(text) if text.strip() else {}
                note = str(parsed.get("result") or text)
            except ValueError:
                note = text
            return 0, scrub_note(note)
    except Exception as exc:
        return 1, scrub_note(f"HTTP POST {url}: {exc}")


class RestartContext:
    """Зависимости для выполнения рестартов (удобно подменять в тестах)."""

    def __init__(
        self,
        *,
        repo_root: Path,
        logs_dir: Path | None = None,
        environ: Mapping[str, str] | None = None,
        windows: bool | None = None,
        python_exe: str = sys.executable,
        run_shell_to_log: Callable[[str, Path, Path, float], tuple[int | None, str]] = _default_run_shell_to_log,
        run_argv: Callable[[list[str], Path, float], tuple[int | None, str]] = _default_run_argv,
        http_post: Callable[[str, dict[str, Any], float], tuple[int, str]] = _default_http_post,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.logs_dir = Path(logs_dir) if logs_dir is not None else (self.repo_root / "logs")
        self.environ = os.environ if environ is None else environ
        self.windows = (sys.platform == "win32") if windows is None else windows
        self.python_exe = python_exe
        self.run_shell_to_log = run_shell_to_log
        self.run_argv = run_argv
        self.http_post = http_post


RestartHandler = Callable[[CheckPlugin, str | None, RestartContext], tuple[int | None, str]]
RESTART_HANDLERS: dict[str, RestartHandler] = {}


def register_restart_handler(restart_type: str, handler: RestartHandler) -> None:
    """Зарегистрировать кастомный способ рестарта плагина."""
    RESTART_HANDLERS[restart_type.strip().lower()] = handler


def _resolve_command_string(spec: RestartSpec, ctx: RestartContext) -> str:
    env_override = str(spec.config.get("env_override") or "").strip()
    if env_override:
        overridden = (ctx.environ.get(env_override) or "").strip()
        if overridden:
            return overridden
    raw = (
        spec.config.get("windows_cmd")
        if ctx.windows and spec.config.get("windows_cmd")
        else spec.config.get("cmd")
    )
    return str(expand_env_template(raw or "", ctx.environ)).strip()


def _restart_command(plugin: CheckPlugin, _docker_state: str | None, ctx: RestartContext) -> tuple[int | None, str]:
    command = _resolve_command_string(plugin.restart, ctx)
    if not command:
        return 1, f"команда рестарта для {plugin.name} не задана"
    timeout_s = float(plugin.restart.config.get("timeout_s") or DEFAULT_RESTART_TIMEOUT_S)
    safe_name = plugin.name.replace(":", "_")
    log_path = ctx.logs_dir / f"restart-{safe_name}.log"
    return ctx.run_shell_to_log(command, ctx.repo_root, log_path, timeout_s)


def _restart_docker_compose(plugin: CheckPlugin, _docker_state: str | None, ctx: RestartContext) -> tuple[int | None, str]:
    cfg = plugin.restart.config
    profile = str(expand_env_template(cfg.get("profile") or "", ctx.environ)).strip()
    compose_rel = str(expand_env_template(cfg.get("file") or "docker/docker-compose.dev.yml", ctx.environ)).strip()
    compose_path = Path(compose_rel)
    if not compose_path.is_absolute():
        compose_path = ctx.repo_root / compose_path
    argv = ["docker", "compose"]
    if profile:
        argv.extend(["--profile", profile])
    argv.extend(["-f", str(compose_path), "up", "-d"])
    timeout_s = float(cfg.get("timeout_s") or DEFAULT_RESTART_TIMEOUT_S)
    return ctx.run_argv(argv, ctx.repo_root, timeout_s)


def container_restart_argv(
    spec: RestartSpec,
    repo_root: Path,
    *,
    existing_state: str | None = None,
    python_exe: str = sys.executable,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Сформировать argv для перезапуска Docker-контейнера (без прямых импортов `gateway`)."""
    env = os.environ if environ is None else environ
    cfg = spec.config
    container = str(expand_env_template(cfg.get("container") or "", env)).strip()
    if existing_state is not None:
        if existing_state.lower() == "running":
            return ["docker", "restart", container]
        return ["docker", "start", container]
    app_id = str(cfg.get("app_id") or "").strip()
    if app_id:
        apps_dir = str(expand_env_template(cfg.get("apps_dir") or (repo_root / "data" / "apps"), env))
        code = "from pathlib import Path; import sys; from gateway import apps; apps.revive(Path(sys.argv[1]))"
        return [python_exe, "-c", code, apps_dir]
    return ["docker", "start", container]


def _restart_docker_container(plugin: CheckPlugin, docker_state: str | None, ctx: RestartContext) -> tuple[int | None, str]:
    argv = container_restart_argv(
        plugin.restart,
        ctx.repo_root,
        existing_state=docker_state,
        python_exe=ctx.python_exe,
        environ=ctx.environ,
    )
    timeout_s = float(plugin.restart.config.get("timeout_s") or DEFAULT_RESTART_TIMEOUT_S)
    return ctx.run_argv(argv, ctx.repo_root, timeout_s)


def _restart_http_post(plugin: CheckPlugin, docker_state: str | None, ctx: RestartContext) -> tuple[int | None, str]:
    command = _resolve_command_string(plugin.restart, ctx)
    if command:
        return _restart_command(plugin, docker_state, ctx)
    cfg = plugin.restart.config
    url = str(expand_env_template(cfg.get("url") or "", ctx.environ)).strip()
    if not url:
        return 1, f"не задан url для http_post рестарта {plugin.name}"
    body = cfg.get("body") if isinstance(cfg.get("body"), dict) else {}
    timeout_s = float(cfg.get("timeout_s") or DEFAULT_HTTP_RESTART_TIMEOUT_S)
    return ctx.http_post(url, dict(body), timeout_s)


def _restart_none(plugin: CheckPlugin, _docker_state: str | None, _ctx: RestartContext) -> tuple[int | None, str]:
    return 1, f"авторестарт для {plugin.name} не настроен (type=none)"


register_restart_handler("command", _restart_command)
register_restart_handler("docker_compose", _restart_docker_compose)
register_restart_handler("docker_container", _restart_docker_container)
register_restart_handler("http_post", _restart_http_post)
register_restart_handler("none", _restart_none)


def execute_restart(
    plugin: CheckPlugin,
    ctx: RestartContext,
    *,
    docker_state: str | None = None,
) -> tuple[int | None, str]:
    """Выполнить перезапуск плагина через зарегистрированный обработчик."""
    handler = RESTART_HANDLERS.get(plugin.restart.type)
    if handler is None:
        return 1, f"неизвестный тип рестарта {plugin.restart.type!r} для {plugin.name}"
    return handler(plugin, docker_state, ctx)
