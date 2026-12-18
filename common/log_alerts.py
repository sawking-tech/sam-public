"""Динамические правила-хелсчеки и алерты по логам в духе Grafana Alerting (#74).

Общий leaf-модуль без зависимости от FastAPI и `gateway/`:
- модель правила `LogAlertRule` + валидация (включая regex и имя сервиса);
- атомарное файловое хранилище `LogAlertStore` (`data/log_alerts.json`) с базовыми правилами из коробки;
- движок оценки `evaluate_rules(...)` по хвостам логов с окном времени `window_s` и `cooldown_s`.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

from common import log_dsl, log_query, log_tail

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RULES_FILE = REPO_ROOT / "data" / "log_alerts.json"
RULES_FILE_ENV = "SAM_LOG_ALERTS_FILE"

EVENT_FIRED = "log_alert_fired"
SEVERITIES = ("warn", "critical")
ACTIONS = ("status_only", "investigate", "alert_user")
CREATORS = ("system", "user", "sam")
RULE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
MAX_EVAL_BYTES = 131072  # 128 КБ хвоста на лог для оценки частоты
_TS_PREFIX_RE = re.compile(
    r"^(?:\[?(?:(\d{4}-\d{2}-\d{2})[ T])?(\d{2}:\d{2}:\d{2})(?:\.\d+)?\]?\s+)"
)
_REPEAT_SUFFIX_RE = re.compile(
    r"\s+\[(?:(?:повтор|блок\s+\d+\s+стр\.)\s+·\s+)?"
    r"(?:(\d{2}:\d{2}:\d{2})-(\d{2}:\d{2}:\d{2})\s+·\s+)?"
    r"×(\d+)(?:\s+·\s+[\d.]+\/[sm])?\]$"
)


@dataclass(frozen=True)
class LogAlertRule:
    id: str
    name: str
    service: str = "*"              # имя лога без .log или "*" для всех
    query: str = ""                 # KQL-запрос (пусто = считать любые строки)
    window_s: int = 300             # окно оценки в секундах
    threshold: int = 50             # порог совпадений за окно (>= threshold -> firing)
    severity: str = "warn"          # warn | critical
    action: str = "investigate"     # status_only | investigate | alert_user
    cooldown_s: int = 300           # минимальный интервал между повторными событиями в EventBus
    enabled: bool = True
    created_by: str = "user"        # system | user | sam

    def to_dict(self) -> dict:
        return asdict(self)


DEFAULT_RULES: tuple[LogAlertRule, ...] = (
    LogAlertRule(
        id="log-storm",
        name="Шторм строк в логах",
        service="*",
        query="",
        window_s=300,
        threshold=500,
        severity="warn",
        action="investigate",
        cooldown_s=600,
        enabled=True,
        created_by="system",
    ),
    LogAlertRule(
        id="error-spike",
        name="Всплеск ошибок и рестартов",
        service="*",
        query='level:(ERROR OR CRITICAL) OR Traceback OR Exception OR "stopped (exit" OR process_stopped',
        window_s=300,
        threshold=5,
        severity="critical",
        action="investigate",
        cooldown_s=300,
        enabled=True,
        created_by="system",
    ),
    LogAlertRule(
        id="http-5xx",
        name="Ошибки 5xx на шлюзе",
        service="gateway",
        query=r'status:500..599 OR raw:~"\" 5\d\d "',
        window_s=300,
        threshold=2,
        severity="critical",
        action="investigate",
        cooldown_s=300,
        enabled=True,
        created_by="system",
    ),
    LogAlertRule(
        id="mcp-tool-fail",
        name="Сбои инструментов MCP",
        service="mcp",
        query='level:(ERROR OR CRITICAL) OR "Error executing tool" OR tool_failed OR raw:~"Tool \'[^\']+\' failed"',
        window_s=600,
        threshold=2,
        severity="warn",
        action="investigate",
        cooldown_s=600,
        enabled=True,
        created_by="system",
    ),
    LogAlertRule(
        id="supervisor-halt",
        name="Сбой или helpless Супервизора",
        service="supervisor",
        query=r'level:(ERROR OR CRITICAL) OR HALTED OR perimeter_anomaly OR "-> helpless" OR raw:~"helpless=(?:да|yes|true)"',
        window_s=600,
        threshold=1,
        severity="critical",
        action="alert_user",
        cooldown_s=600,
        enabled=True,
        created_by="system",
    ),
)

_DEFAULT_RULES_BY_ID: dict[str, LogAlertRule] = {r.id: r for r in DEFAULT_RULES}


def _legacy_pattern_to_kql(pattern: str) -> str:
    """Преобразовать устаревший regex `pattern` в безопасный KQL `raw:~"..."`."""
    if not pattern:
        return ""
    log_dsl.validate_re2_pattern(pattern)
    escaped = pattern.replace("\\", "\\\\").replace('"', '\\"')
    return f'raw:~"{escaped}"'


def rules_file_path() -> Path:
    raw = os.getenv(RULES_FILE_ENV, "").strip()
    return Path(raw) if raw else DEFAULT_RULES_FILE


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    if not slug:
        slug = f"rule-{int(time.time()) % 100000}"
    return slug[:48]


def validate_rule(raw: dict, *, default_creator: str = "user") -> LogAlertRule:
    """Проверить и нормализовать входные поля правила; при ошибке выбросить ValueError."""
    if not isinstance(raw, dict):
        raise ValueError("правило должно быть объектом")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("нужно указать название правила (name)")
    rule_id = str(raw.get("id") or "").strip().lower() or _slugify(name)
    if not RULE_ID_RE.match(rule_id):
        raise ValueError(f"недопустимый id правила: {rule_id!r} (латиница, цифры, - и _)")

    service = str(raw.get("service") or "*").strip() or "*"
    if service != "*":
        service = log_tail.sanitize_log_name(service)

    if "query" in raw and raw.get("query") is not None:
        query = str(raw.get("query") or "").strip()
        if query:
            log_dsl.validate_kql(query)
    elif raw.get("pattern"):
        pat = str(raw.get("pattern") or "")
        try:
            re.compile(pat)
        except re.error as exc:
            raise ValueError(f"некорректный regex в pattern: {exc}") from exc
        query = _legacy_pattern_to_kql(pat)
        log_dsl.validate_kql(query)
    else:
        query = ""

    try:
        window_s = int(raw.get("window_s", 300))
        threshold = int(raw.get("threshold", 50))
        cooldown_s = int(raw.get("cooldown_s", 300))
    except (TypeError, ValueError) as exc:
        raise ValueError("window_s, threshold и cooldown_s должны быть целыми числами") from exc

    if window_s < 10 or window_s > 86400:
        raise ValueError("window_s должен быть в диапазоне 10..86400 с")
    if threshold < 1 or threshold > 1_000_000:
        raise ValueError("threshold должен быть >= 1")
    if cooldown_s < 10 or cooldown_s > 86400:
        raise ValueError("cooldown_s должен быть в диапазоне 10..86400 с")

    severity = str(raw.get("severity") or "warn").strip().lower()
    if severity not in SEVERITIES:
        raise ValueError(f"severity должен быть одним из: {', '.join(SEVERITIES)}")

    action = str(raw.get("action") or "investigate").strip().lower()
    if action not in ACTIONS:
        raise ValueError(f"action должен быть одним из: {', '.join(ACTIONS)}")

    created_by = str(raw.get("created_by") or default_creator).strip().lower()
    if created_by not in CREATORS:
        created_by = default_creator

    enabled = bool(raw.get("enabled", True))
    return LogAlertRule(
        id=rule_id,
        name=name,
        service=service,
        query=query,
        window_s=window_s,
        threshold=threshold,
        severity=severity,
        action=action,
        cooldown_s=cooldown_s,
        enabled=enabled,
        created_by=created_by,
    )


_DEFAULT_RULE_IDS = frozenset(r.id for r in DEFAULT_RULES)


class LogAlertStore:
    """Атомарное хранилище правил в JSON-файле; при первом чтении засевает DEFAULT_RULES."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path if self._path is not None else rules_file_path()

    def _read_raw(self) -> tuple[list[LogAlertRule], list[str]] | None:
        p = self.path
        if not p.is_file():
            return None
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            raw_list = doc.get("rules") if isinstance(doc, dict) else doc
            if not isinstance(raw_list, list):
                return None
            deleted = (
                [str(x) for x in (doc.get("deleted_defaults") or []) if isinstance(x, str)]
                if isinstance(doc, dict) else []
            )
            out: list[LogAlertRule] = []
            for item in raw_list:
                if isinstance(item, dict) and "query" not in item:
                    migrated = dict(item)
                    rid = str(migrated.get("id") or "").strip().lower()
                    creator = str(migrated.get("created_by") or "").strip().lower()
                    if rid in _DEFAULT_RULES_BY_ID and creator == "system":
                        migrated["query"] = _DEFAULT_RULES_BY_ID[rid].query
                    item = migrated
                try:
                    out.append(validate_rule(item))
                except ValueError:
                    continue
            return out, deleted
        except (OSError, ValueError):
            return None

    def _save(self, rules: list[LogAlertRule], deleted_defaults: list[str] | None = None) -> None:
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        payload: dict[str, Any] = {"rules": [r.to_dict() for r in rules]}
        if deleted_defaults:
            payload["deleted_defaults"] = sorted(set(deleted_defaults))
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)

    def list_rules(self) -> list[LogAlertRule]:
        loaded = self._read_raw()
        if loaded is None:
            return list(DEFAULT_RULES)
        out, deleted = loaded
        skip = {r.id for r in out} | set(deleted)
        for default in DEFAULT_RULES:
            if default.id not in skip:
                out.append(default)
        return out

    def upsert_rule(self, raw: dict, *, default_creator: str = "user") -> LogAlertRule:
        rule = validate_rule(raw, default_creator=default_creator)
        loaded = self._read_raw()
        deleted = loaded[1] if loaded is not None else []
        rules = self.list_rules()
        replaced = False
        for i, existing in enumerate(rules):
            if existing.id == rule.id:
                rules[i] = rule
                replaced = True
                break
        if not replaced:
            rules.append(rule)
        deleted = [d for d in deleted if d != rule.id]
        self._save(rules, deleted)
        return rule

    def toggle_rule(self, rule_id: str, enabled: bool) -> LogAlertRule | None:
        return self.update_rule(rule_id, {"enabled": bool(enabled)})

    def update_rule(self, rule_id: str, patch: dict) -> LogAlertRule | None:
        """Обновить поля существующего правила по id с валидацией KQL и порогов."""
        if not isinstance(patch, dict):
            raise ValueError("параметры обновления правила должны быть объектом")
        loaded = self._read_raw()
        deleted = list(loaded[1]) if loaded is not None else []
        rules = self.list_rules()
        allowed_fields = (
            "name",
            "service",
            "query",
            "pattern",
            "window_s",
            "threshold",
            "cooldown_s",
            "severity",
            "action",
            "enabled",
        )
        for i, existing in enumerate(rules):
            if existing.id != rule_id:
                continue
            merged = existing.to_dict()
            for field in allowed_fields:
                if field in patch:
                    merged[field] = patch[field]
            merged["id"] = existing.id
            merged["created_by"] = existing.created_by
            updated = validate_rule(merged, default_creator=existing.created_by)
            rules[i] = updated
            deleted = [d for d in deleted if d != updated.id]
            self._save(rules, deleted)
            return updated
        return None

    def delete_rule(self, rule_id: str) -> bool:
        loaded = self._read_raw()
        deleted = list(loaded[1]) if loaded is not None else []
        rules = self.list_rules()
        kept = [r for r in rules if r.id != rule_id]
        if len(kept) == len(rules):
            return False
        if rule_id in _DEFAULT_RULE_IDS and rule_id not in deleted:
            deleted.append(rule_id)
        self._save(kept, deleted)
        return True


def _line_epoch(line: str, now_ts: float) -> float | None:
    """Извлечь локальную эпоху из JSON `ts` или текстового префикса времени строки."""
    stripped = line.lstrip()
    if stripped.startswith("{"):
        try:
            doc = json.loads(stripped)
            ts_val = str(doc.get("ts") or "").strip() if isinstance(doc, dict) else ""
            if ts_val:
                norm = ts_val[:-1] + "+00:00" if ts_val.endswith("Z") else ts_val
                dt = datetime.fromisoformat(norm)
                if dt.tzinfo is not None:
                    return dt.timestamp()
                return dt.timestamp()
        except ValueError:
            pass
    m = _TS_PREFIX_RE.match(line)
    if not m:
        return None
    date_part, time_part = m.group(1), m.group(2)
    ref = datetime.fromtimestamp(now_ts)
    try:
        if date_part:
            dt = datetime.strptime(f"{date_part} {time_part}", "%Y-%m-%d %H:%M:%S")
        else:
            t = datetime.strptime(time_part, "%H:%M:%S")
            dt = ref.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=0)
            # Если строка с конца прошлых суток (напр. 23:59 при текущем 00:01)
            if dt.timestamp() - now_ts > 3600:
                dt = datetime.fromtimestamp(dt.timestamp() - 86400)
        return dt.timestamp()
    except ValueError:
        return None


def _hhmmss_epoch(hhmmss: str, anchor_ts: float) -> float | None:
    try:
        t = datetime.strptime(hhmmss.strip(), "%H:%M:%S")
    except ValueError:
        return None
    ref = datetime.fromtimestamp(anchor_ts)
    return ref.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=0).timestamp()


def line_window_weight(
    line: str,
    cutoff: float,
    now_ts: float,
    *,
    pattern_matched: bool,
) -> int:
    """Вернуть реальный вес строки в окне `[cutoff, now_ts]` с учётом агрегации повторов."""
    if not pattern_matched:
        return 0
    line_ts = _line_epoch(line, now_ts)
    if line_ts is not None and line_ts < cutoff:
        return 0

    count = 1
    first_hhmmss = ""
    last_hhmmss = ""
    stripped = (line or "").lstrip()
    if stripped.startswith("{"):
        try:
            doc = json.loads(stripped)
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            raw_cnt = doc.get("repeat_count")
            if isinstance(raw_cnt, (int, float)) and raw_cnt >= 1:
                count = int(raw_cnt)
            first_hhmmss = str(doc.get("repeat_first_ts") or "").strip()
            last_hhmmss = str(doc.get("repeat_last_ts") or "").strip()
    if not first_hhmmss and not last_hhmmss and count == 1:
        m_rep = _REPEAT_SUFFIX_RE.search(line or "")
        if m_rep:
            first_hhmmss = m_rep.group(1) or ""
            last_hhmmss = m_rep.group(2) or ""
            count = max(1, int(m_rep.group(3)))

    base = max(1, count)
    if not first_hhmmss or not last_hhmmss or base <= 1:
        return base

    anchor = line_ts if line_ts is not None else now_ts
    first_ts = _hhmmss_epoch(first_hhmmss, anchor)
    last_ts = _hhmmss_epoch(last_hhmmss, anchor)
    if first_ts is None or last_ts is None:
        return base
    if first_ts > last_ts:
        first_ts -= 86400.0
    if last_ts > now_ts + 3600.0:
        first_ts -= 86400.0
        last_ts -= 86400.0
    if last_ts < cutoff:
        return 0
    if first_ts >= cutoff or last_ts <= first_ts:
        return base
    return max(1, round(base * (last_ts - cutoff) / (last_ts - first_ts)))


def _read_recent_lines(path: Path, max_bytes: int = MAX_EVAL_BYTES) -> list[str]:
    try:
        size = path.stat().st_size
        read_size = min(size, max_bytes)
        with path.open("rb") as fh:
            if read_size < size:
                fh.seek(size - read_size)
            raw = fh.read(read_size)
    except OSError:
        return []
    text = raw.decode("utf-8", errors="replace")
    if read_size < size:
        nl = text.find("\n")
        if nl != -1:
            text = text[nl + 1:]
    return [ln for ln in text.splitlines() if ln.strip()]


def evaluate_rules(
    rules: Iterable[LogAlertRule],
    *,
    logs_dir: Path = log_tail.LOGS_DIR,
    state: dict[str, float] | None = None,
    now: float | None = None,
) -> tuple[list[dict], list[dict]]:
    """Оценить правила по текущим логам через DuckDB.

    Возвращает `(statuses, newly_fired)`:
    - `statuses`: статус каждого правила для UI и `/health`;
    - `newly_fired`: события для `EventBus` (только сработавшие, активные, не `status_only` и вне `cooldown_s`).
    """
    ts_now = time.time() if now is None else now
    cooldown_map = state if state is not None else {}
    rules_list = list(rules)
    all_services = log_tail.list_logs(logs_dir)
    enabled_rules = [r for r in rules_list if r.enabled]

    active_services: list[str] = []
    for svc in all_services:
        targeting = [r for r in enabled_rules if r.service == "*" or r.service == svc]
        if not targeting:
            continue
        svc_cutoff = min(ts_now - r.window_s for r in targeting)
        try:
            mtime = (logs_dir / f"{svc}.log").stat().st_mtime
        except OSError:
            mtime = 0.0
        if mtime >= svc_cutoff:
            active_services.append(svc)

    statuses: list[dict] = []
    newly_fired: list[dict] = []

    con = (
        log_query.open_logs_db(
            logs_dir,
            services=active_services,
            max_bytes_per_file=MAX_EVAL_BYTES,
            now_ts=ts_now,
            lock_external_access=True,
        )
        if active_services
        else None
    )

    try:
        for rule in rules_list:
            if not rule.enabled:
                statuses.append({
                    **rule.to_dict(),
                    "status": "disabled",
                    "matches": 0,
                    "matched_services": [],
                    "sample": "",
                    "last_fired_at": cooldown_map.get(rule.id),
                })
                continue

            targets = (
                list(active_services)
                if rule.service == "*"
                else ([rule.service] if rule.service in active_services else [])
            )
            cutoff = ts_now - rule.window_s
            total_matches = 0
            matched_services: list[str] = []
            sample = ""

            if con is not None and targets:
                try:
                    total_matches, matched_services, sample = log_query.evaluate_rule_hits_duckdb(
                        con,
                        services=targets,
                        query=rule.query,
                        cutoff_epoch=cutoff,
                        now_ts=ts_now,
                    )
                except ValueError:
                    total_matches, matched_services, sample = 0, [], ""

            firing = total_matches >= rule.threshold
            clean_sample = log_tail.scrub_log_text(sample)[:240] if sample else ""
            last_fired = cooldown_map.get(rule.id)

            if firing and rule.action != "status_only":
                if last_fired is None or (ts_now - last_fired) >= rule.cooldown_s:
                    cooldown_map[rule.id] = ts_now
                    last_fired = ts_now
                    newly_fired.append({
                        "rule_id": rule.id,
                        "name": rule.name,
                        "service": rule.service,
                        "severity": rule.severity,
                        "action": rule.action,
                        "matches": total_matches,
                        "threshold": rule.threshold,
                        "window_s": rule.window_s,
                        "matched_services": matched_services,
                        "sample": clean_sample,
                    })

            statuses.append({
                **rule.to_dict(),
                "status": "firing" if firing else "ok",
                "matches": total_matches,
                "matched_services": matched_services,
                "sample": clean_sample,
                "last_fired_at": last_fired,
            })
    finally:
        if con is not None:
            con.close()

    return statuses, newly_fired
