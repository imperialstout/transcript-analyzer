"""Settings-page backup control (synthetic data only; destination and sources live under tmp_path)."""
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from analyzer import ui


@pytest.fixture
def bk(workcall, tmp_path, monkeypatch):
    mod = ui._backup_module()
    drive = tmp_path / "drive"
    drive.mkdir()
    monkeypatch.setenv("BACKUP_DIR", str(drive / "_state-backup"))
    monkeypatch.setenv("BACKUP_MACHINE_ID", "laptop-a")
    monkeypatch.setenv("STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(mod, "CONFIG", SimpleNamespace(manifest_path=workcall.manifest_path))
    for name in ("CONFIG_DIR", "CLAUDE_DIR", "LAUNCHD_DIR"):
        monkeypatch.setattr(mod, name, tmp_path / "nowhere" / name)
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "state" / "brief-state.json").write_text('[{"text": "Call Alex Example"}]')
    return mod


@pytest.fixture
def client(workcall):
    return ui.create_app().test_client()


def flash_of(resp):
    assert resp.status_code == 302
    q = parse_qs(urlparse(resp.headers["Location"]).query)
    assert urlparse(resp.headers["Location"]).path == "/settings"
    return q.get("flash", [""])[0], q.get("ft", [""])[0]


def test_settings_shows_button_and_last_backup(bk, client):
    html = client.get("/settings").get_data(as_text=True)
    assert 'action="/settings/backup-state"' in html and "Back up state now" in html
    assert "Last backup: none yet" in html
    client.post("/settings/backup-state")
    html = client.get("/settings").get_data(as_text=True)
    assert "Last backup: just now (" in html


def test_post_forces_a_snapshot_and_flashes_the_summary(bk, client, tmp_path):
    msg, ft = flash_of(client.post("/settings/backup-state"))
    assert ft == "ok" and msg.startswith("backup: ") and "-> " in msg
    msg2, ft2 = flash_of(client.post("/settings/backup-state"))      # force: not throttled
    assert ft2 == "ok" and "-> " in msg2
    assert len(list((tmp_path / "drive" / "_state-backup" / "laptop-a").iterdir())) == 2
    assert "Alex Example" not in msg


def test_post_when_drive_missing_is_a_visible_error(bk, client, tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "gone" / "_state-backup"))
    msg, ft = flash_of(client.post("/settings/backup-state"))
    assert ft == "err" and "unavailable" in msg


def test_post_failure_does_not_500(bk, client, monkeypatch):
    def boom(**kw):
        raise OSError("disk full: /secret/path")
    monkeypatch.setattr(bk, "run_backup", boom)
    msg, ft = flash_of(client.post("/settings/backup-state"))
    assert ft == "err" and "OSError" in msg and "/secret/path" not in msg


def test_settings_page_survives_backup_module_failure(bk, client, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(bk, "describe_last_backup", boom)
    r = client.get("/settings")
    assert r.status_code == 200 and "Back up state now" in r.get_data(as_text=True)


def test_startup_backup_is_throttled_and_never_raises(bk, tmp_path, monkeypatch):
    seen = {}

    def fake(**kw):
        seen.update(kw)
        raise RuntimeError("boom")
    monkeypatch.setattr(bk, "run_backup", fake)
    ui._startup_backup()                       # must swallow
    assert seen.get("force") in (False, None)


def test_backup_module_loads_once_under_concurrency(monkeypatch):
    import importlib.util
    import threading
    import time

    monkeypatch.setattr(ui, "_backup_mod", None)
    loads = []
    real = importlib.util.spec_from_file_location

    def slow(*a, **k):
        loads.append(1)
        time.sleep(0.05)
        return real(*a, **k)
    monkeypatch.setattr(importlib.util, "spec_from_file_location", slow)
    barrier, got = threading.Barrier(6), []

    def work():
        barrier.wait()
        got.append(ui._backup_module())
    threads = [threading.Thread(target=work) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(loads) == 1 and len({id(m) for m in got}) == 1


def test_settings_page_shows_unknown_when_module_cannot_load(workcall, monkeypatch):
    def boom():
        raise ImportError("x")
    monkeypatch.setattr(ui, "_backup_module", boom)
    r = ui.create_app().test_client().get("/settings")
    assert r.status_code == 200 and "Last backup: unknown" in r.get_data(as_text=True)
