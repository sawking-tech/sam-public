"""Тесты браузерных приложений (`runtime='browser'`) без Docker, `sam-state`/`sam-data` и закрытия находок ревью."""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from gateway import app_state, apps, main
from gateway.features import FeatureKeys, override_map
from gateway.sqlite_store import SqliteStore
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

    # Перезагрузка манифеста с диска и update без Docker; command для browser всегда остаётся пустым
    reloaded = apps.find(tmp_path, m.slug)
    assert reloaded is not None and reloaded.runtime == apps.RUNTIME_BROWSER
    m2, err = apps.update(
        tmp_path, reloaded, files={"index.html": "<h1>Обновлено</h1>"}, command="python -m http.server", run=_fail_docker
    )
    assert err is None
    assert m2.command == ""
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


def test_app_make_auto_browser_works_even_when_docker_disabled_and_rejects_tools(tmp_path):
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

        # tools не поддерживаются для browser-приложений
        err_tools = apps_tool.app_make_impl(
            {
                "name": "С ручками",
                "files": {"index.html": "<p>ok</p>"},
                "tools": [{"name": "ping", "description": "p", "method": "GET", "path": "/ping"}],
            },
            tmp_path,
            events.append,
            run=_fail_docker,
        )
        assert "tools" in err_tools

        # Обновление существующего browser-приложения работает даже при dep:docker=False
        upd = apps_tool.app_update_impl(
            {"app": events[0]["slug"], "files": {"index.html": "<p>v2</p>"}},
            tmp_path,
            events.append,
            run=_fail_docker,
        )
        assert "обновлено" in upd

    # Явное отключение самого флага apps блокирует и browser-приложения
    with override_map({FeatureKeys.APPS: False}):
        blocked = apps_tool.app_make_impl(
            {"name": "Заметки 2", "files": {"index.html": "<p>ok</p>"}},
            tmp_path,
            events.append,
            run=_fail_docker,
        )
    assert "apps" in blocked


def test_browser_app_http_serving_csrf_closed_and_same_origin_state_api(tmp_path, monkeypatch):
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

    # Каркас отдаёт sandbox allow-downloads и postMessage-мост для SAMApp с защитой dataUrl от ..
    r_view = client.get(f"/apps/{m.slug}")
    assert r_view.status_code == 200
    assert 'sandbox="allow-scripts allow-downloads"' in r_view.text
    assert "sam:rpc" in r_view.text
    assert 's === ".."' in r_view.text
    assert ".pathname.startsWith(`${base}/data/`)" in r_view.text

    # P0 #2: запись напрямую по /apps/ запрещена (405) — закрывает cross-site POST CSRF
    assert client.post(f"/apps/{m.slug}/sam-state.json", content=b'{"pwn":1}').status_code == 405
    assert client.put(f"/apps/{m.slug}/sam-data/a.txt", content=b"x").status_code == 405
    assert client.delete(f"/apps/{m.slug}/sam-data/a.txt").status_code == 405

    # Same-origin API /sam/apps/{slug}/state: чужой Origin отклонён
    r_foreign = client.put(
        f"/sam/apps/{m.slug}/state",
        content=b'{"ok":1}',
        headers={"origin": "https://evil.example", "content-type": "application/json"},
    )
    assert r_foreign.status_code == 400

    # Чтение -> запись -> переживает app_update
    assert client.get(f"/sam/apps/{m.slug}/state").json() == {}
    r_save = client.put(
        f"/sam/apps/{m.slug}/state",
        content=json.dumps({"items": ["купить хлеб"]}),
        headers={"content-type": "application/json"},
    )
    assert r_save.status_code == 200
    assert client.get(f"/sam/apps/{m.slug}/state").json() == {"items": ["купить хлеб"]}
    assert client.get(f"/apps/{m.slug}/sam-state.json").json() == {"items": ["купить хлеб"]}

    apps.update(tmp_path, m, files={"index.html": "<h1>Board v2</h1>"}, run=_fail_docker)
    assert client.get(f"/sam/apps/{m.slug}/state").json() == {"items": ["купить хлеб"]}

    # NaN/Infinity, битый JSON, нечисловой Content-Length и обход MAX_BYTES после dumps отклоняются
    assert client.put(f"/sam/apps/{m.slug}/state", content=b"{broken").status_code == 400
    assert client.put(f"/sam/apps/{m.slug}/state", content=b'{"x": NaN}').status_code == 400
    assert client.put(f"/sam/apps/{m.slug}/state", content=b'{"x": Infinity}').status_code == 400
    assert client.put(f"/sam/apps/{m.slug}/state", content=b"{}", headers={"content-length": "abc"}).status_code == 400
    assert client.put(f"/sam/apps/{m.slug}/state", content=b"x" * (app_state.MAX_BYTES + 1)).status_code == 413
    expanding = b"[" + b"1e5," * 200_000 + b"1e5]"
    assert len(expanding) < app_state.MAX_BYTES
    assert client.put(f"/sam/apps/{m.slug}/state", content=expanding).status_code == 413


def test_browser_app_universal_storage_isolation_collisions_and_cleanup(tmp_path, monkeypatch):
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

    # Изоляция sam-data/state.json от sam-state.json (P1 #4)
    assert client.put(f"/sam/apps/{m.slug}/state", content=b'{"v":42}').status_code == 200
    assert client.put(f"/sam/apps/{m.slug}/data/state.json", content=b"binary-not-state").status_code == 200
    assert client.get(f"/sam/apps/{m.slug}/state").json() == {"v": 42}
    assert client.get(f"/sam/apps/{m.slug}/data/state.json").content == b"binary-not-state"

    # Бинарь PNG
    raw_bin = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\x00\xfe"
    assert client.put(f"/sam/apps/{m.slug}/data/img/pic.png", content=raw_bin).status_code == 200
    r_bin = client.get(f"/sam/apps/{m.slug}/data/img/pic.png")
    assert r_bin.status_code == 200 and r_bin.content == raw_bin and r_bin.headers["content-type"] == "image/png"

    # Коллизии файл/папка возвращают 409 Conflict вместо 500 (P1 #5)
    assert client.put(f"/sam/apps/{m.slug}/data/node", content=b"file").status_code == 200
    assert client.put(f"/sam/apps/{m.slug}/data/node/child.txt", content=b"x").status_code == 409
    assert client.put(f"/sam/apps/{m.slug}/data/img", content=b"overwrite-dir").status_code == 409

    # Зарезервированные имена Windows и traversal -> 400
    assert client.put(f"/sam/apps/{m.slug}/data/CON.txt", content=b"no").status_code == 400
    ok_esc, code_esc, _ = app_state.write_file(tmp_path, m, "../escape.txt", b"no")
    assert ok_esc is False and code_esc == 400

    # Удаление файла подчищает пустые директории
    assert client.delete(f"/sam/apps/{m.slug}/data/img/pic.png").status_code == 200
    assert not (tmp_path / m.id / apps.DATA / app_state.FILES_DIR / "img").exists()

    # Гонка с apps.delete: запись после удаления возвращает 404 и не воскрешает папку (P1 #7)
    assert apps.delete(tmp_path, m, run=_fail_docker) is None
    ok_del, code_del, _ = app_state.write_file(tmp_path, m, "zombie.txt", b"no")
    assert ok_del is False and code_del == 404
    assert not (tmp_path / m.id).exists()


@pytest.mark.parametrize("filename, payload, expect_attachment", [
    ("evil.svg", b"<svg onload=alert(1)></svg>", True),
    ("отчёт.html", b"<script>alert(1)</script>", True),
    ("data.xml", b"<root/>", True),
    ("code.js", b"alert(1)", True),
    ("pic.png", b"\x89PNG\r\n\x1a\n", False),
    ("note.txt", b"hello", False),
])
def test_sam_data_allowlist_mimes_and_rfc5987_cyrillic(
    tmp_path, monkeypatch, filename, payload, expect_attachment
):
    monkeypatch.setattr(apps, "APPS_DIR", tmp_path)
    m, err = apps.create(
        tmp_path, name="XSS тест", command="", files={"index.html": "<p>ok</p>"},
        run=_fail_docker, runtime=apps.RUNTIME_BROWSER,
    )
    assert err is None
    client = TestClient(main.app)
    assert client.put(f"/sam/apps/{m.slug}/data/{filename}", content=payload).status_code == 200
    for url in (f"/sam/apps/{m.slug}/data/{filename}", f"/apps/{m.slug}/sam-data/{filename}"):
        got = client.get(url)
        assert got.status_code == 200
        assert got.headers["content-security-policy"] == main.DATA_SANDBOX_CSP
        assert "allow-scripts" not in got.headers["content-security-policy"]
        assert got.headers["x-content-type-options"] == "nosniff"
        disp = got.headers.get("content-disposition", "")
        if expect_attachment:
            assert disp.startswith("attachment;")
            assert "filename*=UTF-8''" in disp
        else:
            assert disp == ""


def test_sam_data_concurrent_writes_have_no_tmp_collision(tmp_path):
    m, err = apps.create(
        tmp_path, name="Гонки", command="", files={"index.html": "<p>ok</p>"},
        run=_fail_docker, runtime=apps.RUNTIME_BROWSER,
    )
    assert err is None

    def writer(i: int):
        ok, code, msg = app_state.write_file(tmp_path, m, "shared.json", json.dumps({"n": i}).encode("utf-8"))
        assert ok is True and code == 200 and msg is None

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(writer, range(32)))

    final = json.loads(app_state.read_file(tmp_path, m, "shared.json").read_text(encoding="utf-8"))
    assert isinstance(final["n"], int) and 0 <= final["n"] < 32
    tmp_dir = tmp_path / m.id / apps.DATA / app_state.TMP_DIR
    assert list(tmp_dir.iterdir()) == []


def test_sqlite_store_nested_savepoint_and_base_exception_rollback():
    store = SqliteStore(":memory:")
    try:
        store.executescript("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT);")
        with store.transaction(immediate=True) as conn:
            conn.execute("INSERT INTO kv VALUES ('outer', '1')")
            with pytest.raises(ValueError):
                with store.transaction(immediate=True) as inner:
                    inner.execute("INSERT INTO kv VALUES ('inner', '2')")
                    raise ValueError("rollback inner only")
            # Внешняя транзакция не откатилась и не закоммитилась раньше времени
            assert conn.execute("SELECT k FROM kv ORDER BY k").fetchall()[0]["k"] == "outer"
            assert len(conn.execute("SELECT k FROM kv").fetchall()) == 1

        # BaseException откатывает внешнюю транзакцию и освобождает lock
        with pytest.raises(KeyboardInterrupt):
            with store.transaction(immediate=True) as conn:
                conn.execute("INSERT INTO kv VALUES ('aborted', '3')")
                raise KeyboardInterrupt()

        rows = [r["k"] for r in store.fetchall("SELECT k FROM kv ORDER BY k")]
        assert rows == ["outer"]
    finally:
        store.close()
