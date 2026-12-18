"""Супервизор поднят? Нет - поднять (SAM-195, холодный старт).

Любой долгоживущий модуль стенда (шлюз, слух, мост, агрегатор MCP, радар) раз в KEEP_S проверяет, что внешний
Супервизор (`python -m supervisor`) жив, и поднимает его; Супервизор поднимает шлюз, Cortex и остальные сервисы.
`start_sam.ps1` зовёт ту же проверку один раз в конце полного старта: `python -m supervisor.keeper`.

Супервизор жив, пока свеж его файл живости `supervisor.health` в шине.
Файла нет или он старше HEALTH_STALE_S - Супервизор запускается. Замок `supervisor.lock` в шине держит процесс
Супервизора, ОС снимает его со смертью процесса; второй экземпляр выходит одной строкой.
Пока лежит флаг остановки стенда `.sam_stop` (`start_sam.ps1 -Stop`), Супервизор не поднимается.

Вывод Супервизора - только ротируемый файл `logs/supervisor.log` (и `stderr` на случай фатального падения старта).
Решение (should_start) отделено от файла, флага, часов и процессов.
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from common import bus_health as voice_health
from common.bus_health import BUS_DIR
from common.env import env_float
from common.proc_tree import NEW_GROUP

REPO = Path(__file__).resolve().parents[1]
MODULE = "supervisor.keeper"
RUNNER_MODULE = "supervisor"
LAUNCH_ARG = "--launch"
HEALTH_NAME = "supervisor.health"
LOCK_NAME = "supervisor.lock"
LOG = REPO / "logs" / "supervisor.log"
STOP_FLAG = REPO / ".sam_stop"  # start_sam.ps1, $STOPFLAG
# Проверка раз в 30 с: Супервизор опрашивает раз в 15 с, его пропажа заметна за пару опросов
KEEP_S = env_float("SAM_SUPERVISOR_KEEP_S", env_float("SAM_STAND_WATCH_KEEP_S", 30.0))
# Файл пишется раз в 15 с (или чаще); 10 с для обратной совместимости (переопределяется env)
HEALTH_STALE_S = env_float("SAM_SUPERVISOR_HEALTH_STALE_S", env_float("SAM_STAND_WATCH_HEALTH_STALE_S", 10.0))
WINDOWS_FLAGS = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if sys.platform == "win32" else 0


def health_path(bus: Path = BUS_DIR) -> Path:
    return bus / HEALTH_NAME


def lock_path(bus: Path = BUS_DIR) -> Path:
    return bus / LOCK_NAME


def should_start(doc: dict | None, now: float, stopped: bool, stale_s: float = HEALTH_STALE_S) -> bool:
    """Поднимать Супервизор: стенд не остановлен, а файла живости нет или он старше stale_s."""
    if stopped:
        return False
    return not doc or now - float(doc.get("at") or 0) > stale_s


def acquire_lock(path: Path | None = None):
    """Замок Супервизора или None, если его держит другой процесс."""
    from filelock import FileLock, Timeout

    path = path or lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(path))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return None
    return lock


def _popen(args: list[str], *, stdout, stderr) -> None:
    subprocess.Popen(
        args,
        cwd=str(REPO),
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        creationflags=WINDOWS_FLAGS,
        **NEW_GROUP,
    )


def spawn(python: str = sys.executable) -> None:
    """Промежуточный процесс, который запустит Супервизор и выйдет."""
    _popen([python, "-u", "-m", MODULE, LAUNCH_ARG], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def launch(python: str = sys.executable, log: Path = LOG) -> None:
    """Запустить Супервизор в отдельном процессе; stderr идёт в лог, stdout подавлен (лог пишет logger)."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as err_out:
        _popen([python, "-u", "-m", RUNNER_MODULE], stdout=subprocess.DEVNULL, stderr=err_out)


def ensure(
    read: Callable[[], dict | None] = lambda: voice_health.read(health_path()),
    stopped: Callable[[], bool] = STOP_FLAG.exists,
    start: Callable[[], None] = spawn,
    clock: Callable[[], float] = time.time,
) -> bool:
    """Поднять Супервизор, если он не жив; True - запущен."""
    if not should_start(read(), clock(), stopped()):
        return False
    start()
    return True


def _ensure_safely(who: str) -> None:
    """Сбой проверки не роняет модуль: строка в его лог, следующая проверка через KEEP_S."""
    try:
        if ensure():
            print(f"[{who}] Супервизор не отвечал - запущен, лог {LOG}", flush=True)
    except Exception as e:
        print(f"[{who}] Супервизор не поднят: {e}", flush=True)


def start(who: str, every_s: float = KEEP_S) -> None:
    """Поток модуля: раз в every_s поднять Супервизор, если он не жив."""
    if every_s <= 0:
        return

    def keep() -> None:
        while True:
            time.sleep(every_s)
            _ensure_safely(who)

    threading.Thread(target=keep, daemon=True, name="supervisor-keeper").start()


def main(argv: list[str]) -> None:
    if LAUNCH_ARG in argv:
        launch()
        return
    started = ensure()
    print(f"  Supervisor {'started, log ' + str(LOG) if started else 'already running'}", flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
