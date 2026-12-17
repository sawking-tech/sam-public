"""Автономный раннер самовосстановления Cortex (ADR-030, fail-closed proof-of-life + FSM).

Работает независимо от `gateway/` и органов (`voice/`, `radar/`, `mcp/`):
- координируется с `scripts/stand_watch.py` через `BUS_DIR/recovery.lease.json` (без split-brain);
- защищён неблокирующим замком `cortex_supervisor.lock` и персистентным `recovery-state.json`
  (атомарная запись, fallback в temp при мёртвой шине, безопасный `--once` из крона);
- управляется конечным автоматом `fsm.py` и приоритетным реестром `topology.py` (P0 -> P1 -> P2 -> P3);
- пишет write-ahead tamper-evident журнал аудита `recovery-audit.jsonl` (SHA-256 хэш-цепочка + `fsync`).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from common import bus_health, cli_base
from common.access import auth_headers
from common.env import env_float
from common.log_tail import LOGS_DIR, component_log_tail, scrub_log_text
from .anomalies import (
    SUPERVISOR_HEALTH_FILE,
    Anomaly,
    Severity,
    check_disk_space,
    check_security_perimeter,
    check_supervisor_health,
    is_security_tamper,
)
from .escalation import (
    EVENTS_FILE,
    BreakGlassLease,
    clear_recovery_lease,
    write_recovery_lease,
)
from .fsm import Effect, FsmConfig, FsmContext, Signals, SupervisorState, transition
from .ownership import claim_by_cortex, read_ownership, release_to_supervisor
from .topology import RECOVERY_ORDER, ModuleSpec, is_critical_component, plan_recovery_order

REPO_ROOT = Path(__file__).resolve().parents[2]
SYSTEM_MAP_PATH = Path(__file__).resolve().parents[1] / "SYSTEM_MAP.md"
CORTEX_SUPERVISOR_HEALTH = "cortex_supervisor.health"
STATE_FILE = "recovery-state.json"
CURSOR_FILE = "cortex_supervisor.cursor"
AUDIT_FILE = "recovery-audit.jsonl"
LOCK_FILE = "cortex_supervisor.lock"
STOP_FLAG_NAME = ".sam_stop"

DEFAULT_GATEWAY_URL = os.getenv("SAM_GATEWAY_URL", "http://127.0.0.1:8000").rstrip("/")
DEFAULT_POLL_S = env_float("SAM_CORTEX_SUPERVISOR_POLL_S", 15.0)
SILENCE_PROBE_S = env_float("SAM_CORTEX_SILENCE_PROBE_S", 60.0)
DEADMAN_SILENCE_S = env_float("SAM_CORTEX_DEADMAN_SILENCE_S", 3600.0)  # 1 час тотальной тишины без связи с миром
WAKE_CMD_ENV = "SAM_CORTEX_WAKE_CMD"  # локальный CLI-будильник Cortex (напр. `claude -p` или `python -m cortex.acp`)
HEALTH_PROBE_TIMEOUT_S = env_float("SAM_CORTEX_HEALTH_TIMEOUT_S", 3.0)
LOCK_STALE_S = env_float("SAM_CORTEX_LOCK_STALE_S", 180.0)
MAX_EVENTS_READ_BYTES = 1024 * 1024  # 1 МБ за один тик
SYSTEM_MAP_MAX_CHARS = 8192
RECOVERY_SCHEMA_VERSION = 1

# Файлы шины, mtime которых доказывает недавнюю активность мира / стенда.
WORLD_ACTIVITY_FILES = (
    "stand_watch.health",
    "voice.health",
    "bridge.health",
    "voice-in.jsonl",
    "lead-in.jsonl",
    "lead.alive",
    "supervisor-events.jsonl",
)


@dataclass(frozen=True)
class ProofOfLife:
    """Итог активной проверки доказательства жизни системы (fail-closed)."""

    all_green: bool
    reason: str
    gateway_health: dict[str, Any] | None = None
    anomalies: tuple[Anomaly, ...] = ()
    down_components: tuple[str, ...] = ()
    non_critical_down: tuple[str, ...] = ()


@dataclass(frozen=True)
class RecoveryMission:
    """Контекст одноразовой миссии восстановления для Cortex."""

    lease: BreakGlassLease
    incident_id: str
    reason: str
    recovery_plan: tuple[ModuleSpec, ...]
    events: tuple[dict[str, Any], ...]
    anomalies: tuple[Anomaly, ...]
    gateway_health: dict[str, Any] | None
    log_tails: dict[str, str]
    system_map: str


@dataclass(frozen=True)
class TickResult:
    """Наблюдаемый итог одного тика `SupervisorRunner`."""

    state: SupervisorState
    effects: tuple[Effect, ...]
    events_read: int = 0
    proof: ProofOfLife | None = None
    mission_id: str | None = None
    incident_id: str | None = None
    locked_by_other: bool = False


def evaluate_proof_of_life(
    gateway_health: dict[str, Any] | None,
    anomalies: list[Anomaly] | tuple[Anomaly, ...] = (),
    *,
    bus_writable: bool = True,
) -> ProofOfLife:
    """Fail-closed проверка: зелёное только при наличии свежего доказательства, что ядро (P0/P1) работает.

    Падение опциональных/некритичных органов (`radar`, `tts`) фиксируется в `non_critical_down`,
    но само по себе не выдаёт `BreakGlassLease`.
    """
    anoms = tuple(anomalies)
    if not bus_writable:
        return ProofOfLife(False, "единая шина стенда недоступна на запись", gateway_health, anoms, ("bus",))

    critical_anoms = [a for a in anoms if a.severity == Severity.CRITICAL]
    if critical_anoms:
        codes = ", ".join(a.code for a in critical_anoms)
        down = ("logs",) if any(a.code == "disk_low" for a in critical_anoms) else ()
        return ProofOfLife(False, f"критические аномалии периметра: {codes}", gateway_health, anoms, down)

    if not isinstance(gateway_health, dict) or not gateway_health:
        return ProofOfLife(
            False,
            "GET /health шлюза не ответил или вернул пустой ответ",
            gateway_health,
            anoms,
            ("gateway",),
        )

    if str(gateway_health.get("status", "")).lower() != "ok":
        return ProofOfLife(
            False,
            f"статус шлюза не ok: {gateway_health.get('status')!r}",
            gateway_health,
            anoms,
            ("gateway",),
        )

    components = gateway_health.get("components")
    if not isinstance(components, dict) or not components:
        return ProofOfLife(
            False,
            "GET /health шлюза не содержит непустой раздел components",
            gateway_health,
            anoms,
            ("gateway",),
        )

    crit_down: list[str] = []
    non_crit_down: list[str] = []
    for comp, val in sorted(components.items()):
        low = str(val).strip().lower()
        if low.startswith(("down", "timeout", "error", "fail")):
            if is_critical_component(comp):
                crit_down.append(comp)
            else:
                non_crit_down.append(comp)

    if crit_down:
        return ProofOfLife(
            False,
            f"критические компоненты не работают: {', '.join(crit_down)}",
            gateway_health,
            anoms,
            tuple(crit_down + non_crit_down),
            tuple(non_crit_down),
        )

    return ProofOfLife(
        True,
        "все критические проверки зелёные",
        gateway_health,
        anoms,
        tuple(non_crit_down),
        tuple(non_crit_down),
    )


def probe_gateway_health_http(
    url: str = DEFAULT_GATEWAY_URL + "/health",
    timeout_s: float = HEALTH_PROBE_TIMEOUT_S,
) -> dict[str, Any] | None:
    """Активный опрос `GET /health` шлюза для подтверждения жизни системы."""
    req = urllib.request.Request(url, method="GET", headers=auth_headers())
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def read_git_dirty_paths(repo_root: Path = REPO_ROOT) -> tuple[str, ...]:
    """Вернуть список незакоммиченных путей из `git status --porcelain` (пустой при ошибке)."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return ()
        paths: list[str] = []
        for line in proc.stdout.splitlines():
            if len(line) > 3:
                entry = line[3:].strip()
                if " -> " in entry:
                    entry = entry.split(" -> ", 1)[1].strip()
                if entry:
                    paths.append(entry)
        return tuple(paths)
    except Exception:
        return ()


def default_restart_supervisor(repo_root: Path = REPO_ROOT, logs_dir: Path = LOGS_DIR) -> bool:
    """Поднять `scripts/stand_watch.py` фоном без `DETACHED_PROCESS` (с выводом в `logs/stand_watch.log`)."""
    script = repo_root / "scripts" / "stand_watch.py"
    if not script.is_file():
        return False
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_fh = (logs_dir / "stand_watch.log").open("ab")
    except OSError:
        log_fh = None
    try:
        kwargs: dict[str, Any] = {
            "cwd": str(repo_root),
            "stdout": log_fh if log_fh is not None else subprocess.DEVNULL,
            "stderr": log_fh if log_fh is not None else subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen([sys.executable, "-u", str(script)], **kwargs)
        return True
    except OSError:
        return False
    finally:
        if log_fh is not None:
            try:
                log_fh.close()
            except OSError:
                pass


def build_wake_prompt(mission: RecoveryMission) -> str:
    """Собрать компактный промпт пробуждения для автономного Cortex (ADR-030)."""
    plan_lines = "\n".join(f"- {m.tier} {m.name}: {m.role}" for m in mission.recovery_plan)
    anoms = ", ".join(a.code for a in mission.anomalies) or "нет"
    logs_block = "\n\n".join(mission.log_tails.values()) if mission.log_tails else "(срезы логов отсутствуют)"
    return (
        f"Пульс Cortex (mission={mission.lease.mission_id}, incident={mission.incident_id}): {mission.reason}. "
        f"Аномалии: {anoms}.\n"
        f"Проверь состояние стенда по порядку (при необходимости см. скилл self-recovery):\n{plan_lines}\n\n"
        f"Хвосты логов:\n{logs_block[:4096]}\n\n"
        f"Карта (cortex/SYSTEM_MAP.md):\n{mission.system_map[:3072]}\n"
    )


def wake_cortex_subprocess(
    mission: RecoveryMission,
    *,
    cmd: str | None = None,
    repo_root: Path = REPO_ROOT,
    timeout_s: float = 900.0,
) -> tuple[str, bool]:
    """Разбудить модель Cortex локальным CLI-процессом (`SAM_CORTEX_WAKE_CMD`), передав промпт в stdin."""
    import shlex

    command = (os.getenv(WAKE_CMD_ENV, "") if cmd is None else cmd).strip()
    if not command:
        return f"не задан {WAKE_CMD_ENV}", True
    try:
        raw_argv = shlex.split(command, posix=(sys.platform != "win32"))
        argv = [
            tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'") else tok
            for tok in raw_argv
        ]
        proc = subprocess.run(
            argv,
            input=build_wake_prompt(mission),
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(5.0, float(timeout_s)),
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip()[:500]
        if proc.returncode == 0:
            return out or "ok", False
        return f"exit={proc.returncode}: {out}", True
    except subprocess.TimeoutExpired:
        return f"timeout после {int(timeout_s)} с", True
    except OSError as e:
        return f"ошибка запуска {WAKE_CMD_ENV}: {e}", True


def _load_system_map(path: Path = SYSTEM_MAP_PATH) -> str:
    try:
        return path.read_text(encoding="utf-8")[:SYSTEM_MAP_MAX_CHARS]
    except OSError:
        return ""


def _acquire_file_lock(lock_path: Path, now: float, stale_s: float = LOCK_STALE_S) -> bool:
    """Неблокирующий файловый замок (кроссплатформенный `O_CREAT | O_EXCL` с очисткой протухшего замка)."""
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            payload = json.dumps({"pid": os.getpid(), "at": now}).encode("utf-8")
            os.write(fd, payload)
        finally:
            os.close(fd)
        return True
    except FileExistsError:
        try:
            doc = json.loads(lock_path.read_text(encoding="utf-8"))
            at = float(doc.get("at") or 0.0)
            if now - at > stale_s:
                lock_path.unlink(missing_ok=True)
                return _acquire_file_lock(lock_path, now, stale_s)
        except (OSError, ValueError):
            pass
        return False
    except OSError:
        return False


def _release_file_lock(lock_path: Path) -> None:
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def verify_audit_chain(audit_path: Path) -> tuple[bool, int]:
    """Проверить целостность хэш-цепочки `recovery-audit.jsonl`; вернуть `(ok, count)`."""
    if not audit_path.is_file():
        return True, 0
    prev = "0" * 64
    count = 0
    try:
        for line in audit_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            item = json.loads(line)
            if not isinstance(item, dict):
                return False, count
            expected_hash = item.get("hash")
            if item.get("prev_hash") != prev or item.get("seq") != count + 1:
                return False, count
            body = {k: v for k, v in item.items() if k != "hash"}
            canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            calc = hashlib.sha256(f"{prev}:{canonical}".encode("utf-8")).hexdigest()
            if calc != expected_hash:
                return False, count
            prev = calc
            count += 1
        return True, count
    except (OSError, ValueError):
        return False, count


def read_recovery_snapshot(bus_dir: Path = bus_health.BUS_DIR, *, audit_tail: int = 20) -> dict[str, Any]:
    """Снимок состояния самовосстановления для `GET /sam/stand/recovery` (борда / Grafana / CLI)."""
    state_doc = bus_health.read(bus_dir / STATE_FILE) or {}
    audit_path = bus_dir / AUDIT_FILE
    audit_entries: list[dict[str, Any]] = []
    if audit_path.is_file():
        try:
            lines = audit_path.read_text(encoding="utf-8", errors="replace").splitlines()
            for raw in lines[-max(1, min(audit_tail, 100)):]:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    item = json.loads(raw)
                    if isinstance(item, dict):
                        audit_entries.append(item)
                except ValueError:
                    continue
        except OSError:
            pass
    chain_ok, chain_len = verify_audit_chain(audit_path)
    return {
        "schema_version": RECOVERY_SCHEMA_VERSION,
        "state": state_doc.get("fsm", {}).get("state", SupervisorState.GREEN.value),
        "epoch": state_doc.get("epoch", 0),
        "updated_at": state_doc.get("updated_at"),
        "reason": state_doc.get("reason", ""),
        "incident_id": state_doc.get("incident_id"),
        "lease": state_doc.get("lease"),
        "fsm": state_doc.get("fsm", {}),
        "audit_chain_ok": chain_ok,
        "audit_total": chain_len,
        "recent_audit": audit_entries,
        "ownership": read_ownership(bus_dir),
        "recovery_order": [
            {"name": m.name, "tier": m.tier, "priority": m.priority, "critical": m.critical, "depends_on": list(m.depends_on)}
            for m in RECOVERY_ORDER
        ],
    }


class SupervisorRunner:
    """Автономный цикл взаимного надзора и восстановления Cortex поверх FSM и приоритетов."""

    def __init__(
        self,
        *,
        bus_dir: Path = bus_health.BUS_DIR,
        repo_root: Path = REPO_ROOT,
        logs_dir: Path = LOGS_DIR,
        fallback_dir: Path | None = None,
        fsm_config: FsmConfig = FsmConfig(),
        probe_gateway_health: Callable[[], dict[str, Any] | None] = probe_gateway_health_http,
        read_health: Callable[[Path], dict[str, Any] | None] = bus_health.read,
        restart_supervisor: Callable[[], bool] | None = None,
        run_recovery: Callable[[RecoveryMission], str] | None = None,
        git_dirty_paths: Callable[[], tuple[str, ...]] | None = None,
        check_disk: Callable[[Path], Anomaly | None] = check_disk_space,
        stopped: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time.time,
        stale_s: float = bus_health.STALE_S,
        silence_probe_s: float = SILENCE_PROBE_S,
        log: Callable[[str], None] = lambda msg: print(msg, flush=True),
    ) -> None:
        self._bus_dir = bus_dir
        self._repo_root = repo_root
        self._logs_dir = logs_dir
        self._fallback_dir = fallback_dir or (Path(tempfile.gettempdir()) / "sam-cortex-fallback")
        self._cfg = fsm_config
        self._probe_gateway = probe_gateway_health
        self._read_health = read_health
        self._restart_supervisor = restart_supervisor or (lambda: default_restart_supervisor(repo_root, logs_dir))
        self._run_recovery = run_recovery
        self._git_dirty_paths = git_dirty_paths or (lambda: read_git_dirty_paths(repo_root))
        self._check_disk = check_disk
        self._stopped = stopped or (lambda: (repo_root / STOP_FLAG_NAME).exists())
        self._clock = clock
        self._stale_s = stale_s
        self._silence_probe_s = silence_probe_s
        self._log = log

        self.fsm: FsmContext = FsmContext()
        self.lease: BreakGlassLease | None = None
        self.incident_id: str | None = None
        self.epoch: int = 0
        self._last_probe_at: float | None = None
        self._last_reason: str = ""
        self._load_state()

    def _active_state_dir(self, bus_ok: bool) -> Path:
        return self._bus_dir if bus_ok else self._fallback_dir

    def _bus_writable(self) -> bool:
        try:
            self._bus_dir.mkdir(parents=True, exist_ok=True)
            probe = self._bus_dir / ".cortex_probe.tmp"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    def _load_state(self) -> None:
        """Загрузить персистентное состояние FSM и lease; при битом JSON — бэкап и fail-closed `SUSPECT`."""
        for base in (self._bus_dir, self._fallback_dir):
            path = base / STATE_FILE
            if not path.is_file():
                continue
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(doc, dict):
                    raise ValueError("state is not a JSON object")
                self.fsm = FsmContext.from_dict(doc.get("fsm") or {})
                raw_lease = doc.get("lease")
                self.lease = BreakGlassLease.from_dict(raw_lease) if isinstance(raw_lease, dict) else None
                self.incident_id = doc.get("incident_id")
                self.epoch = int(doc.get("epoch", 0))
                self._last_reason = str(doc.get("reason") or "")
                return
            except (OSError, ValueError):
                try:
                    corrupt = path.with_suffix(f".corrupt.{int(self._clock())}")
                    os.replace(path, corrupt)
                except OSError:
                    pass
                self.fsm = FsmContext(state=SupervisorState.SUSPECT, suspect_ticks=1)
                self.lease = None
                return

    def _save_state(self, now: float, *, bus_ok: bool) -> None:
        self.epoch += 1
        doc = {
            "schema_version": RECOVERY_SCHEMA_VERSION,
            "epoch": self.epoch,
            "updated_at": now,
            "reason": self._last_reason,
            "incident_id": self.incident_id,
            "fsm": self.fsm.to_dict(),
            "lease": self.lease.to_dict() if self.lease is not None else None,
        }
        target_dir = self._active_state_dir(bus_ok)
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            bus_health.write(target_dir / STATE_FILE, doc)
        except OSError:
            pass

    def _read_cursor(self) -> int:
        cursor_path = self._bus_dir / CURSOR_FILE
        try:
            return max(0, int(cursor_path.read_text(encoding="utf-8").strip()))
        except (OSError, ValueError):
            return 0

    def _save_cursor(self, offset: int) -> None:
        try:
            self._bus_dir.mkdir(parents=True, exist_ok=True)
            (self._bus_dir / CURSOR_FILE).write_text(str(offset), encoding="utf-8")
        except OSError:
            pass

    def _peek_new_events(self) -> tuple[list[dict[str, Any]], int | None]:
        """Прочитать завершённые строки (до последнего `\\n`, не более `MAX_EVENTS_READ_BYTES`) без сдвига курсора."""
        events_path = self._bus_dir / EVENTS_FILE
        if not events_path.is_file():
            return [], None
        try:
            size = events_path.stat().st_size
            offset = self._read_cursor()
            if size < offset:
                offset = 0
            if size == offset:
                return [], None
            with events_path.open("rb") as fh:
                fh.seek(offset)
                raw = fh.read(MAX_EVENTS_READ_BYTES)
        except OSError:
            return [], None

        last_nl = raw.rfind(b"\n")
        if last_nl == -1:
            return [], None
        chunk = raw[: last_nl + 1]
        new_offset = offset + len(chunk)
        parsed: list[dict[str, Any]] = []
        for line in chunk.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    parsed.append(item)
            except ValueError:
                continue
        return parsed, new_offset

    def _append_audit(self, entry: dict[str, Any], *, bus_ok: bool) -> bool:
        """Write-ahead tamper-evident запись аудита (SHA-256 хэш-цепочка + `fsync`, fallback при OSError)."""
        candidates = (
            [self._bus_dir / AUDIT_FILE, self._fallback_dir / AUDIT_FILE]
            if bus_ok
            else [self._fallback_dir / AUDIT_FILE]
        )
        for path in candidates:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                prev_hash = "0" * 64
                seq = 1
                if path.is_file():
                    lines = [ln for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                    if lines:
                        last = json.loads(lines[-1])
                        prev_hash = str(last.get("hash") or prev_hash)
                        seq = int(last.get("seq", len(lines))) + 1
                body = {**entry, "seq": seq, "prev_hash": prev_hash}
                # Маскируем строковые значения до хэширования, чтобы хэш соответствовал записанной строке
                clean_body = json.loads(scrub_log_text(json.dumps(body, ensure_ascii=False)))
                canonical = json.dumps(clean_body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                digest = hashlib.sha256(f"{prev_hash}:{canonical}".encode("utf-8")).hexdigest()
                clean_body["hash"] = digest
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(clean_body, ensure_ascii=False) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                return True
            except (OSError, ValueError):
                continue
        return False

    def _collect_log_tails(self, plan: list[ModuleSpec]) -> dict[str, str]:
        tails: dict[str, str] = {}
        names = [spec.name for spec in plan if spec.name not in ("logs", "bus", "storage")]
        if not names:
            names = ["gateway", "stand_watch"]
        for comp in names[:4]:
            tail = component_log_tail(comp, logs_dir=self._logs_dir)
            if tail:
                tails[comp] = tail
        return tails

    def _confirm_escalation(
        self,
        events: list[dict[str, Any]],
        gw_health: dict[str, Any] | None,
        proof_green: bool,
    ) -> list[dict[str, Any]]:
        """Фильтрует устаревшие/подложные эскалации: при `proof_green=True` требуем подтверждения, что компонент не `up`."""
        raw = [e for e in events if e.get("type") in ("escalate_cortex", "break_glass")]
        if not raw:
            return []
        if not proof_green:
            return raw
        components = gw_health.get("components") if isinstance(gw_health, dict) else None
        confirmed: list[dict[str, Any]] = []
        for ev in raw:
            comp = ev.get("component")
            if isinstance(comp, str) and isinstance(components, dict) and comp in components:
                val = str(components[comp]).strip().lower()
                if val.startswith(("down", "timeout", "error", "fail")):
                    confirmed.append(ev)
        return confirmed

    def tick(self, *, reset_halt: bool = False) -> TickResult:
        """Выполнить один защищённый замком цикл: загрузка -> события -> FSM -> эффекты -> сохранение."""
        now = self._clock()
        bus_ok = self._bus_writable()
        lock_path = self._active_state_dir(bus_ok) / LOCK_FILE
        if not _acquire_file_lock(lock_path, now):
            return TickResult(state=self.fsm.state, effects=(Effect.NONE,), locked_by_other=True)

        try:
            return self._tick_locked(now=now, bus_ok=bus_ok, reset_halt=reset_halt)
        finally:
            _release_file_lock(lock_path)

    def _tick_locked(self, *, now: float, bus_ok: bool, reset_halt: bool) -> TickResult:
        self._load_state()
        is_stopped = self._stopped()

        events, pending_offset = self._peek_new_events() if bus_ok else ([], None)
        sup_anomaly: Anomaly | None = None
        if bus_ok:
            sup_doc = self._read_health(self._bus_dir / SUPERVISOR_HEALTH_FILE)
            sup_anomaly = check_supervisor_health(sup_doc, now, stale_s=self._stale_s)

        perimeter_anomalies = check_security_perimeter(
            self._repo_root,
            dirty_paths=self._git_dirty_paths(),
            bus_writable=bus_ok,
        )
        disk_anom = self._check_disk(self._bus_dir if bus_ok else self._repo_root)
        if disk_anom is not None:
            perimeter_anomalies.append(disk_anom)

        tamper = is_security_tamper(perimeter_anomalies)
        silence_due = self._last_probe_at is None or (now - self._last_probe_at >= self._silence_probe_s)
        need_probe = bool(
            is_stopped
            or reset_halt
            or events
            or sup_anomaly is not None
            or perimeter_anomalies
            or not bus_ok
            or self.fsm.state != SupervisorState.GREEN
            or silence_due
        )

        if not need_probe:
            return TickResult(state=self.fsm.state, effects=(Effect.NONE,), events_read=0)

        self._last_probe_at = now
        gw_health = None if is_stopped else self._probe_gateway()
        proof = evaluate_proof_of_life(gw_health, perimeter_anomalies, bus_writable=bus_ok)
        confirmed_esc = self._confirm_escalation(events, gw_health, proof.all_green)
        lease_expired = bool(self.lease and self.lease.active and self.lease.is_expired(now))

        sig = Signals(
            stopped=is_stopped,
            proof_green=proof.all_green,
            supervisor_alive=(sup_anomaly is None) if bus_ok else False,
            escalated=bool(confirmed_esc),
            security_tamper=tamper,
            lease_expired=lease_expired,
            mission_failed=False,
            reset_halt=reset_halt,
            now=now,
        )
        prev_state = self.fsm.state
        tr = transition(self.fsm, sig, self._cfg)
        self.fsm = tr.next_ctx
        self._last_reason = proof.reason

        if reset_halt and self.fsm.state != SupervisorState.HALTED:
            self._append_audit({"type": "halt_reset", "at": now}, bus_ok=bus_ok)

        # Выполняем эффекты строго в порядке: отзыв старой аренды -> halt / restart / recovery.
        for eff in tr.effects:
            if eff == Effect.REVOKE_LEASE:
                if self.lease is not None and self.lease.active:
                    self.lease.revoke(now)
                    self._append_audit(
                        {
                            "type": "lease_revoked",
                            "mission_id": self.lease.mission_id,
                            "incident_id": self.incident_id,
                            "at": now,
                            "reason": proof.reason,
                        },
                        bus_ok=bus_ok,
                    )
                clear_recovery_lease(self._bus_dir)
                # Явно взводим надзор обратно только когда система подтверждённо вышла в GREEN/DEGRADED_SUPERVISOR.
                if self.fsm.state in (SupervisorState.GREEN, SupervisorState.DEGRADED_SUPERVISOR):
                    release_to_supervisor(release_all=True, bus_dir=self._bus_dir, now=now)

            elif eff == Effect.HALT_NEEDS_HUMAN:
                clear_recovery_lease(self._bus_dir)
                # Не дублируем запись в аудит на каждом тике, если уже находимся в HALTED
                if prev_state != SupervisorState.HALTED:
                    self._append_audit(
                        {
                            "type": "halted_needs_human",
                            "incident_id": self.incident_id,
                            "at": now,
                            "reason": proof.reason,
                            "tamper": tamper,
                            "anomalies": [a.code for a in perimeter_anomalies],
                        },
                        bus_ok=bus_ok,
                    )
                    self._log(
                        f"[cortex-supervisor] Остановлен до ручного сброса "
                        f"(python -m cortex.supervisor --reset-halt): {proof.reason}"
                    )

            elif eff == Effect.RESTART_SUPERVISOR:
                self._log("[cortex-supervisor] stand_watch не отвечает при зелёном шлюзе — перезапускаю")
                self._restart_supervisor()

            elif eff == Effect.RUN_RECOVERY:
                inc_id = next(
                    (str(e["incident_id"]) for e in confirmed_esc if e.get("incident_id")),
                    self.incident_id or uuid.uuid4().hex[:12],
                )
                self.incident_id = inc_id
                reason = (
                    proof.reason
                    if not proof.all_green
                    else str(confirmed_esc[0].get("reason") or f"эскалация {confirmed_esc[0].get('component')}")
                )
                self._last_reason = reason
                self.lease = BreakGlassLease(
                    mission_id=uuid.uuid4().hex[:12],
                    incident_id=inc_id,
                    reason=reason,
                    granted_at=now,
                    expires_at=now + self._cfg.lease_ttl_s,
                )
                # 1) Аренда, владение (блэкхол для надзора) и состояние фиксируются ДО запуска миссии.
                down_names = list(proof.down_components) + [
                    str(e.get("component")) for e in confirmed_esc if e.get("component")
                ]
                plan = plan_recovery_order(down_names or ["gateway", "stand_watch"])
                claim_by_cortex(
                    [m.name for m in plan],
                    reason=reason,
                    override_all=(sup_anomaly is not None or not proof.all_green),
                    bus_dir=self._bus_dir,
                    now=now,
                )
                write_recovery_lease(self.lease, self._bus_dir)
                self._save_state(now, bus_ok=bus_ok)
                if pending_offset is not None:
                    self._save_cursor(pending_offset)
                    pending_offset = None

                # 2) Write-ahead аудит ДО запуска миссии.
                all_anoms = tuple(([sup_anomaly] if sup_anomaly else []) + list(perimeter_anomalies))
                self._append_audit(
                    {
                        "type": "lease_granted",
                        "mission_id": self.lease.mission_id,
                        "incident_id": inc_id,
                        "at": now,
                        "expires_at": self.lease.expires_at,
                        "reason": reason,
                        "plan": [m.name for m in plan],
                        "anomalies": [a.code for a in all_anoms],
                    },
                    bus_ok=bus_ok,
                )

                # 3) Запуск миссии (с обработкой провала).
                mission = RecoveryMission(
                    lease=self.lease,
                    incident_id=inc_id,
                    reason=reason,
                    recovery_plan=tuple(plan),
                    events=tuple(confirmed_esc),
                    anomalies=all_anoms,
                    gateway_health=gw_health,
                    log_tails=self._collect_log_tails(plan),
                    system_map=_load_system_map(self._repo_root / "cortex" / "SYSTEM_MAP.md"),
                )
                outcome, failed = self._execute_mission(mission, bus_ok=bus_ok)
                self._append_audit(
                    {
                        "type": "mission_failed" if failed else "mission_executed",
                        "mission_id": self.lease.mission_id,
                        "incident_id": inc_id,
                        "at": self._clock(),
                        "outcome": outcome,
                    },
                    bus_ok=bus_ok,
                )
                if failed:
                    # Немедленно уведомляем FSM о провале миссии (чтобы обновился HALTED / backoff).
                    fail_tr = transition(
                        self.fsm,
                        Signals(
                            stopped=False,
                            proof_green=False,
                            supervisor_alive=sig.supervisor_alive,
                            escalated=sig.escalated,
                            mission_failed=True,
                            now=self._clock(),
                        ),
                        self._cfg,
                    )
                    self.fsm = fail_tr.next_ctx
                    if Effect.REVOKE_LEASE in fail_tr.effects:
                        self.lease.revoke(self._clock())
                        clear_recovery_lease(self._bus_dir)
                    if Effect.HALT_NEEDS_HUMAN in fail_tr.effects:
                        self._append_audit(
                            {
                                "type": "halted_needs_human",
                                "incident_id": inc_id,
                                "at": self._clock(),
                                "reason": f"исчерпан лимит миссий ({self.fsm.missions_attempted})",
                            },
                            bus_ok=bus_ok,
                        )

        self._save_state(now, bus_ok=bus_ok)
        if pending_offset is not None:
            self._save_cursor(pending_offset)

        return TickResult(
            state=self.fsm.state,
            effects=tr.effects,
            events_read=len(events),
            proof=proof,
            mission_id=self.lease.mission_id if self.lease else None,
            incident_id=self.incident_id,
        )

    def _execute_mission(self, mission: RecoveryMission, *, bus_ok: bool = True) -> tuple[str, bool]:
        if self._run_recovery is None:
            if os.getenv(WAKE_CMD_ENV, "").strip():
                outcome, failed = wake_cortex_subprocess(
                    mission,
                    repo_root=self._repo_root,
                    timeout_s=self._cfg.lease_ttl_s,
                )
                if failed:
                    self._log(
                        f"[cortex-supervisor] пробуждение Cortex ({mission.lease.mission_id}) не удалось: {outcome}"
                    )
                return outcome, failed
            # Встроенный автономный восстановительный агент (agent_loop + JSONL-память + тулколлинг без MCP).
            try:
                from .recovery_agent import run_recovery_agent

                res = run_recovery_agent(
                    mission,
                    state_dir=self._active_state_dir(bus_ok),
                    repo_root=self._repo_root,
                    logs_dir=self._logs_dir,
                    probe_gateway=self._probe_gateway,
                )
                return str(res), False
            except Exception as e:
                self._log(f"[cortex-supervisor] автономный агент ({mission.lease.mission_id}) упал: {e}")
                return f"error: {type(e).__name__}: {e}", True
        try:
            res = self._run_recovery(mission)
            return str(res), False
        except Exception as e:
            self._log(f"[cortex-supervisor] миссия {mission.lease.mission_id} упала: {e}")
            return f"error: {type(e).__name__}: {e}", True


def run_forever(poll_s: float = DEFAULT_POLL_S) -> None:
    """Запустить автономный цикл взаимного надзора Cortex с собственным heartbeat в шине."""
    runner = SupervisorRunner()
    mark = {"tick": time.time()}
    bus_health.start_beat(
        bus_health.BUS_DIR / CORTEX_SUPERVISOR_HEALTH,
        lambda: {"loop": bus_health.loop_alive(mark.get("tick"), time.time(), max(poll_s * 3, bus_health.STALE_S))},
        lambda: {"pid": os.getpid(), "state": runner.fsm.state.value},
    )
    print(f"[cortex-supervisor] запущен, PID {os.getpid()}", flush=True)
    if runner.fsm.state == SupervisorState.HALTED:
        print(
            f"[cortex-supervisor] HALTED (остановлен до ручного сброса --reset-halt): {runner._last_reason or 'без причины'}",
            flush=True,
        )
    while True:
        mark["tick"] = time.time()
        try:
            runner.tick()
        except Exception as e:
            print(f"[cortex-supervisor] ошибка тика: {e}", file=sys.stderr, flush=True)
        time.sleep(poll_s)


def check_total_silence(
    *,
    bus_dir: Path = bus_health.BUS_DIR,
    repo_root: Path = REPO_ROOT,
    now: float | None = None,
    silence_s: float = DEADMAN_SILENCE_S,
    probe_gateway: Callable[[], dict[str, Any] | None] = probe_gateway_health_http,
) -> str | None:
    """Dead-man's switch для вечного крона Cortex (ADR-030).

    Возвращает `None` (пустой вывод, модель не будится), если стенд планово остановлен (`.sam_stop`)
    или за последние `silence_s` секунд были свежие признаки связи с миром и критический `/health` зелёный.
    При тотальной тишине или недоступности `/health` возвращает срочную директиву на запуск скилла `self-recovery`.
    """
    if (repo_root / STOP_FLAG_NAME).exists():
        return None
    current = time.time() if now is None else now
    freshest_age: float | None = None
    for name in WORLD_ACTIVITY_FILES:
        path = bus_dir / name
        try:
            if path.is_file():
                age = max(0.0, current - path.stat().st_mtime)
                if freshest_age is None or age < freshest_age:
                    freshest_age = age
        except OSError:
            continue

    gw = probe_gateway()
    proof = evaluate_proof_of_life(gw, bus_writable=bus_dir.is_dir())
    world_silent = freshest_age is None or freshest_age >= silence_s
    if not world_silent and proof.all_green:
        return None

    reasons: list[str] = []
    if freshest_age is None:
        reasons.append("в шине нет ни одного файла активности мира")
    elif freshest_age >= silence_s:
        reasons.append(f"тотальная тишина в шине {int(freshest_age // 60)} мин (>= {int(silence_s // 60)} мин)")
    if not proof.all_green:
        reasons.append(proof.reason)
    return (
        "Внутренний пульс: нет свежих признаков связи с миром ("
        + "; ".join(reasons)
        + "). Если это не плановая пауза, проверь хелсчеки стенда (при необходимости — скилл self-recovery)."
    )


def cli_main(argv: list[str] | None = None) -> int:
    parser = cli_base.make_parser(
        prog="python -m cortex.supervisor",
        description="Автономный надзор и самовосстановление Cortex (ADR-030, #44)",
    )
    parser.add_argument("--once", action="store_true", help="Выполнить один тик и выйти (режим крона)")
    parser.add_argument("--deadman", action="store_true", help="Проверка тотальной тишины (gate для вечного крона)")
    parser.add_argument("--reset-halt", action="store_true", help="Сбросить липкое состояние HALTED")
    parser.add_argument("--poll", type=float, default=DEFAULT_POLL_S, help="Интервал опроса в секундах")

    def _handle(args: argparse.Namespace, ctx: cli_base.CliContext) -> int:
        if args.deadman:
            alarm = check_total_silence()
            if alarm:
                cli_base.emit_output(ctx, compact=alarm, data={"alarm": True, "message": alarm})
            elif ctx.as_json:
                cli_base.emit_output(ctx, compact="", data={"alarm": False})
            return cli_base.EXIT_OK

        if args.once or args.reset_halt:
            runner = SupervisorRunner()
            res = runner.tick(reset_halt=args.reset_halt)
            payload = {
                "state": res.state.value,
                "effects": [e.value for e in res.effects],
                "events_read": res.events_read,
                "mission_id": res.mission_id,
                "incident_id": res.incident_id,
                "locked_by_other": res.locked_by_other,
            }
            compact = f"[{ctx.node}] state={res.state.value} effects={','.join(payload['effects'])}"
            cli_base.emit_output(ctx, compact=compact, data=payload)
            return cli_base.EXIT_OK

        run_forever(poll_s=args.poll)
        return cli_base.EXIT_OK

    return cli_base.run_cli(parser, argv, _handle)
