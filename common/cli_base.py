"""Единый базовый CLI-контракт для всех CLI-first модулей SAM (#44, ADR-030, ADR-031).

Чистый leaf-модуль в `common/` (0 зависимостей от пакетов SAM):
- Глобальные флаги: `--json` (машинный вывод), `--compact` (по умолчанию для LLM), `--node` / `SAM_NODE`
  (идентификатор целевого узла для мульти-инстансности, по умолчанию `local`).
- Единые exit-коды:
  - `EXIT_OK = 0` — успех;
  - `EXIT_USAGE = 2` — ошибка аргументов / валидации / бизнес-ограничения;
  - `EXIT_DENIED = 3` — отказ политики безопасности / доступа;
  - `EXIT_UNAVAILABLE = 4` — узел или служба недоступны;
  - `EXIT_ERROR = 1` — прочая внутренняя ошибка.
- Ошибки пишутся строго одной строкой в `stderr` (или JSON в `stderr` при `--json`), без 200-строчного traceback.
- Поддержка передачи произвольного текста через `stdin` (защита от инъекций и экранирования кавычек).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from typing import Any, Callable, NoReturn

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_DENIED = 3
EXIT_UNAVAILABLE = 4

NODE_ENV = "SAM_NODE"
DEFAULT_NODE = "local"


class CliError(Exception):
    """Ожидаемая ошибка CLI с явным exit-кодом (выводится одной строкой в stderr без traceback)."""

    def __init__(self, message: str, code: int = EXIT_USAGE) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


@dataclass(frozen=True)
class CliContext:
    node: str
    as_json: bool
    compact: bool


class SamArgumentParser(argparse.ArgumentParser):
    """ArgumentParser, который при ошибке аргументов бросает `CliError(..., EXIT_USAGE)` вместо `SystemExit`."""

    def error(self, message: str) -> NoReturn:
        raise CliError(message, code=EXIT_USAGE)


def add_common_flags(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Добавить единые глобальные флаги `--json`, `--compact`, `--node` (fallback `SAM_NODE`)."""
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument("--json", dest="as_json", action="store_true", help="Вывод в формате JSON (для пайпов)")
    fmt.add_argument("--compact", dest="compact", action="store_true", help="Компактный вывод для LLM (по умолчанию)")
    parser.add_argument(
        "--node",
        default=os.getenv(NODE_ENV, DEFAULT_NODE).strip() or DEFAULT_NODE,
        help=f"Идентификатор целевого узла (env {NODE_ENV}, по умолчанию {DEFAULT_NODE!r})",
    )
    return parser


def make_parser(prog: str, description: str) -> SamArgumentParser:
    """Создать базовый парсер SAM CLI с уже подключёнными глобальными флагами."""
    parser = SamArgumentParser(prog=prog, description=description)
    add_common_flags(parser)
    return parser


def context_from_args(args: argparse.Namespace) -> CliContext:
    as_json = bool(getattr(args, "as_json", False))
    node = str(getattr(args, "node", DEFAULT_NODE) or DEFAULT_NODE).strip() or DEFAULT_NODE
    return CliContext(node=node, as_json=as_json, compact=not as_json)


def read_text_arg(value: str | None, *, stdin: Any = None) -> str:
    """Взять текст из аргумента `--content` / `--summary` или из `stdin` (защита от кавычек и инъекций)."""
    if value is not None and value != "-":
        return value
    stream = sys.stdin if stdin is None else stdin
    return stream.read()


def emit_output(
    ctx: CliContext,
    *,
    compact: str,
    data: dict[str, Any],
    stdout: Any = None,
) -> None:
    """Вывести результат в `stdout` в выбранном формате (`--json` или `--compact`)."""
    out = sys.stdout if stdout is None else stdout
    if ctx.as_json:
        payload = {"ok": True, "node": ctx.node, **data}
        print(json.dumps(payload, ensure_ascii=False), file=out, flush=True)
    else:
        if compact:
            print(compact, file=out, flush=True)


def emit_error(
    message: str,
    *,
    code: int = EXIT_USAGE,
    as_json: bool = False,
    node: str = DEFAULT_NODE,
    stderr: Any = None,
) -> int:
    """Вывести ошибку одной строкой в `stderr` и вернуть exit-код (без Python traceback)."""
    err = sys.stderr if stderr is None else stderr
    if as_json:
        print(
            json.dumps({"ok": False, "node": node, "code": code, "error": message}, ensure_ascii=False),
            file=err,
            flush=True,
        )
    else:
        print(f"error({code}) [{node}]: {message}", file=err, flush=True)
    return code


def run_cli(
    parser: argparse.ArgumentParser,
    argv: list[str] | None,
    handler: Callable[[argparse.Namespace, CliContext], int],
    *,
    stderr: Any = None,
) -> int:
    """Единая точка запуска CLI: парсинг -> обработчик -> чистая обработка ошибок без traceback."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    wants_json = "--json" in raw_argv
    default_node = os.getenv(NODE_ENV, DEFAULT_NODE).strip() or DEFAULT_NODE
    try:
        args = parser.parse_args(raw_argv)
        ctx = context_from_args(args)
        return int(handler(args, ctx))
    except CliError as e:
        return emit_error(e.message, code=e.code, as_json=wants_json, node=default_node, stderr=stderr)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else EXIT_OK
    except Exception as e:
        return emit_error(
            f"{type(e).__name__}: {e}",
            code=EXIT_ERROR,
            as_json=wants_json,
            node=default_node,
            stderr=stderr,
        )
