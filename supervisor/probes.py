"""Единый расширяемый исполнитель проверок (HTTP, пульсы, процессы, Docker, TCP, команды)."""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from common import bus_health
from supervisor.plugins import CheckPlugin, ProbeSpec, expand_env_template

DEFAULT_HTTP_TIMEOUT_S = 3.0
DEFAULT_TCP_TIMEOUT_S = 2.0
DEFAULT_CMD_TIMEOUT_S = 5.0
DEFAULT_DOCKER_TIMEOUT_S = 5.0
DEFAULT_PROC_TIMEOUT_S = 10.0

_PROCESS_QUERY = (
    "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
    "ForEach-Object { $_.CommandLine }"
)


@dataclass(frozen=True)
class ProbeResult:
    """Итог проверки одного плагина (модуля, контейнера или внешней службы)."""

    name: str
    status: str  # "up" | "down" | "unhealthy" | "restarting" | "waiting_dep" | "x2"...
    probe_kind: str
    detail: str
    pulse_age_s: float | None = None
    http_ok: bool | None = None
    proc_count: int | None = None
    docker_state: str | None = None
    payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class ContainerStatus:
    """Состояние Docker-контейнера из `docker ps -a`."""

    name: str
    state: str
    status: str
    healthy: bool


def parse_docker_ps_output(stdout: str) -> dict[str, ContainerStatus]:
    """Разобрать строки `docker ps -a --format '{{.Names}}\\t{{.State}}\\t{{.Status}}'`."""
    out: dict[str, ContainerStatus] = {}
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("\t", 2)
        if len(parts) < 2:
            continue
        name = parts[0].strip()
        state = parts[1].strip().lower()
        status = parts[2].strip() if len(parts) > 2 else state
        healthy = state == "running" and "(unhealthy)" not in status.lower()
        if name:
            out[name] = ContainerStatus(name=name, state=state, status=status, healthy=healthy)
    return out


def _parse_json_or_none(raw: str) -> Any:
    if not raw or not raw.strip():
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def extract_json_path(data: Any, path: str) -> tuple[bool, Any]:
    """Извлечь значение по dot-path (`a.b.0.c`) из JSON-структуры."""
    if data is None or not path:
        return False, None
    cur: Any = data
    for part in str(path).split("."):
        if not part:
            continue
        if isinstance(cur, Mapping):
            if part not in cur:
                return False, None
            cur = cur[part]
        elif isinstance(cur, (list, tuple)) and part.isdigit():
            idx = int(part)
            if idx < 0 or idx >= len(cur):
                return False, None
            cur = cur[idx]
        else:
            return False, None
    return True, cur


def _normalize_scalar(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val).strip()


_FALSY_STATUSES = frozenset({"false", "0", "down", "error", "err", "fail", "failed", "unhealthy", "dead", "stopped"})


def normalize_contract(raw_text: str, body: Any, cfg: Mapping[str, Any]) -> tuple[str, str]:
    """Сконвертировать произвольный ответ пробы (HTTP/CLI/Pulse) к статусу `up`/`down`/`unhealthy`/...."""
    parsed = body if body is not None else _parse_json_or_none(raw_text)
    expect_path = str(cfg.get("expect_path") or cfg.get("expect_key") or "").strip()
    status_map = cfg.get("status_map")
    has_expect_val = "expect_value" in cfg
    has_expect_in = "expect_in" in cfg

    if expect_path:
        found, val = extract_json_path(parsed, expect_path)
        if not found:
            return "down", f"в ответе нет поля {expect_path!r}"
        if isinstance(status_map, Mapping):
            key = _normalize_scalar(val)
            mapped = status_map.get(key)
            if mapped is None:
                mapped = status_map.get(key.lower())
            if mapped is None:
                return "down", f"{expect_path}={val!r} не найден в status_map"
            norm = str(mapped).strip().lower() or "down"
            return norm, f"{expect_path}={val!r} -> {norm}"
        if has_expect_in:
            allowed = cfg.get("expect_in") or ()
            if val not in allowed and _normalize_scalar(val) not in {_normalize_scalar(x) for x in allowed}:
                return "down", f"{expect_path}={val!r} не входит в expect_in"
        elif has_expect_val:
            expected = cfg.get("expect_value")
            if val != expected and (isinstance(val, bool) or _normalize_scalar(val) != _normalize_scalar(expected)):
                return "down", f"{expect_path}={val!r} != {expected!r}"
        else:
            if not val or _normalize_scalar(val).lower() in _FALSY_STATUSES:
                return "down", f"{expect_path}={val!r}"

    expect_contains = cfg.get("expect_contains")
    if expect_contains is not None and str(expect_contains) not in (raw_text or ""):
        return "down", f"в ответе нет подстроки {expect_contains!r}"

    expect_regex = cfg.get("expect_regex")
    if expect_regex:
        if not re.search(str(expect_regex), raw_text or ""):
            return "down", f"ответ не совпал с regex {expect_regex!r}"

    return "up", ""


def _default_fetch_http(
    url: str,
    timeout_s: float,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: Any = None,
) -> tuple[int | None, Any, str, str]:
    req_method = (method or "GET").strip().upper()
    req_headers = {str(k): str(v) for k, v in (headers or {}).items()}
    data_bytes: bytes | None = None
    if body is not None:
        if isinstance(body, (dict, list)):
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        else:
            data_bytes = str(body).encode("utf-8")
    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=req_method)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            code = getattr(resp, "status", 200) or 200
            return int(code), _parse_json_or_none(raw), "", raw
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            raw = ""
        return int(exc.code), _parse_json_or_none(raw), f"HTTPError: {exc}", raw
    except Exception as exc:
        return None, None, f"{type(exc).__name__}: {exc}", ""


def _default_list_python_cmdlines() -> list[str] | None:
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", _PROCESS_QUERY],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=DEFAULT_PROC_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _default_read_pulse(bus_dir: Path, filename: str) -> dict[str, Any] | None:
    return bus_health.read(Path(bus_dir) / filename)


def _default_run_docker_ps() -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}\t{{.State}}\t{{.Status}}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=DEFAULT_DOCKER_TIMEOUT_S,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _default_check_tcp(host: str, port: int, timeout_s: float) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True, f"tcp://{host}:{port} открыт"
    except OSError as exc:
        return False, f"tcp://{host}:{port}: {exc}"


def _default_run_command(cmd: Any, cwd: Path, timeout_s: float) -> tuple[int, str, str]:
    try:
        shell = isinstance(cmd, str)
        proc = subprocess.run(
            cmd,
            shell=shell,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


class ProbeContext:
    """Кэш общих снимков (процессы, Docker, ответ `/health` шлюза) на один тик опроса."""

    def __init__(
        self,
        *,
        repo_root: Path,
        bus_dir: Path,
        environ: Mapping[str, str] | None = None,
        now: float | None = None,
        fetch_http: Callable[..., tuple[Any, ...]] = _default_fetch_http,
        list_python_cmdlines: Callable[[], list[str] | None] = _default_list_python_cmdlines,
        read_pulse: Callable[[Path, str], dict[str, Any] | None] = _default_read_pulse,
        run_docker_ps: Callable[[], tuple[int, str, str]] = _default_run_docker_ps,
        check_tcp: Callable[[str, int, float], tuple[bool, str]] = _default_check_tcp,
        run_command: Callable[[Any, Path, float], tuple[int, str, str]] = _default_run_command,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.bus_dir = Path(bus_dir)
        self.environ = os.environ if environ is None else environ
        self.now = float(time.time() if now is None else now)
        self.fetch_http = fetch_http
        self._list_python = list_python_cmdlines
        self.read_pulse = read_pulse
        self._run_docker_ps = run_docker_ps
        self.check_tcp = check_tcp
        self.run_command = run_command

        self._cmdlines_loaded = False
        self._cmdlines: list[str] | None = None
        self._docker_loaded = False
        self._docker_map: dict[str, ContainerStatus] = {}
        self._docker_error: str = ""
        self.gateway_body: dict[str, Any] | None = None

    def python_cmdlines(self) -> list[str] | None:
        if not self._cmdlines_loaded:
            self._cmdlines = self._list_python()
            self._cmdlines_loaded = True
        return self._cmdlines

    def docker_containers(self) -> tuple[dict[str, ContainerStatus], str]:
        if not self._docker_loaded:
            code, out, err = self._run_docker_ps()
            if code != 0:
                self._docker_error = (err or out or f"exit {code}").strip()
                self._docker_map = {}
            else:
                self._docker_error = ""
                self._docker_map = parse_docker_ps_output(out)
            self._docker_loaded = True
        return self._docker_map, self._docker_error


ProbeHandler = Callable[[str, ProbeSpec, ProbeContext], ProbeResult]
PROBE_HANDLERS: dict[str, ProbeHandler] = {}


def register_probe_handler(probe_type: str, handler: ProbeHandler) -> None:
    """Зарегистрировать кастомный обработчик пробы для плагинов."""
    PROBE_HANDLERS[probe_type.strip().lower()] = handler


def _call_fetch_http(
    ctx: ProbeContext,
    url: str,
    timeout_s: float,
    method: str,
    headers: Mapping[str, str] | None,
    req_body: Any,
) -> tuple[int | None, Any, str, str]:
    if ctx.fetch_http is _default_fetch_http:
        return _default_fetch_http(url, timeout_s, method=method, headers=headers, body=req_body)
    if method == "GET" and not headers and req_body is None:
        res = ctx.fetch_http(url, timeout_s)
    else:
        try:
            res = ctx.fetch_http(url, timeout_s, method=method, headers=headers, body=req_body)
        except TypeError:
            res = ctx.fetch_http(url, timeout_s)
    if len(res) >= 4:
        return res[0], res[1], str(res[2] or ""), str(res[3] or "")
    code, body, err = res[0], res[1], str(res[2] or "")
    raw_text = json.dumps(body, ensure_ascii=False) if isinstance(body, (dict, list)) else (str(body) if body is not None else "")
    return code, body, err, raw_text


def _allowed_http_codes(raw: Any) -> set[int] | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple, set)):
        return {int(x) for x in raw}
    return {int(raw)}


def _probe_http(name: str, spec: ProbeSpec, ctx: ProbeContext) -> ProbeResult:
    url = str(expand_env_template(spec.config.get("url") or "", ctx.environ)).strip()
    timeout_s = float(spec.config.get("timeout_s") or DEFAULT_HTTP_TIMEOUT_S)
    method = str(spec.config.get("method") or "GET").strip().upper()
    raw_headers = expand_env_template(spec.config.get("headers") or {}, ctx.environ)
    headers = raw_headers if isinstance(raw_headers, Mapping) else {}
    req_body = expand_env_template(spec.config.get("body"), ctx.environ) if "body" in spec.config else None
    allowed_codes = _allowed_http_codes(spec.config.get("expect_status"))
    if not url:
        return ProbeResult(name, "down", "http", "не задан url пробы")

    code, body, err, raw_text = _call_fetch_http(ctx, url, timeout_s, method, headers, req_body)
    code_ok = (code is not None and code in allowed_codes) if allowed_codes is not None else (code is not None and 200 <= code < 300)
    if not code_ok:
        detail = err or (f"HTTP {code}" if code is not None else "нет ответа")
        return ProbeResult(name, "down", "http", f"{url} -> {detail}", http_ok=False)

    status, reason = normalize_contract(raw_text, body, spec.config)
    payload_dict = body if isinstance(body, dict) else None
    if status != "up":
        return ProbeResult(
            name,
            status,
            "http",
            f"{url} -> {reason}",
            http_ok=False,
            payload=payload_dict,
        )
    suffix = f" ({reason})" if reason else ""
    return ProbeResult(name, "up", "http", f"{url} -> HTTP {code}{suffix}", http_ok=True, payload=payload_dict)


def _parse_ts(raw: Any) -> float:
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return 0.0
        try:
            return float(s)
        except ValueError:
            pass
        try:
            iso = s[:-1] + "+00:00" if s.endswith("Z") else s
            return datetime.fromisoformat(iso).timestamp()
        except ValueError:
            return 0.0
    return 0.0


_DEFAULT_PULSE_OK = frozenset({"up", "ok", "healthy", "alive", "running", "ready", "true"})


def _probe_pulse(name: str, spec: ProbeSpec, ctx: ProbeContext) -> ProbeResult:
    filename = str(spec.config.get("file") or "").strip()
    stale_s = float(spec.config.get("stale_s") or bus_health.STALE_S)
    if not filename:
        return ProbeResult(name, "down", "pulse", "не указан файл пульса")
    doc = ctx.read_pulse(ctx.bus_dir, filename)
    if not doc:
        return ProbeResult(name, "down", "pulse", f"файл пульса {filename} отсутствует", pulse_age_s=None)

    ts_field = str(spec.config.get("ts_field") or "at").strip()
    status_field = str(spec.config.get("status_field") or "status").strip()
    custom_contract = any(
        k in spec.config
        for k in ("ts_field", "status_field", "ok_values", "status_map", "expect_path", "expect_key", "expect_value", "expect_in")
    )

    at = _parse_ts(doc.get(ts_field))
    age_s = max(0.0, round(ctx.now - at, 1)) if at > 0 else None
    raw_status = doc.get(status_field)

    if not custom_contract:
        st = bus_health.state(doc, ctx.now, stale_s=stale_s)
        if st == bus_health.UP:
            return ProbeResult(
                name,
                "up",
                "pulse",
                f"пульс {filename} свежий ({age_s} с, status={raw_status})",
                pulse_age_s=age_s,
                payload=doc,
            )
        return ProbeResult(
            name,
            "down",
            "pulse",
            f"пульс {filename} устарел или degraded ({age_s} с, status={raw_status})",
            pulse_age_s=age_s,
            payload=doc,
        )

    if at <= 0 or (ctx.now - at) > stale_s:
        return ProbeResult(
            name,
            "down",
            "pulse",
            f"пульс {filename} устарел ({age_s} с, поле {ts_field})",
            pulse_age_s=age_s,
            payload=doc,
        )

    if any(k in spec.config for k in ("expect_path", "expect_key", "expect_contains", "expect_regex")):
        norm_status, reason = normalize_contract(json.dumps(doc, ensure_ascii=False), doc, spec.config)
        return ProbeResult(
            name,
            norm_status,
            "pulse",
            f"пульс {filename}: {reason or f'status={raw_status}'} ({age_s} с)",
            pulse_age_s=age_s,
            payload=doc,
        )

    status_map = spec.config.get("status_map")
    key = _normalize_scalar(raw_status)
    if isinstance(status_map, Mapping):
        mapped = status_map.get(key)
        if mapped is None:
            mapped = status_map.get(key.lower())
        norm = str(mapped).strip().lower() if mapped is not None else "down"
        return ProbeResult(
            name,
            norm,
            "pulse",
            f"пульс {filename} ({age_s} с, {status_field}={raw_status!r} -> {norm})",
            pulse_age_s=age_s,
            payload=doc,
        )

    ok_values = {str(x).strip().lower() for x in (spec.config.get("ok_values") or _DEFAULT_PULSE_OK)}
    is_ok = key.lower() in ok_values
    return ProbeResult(
        name,
        "up" if is_ok else "down",
        "pulse",
        f"пульс {filename} ({age_s} с, {status_field}={raw_status!r})",
        pulse_age_s=age_s,
        payload=doc,
    )


def _probe_process(name: str, spec: ProbeSpec, ctx: ProbeContext) -> ProbeResult:
    match = str(expand_env_template(spec.config.get("match") or "", ctx.environ)).strip()
    expected = int(spec.config.get("expected_count") or 1)
    if not match:
        return ProbeResult(name, "down", "process", "не задана строка поиска процесса")
    lines = ctx.python_cmdlines()
    if lines is None:
        return ProbeResult(name, "up", "process", "таблица процессов недоступна (пропуск подсчёта)")
    count = sum(1 for ln in lines if match in ln)
    if count == expected:
        return ProbeResult(name, "up", "process", f"процесс запущен ({count}x)", proc_count=count)
    if count == 0:
        return ProbeResult(name, "down", "process", f"процесс не найден ({match})", proc_count=0)
    return ProbeResult(name, f"x{count}", "process", f"дубль процесса: найдено {count} ({match})", proc_count=count)


def _probe_docker(name: str, spec: ProbeSpec, ctx: ProbeContext) -> ProbeResult:
    container = str(expand_env_template(spec.config.get("container") or "", ctx.environ)).strip()
    if not container:
        return ProbeResult(name, "down", "docker", "не указано имя контейнера")
    containers, docker_err = ctx.docker_containers()
    if docker_err:
        return ProbeResult(name, "down", "docker", f"docker недоступен: {docker_err}", docker_state=None)
    st = containers.get(container)
    if st is None:
        return ProbeResult(name, "down", "docker", f"контейнер {container} отсутствует", docker_state=None)
    if st.healthy:
        return ProbeResult(name, "up", "docker", f"{container}: {st.status}", docker_state=st.state)
    if st.state == "restarting":
        return ProbeResult(name, "restarting", "docker", f"{container}: {st.status}", docker_state=st.state)
    if "(unhealthy)" in st.status.lower():
        return ProbeResult(name, "unhealthy", "docker", f"{container}: {st.status}", docker_state=st.state)
    return ProbeResult(name, "down", "docker", f"{container}: {st.state} ({st.status})", docker_state=st.state)


def _probe_tcp(name: str, spec: ProbeSpec, ctx: ProbeContext) -> ProbeResult:
    host = str(expand_env_template(spec.config.get("host") or "127.0.0.1", ctx.environ)).strip()
    raw_port = expand_env_template(spec.config.get("port") or 0, ctx.environ)
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        return ProbeResult(name, "down", "tcp", f"неверный порт {raw_port!r}")
    timeout_s = float(spec.config.get("timeout_s") or DEFAULT_TCP_TIMEOUT_S)
    ok, detail = ctx.check_tcp(host, port, timeout_s)
    return ProbeResult(name, "up" if ok else "down", "tcp", detail)


def _probe_command(name: str, spec: ProbeSpec, ctx: ProbeContext) -> ProbeResult:
    cmd = expand_env_template(spec.config.get("cmd") or "", ctx.environ)
    timeout_s = float(spec.config.get("timeout_s") or DEFAULT_CMD_TIMEOUT_S)
    ok_codes = _allowed_http_codes(spec.config.get("ok_exit_codes")) or {0}
    if not cmd:
        return ProbeResult(name, "down", "command", "не задана команда пробы")
    code, out, err = ctx.run_command(cmd, ctx.repo_root, timeout_s)
    if code not in ok_codes:
        note = (err or out or "").strip().splitlines()[-1] if (err or out or "").strip() else f"exit {code}"
        return ProbeResult(name, "down", "command", note[:200])
    parsed = _parse_json_or_none(out or "")
    status, reason = normalize_contract(out or "", parsed, spec.config)
    payload_dict = parsed if isinstance(parsed, dict) else None
    if status != "up":
        return ProbeResult(name, status, "command", reason[:200], payload=payload_dict)
    note = reason or ((out or err or "").strip().splitlines()[-1] if (out or err or "").strip() else f"exit {code}")
    return ProbeResult(name, "up", "command", note[:200], payload=payload_dict)


def _probe_gateway_component(name: str, spec: ProbeSpec, ctx: ProbeContext) -> ProbeResult:
    component = str(spec.config.get("component") or name).strip()
    pulse_file = str(spec.config.get("pulse_file") or "").strip()
    stale_s = float(spec.config.get("stale_s") or bus_health.STALE_S)
    if pulse_file:
        doc = ctx.read_pulse(ctx.bus_dir, pulse_file)
        if doc:
            at = float(doc.get("at") or 0.0)
            age_s = max(0.0, round(ctx.now - at, 1)) if at > 0 else None
            st = bus_health.state(doc, ctx.now, stale_s=stale_s)
            return ProbeResult(
                name,
                "up" if st == bus_health.UP else "down",
                "pulse",
                f"пульс {pulse_file}: {doc.get('status')} ({age_s} с)",
                pulse_age_s=age_s,
                payload=doc,
            )

    body = ctx.gateway_body
    if body is None:
        return ProbeResult(name, "waiting_dep", "gateway_hc", "gateway недоступен, ожидание подъёма gateway")
    components = body.get("components")
    val = components.get(component) if isinstance(components, dict) else None
    if val is None:
        return ProbeResult(name, "down", "gateway_hc", f"компонент {component} отсутствует в /health шлюза")
    if str(val).lower() == "ok":
        return ProbeResult(name, "up", "gateway_hc", f"/health components.{component} = ok")
    return ProbeResult(name, "down", "gateway_hc", f"/health components.{component} = {val!r}")


def _probe_composite(name: str, spec: ProbeSpec, ctx: ProbeContext) -> ProbeResult:
    children = spec.config.get("probes") or ()
    if not children:
        return ProbeResult(name, "down", "composite", "пустая composite проба")

    results: list[ProbeResult] = []
    for raw_child in children:
        if not isinstance(raw_child, Mapping):
            continue
        child_type = str(raw_child.get("type") or "").strip().lower()
        child_cfg = {k: v for k, v in raw_child.items() if k != "type"}
        child_spec = ProbeSpec(type=child_type, config=child_cfg)
        # Если в composite (напр. voice/bridge) нет файла пульса при старте - опираемся на процесс (как в stand_checks)
        if child_type == "pulse":
            filename = str(child_spec.config.get("file") or "").strip()
            if filename and ctx.read_pulse(ctx.bus_dir, filename) is None:
                continue
        results.append(evaluate_probe(name, child_spec, ctx))

    if not results:
        return ProbeResult(name, "down", "composite", "нет доступных подпроб")

    worst_res = next((r for r in results if r.status != "up"), results[0])
    kinds = "+".join(r.probe_kind for r in results)
    details = "; ".join(r.detail for r in results if r.detail)
    pulse_age = next((r.pulse_age_s for r in results if r.pulse_age_s is not None), None)
    http_ok = next((r.http_ok for r in results if r.http_ok is not None), None)
    proc_count = next((r.proc_count for r in results if r.proc_count is not None), None)
    payload = next((r.payload for r in results if isinstance(r.payload, dict)), None)

    return ProbeResult(
        name=name,
        status=worst_res.status,
        probe_kind=kinds,
        detail=details,
        pulse_age_s=pulse_age,
        http_ok=http_ok,
        proc_count=proc_count,
        payload=payload,
    )


register_probe_handler("http", _probe_http)
register_probe_handler("pulse", _probe_pulse)
register_probe_handler("process", _probe_process)
register_probe_handler("docker", _probe_docker)
register_probe_handler("tcp", _probe_tcp)
register_probe_handler("command", _probe_command)
register_probe_handler("gateway_component", _probe_gateway_component)
register_probe_handler("composite", _probe_composite)


def evaluate_probe(name: str, spec: ProbeSpec, ctx: ProbeContext) -> ProbeResult:
    """Выполнить одну пробу `ProbeSpec` через зарегистрированный обработчик."""
    handler = PROBE_HANDLERS.get(spec.type)
    if handler is None:
        return ProbeResult(name, "down", spec.type or "unknown", f"неизвестный тип пробы: {spec.type!r}")
    return handler(name, spec, ctx)


def run_probes(plugins: Iterable[CheckPlugin], ctx: ProbeContext) -> dict[str, ProbeResult]:
    """Проверить все активные плагины, сначала опросив `gateway` (для `gateway_component`)."""
    ordered = list(plugins)
    ordered.sort(key=lambda p: (0 if p.name == "gateway" else 1, p.priority, p.name))
    results: dict[str, ProbeResult] = {}
    for plugin in ordered:
        res = evaluate_probe(plugin.name, plugin.probe, ctx)
        if plugin.name == "gateway" and isinstance(res.payload, dict):
            ctx.gateway_body = res.payload
        results[plugin.name] = res
    return results
