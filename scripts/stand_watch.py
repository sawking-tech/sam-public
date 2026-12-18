"""Внешний детерминированный Супервизор за стендом SAM (`supervisor/` + `scripts/stand_watch.py`).

  python -u scripts/stand_watch.py        (поднимает gateway/stand_watch_keeper.py;
                                           полный лог logs/supervisor.log, stdout в logs/stand_watch.log)

Супервизор в одном экземпляре (замок в шине). Все модули, контейнеры БД/приложений и
подключённые плагины (`config/supervisor.d/*.json`) проверяются и поднимаются через
единый обобщённый конвейер:
  WatchPlan (фичефлаги) -> пробы -> рестарты с backoff -> helpless + пинги Cortex -> автоснятие.
Состояние сервисов сохраняется в `data/voice/bus/supervisor-state.json` и переживает
перезапуск самого Супервизора.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

# Запуск из любой папки: корень репозитория на пути импорта и загрузка .env (#64)
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
try:
    from dotenv import load_dotenv as _load_dotenv
    _load_dotenv(REPO_ROOT / ".env")
except Exception:
    pass

from common import bus_health as voice_health  # noqa: E402
from common.access import auth_headers  # noqa: E402
from common.env import env_float  # noqa: E402
from common.log_tail import component_log_tail as _component_log_tail  # noqa: E402
from gateway import restart  # noqa: E402
from gateway import stand_checks as sc  # noqa: E402
from gateway import stand_watch_keeper as keeper  # noqa: E402
from gateway.stand_checks import DOWN  # noqa: E402
from gateway.stand_report import COMPRESS_PREFIX, GATEWAY, REPORT_PATH, UP  # noqa: E402
from supervisor import (  # noqa: E402
    DEFAULT_BUS_DIR as _DEFAULT_BUS_DIR,
    HEARTBEAT_LOG_S as _HEARTBEAT_LOG_S,
    Action as _SupAction,
    CheckPlugin as _CheckPlugin,
    EscalationPolicy as _SupPolicy,
    PluginRegistry as _PluginRegistry,
    ProbeContext as _ProbeContext,
    ProbeResult as _ProbeResult,
    ProbeSpec as _ProbeSpec,
    RestartContext as _RestartContext,
    ServiceFailureState as _ServiceFailureState,
    ServiceRecord as _ServiceRecord,
    WatchPlan as _WatchPlan,
    check_disk_space as _check_disk_space,
    check_security_perimeter as _check_perimeter,
    decide_action as _decide_action,
    emit_bus_event as _emit_bus_event,
    execute_restart as _execute_restart,
    is_helpless as _is_helpless,
    load_state as _load_state,
    mark_helpless as _mark_helpless,
    ping_due as _ping_due,
    read_git_dirty_paths as _read_git_dirty_paths,
    read_ownership as _read_ownership,
    record_health as _record_health,
    record_helpless_ping as _record_helpless_ping,
    run_probes as _run_probes,
    save_state as _save_state,
    scrub_note as _scrub_note,
    setup_supervisor_logger as _setup_supervisor_logger,
)

POLL_S = float(os.getenv("SAM_STAND_WATCH_POLL_S", "15"))
BEAT_S = float(os.getenv("SAM_STAND_WATCH_BEAT_S", "30"))
ERROR_EVERY_S = 60.0
HTTP_TIMEOUT_S = 3
REPORT_URL = sc.GATEWAY_URL + REPORT_PATH
RESTART_URL = sc.GATEWAY_URL + "/sam/stand/restart"
RECOVERY_PING_URL = sc.GATEWAY_URL + "/sam/stand/recovery/ping"
CORTEX_PING_CMD_ENV = "SAM_CORTEX_PING_CMD"
JSON_HEADERS = {"Content-Type": "application/json"}
COMPRESS_STALE_S = float(os.getenv("SAM_STAND_WATCH_COMPRESS_STALE_S", "600"))
STALLED = "stalled"
GATEWAY_DOWN_S = env_float("SAM_STAND_WATCH_GATEWAY_DOWN_S", 90.0)
LOOP_STALE_S = env_float("SAM_STAND_WATCH_LOOP_STALE_S", 120.0)
CORTEX_DOWN_S = env_float("SAM_STAND_WATCH_CORTEX_DOWN_S", 30.0)
BACKOFF_MAX = env_float("SAM_STAND_WATCH_BACKOFF_MAX", 8.0)
FIRST_RETRY_DELAY_S = env_float("SAM_SUPERVISOR_FIRST_RETRY_DELAY_S", 15.0)
PING_INTERVAL_S = env_float("SAM_SUPERVISOR_PING_INTERVAL_S", 300.0)
WAITING_DEP = "waiting_dep"


def compression_stalled(session: dict, stale_s: float = COMPRESS_STALE_S) -> bool:
    """Выше потолка, и либо держится на потолке дольше порога непрерывно, либо последнее сжатие старше порога."""
    if not session.get("above_ceiling"):
        return False
    for busy in (session.get("running_s"), session.get("waiting_s")):
        if busy is not None and busy < stale_s:
            return False
    above_s = session.get("above_ceiling_s")
    if above_s is not None and above_s > stale_s:
        return True
    ago = session.get("last_ok_ago_s")
    return ago is None or ago > stale_s


def compression_states(
    gateway_health: dict | None,
    stale_s: float = COMPRESS_STALE_S,
    previous: dict[str, str] | None = None,
) -> dict[str, str]:
    """Состояние сжатия по сессиям из раздела compression в /health шлюза."""
    if gateway_health is None:
        return {k: v for k, v in (previous or {}).items() if k.startswith(COMPRESS_PREFIX)}
    sessions = (gateway_health.get("compression") or {}).get("sessions") or {}
    return {
        f"{COMPRESS_PREFIX}{sid}": STALLED if compression_stalled(s, stale_s) else UP
        for sid, s in sessions.items()
    }


def snapshot(previous: dict[str, str] | None = None, now: float | None = None) -> dict[str, str]:
    """Снимок состояний компонентов для обратной совместимости."""
    state, bodies = sc.component_states(now=now)
    gateway_body = bodies.get(GATEWAY)
    state.update(sc.cortex_state(gateway_body, previous))
    state.update(compression_states(gateway_body, previous=previous))
    return state


def changes(before: dict[str, str], now: dict[str, str]) -> list[str]:
    """Что поменялось: «bridge up -> down». Первый снимок - все, что не up."""
    if not before:
        return [f"{k} {v}" for k, v in now.items() if v != UP]
    return [f"{k} {before.get(k)} -> {v}" for k, v in now.items() if before.get(k) != v]


def report_due(
    reported: dict[str, str] | None,
    now: dict[str, str],
    last_sent: float | None,
    at: float,
    beat_s: float = BEAT_S,
) -> dict | None:
    """Отчёт шлюзу или None: состояние изменилось - сразу, иначе раз в beat_s."""
    if reported != now or last_sent is None or at - last_sent >= beat_s:
        return {"states": dict(now)}
    return None


class Reporter:
    """Отчёты шлюзу: что принято, когда отправлено, троттлинг ошибки."""

    def __init__(
        self,
        send: Callable[[dict], None],
        beat_s: float = BEAT_S,
        error_every_s: float = ERROR_EVERY_S,
        clock: Callable[[], float] = time.monotonic,
        warn: Callable[[str], None] | None = None,
    ) -> None:
        self._send, self._beat_s, self._error_every_s, self._clock = send, beat_s, error_every_s, clock
        self._warn = warn or (lambda line: print(line, file=sys.stderr, flush=True))
        self.reported: dict[str, str] | None = None
        self._last_sent: float | None = None
        self._last_warn: float | None = None

    def tick(self, now: dict[str, str]) -> bool:
        """Отправить отчёт, если пора; True - шлюз принял."""
        at = self._clock()
        report = report_due(self.reported, now, self._last_sent, at, self._beat_s)
        if report is None:
            return False
        try:
            self._send(report)
        except Exception as e:
            if self._last_warn is None or at - self._last_warn >= self._error_every_s:
                self._last_warn = at
                self._warn(f"[стенд] шлюз не принял отчёт супервизора ({REPORT_URL}): {e}; супервизор работает дальше")
            return False
        self.reported, self._last_sent = dict(now), at
        return True


class DownKeeper:
    """Подъём лежащего компонента с backoff (оставлен для обратной совместимости тестов)."""

    def __init__(
        self,
        what: str,
        act: Callable[[], tuple[int | None, str]],
        stopped: Callable[[], bool],
        down_s: float,
        clock: Callable[[], float] = time.monotonic,
        log: Callable[[str], None] = print,
        unable: str = "",
        backoff_max: float = BACKOFF_MAX,
    ) -> None:
        self._what, self._act, self._stopped, self._down_s, self._unable = what, act, stopped, down_s, unable
        self._wait_s, self._wait_max = down_s, down_s * backoff_max
        self._clock, self._log = clock, log
        self._down_since: float | None = None

    def tick(self, state: str | None) -> bool:
        """state - состояние компонента в снимке; True - действие подъёма запущено."""
        at = self._clock()
        if state != DOWN or self._stopped():
            self._down_since, self._wait_s = None, self._down_s
            return False
        if self._down_since is None:
            self._down_since = at
        if at - self._down_since < self._wait_s:
            return False
        waited, self._down_since = self._wait_s, at
        if self._unable:
            self._log(f"[стенд] {self._what} лежит дольше {waited:.0f} с, {self._unable}")
            return False
        self._wait_s = min(self._wait_s * 2, self._wait_max)
        self._log(
            f"[стенд] {self._what} лежит дольше {waited:.0f} с - поднимаю, следующая попытка через "
            f"{self._wait_s:.0f} с"
        )
        code, line = self._act()
        result = "действие идёт дольше срока" if code is None else f"код {code}"
        self._log(f"[стенд] {self._what}, подъём: {result}" + (f", {line}" if line else ""))
        return True


def GatewayKeeper(
    command: str,
    run: Callable[[str], tuple[int | None, str]],
    stopped: Callable[[], bool],
    down_s: float = GATEWAY_DOWN_S,
    clock: Callable[[], float] = time.monotonic,
    log: Callable[[str], None] = print,
) -> DownKeeper:
    """Обёртка холодного старта шлюза для совместимости с прежними тестами."""
    unable = "" if command else f"поднять нечем: {restart.cmd_env(GATEWAY)} не задан"
    return DownKeeper("шлюз", lambda: run(command), stopped, down_s, clock, log, unable)


def CortexKeeper(
    post: Callable[[], tuple[int | None, str]],
    stopped: Callable[[], bool],
    down_s: float = CORTEX_DOWN_S,
    clock: Callable[[], float] = time.monotonic,
    log: Callable[[str], None] = print,
) -> DownKeeper:
    """Обёртка подъёма Cortex для совместимости с прежними тестами."""
    return DownKeeper("Cortex", post, stopped, down_s, clock, log)


def post_cortex_restart(url: str = RESTART_URL) -> tuple[int | None, str]:
    body = json.dumps({"name": restart.CORTEX, "force": False}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={**JSON_HEADERS, **auth_headers()})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as res:
            raw = res.read()
    except Exception as e:
        return 1, f"шлюз не принял перезапуск Cortex: {e}"
    try:
        return 0, str(json.loads(raw or b"{}").get("result", ""))
    except ValueError:
        return 0, ""


def run_gateway_command(command: str) -> tuple[int | None, str]:
    return asyncio.run(restart.run_command(command, restart.LOG_DIR / f"restart-{GATEWAY}.log"))


def ping_cortex_recovery(
    event: dict[str, Any],
    *,
    url: str = RECOVERY_PING_URL,
    environ: Mapping[str, str] = os.environ,
) -> tuple[bool, str]:
    """Разбудить Cortex при `helpless`/`perimeter_anomaly`: POST в шлюз + опционально SAM_CORTEX_PING_CMD."""
    notes: list[str] = []
    delivered = False

    body = json.dumps(event, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={**JSON_HEADERS, **auth_headers()})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as res:
            raw = res.read().decode("utf-8", errors="replace")
            delivered = 200 <= getattr(res, "status", 200) < 300
            notes.append(f"HTTP {getattr(res, 'status', 200)}: {_scrub_note(raw, 160)}")
    except Exception as exc:
        notes.append(f"HTTP ping не доставлен: {_scrub_note(str(exc), 160)}")

    cmd = (environ.get(CORTEX_PING_CMD_ENV) or "").strip()
    if cmd:
        child_env = dict(environ)
        child_env["SAM_HELPLESS_COMPONENT"] = str(event.get("component") or event.get("code") or "")
        child_env["SAM_HELPLESS_EVENT_JSON"] = json.dumps(event, ensure_ascii=False)
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=str(REPO_ROOT),
                env=child_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            if proc.returncode == 0:
                delivered = True
            notes.append(f"ping_cmd rc={proc.returncode}")
        except (OSError, subprocess.SubprocessError) as exc:
            notes.append(f"ping_cmd err={_scrub_note(str(exc), 120)}")

    return delivered, "; ".join(notes)


def start_health(mark: dict) -> None:
    """Файл живости супервизора в шине."""
    voice_health.start_beat(
        keeper.health_path(),
        lambda: {"loop": voice_health.loop_alive(mark.get("tick"), time.time(), LOOP_STALE_S)},
        lambda: {"pid": os.getpid()},
    )


def post_report(report: dict, url: str = REPORT_URL) -> None:
    """POST JSON в шлюз; не 2xx или нет связи - исключение."""
    body = json.dumps(report, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={**JSON_HEADERS, **auth_headers()})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S):
        pass


def _bus_is_writable(bus_dir: Path = voice_health.BUS_DIR) -> bool:
    try:
        bus_dir.mkdir(parents=True, exist_ok=True)
        probe = bus_dir / ".stand_watch_probe.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


class SupervisorBridge:
    """Единый конвейер внешнего Супервизора: плагины, пробы, рестарты, персистентность, пинги и лог."""

    def __init__(
        self,
        repo_root: Path = REPO_ROOT,
        *,
        bus_dir: Path = _DEFAULT_BUS_DIR,
        policy: _SupPolicy = _SupPolicy(),
        emit: Callable[[dict], Any] | None = None,
        read_log: Callable[[str], str] = _component_log_tail,
        clock: Callable[[], float] = time.time,
        log: Callable[[str], None] = print,
        logger: logging.Logger | None = None,
        restart_fn: Callable[[_CheckPlugin, str | None], tuple[int | None, str]] | None = None,
        ping_cortex_fn: Callable[[dict[str, Any]], tuple[bool, str]] | None = None,
        stopped_fn: Callable[[], bool] = lambda: False,
        heartbeat_s: float = _HEARTBEAT_LOG_S,
        check_disk: bool = True,
    ) -> None:
        self._repo_root = Path(repo_root)
        self._bus_dir = Path(bus_dir)
        self._policy = policy
        self._emit = emit or (lambda ev: _emit_bus_event(self._bus_dir, ev))
        self._read_log = read_log
        self._clock = clock
        self._log = log
        self._logger = logger
        self._restart_fn = restart_fn
        self._ping_cortex_fn = ping_cortex_fn
        self._stopped_fn = stopped_fn
        self._heartbeat_s = heartbeat_s
        self._check_disk = check_disk

        self._state = _load_state(self._bus_dir)
        self._last_plan_sig: tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]] | None = None
        self._last_dep_wait: dict[str, str] = {}
        self._was_stopped: bool = False
        self._last_heartbeat_ts: float = 0.0

        if self._state.services:
            helpless_now = sorted(_read_ownership(self._bus_dir))
            self._info(
                f"восстановлено персистентное состояние после рестарта Супервизора: "
                f"сервисов={len(self._state.services)}, helpless={helpless_now or 'нет'}"
            )

    def _info(self, msg: str) -> None:
        if self._logger is not None:
            self._logger.info("%s", msg)
        else:
            self._log(f"[стенд] {msg}")

    def _warn(self, msg: str) -> None:
        if self._logger is not None:
            self._logger.warning("%s", msg)
        else:
            self._log(f"[стенд] WARN: {msg}")

    def _error(self, msg: str) -> None:
        if self._logger is not None:
            self._logger.error("%s", msg)
        else:
            self._log(f"[стенд] ERROR: {msg}")

    def _ping_cortex(self, ev: dict[str, Any]) -> tuple[bool, str] | None:
        if self._ping_cortex_fn is None:
            return None
        try:
            return self._ping_cortex_fn(ev)
        except Exception as exc:
            return False, _scrub_note(str(exc), 160)

    def tick(
        self,
        snap: Mapping[str, str],
        *,
        bus_writable: bool = True,
        dirty_paths: tuple[str, ...] = (),
    ) -> list[dict]:
        """Упрощённый вызов по словарю `{component: status}` (обратная совместимость)."""
        plugins = []
        probes: dict[str, _ProbeResult] = {}
        for comp, st in sorted(snap.items()):
            if comp.startswith(COMPRESS_PREFIX):
                continue
            plugins.append(
                _CheckPlugin(
                    name=comp,
                    kind="process",
                    tier="P2",
                    priority=2,
                    role=comp,
                    probe=_ProbeSpec("process", {"match": comp}),
                    source="snapshot",
                )
            )
            probes[comp] = _ProbeResult(
                name=comp,
                status=str(st),
                probe_kind="snapshot",
                detail=f"status={st}",
            )
        plan = _WatchPlan(active=tuple(plugins), disabled={}, docker_needed=False)
        return self.tick_plan(plan, probes, bus_writable=bus_writable, dirty_paths=dirty_paths)

    def tick_plan(
        self,
        plan: _WatchPlan,
        probes: Mapping[str, _ProbeResult],
        *,
        bus_writable: bool = True,
        dirty_paths: tuple[str, ...] = (),
    ) -> list[dict]:
        """Выполнить полный цикл оценки плана, обновления состояния, рестартов и пингов Cortex."""
        now = float(self._clock())
        emitted: list[dict] = []

        # 1. Логируем смены плана (фичефлаги, контейнеры, drop-in плагины, ошибки парсинга)
        plan_sig = (
            tuple(pl.name for pl in plan.active),
            tuple(f"{k}={v}" for k, v in sorted(plan.disabled.items())),
            tuple(plan.errors),
        )
        if plan_sig != self._last_plan_sig:
            self._last_plan_sig = plan_sig
            disabled_txt = ", ".join(f"{k} ({v})" for k, v in sorted(plan.disabled.items())) or "нет"
            self._info(
                f"активный план: [{', '.join(pl.name for pl in plan.active)}]; "
                f"выключены флагами/условиями: {disabled_txt}"
            )
            for err in plan.errors:
                self._warn(f"ошибка плагина в config/supervisor.d: {err}")

        self._state.disabled = dict(plan.disabled)
        active_names = {pl.name for pl in plan.active}
        for gone in set(self._state.services) - active_names:
            self._state.services.pop(gone, None)

        # 2. Обновляем карточки сервисов и фиксируем смены статуса в лог
        for plugin in plan.active:
            probe = probes.get(plugin.name) or _ProbeResult(
                name=plugin.name, status=DOWN, probe_kind="missing", detail="проба не вернула результат"
            )
            rec = self._state.services.get(plugin.name)
            if rec is None:
                rec = _ServiceRecord(name=plugin.name, kind=plugin.kind, source=plugin.source)
                self._state.services[plugin.name] = rec
            prev_status = rec.status
            rec.kind = plugin.kind
            rec.source = plugin.source
            rec.probe_kind = probe.probe_kind
            rec.status = probe.status
            rec.detail = probe.detail
            rec.pulse_age_s = probe.pulse_age_s
            rec.last_check_ts = now
            if prev_status != probe.status and not (prev_status == "unknown" and probe.status == UP):
                self._info(
                    f"{plugin.name} ({probe.probe_kind}): {prev_status} -> {probe.status} ({probe.detail})"
                )

        # 3. Проверки периметра и диска
        anomalies = _check_perimeter(self._repo_root, dirty_paths=dirty_paths, bus_writable=bus_writable)
        if self._check_disk:
            disk_anom = _check_disk_space(self._bus_dir if self._bus_dir.exists() else self._repo_root)
            if disk_anom is not None:
                anomalies.append(disk_anom)
        codes = [a.code for a in anomalies]
        if codes != list(self._state.last_anomalies):
            self._state.last_anomalies = codes
            for a in anomalies:
                ev = {
                    "event": "perimeter_anomaly",
                    "code": a.code,
                    "severity": a.severity.value,
                    "detail": a.detail,
                    "ts": now,
                }
                self._emit(ev)
                emitted.append(ev)
                ping_res = self._ping_cortex(ev)
                ping_note = f"; ping Cortex: {ping_res[1]}" if ping_res else ""
                self._error(f"аномалия периметра ({a.severity.value}): {a.code} - {a.detail}{ping_note}")

        # 4. Флаг ручной остановки (.sam_stop) ставит рестарты на паузу, но сохраняет актуальные статусы
        if self._stopped_fn():
            if not self._was_stopped:
                self._was_stopped = True
                self._info("стенд на паузе (.sam_stop): рестарты и эскалация временно приостановлены")
            self._state.updated_ts = now
            self._state.supervisor_pid = os.getpid()
            _save_state(self._bus_dir, self._state)
            return emitted
        if self._was_stopped:
            self._was_stopped = False
            self._info("пауза (.sam_stop) снята: возобновляю контроль и подъём модулей")

        down_order = [
            pl.name
            for pl in plan.active
            if (probes.get(pl.name) is not None and probes[pl.name].status != UP)
        ]

        # 5. Основной цикл по активным плагинам в порядке P0 -> P3
        for plugin in plan.active:
            comp = plugin.name
            probe = probes.get(comp) or _ProbeResult(comp, DOWN, "missing", "проба не вернула результат")
            rec = self._state.services[comp]

            if probe.status == UP:
                self._last_dep_wait.pop(comp, None)
                rec.consecutive_failures = 0
                rec.retry_attempts = 0
                rec.down_since_ts = None
                rec.last_up_ts = now
                cleared_info = _record_health(
                    self._bus_dir,
                    comp,
                    healthy=True,
                    green_streak_to_clear=self._policy.green_streak_to_clear,
                    now=now,
                )
                if cleared_info:
                    rec.green_streak = int(cleared_info.get("green_streak") or 0)
                    if cleared_info.get("cleared"):
                        ev = {
                            "event": "service_recovered",
                            "component": comp,
                            "green_streak": rec.green_streak,
                            "ts": now,
                        }
                        self._emit(ev)
                        emitted.append(ev)
                        self._info(f"{comp} стабильно зелёный ({rec.green_streak}) - helpless снят автоматически")
                    else:
                        self._info(
                            f"{comp} вернулся в up: зелёная проверка {rec.green_streak}/{self._policy.green_streak_to_clear}"
                        )
                else:
                    rec.green_streak = 0
                continue

            # Защита от бессмысленных рестартов, если зависимость лежит
            unmet_dep = next(
                (dep for dep in plugin.depends_on if dep in probes and probes[dep].status != UP),
                None,
            )
            if probe.status == WAITING_DEP or unmet_dep is not None:
                dep_reason = f"ожидает {unmet_dep}" if unmet_dep else probe.detail
                if self._last_dep_wait.get(comp) != dep_reason:
                    self._last_dep_wait[comp] = dep_reason
                    self._info(f"{comp}: рестарт отложен ({dep_reason})")
                continue
            self._last_dep_wait.pop(comp, None)

            _record_health(
                self._bus_dir,
                comp,
                healthy=False,
                green_streak_to_clear=self._policy.green_streak_to_clear,
                now=now,
            )
            rec.green_streak = 0

            ownership = _read_ownership(self._bus_dir)
            if comp in ownership:
                entry = ownership[comp]
                if _ping_due(entry, ping_interval_s=self._policy.ping_interval_s, now=now):
                    log_tail = self._read_log(comp)
                    updated = _record_helpless_ping(self._bus_dir, comp, log_tail=log_tail, now=now)
                    ping_count = int((updated or entry).get("ping_count") or 1)
                    ev = {
                        "event": "service_helpless_ping",
                        "component": comp,
                        "reason": str(entry.get("reason") or probe.detail),
                        "fail_count": int(entry.get("fail_count") or rec.consecutive_failures),
                        "ping_count": ping_count,
                        "log_tail": log_tail,
                        "recovery_order": down_order,
                        "ts": now,
                    }
                    self._emit(ev)
                    emitted.append(ev)
                    ping_res = self._ping_cortex(ev)
                    ping_note = ping_res[1] if ping_res else "событие записано в шину"
                    self._warn(f"{comp} всё ещё в helpless -> пинг Cortex #{ping_count} ({ping_note})")
                continue

            if rec.down_since_ts is None:
                rec.down_since_ts = now
            rec.consecutive_failures += 1

            action = _decide_action(
                _ServiceFailureState(
                    fail_count=rec.consecutive_failures,
                    retry_attempts=rec.retry_attempts,
                    last_retry_ts=rec.last_retry_ts,
                    down_since_ts=rec.down_since_ts,
                    escalated=False,
                    last_error=probe.detail or probe.status,
                ),
                self._policy,
                now=now,
            )

            if action == _SupAction.RETRY:
                rec.retry_attempts += 1
                rec.last_retry_ts = now
                rec.total_restarts += 1
                if self._restart_fn is not None:
                    code, raw_note = self._restart_fn(plugin, probe.docker_state)
                    note = _scrub_note(raw_note)
                    rec.last_retry_exit = code
                    rec.last_retry_note = note
                    res_txt = "выполняется дольше таймаута" if code is None else f"код {code}"
                    self._info(
                        f"{comp}: попытка рестарта {rec.retry_attempts}/{self._policy.max_retries} "
                        f"({plugin.restart.type}) -> {res_txt}" + (f" [{note}]" if note else "")
                    )
                else:
                    self._info(f"{comp}: попытка рестарта {rec.retry_attempts}/{self._policy.max_retries}")

            elif action == _SupAction.MARK_HELPLESS:
                log_tail = self._read_log(comp)
                reason = (
                    f"{comp} не поднялся после {rec.retry_attempts} попыток рестарта "
                    f"({probe.status}: {probe.detail})"
                )
                _mark_helpless(
                    self._bus_dir,
                    comp,
                    reason=reason,
                    fail_count=rec.consecutive_failures,
                    log_tail=log_tail,
                    now=now,
                )
                rec.total_incidents += 1
                ev = {
                    "event": "service_helpless",
                    "component": comp,
                    "reason": reason,
                    "fail_count": rec.consecutive_failures,
                    "ping_count": 1,
                    "log_tail": log_tail,
                    "recovery_order": down_order,
                    "ts": now,
                }
                self._emit(ev)
                emitted.append(ev)
                ping_res = self._ping_cortex(ev)
                ping_note = f"; пинг Cortex #1: {ping_res[1]}" if ping_res else ""
                self._error(f"{comp} переведён в helpless: {reason}{ping_note}")

        # 6. Периодическая сводка в полный лог (раз в heartbeat_s)
        if self._heartbeat_s > 0 and (
            self._last_heartbeat_ts == 0.0 or (now - self._last_heartbeat_ts) >= self._heartbeat_s
        ):
            self._last_heartbeat_ts = now
            helpless_now = sorted(_read_ownership(self._bus_dir))
            up_cnt = sum(1 for n in active_names if self._state.services.get(n) and self._state.services[n].status == UP)
            self._info(
                f"heartbeat: up={up_cnt}/{len(active_names)}, "
                f"down={len(down_order)}, helpless={helpless_now or 'нет'}, "
                f"выключено={len(plan.disabled)}"
            )

        # 7. Атомарное сохранение состояния на диск (переживание рестарта)
        self._state.updated_ts = now
        self._state.supervisor_pid = os.getpid()
        _save_state(self._bus_dir, self._state)
        return emitted


def main() -> None:
    lock = keeper.acquire_lock()
    if lock is None:
        print(f"[стенд] супервизор уже запущен (замок {keeper.lock_path()}), второй экземпляр выходит", flush=True)
        return

    logger = _setup_supervisor_logger(stream=True)
    mark = {"tick": time.time()}
    start_health(mark)

    registry = _PluginRegistry()
    policy = _SupPolicy(
        first_retry_delay_s=FIRST_RETRY_DELAY_S,
        ping_interval_s=PING_INTERVAL_S,
    )
    restart_ctx = _RestartContext(repo_root=REPO_ROOT, environ=os.environ)

    supervisor = SupervisorBridge(
        repo_root=REPO_ROOT,
        bus_dir=_DEFAULT_BUS_DIR,
        policy=policy,
        logger=logger,
        restart_fn=lambda pl, d_state: _execute_restart(pl, restart_ctx, docker_state=d_state),
        ping_cortex_fn=lambda ev: ping_cortex_recovery(ev, environ=os.environ),
        stopped_fn=keeper.STOP_FLAG.exists,
    )

    reporter = Reporter(post_report, warn=lambda line: logger.warning("%s", line))
    before: dict[str, str] = {}
    logger.info(
        "внешний Супервизор запущен, PID %s (poll=%.0fs, beat=%.0fs, ping_interval=%.0fs)",
        os.getpid(),
        POLL_S,
        BEAT_S,
        PING_INTERVAL_S,
    )

    while True:
        now_ts = time.time()
        mark["tick"] = now_ts
        plan = registry.resolve(REPO_ROOT, environ=os.environ)
        probe_ctx = _ProbeContext(repo_root=REPO_ROOT, bus_dir=_DEFAULT_BUS_DIR, environ=os.environ, now=now_ts)
        probes = _run_probes(plan.active, probe_ctx)

        report_states = {name: res.status for name, res in probes.items()}
        gw_probe = probes.get(GATEWAY)
        gw_body = gw_probe.payload if gw_probe is not None and gw_probe.http_ok else None
        report_states.update(compression_states(gw_body, previous=before))

        for line in changes(before, report_states):
            logger.info("смена состояния отчёта: %s", line)
        before = report_states

        reporter.tick(report_states)
        supervisor.tick_plan(
            plan,
            probes,
            bus_writable=_bus_is_writable(),
            dirty_paths=tuple(_read_git_dirty_paths(REPO_ROOT)),
        )
        time.sleep(POLL_S)


if __name__ == "__main__":
    main()
