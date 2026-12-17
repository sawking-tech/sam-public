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

from common import log_tail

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


@dataclass(frozen=True)
class LogAlertRule:
    id: str
    name: str
    service: str = "*"              # имя лога без .log или "*" для всех
    pattern: str = ""               # regex/подстрока; пусто = считать любые строки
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
        pattern="",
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
        pattern=r"(?i)ERROR|Traceback|Exception|stopped \(exit",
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
        pattern=r'" 5\d\d ',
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
        pattern=r"(?i)Tool '[^']+' failed|Error executing tool",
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
        name="Блокировка или сбой надзора",
        service="cortexsup",
        pattern=r"(?i)HALTED|Остановлен до ручного сброса|упал:",
        window_s=600,
        threshold=1,
        severity="critical",
        action="alert_user",
        cooldown_s=600,
        enabled=True,
        created_by="system",
    ),
)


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

    pattern = str(raw.get("pattern") or "")
    if pattern:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"некорректный regex в pattern: {exc}") from exc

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
        pattern=pattern,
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
        loaded = self._read_raw()
        deleted = loaded[1] if loaded is not None else []
        rules = self.list_rules()
        for i, existing in enumerate(rules):
            if existing.id == rule_id:
                updated = LogAlertRule(**{**existing.to_dict(), "enabled": bool(enabled)})
                rules[i] = updated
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
    """Извлечь локальную эпоху из префикса времени строки, если он есть."""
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
    """Оценить правила по текущим логам.

    Возвращает `(statuses, newly_fired)`:
    - `statuses`: статус каждого правила для UI и `/health`;
    - `newly_fired`: события для `EventBus` (только сработавшие, активные, не `status_only` и вне `cooldown_s`).
    """
    ts_now = time.time() if now is None else now
    cooldown_map = state if state is not None else {}
    all_services = log_tail.list_logs(logs_dir)
    lines_cache: dict[str, tuple[float, list[str]]] = {}

    def _service_lines(svc: str) -> tuple[float, list[str]]:
        if svc not in lines_cache:
            p = logs_dir / f"{svc}.log"
            try:
                mtime = p.stat().st_mtime
            except OSError:
                mtime = 0.0
            lines_cache[svc] = (mtime, _read_recent_lines(p))
        return lines_cache[svc]

    statuses: list[dict] = []
    newly_fired: list[dict] = []

    for rule in rules:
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

        targets = all_services if rule.service == "*" else ([rule.service] if rule.service in all_services else [])
        rx = re.compile(rule.pattern) if rule.pattern else None
        cutoff = ts_now - rule.window_s

        total_matches = 0
        matched_services: list[str] = []
        sample = ""

        for svc in targets:
            mtime, lines = _service_lines(svc)
            if mtime < cutoff:
                continue
            svc_hits = 0
            for ln in lines:
                line_ts = _line_epoch(ln, ts_now)
                if line_ts is not None and line_ts < cutoff:
                    continue
                if rx is None or rx.search(ln):
                    svc_hits += 1
                    sample = ln
            if svc_hits:
                total_matches += svc_hits
                matched_services.append(f"{svc}:{svc_hits}")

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

    return statuses, newly_fired
