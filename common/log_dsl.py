"""Компилятор компактного языка запросов (KQL) в параметризованный DuckDB SQL.

Чистый leaf-модуль (`common/`): разбирает KQL-предикаты без внешних зависимостей и
строит безопасное `WHERE`-выражение с `?`-параметрами и белым списком колонок
таблицы `logs` (+ валидированных JSON-полей `fields_json`).
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Any

import duckdb

from common.logging import normalize_level

MAX_QUERY_LEN = 4096
MAX_DEPTH = 32

_FIELD_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}(?:\.[A-Za-z_][A-Za-z0-9_]{0,63})*$")
_RANGE_NUM_RE = re.compile(r"^(?P<lo>[+-]?\d+(?:\.\d+)?)\.\.(?P<hi>[+-]?\d+(?:\.\d+)?)$")
_NUMBER_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")

_CORE_COLUMNS: dict[str, tuple[str, bool]] = {
    "level": ("level", False),
    "service": ("service", False),
    "message": ("message", False),
    "msg": ("message", False),
    "correlation_id": ("correlation_id", False),
    "corr": ("correlation_id", False),
    "trace_id": ("correlation_id", False),
    "task_id": ("correlation_id", False),
    "repeat_count": ("repeat_count", True),
    "count": ("repeat_count", True),
    "repeat_rate_s": ("repeat_rate_s", True),
    "rate": ("repeat_rate_s", True),
    "raw": ("raw_line", False),
    "raw_line": ("raw_line", False),
}
_SUBSTRING_FIELDS = frozenset({"message", "msg", "raw", "raw_line"})

_RE2_LOCK = threading.RLock()
_RE2_CON: duckdb.DuckDBPyConnection | None = None


def validate_re2_pattern(pattern: str) -> None:
    """Проверить совместимость regex с DuckDB RE2; при ошибке выбросить ValueError."""
    if not pattern:
        return
    global _RE2_CON
    with _RE2_LOCK:
        if _RE2_CON is None:
            _RE2_CON = duckdb.connect(":memory:")
        try:
            _RE2_CON.execute("SELECT regexp_matches('', ?)", [pattern]).fetchone()
        except duckdb.Error as exc:
            raise ValueError(f"невалидная RE2-регулярка для DuckDB ({pattern!r}): {exc}") from exc


@dataclass(frozen=True)
class _Tok:
    kind: str  # LPAREN | RPAREN | OP | AND | OR | NOT | WORD | QUOTED
    value: str
    pos: int
    quoted: bool = False
    escaped: bool = False
    wildcard_mask: tuple[bool, ...] = ()


def _tokenize(src: str) -> list[_Tok]:
    tokens: list[_Tok] = []
    n = len(src)
    i = 0
    while i < n:
        ch = src[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "(":
            tokens.append(_Tok("LPAREN", "(", i))
            i += 1
            continue
        if ch == ")":
            tokens.append(_Tok("RPAREN", ")", i))
            i += 1
            continue
        if src.startswith((":~", "=~", "!~", "!=", ">=", "<="), i):
            tokens.append(_Tok("OP", src[i : i + 2], i))
            i += 2
            continue
        if ch in (":", ">", "<", "="):
            tokens.append(_Tok("OP", ch, i))
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            start = i
            i += 1
            buf: list[str] = []
            closed = False
            while i < n:
                cur = src[i]
                if cur == "\\" and i + 1 < n and src[i + 1] in (quote, "\\"):
                    buf.append(src[i + 1])
                    i += 2
                    continue
                if cur == quote:
                    closed = True
                    i += 1
                    break
                buf.append(cur)
                i += 1
            if not closed:
                raise ValueError(f"незакрытая кавычка {quote} в KQL-запросе на позиции {start}")
            qval = "".join(buf)
            tokens.append(_Tok("QUOTED", qval, start, quoted=True, escaped=False, wildcard_mask=(False,) * len(qval)))
            continue

        # Унарный минус `-term` (если предыдущий токен не оператор сравнения/сопоставления)
        prev_is_op = bool(tokens and tokens[-1].kind == "OP")
        if ch == "-" and not prev_is_op and i + 1 < n and not src[i + 1].isspace():
            tokens.append(_Tok("NOT", "-", i))
            i += 1
            continue

        start = i
        buf_chars: list[str] = []
        wild_flags: list[bool] = []
        had_escape = False
        while (
            i < n
            and not src[i].isspace()
            and src[i] not in ('(', ')', '"', "'", ':', '>', '<', '=')
            and not src.startswith(("!=", "!~"), i)
        ):
            if src[i] == "\\" and i + 1 < n:
                had_escape = True
                nxt_ch = src[i + 1]
                buf_chars.append(nxt_ch)
                wild_flags.append(False)
                i += 2
                continue
            cur_ch = src[i]
            buf_chars.append(cur_ch)
            wild_flags.append(cur_ch in ("*", "?"))
            i += 1
        word = "".join(buf_chars)
        upper = word.upper()
        if not had_escape and upper in ("AND", "OR", "NOT"):
            tokens.append(_Tok(upper, word, start))
        else:
            tokens.append(
                _Tok(
                    "WORD",
                    word,
                    start,
                    quoted=False,
                    escaped=had_escape,
                    wildcard_mask=tuple(wild_flags),
                )
            )
    return tokens


def _resolve_field(name: str) -> tuple[str, bool, bool]:
    """Вернуть `(sql_expr, is_numeric_col, is_substring_default)` или выбросить ValueError."""
    if not _FIELD_NAME_RE.match(name):
        raise ValueError(f"недопустимое имя поля в KQL: {name!r}")
    low = name.lower()
    if low in _CORE_COLUMNS:
        col, is_num = _CORE_COLUMNS[low]
        return col, is_num, (low in _SUBSTRING_FIELDS)
    return f"json_extract_string(fields_json, '$.{name}')", False, False


def _has_wildcard(tok: _Tok) -> bool:
    return not tok.quoted and any(tok.wildcard_mask)


def _is_exists_star(tok: _Tok) -> bool:
    return not tok.quoted and tok.value == "*" and tok.wildcard_mask == (True,)


def _build_ilike_pattern(tok: _Tok, *, wrap_substring: bool) -> str:
    parts: list[str] = []
    mask = tok.wildcard_mask if len(tok.wildcard_mask) == len(tok.value) else (False,) * len(tok.value)
    for ch, is_wild in zip(tok.value, mask):
        if is_wild:
            parts.append("%" if ch == "*" else "_")
        elif ch in ("\\", "%", "_"):
            parts.append("\\" + ch)
        else:
            parts.append(ch)
    pat = "".join(parts)
    if wrap_substring:
        if not pat.startswith("%"):
            pat = "%" + pat
        if not pat.endswith("%"):
            pat = pat + "%"
    return pat


class _KqlParser:
    def __init__(self, tokens: list[_Tok]) -> None:
        self._toks = tokens
        self._pos = 0

    def _peek(self, offset: int = 0) -> _Tok | None:
        idx = self._pos + offset
        return self._toks[idx] if idx < len(self._toks) else None

    def _pop(self) -> _Tok:
        tok = self._toks[self._pos]
        self._pos += 1
        return tok

    def _check_depth(self, next_depth: int, pos: int) -> None:
        if next_depth > MAX_DEPTH:
            raise ValueError(f"превышена максимальная глубина вложенности KQL ({MAX_DEPTH}) на позиции {pos}")

    def parse(self) -> tuple[str, list[Any]]:
        sql, params = self._parse_or(None, 0)
        if self._peek() is not None:
            bad = self._peek()
            assert bad is not None
            raise ValueError(f"неожиданный токен {bad.value!r} в KQL-запросе на позиции {bad.pos}")
        return sql, params

    def _parse_or(self, default_field: str | None, depth: int) -> tuple[str, list[Any]]:
        parts_sql: list[str] = []
        params: list[Any] = []
        s0, p0 = self._parse_and(default_field, depth)
        parts_sql.append(s0)
        params.extend(p0)
        while (tok := self._peek()) is not None and tok.kind == "OR":
            self._pop()
            nxt = self._peek()
            if nxt is None or nxt.kind in ("RPAREN", "OR", "AND"):
                raise ValueError(f"после оператора OR ожидается выражение (позиция {tok.pos})")
            s_next, p_next = self._parse_and(default_field, depth)
            parts_sql.append(s_next)
            params.extend(p_next)
        if len(parts_sql) == 1:
            return parts_sql[0], params
        return "(" + " OR ".join(parts_sql) + ")", params

    def _parse_and(self, default_field: str | None, depth: int) -> tuple[str, list[Any]]:
        parts_sql: list[str] = []
        params: list[Any] = []
        s0, p0 = self._parse_not(default_field, depth)
        parts_sql.append(s0)
        params.extend(p0)
        while (tok := self._peek()) is not None:
            if tok.kind == "AND":
                self._pop()
                nxt = self._peek()
                if nxt is None or nxt.kind in ("RPAREN", "OR", "AND"):
                    raise ValueError(f"после оператора AND ожидается выражение (позиция {tok.pos})")
                s_next, p_next = self._parse_not(default_field, depth)
                parts_sql.append(s_next)
                params.extend(p_next)
                continue
            if tok.kind in ("NOT", "LPAREN", "WORD", "QUOTED") or (
                default_field is not None
                and tok.kind == "OP"
                and tok.value in (">=", "<=", ">", "<", ":~", "=~", "!~", "=", "!=")
            ):
                # Неявный AND между соседними термами
                s_next, p_next = self._parse_not(default_field, depth)
                parts_sql.append(s_next)
                params.extend(p_next)
                continue
            break
        if len(parts_sql) == 1:
            return parts_sql[0], params
        return "(" + " AND ".join(parts_sql) + ")", params

    def _parse_not(self, default_field: str | None, depth: int) -> tuple[str, list[Any]]:
        tok = self._peek()
        if tok is not None and tok.kind == "NOT":
            self._pop()
            self._check_depth(depth + 1, tok.pos)
            nxt = self._peek()
            if nxt is None or nxt.kind in ("RPAREN", "OR", "AND"):
                raise ValueError(f"после NOT ожидается выражение (позиция {tok.pos})")
            inner_sql, inner_params = self._parse_not(default_field, depth + 1)
            return f"(NOT {inner_sql})", inner_params
        return self._parse_primary(default_field, depth)

    def _parse_primary(self, default_field: str | None, depth: int) -> tuple[str, list[Any]]:
        tok = self._peek()
        if tok is None:
            raise ValueError("неожиданный конец KQL-запроса")
        if tok.kind == "LPAREN":
            self._pop()
            self._check_depth(depth + 1, tok.pos)
            if self._peek() is not None and self._peek().kind == "RPAREN":
                raise ValueError(f"пустые скобки '()' в KQL-запросе на позиции {tok.pos}")
            sql, params = self._parse_or(default_field, depth + 1)
            closing = self._peek()
            if closing is None or closing.kind != "RPAREN":
                raise ValueError(f"незакрытая скобка '(' на позиции {tok.pos}")
            self._pop()
            return sql, params

        if default_field is not None and tok.kind == "OP" and tok.value in (
            ">=", "<=", ">", "<", ":~", "=~", "!~", "=", "!="
        ):
            op_tok = self._pop()
            return self._compile_field_op(default_field, op_tok, depth)

        if tok.kind in ("WORD", "QUOTED"):
            nxt = self._peek(1)
            if tok.kind == "WORD" and nxt is not None and nxt.kind == "OP":
                field_tok = self._pop()
                op_tok = self._pop()
                return self._compile_field_op(field_tok.value, op_tok, depth)
            term_tok = self._pop()
            if default_field is not None:
                return self._compile_field_match(default_field, term_tok)
            return self._compile_bare(term_tok)

        raise ValueError(f"неожиданный токен {tok.value!r} в KQL-запросе на позиции {tok.pos}")

    def _compile_field_op(self, field_name: str, op_tok: _Tok, depth: int) -> tuple[str, list[Any]]:
        val_tok = self._peek()
        if val_tok is None:
            raise ValueError(f"после '{field_name}{op_tok.value}' ожидается значение (позиция {op_tok.pos})")

        if op_tok.value == ":" and val_tok.kind == "LPAREN":
            _resolve_field(field_name)  # проверяем имя поля до спуска в группу
            self._pop()
            self._check_depth(depth + 1, val_tok.pos)
            if self._peek() is not None and self._peek().kind == "RPAREN":
                raise ValueError(f"пустая группа '{field_name}:()' на позиции {val_tok.pos}")
            sql, params = self._parse_or(field_name, depth + 1)
            closing = self._peek()
            if closing is None or closing.kind != "RPAREN":
                raise ValueError(f"незакрытая скобка '(' после '{field_name}:' на позиции {val_tok.pos}")
            self._pop()
            return sql, params

        if val_tok.kind not in ("WORD", "QUOTED"):
            raise ValueError(f"после '{field_name}{op_tok.value}' ожидается значение, получено {val_tok.value!r}")
        self._pop()

        if op_tok.value in (":", "="):
            return self._compile_field_match(field_name, val_tok)

        if op_tok.value == "!=":
            inner_sql, inner_params = self._compile_field_match(field_name, val_tok)
            return f"(NOT ({inner_sql}))", inner_params

        if op_tok.value in (":~", "=~"):
            col_expr, _, _ = _resolve_field(field_name)
            validate_re2_pattern(val_tok.value)
            return f"regexp_matches(COALESCE(CAST({col_expr} AS VARCHAR), ''), ?)", [val_tok.value]

        if op_tok.value == "!~":
            col_expr, _, _ = _resolve_field(field_name)
            validate_re2_pattern(val_tok.value)
            return f"(NOT regexp_matches(COALESCE(CAST({col_expr} AS VARCHAR), ''), ?))", [val_tok.value]

        # Числовое сравнение: >=, <=, >, <
        col_expr, is_num, _ = _resolve_field(field_name)
        if not _NUMBER_RE.match(val_tok.value):
            raise ValueError(f"для оператора '{field_name}{op_tok.value}' требуется число, получено {val_tok.value!r}")
        num_val = float(val_tok.value)
        num_expr = col_expr if is_num else f"TRY_CAST({col_expr} AS DOUBLE)"
        return f"COALESCE({num_expr} {op_tok.value} ?, FALSE)", [num_val]

    def _compile_field_match(self, field_name: str, tok: _Tok) -> tuple[str, list[Any]]:
        col_expr, is_num, is_substr = _resolve_field(field_name)
        if _is_exists_star(tok):
            return f"COALESCE(CAST({col_expr} AS VARCHAR) <> '', FALSE)", []

        if not tok.quoted and not tok.escaped:
            m_range = _RANGE_NUM_RE.match(tok.value)
            if m_range:
                lo = float(m_range.group("lo"))
                hi = float(m_range.group("hi"))
                if lo > hi:
                    raise ValueError(f"некорректный диапазон {tok.value!r}: левая граница больше правой")
                num_expr = col_expr if is_num else f"TRY_CAST({col_expr} AS DOUBLE)"
                return f"COALESCE({num_expr} BETWEEN ? AND ?, FALSE)", [lo, hi]

        if _has_wildcard(tok):
            pat = _build_ilike_pattern(tok, wrap_substring=is_substr)
            return f"COALESCE(CAST({col_expr} AS VARCHAR), '') ILIKE ? ESCAPE '\\'", [pat]

        if is_num:
            if not _NUMBER_RE.match(tok.value):
                raise ValueError(f"поле {field_name!r} числовое, получено {tok.value!r}")
            return f"COALESCE({col_expr} = ?, FALSE)", [float(tok.value)]

        if is_substr:
            return f"CONTAINS(LOWER(COALESCE({col_expr}, '')), LOWER(?))", [tok.value]

        expected = normalize_level(tok.value, default=tok.value) if field_name.lower() == "level" else tok.value
        return f"LOWER(COALESCE({col_expr}, '')) = LOWER(?)", [expected]

    def _compile_bare(self, tok: _Tok) -> tuple[str, list[Any]]:
        if _has_wildcard(tok):
            return r"raw_line ILIKE ? ESCAPE '\'", [_build_ilike_pattern(tok, wrap_substring=True)]
        return "CONTAINS(LOWER(raw_line), LOWER(?))", [tok.value]


def compile_kql(query: str | None) -> tuple[str, list[Any]]:
    """Скомпилировать KQL-строку в безопасное DuckDB `WHERE`-условие `(sql, params)`."""
    text = str(query or "").strip()
    if not text:
        return "TRUE", []
    if len(text) > MAX_QUERY_LEN:
        raise ValueError(f"KQL-запрос слишком длинный ({len(text)} > {MAX_QUERY_LEN})")
    tokens = _tokenize(text)
    if not tokens:
        return "TRUE", []
    return _KqlParser(tokens).parse()


def validate_kql(query: str | None) -> None:
    """Проверить синтаксис KQL (включая RE2-регулярки); при ошибке выбросить ValueError."""
    compile_kql(query)
