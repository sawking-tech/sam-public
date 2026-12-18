"""Холодный старт Супервизора (SAM-195): модули поднимают Супервизор, он держит замок и команду холодного старта."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from gateway import restart
from supervisor import keeper

ROOT = Path(__file__).resolve().parent.parent

NOW = 1000.0
STALE = 10.0


@pytest.mark.parametrize("doc, stopped, expected", [
    (None, False, True),                          # Супервизор не запускался или файл убран при -Stop
    ({"at": NOW - STALE - 1}, False, True),       # процесса Супервизора нет: файл не пишется
    ({"at": NOW - STALE + 1}, False, False),      # жив
    ({"at": NOW - 1, "status": "degraded"}, False, False),   # повис, но замок у него: второй выйдет
    (None, True, False),                          # стенд остановлен (.sam_stop)
    ({"at": NOW - STALE - 1}, True, False),
], ids=["missing", "stale", "fresh", "hung-holds-lock", "stopped", "stopped-stale"])
def test_should_start(doc, stopped, expected):
    assert keeper.should_start(doc, NOW, stopped, STALE) is expected


def test_ensure_starts_only_a_dead_supervisor():
    started = []
    assert keeper.ensure(lambda: None, lambda: False, lambda: started.append(1), lambda: NOW)
    assert not keeper.ensure(lambda: {"at": NOW}, lambda: False, lambda: started.append(1), lambda: NOW)
    assert not keeper.ensure(lambda: None, lambda: True, lambda: started.append(1), lambda: NOW)
    assert started == [1]


def test_zero_period_starts_no_thread(monkeypatch):
    monkeypatch.setattr(keeper.threading, "Thread", lambda *a, **k: pytest.fail("поток не нужен"))
    keeper.start("test", every_s=0)


def test_lock_is_held_by_one_process(tmp_path):
    path = tmp_path / keeper.LOCK_NAME
    first = keeper.acquire_lock(path)
    assert first is not None
    assert keeper.acquire_lock(path) is None
    first.release()
    assert keeper.acquire_lock(path) is not None


def test_second_supervisor_exits_with_one_line(tmp_path):
    """Замок занят - запуск `python -u -m supervisor` выходит сразу, до опроса стенда, одной строкой."""
    lock = keeper.acquire_lock(tmp_path / keeper.LOCK_NAME)
    env = {**os.environ, "SAM_VOICE_BUS_DIR": str(tmp_path), "PYTHONIOENCODING": "utf-8"}
    out = subprocess.run([sys.executable, "-u", "-m", "supervisor"], cwd=ROOT, env=env, capture_output=True, text=True,
                         encoding="utf-8", timeout=60)
    lock.release()
    lines = out.stdout.strip().splitlines()
    assert out.returncode == 0
    assert len(lines) == 1 and "уже запущен" in lines[0]
    assert not (tmp_path / keeper.HEALTH_NAME).exists()


@pytest.mark.parametrize("environ, windows, expected", [
    ({}, True, f'{restart.POWERSHELL} "{restart.START_SCRIPT}" -Gateway'),
    ({"SAM_RESTART_CMD_GATEWAY": "systemctl restart sam"}, True, "systemctl restart sam"),
    ({"SAM_RESTART_CMD_GATEWAY": "systemctl restart sam"}, False, "systemctl restart sam"),
    ({}, False, ""),
], ids=["windows-default", "env-windows", "env-posix", "posix-none"])
def test_cold_start_command(environ, windows, expected):
    assert restart.cold_start_command(environ, windows) == expected
