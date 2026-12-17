"""STATE_DIR resolution (analyzer/paths.py) and the session-start hook (synthetic HOME only)."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from analyzer import paths

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / ".config" / "transcript-analyzer").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.delenv("STATE_DIR", raising=False)
    return h


def write_env(home, text):
    (home / ".config" / "transcript-analyzer" / ".env").write_text(text, encoding="utf-8")


def test_default_unchanged(home):
    assert paths.state_dir() == home / ".cache" / "transcript-analyzer"


def test_env_override_expands_user(home, monkeypatch):
    monkeypatch.setenv("STATE_DIR", "~/somewhere")
    assert paths.state_dir() == home / "somewhere"


def test_empty_env_means_default(home, monkeypatch):
    write_env(home, "STATE_DIR=/from/dotenv\n")
    monkeypatch.setenv("STATE_DIR", "")
    assert paths.state_dir() == home / ".cache" / "transcript-analyzer"


@pytest.mark.parametrize("line", [
    "STATE_DIR=/mnt/state", 'STATE_DIR="/mnt/state"', "STATE_DIR='/mnt/state'",
    "  STATE_DIR = /mnt/state  ", "export STATE_DIR=/mnt/state",
])
def test_dotenv_fallback(home, line):
    write_env(home, f"OTHER=1\n# STATE_DIR=/commented\n{line}\nMORE=2\n")
    assert paths.state_dir() == Path("/mnt/state")


def test_dotenv_expands_user(home):
    write_env(home, "STATE_DIR=~/st\n")
    assert paths.state_dir() == home / "st"


def test_env_beats_dotenv(home, monkeypatch):
    write_env(home, "STATE_DIR=/from/dotenv\n")
    monkeypatch.setenv("STATE_DIR", "/from/env")
    assert paths.state_dir() == Path("/from/env")


def test_unreadable_dotenv_ignored(home):
    (home / ".config" / "transcript-analyzer" / ".env").write_bytes(b"\xff\xfe\x00STATE_DIR=/x\n\x80")
    assert paths.state_dir() == home / ".cache" / "transcript-analyzer"
    (home / ".config" / "transcript-analyzer" / ".env").unlink()
    (home / ".config" / "transcript-analyzer" / ".env").mkdir()  # a directory, not a file
    assert paths.state_dir() == home / ".cache" / "transcript-analyzer"


def test_dotenv_without_state_dir_is_default(home):
    write_env(home, "DRIVE_BASE=/x\n")
    assert paths.state_dir() == home / ".cache" / "transcript-analyzer"


def test_module_constants_follow_state_dir(tmp_path):
    """Every module-level state path is built from state_dir() in a fresh interpreter."""
    code = (
        "from analyzer import brief_state, speaker_queue, speaker_memory, program_pulse, ui\n"
        "import importlib.util, pathlib\n"
        "print(brief_state._STATE_PATH, speaker_queue._QUEUE_PATH, speaker_memory._MEMORY_PATH,"
        " program_pulse._OVERRIDES_PATH, ui._PROGRAM_OVERRIDES_PATH, sep='\\n')\n"
    )
    home = tmp_path / "h"
    home.mkdir()
    env = {"HOME": str(home), "STATE_DIR": str(tmp_path / "sd"), "PATH": "/usr/bin:/bin"}
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO, env=env,
                         capture_output=True, text=True, check=True).stdout.split("\n")
    sd = str(tmp_path / "sd")
    assert out[:5] == [f"{sd}/brief-state.json", f"{sd}/speaker-queue.json", f"{sd}/speaker-memory.json",
                       f"{sd}/program-overrides.json", f"{sd}/program-overrides.json"]
    env.pop("STATE_DIR")
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO, env=env,
                         capture_output=True, text=True, check=True).stdout.split("\n")
    assert out[0] == f"{home}/.cache/transcript-analyzer/brief-state.json"


def _run_hook(home, extra_env=None, hook=None):
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    env.update(extra_env or {})
    return subprocess.run([sys.executable, str(hook or REPO / "bin" / "brief-state-hook.py")],
                          env=env, capture_output=True, text=True)


def _items():
    return [{"id": "a1", "type": "act", "status": "pending", "text": "Call Alex Example",
             "created_at": __import__("datetime").date.today().isoformat() + "T08:00:00",
             "source_brief": ""}]


def test_hook_default_location(home):
    d = home / ".cache" / "transcript-analyzer"
    d.mkdir(parents=True)
    (d / "brief-state.json").write_text(json.dumps(_items()))
    r = _run_hook(home)
    assert r.returncode == 0 and "Call Alex Example" in r.stdout


def test_hook_honors_state_dir(home, tmp_path):
    sd = tmp_path / "sd"
    sd.mkdir()
    (sd / "brief-state.json").write_text(json.dumps(_items()))
    r = _run_hook(home, {"STATE_DIR": str(sd)})
    assert r.returncode == 0 and "Call Alex Example" in r.stdout
    write_env(home, f"STATE_DIR={sd}\n")
    r = _run_hook(home)
    assert "Call Alex Example" in r.stdout


def test_hook_survives_missing_paths_module(home, tmp_path):
    """A copy of the hook with no sibling analyzer/paths.py falls back to the old default."""
    d = home / ".cache" / "transcript-analyzer"
    d.mkdir(parents=True)
    (d / "brief-state.json").write_text(json.dumps(_items()))
    lone = tmp_path / "lone" / "bin"
    lone.mkdir(parents=True)
    (lone / "brief-state-hook.py").write_text((REPO / "bin" / "brief-state-hook.py").read_text())
    r = _run_hook(home, hook=lone / "brief-state-hook.py")
    assert r.returncode == 0 and "Call Alex Example" in r.stdout


def test_hook_survives_broken_paths_module(home, tmp_path):
    d = home / ".cache" / "transcript-analyzer"
    d.mkdir(parents=True)
    (d / "brief-state.json").write_text(json.dumps(_items()))
    fake = tmp_path / "fake"
    (fake / "bin").mkdir(parents=True)
    (fake / "analyzer").mkdir()
    (fake / "analyzer" / "paths.py").write_text("raise RuntimeError('boom')\n")
    (fake / "bin" / "brief-state-hook.py").write_text((REPO / "bin" / "brief-state-hook.py").read_text())
    r = _run_hook(home, hook=fake / "bin" / "brief-state-hook.py")
    assert r.returncode == 0 and "Call Alex Example" in r.stdout


# ----------------------------------------------------------------- .env parsing parity with python-dotenv

@pytest.mark.parametrize("line,expected", [
    ("STATE_DIR=/mnt/state # my comment", "/mnt/state"),
    ("STATE_DIR=/mnt/state\t# tabbed", "/mnt/state"),
    ("STATE_DIR=/mnt/a#b", "/mnt/a#b"),                       # no whitespace before #: not a comment
    ('STATE_DIR="/mnt/st # kept"', "/mnt/st # kept"),
    ("STATE_DIR='/mnt/st # kept'", "/mnt/st # kept"),
    ('STATE_DIR="/mnt/a b" # trailing', "/mnt/a b"),
    ("export STATE_DIR=/mnt/state   # c", "/mnt/state"),
])
def test_dotenv_inline_comments(home, line, expected):
    write_env(home, line + "\n")
    assert paths.state_dir() == Path(expected)


def test_dotenv_expands_vars(home, monkeypatch):
    monkeypatch.setenv("TA_ROOT", "/data/ta")
    for line, expected in [("STATE_DIR=$TA_ROOT/st", "/data/ta/st"), ("STATE_DIR=${TA_ROOT}/st # c", "/data/ta/st"),
                           ('STATE_DIR="$HOME/st"', str(home / "st"))]:
        write_env(home, line + "\n")
        assert paths.state_dir() == Path(expected), line


def test_env_var_expands_vars_too(home, monkeypatch):
    monkeypatch.setenv("STATE_DIR", "$HOME/viaenv")
    assert paths.state_dir() == home / "viaenv"


# ----------------------------------------------------------------- hook must never crash a session start

@pytest.mark.parametrize("payload", [
    '{"a": 1}',                                                       # non-list JSON
    '"just a string"',
    "[1, 2, 3]",                                                      # list of non-dicts
    "{not json",
    "[]",
])
def test_hook_survives_bad_state_files(home, payload):
    d = home / ".cache" / "transcript-analyzer"
    d.mkdir(parents=True)
    (d / "brief-state.json").write_text(payload)
    r = _run_hook(home)
    assert r.returncode == 0 and r.stdout == "" and "Traceback" not in r.stderr


def test_hook_survives_bad_deadline_and_missing_fields(home):
    d = home / ".cache" / "transcript-analyzer"
    d.mkdir(parents=True)
    today = __import__("datetime").date.today().isoformat()
    items = [{"id": "x1", "type": "they-owe", "status": "pending", "deadline": "garbage", "text": "t",
              "created_at": today + "T08:00:00"},
             {"type": "act", "status": "pending", "text": "no id", "created_at": today + "T08:00:00"}]
    (d / "brief-state.json").write_text(json.dumps(items))
    r = _run_hook(home)
    assert r.returncode == 0 and "Traceback" not in r.stderr


def test_hook_state_path_is_a_directory(home):
    d = home / ".cache" / "transcript-analyzer"
    (d / "brief-state.json").mkdir(parents=True)
    r = _run_hook(home)
    assert r.returncode == 0 and r.stdout == ""


def test_hook_happy_path_output_unchanged(home):
    d = home / ".cache" / "transcript-analyzer"
    d.mkdir(parents=True)
    today = __import__("datetime").date.today().isoformat()
    (d / "brief-state.json").write_text(json.dumps([
        {"id": "a1", "type": "act", "status": "pending", "text": "Call Alex Example", "loe": "S",
         "deadline": "2000-01-01", "notes": "n", "created_at": today + "T08:00:00", "source_brief": ""},
        {"id": "a2", "type": "act", "status": "pending", "text": "Second", "created_at": today + "T08:00:00"},
    ]))
    r = _run_hook(home)
    assert r.stdout == (
        "---\n**Open from morning brief**\n\n⚠ OVERDUE (1 item):\n  • [2000-01-01] Call Alex Example [S] — n\n"
        "\nPending act items (1):\n  • Second\n---\n")
