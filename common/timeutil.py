"""Время без часовых поясов: общее для слоёв, которые сравнивают даты из разных хранилищ.

Mongo отдаёт даты без пояса, SQLite и ISO-строки - с поясом; сравнение смеси падает `TypeError`. Внутри SAM даты
сравниваются как UTC без tzinfo, этот модуль приводит к ним.
"""
from __future__ import annotations

from datetime import datetime, timezone


def as_utc_naive(dt: datetime | None) -> datetime | None:
    """Дата в UTC без tzinfo; None остаётся None, дата без пояса считается уже UTC."""
    if dt is None or dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)
