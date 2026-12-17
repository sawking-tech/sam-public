"""Инструмент SAM для управления правилами-хелсчеками по логам (#74).

Позволяет самой SAM после разбора инцидента повесить, изменить, переключить или удалить
правило наблюдения за логами (`common/log_alerts.py`) без правки кода.
"""
from __future__ import annotations

import json

from common import log_alerts


def log_alert_impl(params: dict, store: log_alerts.LogAlertStore | None = None) -> str:
    """Выполнить действие над правилами логов: list | upsert | toggle | delete."""
    st = store or log_alerts.LogAlertStore()
    action = str(params.get("action") or "list").strip().lower()

    if action == "list":
        rules = [r.to_dict() for r in st.list_rules()]
        return json.dumps({"ok": True, "rules": rules}, ensure_ascii=False)

    if action == "upsert":
        rule_data = {k: v for k, v in params.items() if k != "action"}
        if "reaction" in rule_data:
            rule_data["action"] = rule_data.pop("reaction")
        try:
            rule = st.upsert_rule(rule_data, default_creator="sam")
        except ValueError as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "rule": rule.to_dict()}, ensure_ascii=False)

    if action == "toggle":
        rule_id = str(params.get("id") or "").strip()
        if not rule_id:
            return json.dumps({"ok": False, "error": "нужен id правила"}, ensure_ascii=False)
        updated = st.toggle_rule(rule_id, bool(params.get("enabled", True)))
        if updated is None:
            return json.dumps({"ok": False, "error": f"правило {rule_id!r} не найдено"}, ensure_ascii=False)
        return json.dumps({"ok": True, "rule": updated.to_dict()}, ensure_ascii=False)

    if action == "delete":
        rule_id = str(params.get("id") or "").strip()
        if not rule_id:
            return json.dumps({"ok": False, "error": "нужен id правила"}, ensure_ascii=False)
        if not st.delete_rule(rule_id):
            return json.dumps({"ok": False, "error": f"правило {rule_id!r} не найдено"}, ensure_ascii=False)
        return json.dumps({"ok": True, "deleted": rule_id}, ensure_ascii=False)

    return json.dumps({"ok": False, "error": f"неизвестное action: {action!r} (list, upsert, toggle, delete)"}, ensure_ascii=False)
