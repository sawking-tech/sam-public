"""Полная трассировка wire-запросов и ответов LLM (JSONL без обрезки) + побайтовый дифф префикса.

Перед отправкой в API llm_client формирует финальный словарь kwargs (messages, tools, model, extra_body),
а после ответа записывает пару (финальный запрос + ответ + usage) через llm_trace.record. По умолчанию
SAM_LLM_TRACE_FILE пуст, поэтому накладных расходов и файлов на диске нет.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from common.env import env_bool, env_int
from . import token_usage

TRACE_FILE_ENV = "SAM_LLM_TRACE_FILE"
TRACE_MAX_MB_ENV = "SAM_LLM_TRACE_MAX_MB"
TRACE_FULL_TOOLS_ENV = "SAM_LLM_TRACE_FULL_TOOLS"
DEFAULT_MAX_MB = 20
BYTES_PER_MB = 1024 * 1024
LOG_PREFIX = "[LLMTrace]"
SNIPPET_BEFORE = 40
SNIPPET_AFTER = 120

_REPO_ROOT = Path(__file__).resolve().parents[2]
_lock = threading.Lock()
_seen_tools_hashes: set[str] = set()
_scrub: Callable[[Any], Any] = lambda value: value


def set_scrubber(scrub: Callable[[Any], Any] | None) -> None:
    """Подключить чистку секретов перед записью на диск (None — без чистки)."""
    global _scrub
    _scrub = scrub if scrub is not None else (lambda value: value)


def _field(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _to_plain(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {k: _to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain(v) for v in value]
    if hasattr(value, "model_dump"):
        return _to_plain(value.model_dump())
    return str(value)


def _serialize_tool_calls(tool_calls: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for tc in tool_calls or []:
        fn = _field(tc, "function")
        out.append({
            "id": _field(tc, "id") or "",
            "type": _field(tc, "type") or "function",
            "function": {
                "name": _field(fn, "name") or "",
                "arguments": _field(fn, "arguments") or "",
            },
        })
    return out


def _serialize_message(msg: Any) -> dict[str, Any]:
    raw_content = _field(msg, "content")
    out: dict[str, Any] = {
        "role": _field(msg, "role") or "",
        "content": "" if raw_content is None else _to_plain(raw_content),
    }
    if name := _field(msg, "name"):
        out["name"] = name
    if tc_id := _field(msg, "tool_call_id"):
        out["tool_call_id"] = tc_id
    if tcs := _field(msg, "tool_calls"):
        out["tool_calls"] = _serialize_tool_calls(tcs)
    return out


def _serialize_response(result: Any) -> dict[str, Any]:
    choices = _field(result, "choices") or []
    if not choices:
        return {}
    ch = choices[0]
    msg = _field(ch, "message")
    raw_content = _field(msg, "content")
    out: dict[str, Any] = {
        "finish_reason": _field(ch, "finish_reason"),
        "content": "" if raw_content is None else _to_plain(raw_content),
    }
    if tcs := _field(msg, "tool_calls"):
        out["tool_calls"] = _serialize_tool_calls(tcs)
    return out


def _tool_name(tool: Any) -> str:
    return _field(_field(tool, "function"), "name") or _field(tool, "name") or ""


def _tools_sha256(tools: list[Any]) -> str:
    canonical = json.dumps(_to_plain(tools), sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _tools_meta(tools: Any, *, include_full: bool) -> dict[str, Any]:
    items = list(tools or [])
    meta: dict[str, Any] = {
        "tools_count": len(items),
        "tools_sha256": _tools_sha256(items) if items else "",
        "tools_names": [_tool_name(t) for t in items],
    }
    if include_full and items:
        meta["tools"] = _to_plain(items)
    return meta


def build_record(
    llm_config: dict,
    request: dict,
    result: Any,
    latency_ms: int,
    *,
    include_full_tools: bool = False,
) -> dict[str, Any]:
    """Собрать полную запись одного вызова LLM (wire-запрос + ответ + usage)."""
    session_id, role = token_usage.current_scope()
    usage = token_usage.extract_usage(result)
    if usage is not None:
        inp = usage.get("input") or 0
        cached = usage.get("cached") or 0
        usage = {**usage, "cache_pct": round(cached / inp * 100, 1) if inp > 0 else 0.0}

    rec: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "session": session_id,
        "role": role,
        "source": llm_config.get("source", ""),
        "model": request.get("model") or llm_config.get("model", ""),
        "latency_ms": latency_ms,
        "usage": usage,
        **_tools_meta(request.get("tools"), include_full=include_full_tools),
    }
    if (extra_body := request.get("extra_body")) is not None:
        rec["extra_body"] = _to_plain(extra_body)
    rec["messages"] = [_serialize_message(m) for m in (request.get("messages") or [])]
    rec["response"] = _serialize_response(result)
    return rec


def _resolve_trace_path(raw_path: str) -> Path:
    path = Path(raw_path).expanduser()
    return path if path.is_absolute() else _REPO_ROOT / path


def _rotate_if_needed(path: Path, next_bytes: int, max_bytes: int) -> None:
    if path.exists() and path.stat().st_size + next_bytes > max_bytes:
        backup = path.with_name(path.name + ".1")
        path.replace(backup)


def record(llm_config: dict, request: dict, result: Any, latency_ms: int) -> None:
    """Дописать одну JSONL-строку в SAM_LLM_TRACE_FILE, если переменная задана; сбой не роняет вызов."""
    raw_path = os.getenv(TRACE_FILE_ENV, "").strip()
    if not raw_path:
        return
    try:
        path = _resolve_trace_path(raw_path)
        max_bytes = max(1, env_int(TRACE_MAX_MB_ENV, DEFAULT_MAX_MB)) * BYTES_PER_MB
        full_tools_env = env_bool(TRACE_FULL_TOOLS_ENV, False)
        tools_items = list(request.get("tools") or [])
        tools_sha = _tools_sha256(tools_items) if tools_items else ""

        with _lock:
            is_new_tools = bool(tools_sha) and tools_sha not in _seen_tools_hashes
            rec = build_record(
                llm_config,
                request,
                result,
                latency_ms,
                include_full_tools=(full_tools_env or is_new_tools),
            )
            line = json.dumps(_scrub(rec), ensure_ascii=False, default=str) + "\n"
            path.parent.mkdir(parents=True, exist_ok=True)
            _rotate_if_needed(path, len(line.encode("utf-8")), max_bytes)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
            if is_new_tools:
                _seen_tools_hashes.add(tools_sha)
    except Exception as e:
        print(f"{LOG_PREFIX} запись не удалась: {e}")


def _canon_msg(msg: dict[str, Any]) -> str:
    return json.dumps(msg, sort_keys=True, ensure_ascii=False, default=str)


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _first_char_diff(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    for i in range(limit):
        if a[i] != b[i]:
            return i
    return limit


def _snippet(text: str, offset: int) -> str:
    start = max(0, offset - SNIPPET_BEFORE)
    return text[start:offset + SNIPPET_AFTER]


def diff_wire_requests(prev: dict[str, Any], curr: dict[str, Any]) -> dict[str, Any]:
    """Найти точную точку расхождения KV-префикса между двумя записями wire-запросов."""
    tools_changed = (prev.get("tools_sha256") or "") != (curr.get("tools_sha256") or "")
    prev_msgs = prev.get("messages") or []
    curr_msgs = curr.get("messages") or []

    common_messages = 0
    common_prefix_chars = 0

    for idx, (pm, cm) in enumerate(zip(prev_msgs, curr_msgs)):
        p_canon = _canon_msg(pm)
        c_canon = _canon_msg(cm)
        if p_canon == c_canon:
            common_messages += 1
            common_prefix_chars += len(p_canon)
            continue

        if pm.get("role") != cm.get("role"):
            field = "role"
            p_str, c_str = str(pm.get("role") or ""), str(cm.get("role") or "")
        elif pm.get("content") != cm.get("content"):
            field = "content"
            p_str, c_str = _as_text(pm.get("content")), _as_text(cm.get("content"))
        elif pm.get("tool_calls") != cm.get("tool_calls"):
            field = "tool_calls"
            p_str = _as_text(pm.get("tool_calls"))
            c_str = _as_text(cm.get("tool_calls"))
        else:
            field = "message"
            p_str, c_str = p_canon, c_canon

        offset = _first_char_diff(p_str, c_str)
        common_prefix_chars += offset
        return {
            "tools_changed": tools_changed,
            "common_messages": common_messages,
            "common_prefix_chars": common_prefix_chars,
            "first_diff_index": idx,
            "first_diff_field": field,
            "first_diff_offset": offset,
            "prev_snippet": _snippet(p_str, offset),
            "curr_snippet": _snippet(c_str, offset),
            "prev_usage": prev.get("usage"),
            "curr_usage": curr.get("usage"),
        }

    if len(prev_msgs) != len(curr_msgs):
        idx = min(len(prev_msgs), len(curr_msgs))
        p_tail = _as_text(prev_msgs[idx].get("content"))[:SNIPPET_BEFORE + SNIPPET_AFTER] if idx < len(prev_msgs) else ""
        c_tail = _as_text(curr_msgs[idx].get("content"))[:SNIPPET_BEFORE + SNIPPET_AFTER] if idx < len(curr_msgs) else ""
        return {
            "tools_changed": tools_changed,
            "common_messages": common_messages,
            "common_prefix_chars": common_prefix_chars,
            "first_diff_index": idx,
            "first_diff_field": "length",
            "first_diff_offset": 0,
            "prev_snippet": p_tail,
            "curr_snippet": c_tail,
            "prev_usage": prev.get("usage"),
            "curr_usage": curr.get("usage"),
        }

    return {
        "tools_changed": tools_changed,
        "common_messages": common_messages,
        "common_prefix_chars": common_prefix_chars,
        "first_diff_index": None,
        "first_diff_field": "tools" if tools_changed else "identical",
        "first_diff_offset": 0,
        "prev_snippet": str(prev.get("tools_sha256") or "") if tools_changed else "",
        "curr_snippet": str(curr.get("tools_sha256") or "") if tools_changed else "",
        "prev_usage": prev.get("usage"),
        "curr_usage": curr.get("usage"),
    }
