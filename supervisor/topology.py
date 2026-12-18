"""Приоритетный реестр модулей и систем SAM для порядка восстановления.

Единый источник правды для внешнего Супервизора (`supervisor/`, `scripts/stand_watch.py`)
и API борды (`GET /sam/stand/recovery`): сначала поднимаем наблюдаемость и шину (P0),
затем ядро и канал связи с человеком (P1), инструменты и память (P2), органы (P3).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True)
class ModuleSpec:
    """Описание модуля стенда для упорядоченного восстановления."""

    name: str
    priority: int  # 0 = P0 (наблюдаемость/шина), 1 = P1 (ядро/связь), 2 = P2 (инструменты), 3 = P3 (органы)
    tier: str
    role: str
    depends_on: tuple[str, ...] = ()
    critical: bool = False
    optional: bool = False


RECOVERY_ORDER: tuple[ModuleSpec, ...] = (
    # P0: без логов, шины и хранилища система слепа и не может фиксировать события
    ModuleSpec("logs", 0, "P0", "каталог логов logs/ доступен на запись", critical=True),
    ModuleSpec("bus", 0, "P0", "единая шина стенда data/voice/bus/ доступна на запись", critical=True),
    ModuleSpec("storage", 0, "P0", "локальное хранилище data/sam.db (SQLite) и data/qdrant/", critical=True),
    ModuleSpec("docker:sam-mongo", 0, "P0", "контейнер MongoDB для режима SAM_STORE=mongo", depends_on=("logs",), critical=True),
    ModuleSpec("docker:sam-qdrant", 0, "P0", "контейнер Qdrant для локального QDRANT_URL", depends_on=("logs",), critical=True),
    # P1: управляемость и канал связи с человеком
    ModuleSpec("stand_watch", 1, "P1", "детерминированный внешний Супервизор за стендом", depends_on=("logs", "bus"), critical=True),
    ModuleSpec(
        "gateway",
        1,
        "P1",
        "HTTP/WS шлюз :8000, /health, /monitor, канал до человека",
        depends_on=("logs", "bus", "storage"),
        critical=True,
    ),
    ModuleSpec("cortex", 1, "P1", "агентское ядро Cortex за ACP", depends_on=("logs", "bus"), critical=True),
    # P2: память и инструменты
    ModuleSpec("embedder", 2, "P2", "локальный эмбеддер :10204 для поиска по памяти", depends_on=("logs",)),
    ModuleSpec("mcp", 2, "P2", "агрегатор инструментов ПК :3000", depends_on=("logs",)),
    # P3: органы (поднимаются после возврата управляемости)
    ModuleSpec("tts", 3, "P3", "синтез речи Silero :10202", depends_on=("logs",)),
    ModuleSpec("voice", 3, "P3", "слух и озвучка voice.layer.voice", depends_on=("bus", "tts")),
    ModuleSpec("bridge", 3, "P3", "мост голоса к шлюзу voice.layer.bridge", depends_on=("bus", "voice", "gateway")),
    ModuleSpec("radar", 3, "P3", "радар присутствия :8010", depends_on=("logs",), optional=True),
)

_BY_NAME: dict[str, ModuleSpec] = {spec.name: spec for spec in RECOVERY_ORDER}
_INDEX: dict[str, int] = {spec.name: idx for idx, spec in enumerate(RECOVERY_ORDER)}
# Алиасы имён компонентов, встречающихся в `/health` -> `components`
_HEALTH_ALIASES: dict[str, str] = {
    "sqlite": "storage",
    "mongo": "storage",
    "qdrant": "storage",
}


def get_module_spec(name: str) -> ModuleSpec | None:
    """Найти описание компонента по имени или алиасу."""
    canonical = _HEALTH_ALIASES.get(name, name)
    return _BY_NAME.get(canonical)


def is_critical_component(name: str) -> bool:
    """Является ли компонент критическим (P0/P1)."""
    spec = get_module_spec(name)
    return bool(spec and spec.critical and not spec.optional)


def plan_recovery_order(down_components: Iterable[str]) -> list[ModuleSpec]:
    """Упорядочить упавшие компоненты по приоритету восстановления (P0 -> P1 -> P2 -> P3).

    Неизвестные имена компонентов попадают в конец списка с приоритетом P3, не теряясь.
    """
    seen: set[str] = set()
    specs: list[tuple[int, int, ModuleSpec]] = []
    for raw in down_components:
        name = (raw or "").strip()
        if not name:
            continue
        canonical = _HEALTH_ALIASES.get(name, name)
        if canonical in seen:
            continue
        seen.add(canonical)
        spec = _BY_NAME.get(canonical)
        if spec is not None:
            specs.append((spec.priority, _INDEX[canonical], spec))
        else:
            specs.append((99, len(RECOVERY_ORDER), ModuleSpec(name, 3, "P3", "внешний или неизвестный компонент")))
    specs.sort(key=lambda item: (item[0], item[1], item[2].name))
    return [item[2] for item in specs]
