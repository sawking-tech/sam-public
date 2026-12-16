"""Утилиты поиска CLI и флагов модели (чистый leaf-модуль, #27 P1)."""
from __future__ import annotations

import os
import shutil


def resolve_cli(env_var: str, name: str) -> str | None:
    """Путь к CLI: из env_var, иначе поиск в PATH с учётом PATHEXT (claude.exe, claude.cmd)."""
    return os.getenv(env_var, "").strip() or shutil.which(name)


def claude_model_args(env_var: str, default: str) -> list[str]:
    """`--model X` из env_var (default, если не задана); пустое значение, заданное явно, - модель CLI."""
    model = os.getenv(env_var)
    model = default if model is None else model.strip()
    return ["--model", model] if model else []
