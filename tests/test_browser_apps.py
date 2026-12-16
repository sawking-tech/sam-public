"""Тесты браузерных приложений (`runtime='browser'`) без Docker и изолированного `sam-state.json`."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from gateway import app_state, apps, main
from gateway.features import FeatureKeys, override_map
from gateway.tools import apps as apps_tool


def _fail_docker(argv):
    raise AssertionError(f"Docker не должен вызываться для browser-приложения: {argv}")


def test_browser_app_lifecycle_without_docker(tmp_path):
    m, err = apps.create(
        tmp_path,
        name="Трекер привычек",
        command="",
        files={"index.html": "<h1>Привет</h1>", "app.js": "console.log(1)"},
        run=_fail_docker,
        runtime=apps.RUNTIME_BROWSER,
    )
    assert err is None
    assert m is not None
    assert m.runtime == apps.RUNTIME_BROWSER
    assert m.host_port == 0
    assert m.port == 0
    assert apps.is_browser(m) is True
    assert apps.is_running(m, run=_fail_docker) is True

    # Перезагрузка манифеста с диска и update без Docker
    reloaded = apps.find(tmp_path, m.slug)
    assert reloaded is not None and reloaded.runtime == apps.RUNTIME_BROWSER
    m2, err = apps.update(tmp_path, reloaded, files={"index.html": "<h1>Обновлено</h1>"}, run=_fail_docker)
    assert err is None
    assert (tmp_path / m.id / apps.SRC / "index.html").read_text(encoding="utf-8") == "<h1>Обновлено</h1>"

    # stop / start / revive / delete — ни одного вызова Docker
    apps.stop(tmp_path, m2, run=_fail_docker)
    assert apps.find(tmp_path, m.id).wanted == apps.STOPPED
    assert apps.is_running(apps.find(tmp_path, m.id), run=_fail_docker) is False
    assert apps.start(tmp_path, apps.find(tmp_path, m.id), run=_fail_docker) is None
    assert apps.revive(tmp_path, run=_fail_docker) == []
    assert apps.delete(tmp_path, apps.find(tmp_path, m.id), run=_fail_docker) is None
    assert apps.find(tmp_path, m.id) is None


@pytest.mark.parametrize("rel_path, expected_name", [
    ("", "index.html"),
    ("/", "index.html"),
    ("app.js", "app.js"),
    ("sub/", "index.html"),
    ("sub", "index.html"),
    ("../app.json", None),
    ("../../etc/passwd", None),
    ("missing.js", None),
])
def test_browser_file_resolution_and_traversal_guard(tmp_path, rel_path, expected_name):
    m, err = apps.create(
        tmp_path,
        name="Калькулятор",
        command="",
        files={
            "index.html": "root",
            "app.js": "js",
            "sub/index.html": "nested",
        },
        run=_fail_docker,
        runtime=apps.RUNTIME_BROWSER,
    )
    assert err is None
    got = apps.browser_file(tmp_path, m, rel_path)
    if expected_name is None:
        assert got is None
    else:
        assert got is not None and got.name == expected_name


def test_app_make_auto_browser_works_even_when_docker_disabled(tmp_path):
    events = []
    with override_map({"dep:docker": False}):
        out = apps_tool.app_make_impl(
            {"name": "Заметки", "files": {"index.html": "<p>ok</p>"}},
            tmp_path,
            events.append,
            run=_fail_docker,
        )
    assert "создано" in out
    assert events and events[0]["ok"] is True

    # Явное отключение самого флага apps блокирует и browser-приложения
    with override_map({FeatureKeys.APPS: False}):
        blocked = apps_tool.app_make_impl(
            {"name": "Заметки 2", "files": {"index.html": "<p>ok</p>"}},
            tmp_path,
            events.append,
            run=_fail_docker,
        )
    assert "apps" in blocked


def test_browser_app_http_serving_and_sam_state(tmp_path, monkeypatch):
    monkeypatch.setattr(apps, "APPS_DIR", tmp_path)
    m, err = apps.create(
        tmp_path,
        name="Доска задач",
        command="",
        files={"index.html": "<!doctype html><h1>Board</h1>", "script.js": "window.x = 1;"},
        run=_fail_docker,
        runtime=apps.RUNTIME_BROWSER,
    )
    assert err is None

    client = TestClient(main.app)
    r_index = client.get(f"/apps/{m.slug}/")
    assert r_index.status_code == 200
    assert "<h1>Board</h1>" in r_index.text
    assert r_index.headers["content-security-policy"] == main.BROWSER_SANDBOX_CSP
    assert "allow-downloads" in r_index.headers["content-security-policy"]
    assert "connect-src 'self'" in r_index.headers["content-security-policy"]
    assert "allow-same-origin" not in r_index.headers["content-security-policy"]
    assert r_index.headers["x-content-type-options"] == "nosniff"

    r_view = client.get(f"/apps/{m.slug}")
    assert r_view.status_code == 200
    assert 'sandbox="allow-scripts allow-downloads"' in r_view.text

    r_js = client.get(f"/apps/{m.slug}/script.js")
    assert r_js.status_code == 200
    assert "javascript" in r_js.headers["content-type"]

    r_traversal = client.get(f"/apps/{m.slug}/../app.json")
    assert r_traversal.status_code == 404

    # Изолированное хранилище sam-state.json: пустое -> сохранение -> чтение -> переживает app_update
    r_empty = client.get(f"/apps/{m.slug}/{app_state.PAGE_PATH}")
    assert r_empty.status_code == 200
    assert r_empty.json() == {}

    r_save = client.post(
        f"/apps/{m.slug}/{app_state.PAGE_PATH}",
        content=json.dumps({"items": ["купить хлеб", "полить цветы"]}),
        headers={"content-type": "application/json"},
    )
    assert r_save.status_code == 200
    assert r_save.json() == {"status": "ok"}

    r_get = client.get(f"/apps/{m.slug}/{app_state.PAGE_PATH}")
    assert r_get.status_code == 200
    assert r_get.json() == {"items": ["купить хлеб", "полить цветы"]}

    # app_update не стирает data/state.json
    apps.update(tmp_path, m, files={"index.html": "<h1>Board v2</h1>"}, run=_fail_docker)
    assert client.get(f"/apps/{m.slug}/{app_state.PAGE_PATH}").json() == {"items": ["купить хлеб", "полить цветы"]}

    # Невалидный JSON и превышение лимита отклоняются
    r_bad = client.put(f"/apps/{m.slug}/{app_state.PAGE_PATH}", content=b"{broken")
    assert r_bad.status_code == 400
    r_big = client.put(f"/apps/{m.slug}/{app_state.PAGE_PATH}", content=b"x" * (app_state.MAX_BYTES + 1))
    assert r_big.status_code == 413


def test_browser_app_universal_storage_text_and_binary(tmp_path, monkeypatch):
    monkeypatch.setattr(apps, "APPS_DIR", tmp_path)
    m, err = apps.create(
        tmp_path,
        name="Хранилище",
        command="",
        files={"index.html": "<p>ok</p>"},
        run=_fail_docker,
        runtime=apps.RUNTIME_BROWSER,
    )
    assert err is None
    client = TestClient(main.app)

    # Текст
    r_txt = client.put(f"/apps/{m.slug}/sam-data/notes/hello.txt", content="Привет, мир!".encode("utf-8"))
    assert r_txt.status_code == 200
    r_got_txt = client.get(f"/apps/{m.slug}/sam-data/notes/hello.txt")
    assert r_got_txt.status_code == 200
    assert r_got_txt.text == "Привет, мир!"

    # Бинарь (PNG-заголовок + нулевые байты)
    raw_bin = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\x00\xfe"
    r_bin = client.put(f"/apps/{m.slug}/sam-data/img/pic.png", content=raw_bin)
    assert r_bin.status_code == 200
    r_got_bin = client.get(f"/apps/{m.slug}/sam-data/img/pic.png")
    assert r_got_bin.status_code == 200
    assert r_got_bin.content == raw_bin
    assert r_got_bin.headers["content-type"] == "image/png"

    # Список файлов
    listed = client.get(f"/apps/{m.slug}/sam-data/").json()["files"]
    paths = [f["path"] for f in listed]
    assert paths == ["img/pic.png", "notes/hello.txt"]

    # Path traversal заблокирован и на уровне HTTP, и напрямую в app_state
    assert client.put(f"/apps/{m.slug}/sam-data/../escape.txt", content=b"no").status_code in (400, 404, 405)
    ok_esc, code_esc, _ = app_state.write_file(tmp_path, m, "../escape.txt", b"no")
    assert ok_esc is False and code_esc == 400

    # Удаление
    assert client.delete(f"/apps/{m.slug}/sam-data/notes/hello.txt").status_code == 200
    assert client.get(f"/apps/{m.slug}/sam-data/notes/hello.txt").status_code == 404

