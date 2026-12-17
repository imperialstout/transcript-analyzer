"""bin/backup_state.py (synthetic data only; every machine-local source and the destination live under tmp_path)."""
import importlib.util
import json
import os
import plistlib
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

_spec = importlib.util.spec_from_file_location(
    "backup_state", Path(__file__).resolve().parent.parent / "bin" / "backup_state.py"
)
bk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bk)

SECRET = "sk-test-123"
ENV_TEXT = (
    "# comment kept\n"
    f"ANTHROPIC_API_KEY={SECRET}\n"
    f"# OLD_API_KEY={SECRET}\n"
    "SHAREABLE_PASS=true\n"
    f"export gh_token='{SECRET}'\n"
    f"SOME_SECRET = \"{SECRET}\"\n"
    f"DB_PASSWORD={SECRET}\n"
    f"MY_CREDENTIALS={SECRET}\n"
    "DRIVE_BASE=/x/y\n"
)
NOW = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)
STAMP = "%Y%m%dT%H%M%SZ"


def write_plist(path, env_vars=None):
    d = {"Label": path.name, "ProgramArguments": ["/bin/true"]}
    if env_vars is not None:
        d["EnvironmentVariables"] = env_vars
    path.write_bytes(plistlib.dumps(d))


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A fake machine (state, manifest, config, ~/.claude, LaunchAgents) plus an empty Drive."""
    home = tmp_path / "home"
    state, cfg = home / ".cache" / "ta", home / ".config" / "ta"
    claude, launchd = home / ".claude", home / "Library" / "LaunchAgents"
    for d in (state, cfg, claude / "commands", launchd, home / ".plaud", tmp_path / "drive"):
        d.mkdir(parents=True)
    (state / "brief-state.json").write_text('[{"id": "a1", "text": "Call Alex Example"}]')
    (state / "speaker-queue.json").write_text('{"version": 1, "items": []}')
    (state / "alerts.json").write_text("[]")
    (state / "program-overrides.json").write_text("{}")
    (state / "corpus-snapshot-x.json").write_text("{}")
    (state / "speaker-eval-20261201.json").write_text("{}")
    (state / "brief-state.json.bak-1").write_text("old")
    (state / "brief-state-backup-2026.json").write_text("{}")
    (state / "speaker-memory.json.corrupt-1").write_text("junk")
    (state / "Analyzed-backup-pre").mkdir()
    (state / "Analyzed-backup-pre" / "big.json").write_text("{}")
    manifest = tmp_path / "repo" / ".processed.json"
    manifest.parent.mkdir()
    manifest.write_text('{"a.txt": {"cost_usd": 1}}')
    (cfg / "prog_order.json").write_text('["SI-RCA"]')
    (cfg / ".env").write_text(ENV_TEXT)
    (cfg / "google-token.json").write_text("TOKEN")
    (cfg / "google-credentials.json").write_text("CREDS")
    (home / ".plaud" / "tokens.json").write_text("PLAUD")
    (claude / "CLAUDE.md").write_text("# global instructions\n")
    (claude / "settings.json").write_text('{"secret": "no"}')
    for n in ("morning-brief", "brief-close", "ta-ui"):
        (claude / "commands" / f"{n}.md").write_text(f"# {n}\n")
    write_plist(launchd / "com.bradgross.transcript-analyzer.plist", {
        "PATH": "/usr/bin", "CLAUDE_BIN": "/x/claude", "ANTHROPIC_API_KEY": SECRET,
        "SHARED_FOLDER_URL": f"https://x/{SECRET}", "MODEL_EXEC": "claude-opus-4-8"})
    write_plist(launchd / "com.bradgross.morning-brief.plist")
    write_plist(launchd / "com.bradgross.old-job.plist.disabled", {"GH_SECRET": SECRET, "PATH": "/bin"})
    (launchd / "com.other.thing.plist").write_text("<plist>no</plist>")

    monkeypatch.setenv("STATE_DIR", str(state))
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "drive" / "_state-backup"))
    monkeypatch.setenv("BACKUP_MACHINE_ID", "laptop-a")
    monkeypatch.setattr(bk, "CONFIG", SimpleNamespace(manifest_path=manifest))
    monkeypatch.setattr(bk, "CONFIG_DIR", cfg)
    monkeypatch.setattr(bk, "CLAUDE_DIR", claude)
    monkeypatch.setattr(bk, "LAUNCHD_DIR", launchd)
    return SimpleNamespace(
        tmp=tmp_path, home=home, state=state, cfg=cfg, claude=claude, launchd=launchd,
        manifest=manifest, root=tmp_path / "drive" / "_state-backup",
        mdir=tmp_path / "drive" / "_state-backup" / "laptop-a",
    )


def snaps(env):
    return sorted(p.name for p in env.mdir.iterdir()) if env.mdir.exists() else []


def files_in(snap: Path):
    return sorted(str(p.relative_to(snap)) for p in snap.rglob("*") if p.is_file())


def run(env, capsys, *argv):
    rc = bk.main(list(argv))
    return rc, capsys.readouterr().out


# ----------------------------------------------------------------- snapshot

def test_full_snapshot_contents_and_manifest(env, capsys):
    rc, out = run(env, capsys, "--force")
    assert rc == 0
    [name] = snaps(env)
    assert re.fullmatch(r"\d{8}T\d{6}Z", name)
    snap = env.mdir / name
    assert files_in(snap) == [
        "MANIFEST.json",
        "claude/CLAUDE.md",
        "claude/commands/brief-close.md",
        "claude/commands/morning-brief.md",
        "claude/commands/ta-ui.md",
        "config/env.redacted",
        "config/prog_order.json",
        "launchd/com.bradgross.morning-brief.plist",
        "launchd/com.bradgross.old-job.plist.disabled",
        "launchd/com.bradgross.transcript-analyzer.plist",
        "manifest/.processed.json",
        "state/alerts.json",
        "state/brief-state.json",
        "state/program-overrides.json",
        "state/speaker-queue.json",
    ]
    m = json.loads((snap / "MANIFEST.json").read_text())
    assert m["version"] == 1 and m["machine"] == "laptop-a" and m["created_at"]
    assert {f["path"] for f in m["files"]} == {p for p in files_in(snap) if p != "MANIFEST.json"}
    assert all(set(f) == {"path", "bytes", "sha256", "json_ok"} for f in m["files"])
    total = sum(f["bytes"] for f in m["files"])
    assert out == f"backup: 14 files, {total} bytes, 0 json invalid -> {name}\n"
    assert (snap / "state" / "brief-state.json").read_text() == (env.state / "brief-state.json").read_text()


def test_env_is_redacted_everywhere(env, capsys):
    run(env, capsys, "--force")
    snap = env.mdir / snaps(env)[0]
    for p in snap.rglob("*"):
        if p.is_file():
            assert SECRET not in p.read_text(), p
    red = (snap / "config" / "env.redacted").read_text().splitlines()
    assert "SHAREABLE_PASS=true" in red
    assert "DRIVE_BASE=/x/y" in red and "# comment kept" in red
    for key in ("ANTHROPIC_API_KEY", "gh_token", "SOME_SECRET", "DB_PASSWORD", "MY_CREDENTIALS"):
        assert any(re.fullmatch(rf"(export )?{key}=", ln) for ln in red), key


def test_excludes_and_never_reads_other_secrets(env, capsys):
    run(env, capsys, "--force")
    snap = env.mdir / snaps(env)[0]
    everything = "\n".join(files_in(snap))
    for banned in ("corpus-snapshot", "speaker-eval", ".bak", "backup", "corrupt", "plaud", "google",
                   "settings.json", "com.other", "Analyzed-backup"):
        assert banned not in everything, banned
    blob = "".join(p.read_text() for p in snap.rglob("*") if p.is_file())
    for banned in ("TOKEN", "CREDS", "PLAUD"):
        assert banned not in blob


def test_invalid_json_is_copied_and_flagged(env, capsys):
    (env.state / "speaker-memory.json").write_text("{not json")
    rc, out = run(env, capsys, "--force")
    snap = env.mdir / snaps(env)[0]
    assert (snap / "state" / "speaker-memory.json").read_text() == "{not json"
    m = json.loads((snap / "MANIFEST.json").read_text())
    bad = [f["path"] for f in m["files"] if f["json_ok"] is False]
    assert bad == ["state/speaker-memory.json"]
    assert ", 1 json invalid -> " in out


def test_stdout_never_carries_contents(env, capsys):
    rc, out = run(env, capsys, "--force")
    assert out.count("\n") == 1 and out.startswith("backup: ")
    for needle in (SECRET, "Alex Example", "global instructions", "SI-RCA"):
        assert needle not in out


def test_missing_sources_are_fine(env, capsys):
    for p in (env.manifest, env.cfg / ".env", env.cfg / "prog_order.json", env.claude / "CLAUDE.md"):
        p.unlink()
    rc, out = run(env, capsys, "--force")
    assert rc == 0 and "backup: " in out and "-> " in out


def test_machine_id_from_hostname_is_sanitized(env, capsys, monkeypatch):
    monkeypatch.delenv("BACKUP_MACHINE_ID")
    monkeypatch.setattr(bk.socket, "gethostname", lambda: "Brad's MacBook/Pro.local")
    run(env, capsys, "--force")
    assert [p.name for p in env.root.iterdir()] == ["Brad_s_MacBook_Pro"]


def test_writes_stay_inside_destination(env, capsys, monkeypatch):
    monkeypatch.setenv("BACKUP_MACHINE_ID", "../../escape")
    run(env, capsys, "--force")
    assert not (env.tmp / "escape").exists()
    assert [p.name for p in env.root.iterdir()] == ["_.._escape"]


# ----------------------------------------------------------------- unavailable / partials

def test_missing_drive_skips_with_exit_zero(env, capsys, monkeypatch):
    monkeypatch.setenv("BACKUP_DIR", str(env.tmp / "not-mounted" / "_state-backup"))
    rc, out = run(env, capsys, "--force")
    assert rc == 0
    assert out == "backup: skipped: backup dir unavailable\n"
    assert not (env.tmp / "not-mounted").exists()


def test_default_root_derives_from_drive_base(env, capsys, monkeypatch):
    monkeypatch.delenv("BACKUP_DIR")
    monkeypatch.setattr(bk.config, "_DRIVE_BASE", str(env.tmp / "drive"))
    run(env, capsys, "--force")
    assert snaps(env)


def test_stale_partial_is_removed_fresh_one_kept(env, capsys):
    env.mdir.mkdir(parents=True)
    stale = env.mdir / "20261201T000000Z.partial"
    fresh = env.mdir / "20261202T000000Z.partial"
    for p in (stale, fresh):
        p.mkdir()
        (p / "x").write_text("x")
    old = time.time() - 7200
    os.utime(stale, (old, old))
    run(env, capsys, "--force")
    assert not stale.exists() and fresh.exists()
    assert not [n for n in snaps(env) if n.endswith(".partial") and n != fresh.name]


def test_crash_mid_copy_leaves_only_partial(env, capsys, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(bk.shutil, "copy2", boom)
    rc, out = run(env, capsys, "--force")
    assert rc == 1 and out.startswith("backup: failed")
    assert all(n.endswith(".partial") for n in snaps(env))


# ----------------------------------------------------------------- throttle

def test_unchanged_skips_until_content_changes(env, capsys, monkeypatch):
    t = [NOW]
    monkeypatch.setattr(bk, "_utcnow", lambda: t[0])
    run(env, capsys, "--force")
    (first,) = snaps(env)
    t[0] += timedelta(hours=1)
    rc, out = run(env, capsys, "--min-interval-hours", "0")
    assert rc == 0 and out == f"backup: skipped: unchanged since {first}\n" and snaps(env) == [first]
    (env.state / "brief-state.json").write_text("[]")
    rc, out = run(env, capsys, "--min-interval-hours", "0")
    assert "-> " in out and len(snaps(env)) == 2


def test_too_soon_and_force(env, capsys):
    run(env, capsys, "--force")
    (env.state / "brief-state.json").write_text("[]")
    rc, out = run(env, capsys)
    assert rc == 0 and "too soon" in out and len(snaps(env)) == 1
    # --force bypasses the throttle; sleep-free: rewrite the snapshot's name 7h into the past.
    (old,) = snaps(env)
    older = (datetime.strptime(old, STAMP) - timedelta(hours=7)).strftime(STAMP)
    (env.mdir / old).rename(env.mdir / older)
    rc, out = run(env, capsys)
    assert "-> " in out and len(snaps(env)) == 2


def test_force_bypasses_throttle(env, capsys, monkeypatch):
    t = [NOW]
    monkeypatch.setattr(bk, "_utcnow", lambda: t[0])
    run(env, capsys, "--force")
    t[0] += timedelta(seconds=5)
    rc, out = run(env, capsys, "--force")
    assert len(snaps(env)) == 2


def test_dry_run_writes_nothing(env, capsys):
    rc, out = run(env, capsys, "--dry-run")
    assert rc == 0 and "dry-run" in out and "14 files" in out
    assert not env.root.exists()
    run(env, capsys, "--force")
    before = snaps(env)
    rc, out = run(env, capsys, "--dry-run", "--force")
    assert snaps(env) == before


# ----------------------------------------------------------------- retention

def mk(env, dt):
    d = env.mdir / dt.strftime(STAMP)
    d.mkdir(parents=True, exist_ok=True)
    (d / "MANIFEST.json").write_text(json.dumps({"version": 1, "files": []}))
    return d.name


def test_retention_keeps_24h_plus_newest_per_day(env):
    names = {}
    for key, dt in {
        "h1": NOW - timedelta(hours=1), "h5": NOW - timedelta(hours=5), "h23": NOW - timedelta(hours=23),
        "d2a": NOW - timedelta(days=2, hours=1), "d2b": NOW - timedelta(days=2, hours=5),
        "d3": NOW - timedelta(days=3), "d29": NOW - timedelta(days=29),
        "d31": NOW - timedelta(days=31), "d90": NOW - timedelta(days=90),
    }.items():
        names[key] = mk(env, dt)
    other = env.mdir / "not-a-snapshot"
    other.mkdir()
    (env.mdir / "notes.txt").write_text("keep")
    partial = env.mdir / "20200101T000000Z.partial"
    partial.mkdir()
    deleted = bk.apply_retention(env.mdir, NOW, keep_daily=30)
    assert sorted(deleted) == sorted([names["d2b"], names["d31"], names["d90"]])
    for k in ("h1", "h5", "h23", "d2a", "d3", "d29"):
        assert (env.mdir / names[k]).exists(), k
    assert other.exists() and (env.mdir / "notes.txt").exists() and partial.exists()


def test_keep_daily_option(env):
    a = mk(env, NOW - timedelta(days=2))
    b = mk(env, NOW - timedelta(days=5))
    assert bk.apply_retention(env.mdir, NOW, keep_daily=3) == [b]
    assert (env.mdir / a).exists()


def test_retention_runs_after_backup(env, capsys, monkeypatch):
    old = mk(env, datetime.now(timezone.utc) - timedelta(days=90))
    run(env, capsys, "--force", "--keep-daily", "30")
    assert old not in snaps(env) and len(snaps(env)) == 1


# ----------------------------------------------------------------- list

def test_list(env, capsys):
    run(env, capsys, "--force")
    other = env.root / "laptop-b" / "20261101T000000Z"
    other.mkdir(parents=True)
    (other / "MANIFEST.json").write_text(json.dumps({"files": [{"bytes": 7}, {"bytes": 5}]}))
    rc, out = run(env, capsys, "--list")
    assert rc == 0
    assert "laptop-a (this machine)" in out and "laptop-b" in out
    assert re.search(r"20261101T000000Z\s+2 files\s+12 bytes", out)
    assert "Alex Example" not in out


# ----------------------------------------------------------------- restore

def wipe(env):
    for d in (env.state, env.cfg, env.claude, env.launchd):
        for p in sorted(d.rglob("*"), reverse=True):
            p.unlink() if p.is_file() or p.is_symlink() else p.rmdir()
    env.manifest.unlink()


def test_restore_dry_run_reports_and_writes_nothing(env, capsys):
    run(env, capsys, "--force")
    (env.state / "brief-state.json").write_text("[]")           # differs
    (env.state / "speaker-queue.json").unlink()                 # missing
    rc, out = run(env, capsys, "--restore", "latest")
    assert rc == 0
    assert "exists (differs)  state/brief-state.json" in out
    assert "would restore  state/speaker-queue.json" in out
    assert "exists (identical)  state/alerts.json" in out
    assert not (env.state / "speaker-queue.json").exists()
    assert (env.state / "brief-state.json").read_text() == "[]"
    assert "Alex Example" not in out


def test_restore_apply_skips_existing_unless_forced(env, capsys):
    run(env, capsys, "--force")
    (env.state / "brief-state.json").write_text("[]")
    (env.state / "speaker-queue.json").unlink()
    rc, out = run(env, capsys, "--restore", "latest", "--apply")
    assert rc == 0
    assert (env.state / "speaker-queue.json").read_text() == '{"version": 1, "items": []}'
    assert (env.state / "brief-state.json").read_text() == "[]"
    rc, out = run(env, capsys, "--restore", "latest", "--apply", "--force-overwrite")
    assert "Alex Example" in (env.state / "brief-state.json").read_text()
    pre = list(env.state.glob("brief-state.json.pre-restore-*"))
    assert len(pre) == 1 and pre[0].read_text() == "[]"


def test_round_trip(env, capsys):
    run(env, capsys, "--force")
    before = {p: p.read_bytes() for p in (
        env.state / "brief-state.json", env.state / "speaker-queue.json", env.state / "alerts.json",
        env.manifest, env.cfg / "prog_order.json", env.claude / "CLAUDE.md",
        env.claude / "commands" / "morning-brief.md",
        env.launchd / "com.bradgross.morning-brief.plist",
    )}
    wipe(env)
    rc, out = run(env, capsys, "--restore", "latest", "--apply")
    assert rc == 0
    for p, data in before.items():
        assert p.read_bytes() == data, p
    ta = plistlib.loads((env.launchd / "com.bradgross.transcript-analyzer.plist").read_bytes())
    assert ta["EnvironmentVariables"]["ANTHROPIC_API_KEY"] == "" and ta["EnvironmentVariables"]["PATH"] == "/usr/bin"
    assert (env.launchd / "com.bradgross.old-job.plist.disabled").exists()
    # The env is never restored over .env.
    assert not (env.cfg / ".env").exists()
    restored = (env.cfg / ".env.restored").read_text()
    assert "SHAREABLE_PASS=true" in restored and SECRET not in restored
    assert "ANTHROPIC_API_KEY=" in restored
    assert ".env.restored" in out and "secrets" in out.lower()
    # Idempotent: a second apply changes nothing.
    rc, out2 = run(env, capsys, "--restore", "latest", "--apply")
    assert "would restore" not in out2 and "restored  " not in out2


def test_restore_named_snapshot_and_machine(env, capsys, monkeypatch):
    run(env, capsys, "--force")
    (name,) = snaps(env)
    monkeypatch.setenv("BACKUP_MACHINE_ID", "laptop-b")
    (env.state / "alerts.json").unlink()
    rc, out = run(env, capsys, "--restore", name)
    assert rc == 2 and "not found" in out + ""   # laptop-b has no such snapshot
    rc, out = run(env, capsys, "--restore", name, "--machine", "laptop-a", "--apply")
    assert rc == 0 and (env.state / "alerts.json").exists()


def test_restore_rejects_bad_names(env, capsys):
    run(env, capsys, "--force")
    for bad in ("../x", "nope", "/etc"):
        rc, _ = run(env, capsys, "--restore", bad)
        assert rc == 2


@pytest.mark.parametrize("evil", ["../evil.json", "/abs/evil.json", "state/../../evil.json", "bogus/x.json", "state\\..\\x"])
def test_restore_refuses_traversal(env, capsys, evil):
    run(env, capsys, "--force")
    snap = env.mdir / snaps(env)[0]
    m = json.loads((snap / "MANIFEST.json").read_text())
    m["files"].append({"path": evil, "bytes": 1, "sha256": "0" * 64, "json_ok": True})
    (snap / "MANIFEST.json").write_text(json.dumps(m))
    (env.state / "alerts.json").unlink()
    rc, out = run(env, capsys, "--restore", "latest", "--apply")
    assert rc == 2 and "refus" in out.lower()
    assert not (env.state / "alerts.json").exists()          # nothing was applied
    assert not (env.tmp / "evil.json").exists() and not Path("/abs/evil.json").exists()


def test_restore_skips_tampered_file(env, capsys):
    run(env, capsys, "--force")
    snap = env.mdir / snaps(env)[0]
    (snap / "state" / "alerts.json").write_text("tampered")
    (env.state / "alerts.json").unlink()
    rc, out = run(env, capsys, "--restore", "latest", "--apply")
    assert not (env.state / "alerts.json").exists()
    assert "checksum mismatch  state/alerts.json" in out and rc == 1


def test_unavailable_dir_for_list_and_restore_is_an_error(env, capsys, monkeypatch):
    monkeypatch.setenv("BACKUP_DIR", str(env.tmp / "gone" / "_state-backup"))
    assert run(env, capsys, "--list")[0] == 1
    assert run(env, capsys, "--restore", "latest")[0] == 1


# ----------------------------------------------------------------- UI helpers

def test_describe_last_backup(env, capsys):
    assert "none yet" in bk.describe_last_backup(NOW)
    run(env, capsys, "--force")
    (name,) = snaps(env)
    when = datetime.strptime(name, STAMP).replace(tzinfo=timezone.utc)
    msg = bk.describe_last_backup(when + timedelta(hours=3, minutes=5))
    assert msg == f"Last backup: 3h ago ({name})"
    assert "just now" in bk.describe_last_backup(when + timedelta(seconds=20))
    assert "2d ago" in bk.describe_last_backup(when + timedelta(days=2, hours=1))


def test_describe_last_backup_unavailable(env, monkeypatch):
    monkeypatch.setenv("BACKUP_DIR", str(env.tmp / "gone" / "_state-backup"))
    assert "unavailable" in bk.describe_last_backup(NOW)


# ----------------------------------------------------------------- hardened env redaction

@pytest.mark.parametrize("line,expected", [
    ("export ANTHROPIC_API_KEY=sk-1", "export ANTHROPIC_API_KEY="),
    ('"MY_API_KEY"=sk-1', '"MY_API_KEY"='),
    ("'my-api-key' = sk-1", "'my-api-key'="),
    ("my-auth.header=abc", "my-auth.header="),
    ("api.key=abc", "api.key="),
    ("SHARED_FOLDER_URL=https://x/y?z=1", "SHARED_FOLDER_URL="),
    ('PLAUD_HEADERS={"a": "b"}', "PLAUD_HEADERS="),
    ("GH_PRIVATE=1", "GH_PRIVATE="),
    ("BASIC_AUTH=u:p", "BASIC_AUTH="),
    ("DB_PASSWD=x", "DB_PASSWD="),
    ("SOME_KEY=abc", "SOME_KEY="),
    ("  # export OLD_TOKEN=abc", "  # export OLD_TOKEN="),
    ("##SECRET_X=abc", "##SECRET_X="),
    ("# old: ...API_KEY=sk-abc", "# old: ...API_KEY="),
    ("# note: AUTH_HEADER: Bearer xyz", "# note: AUTH_HEADER:"),
    ("# see https://x/y?token=abc", "# see https://x/y?token="),
])
def test_redact_env_blanks(line, expected):
    assert bk.redact_env(line + "\n") == expected + "\n"


@pytest.mark.parametrize("line", [
    "DEFAULT_PROMPT_KEY=DAILY", "default_prompt_key=DAILY", "SHAREABLE_PASS=true", "DRIVE_BASE=/x/y",
    "CLAUDE_BIN=/opt/claude", "MODEL_EXEC=claude-opus-4-8", "MODEL_OVERRIDE=x", "SELF_NAME=Brad Gross",
    "BACKEND=claude-cli", "EFFORT=high", "PLAUD_ENABLED=true", "# DRIVE_BASE=/x/y", "# a plain comment",
    "# note: nothing secret here", "",
])
def test_redact_env_keeps(line):
    assert bk.redact_env(line + "\n") == line + "\n"


def test_redact_env_multiline_quoted_values_are_dropped():
    text = ('A=1\nAPI_KEY="line1\nline2 secret\nline3 end"\nB=2\n'
            "TOKEN='x\ny'\nC=3\n"
            'ESC_SECRET="a\\"b\nc"\nD=4\n'
            'ONE_LINE_KEY="abc"\nE=5\n')
    assert bk.redact_env(text) == "A=1\nAPI_KEY=\nB=2\nTOKEN=\nC=3\nESC_SECRET=\nD=4\nONE_LINE_KEY=\nE=5\n"


def test_redact_env_preserves_missing_trailing_newline():
    assert bk.redact_env("A=1\nX_TOKEN=s") == "A=1\nX_TOKEN="


def test_env_with_bom_is_read_and_redacted(env, capsys):
    (env.cfg / ".env").write_bytes(b"\xef\xbb\xbfANTHROPIC_API_KEY=" + SECRET.encode() + b"\nDRIVE_BASE=/x\n")
    rc, out = run(env, capsys, "--force")
    red = (env.mdir / snaps(env)[0] / "config" / "env.redacted").read_bytes()
    assert rc == 0 and SECRET.encode() not in red and "unreadable" not in out
    assert red == b"ANTHROPIC_API_KEY=\nDRIVE_BASE=/x\n"


# ----------------------------------------------------------------- plists

def test_plist_env_values_are_blanked_and_others_kept(env, capsys):
    run(env, capsys, "--force")
    snap = env.mdir / snaps(env)[0]
    for name in ("com.bradgross.transcript-analyzer.plist", "com.bradgross.old-job.plist.disabled"):
        assert SECRET not in (snap / "launchd" / name).read_text()
    ta = plistlib.loads((snap / "launchd" / "com.bradgross.transcript-analyzer.plist").read_bytes())
    assert ta["Label"] and ta["ProgramArguments"] == ["/bin/true"]
    assert ta["EnvironmentVariables"] == {"PATH": "/usr/bin", "CLAUDE_BIN": "/x/claude", "ANTHROPIC_API_KEY": "",
                                          "SHARED_FOLDER_URL": "", "MODEL_EXEC": "claude-opus-4-8"}
    old = plistlib.loads((snap / "launchd" / "com.bradgross.old-job.plist.disabled").read_bytes())
    assert old["EnvironmentVariables"] == {"GH_SECRET": "", "PATH": "/bin"}


def test_plist_without_secrets_is_copied_verbatim(env, capsys):
    run(env, capsys, "--force")
    src = env.launchd / "com.bradgross.morning-brief.plist"
    assert (env.mdir / snaps(env)[0] / "launchd" / src.name).read_bytes() == src.read_bytes()


def test_unparseable_plist_is_not_copied_and_is_counted(env, capsys):
    (env.launchd / "com.bradgross.broken.plist").write_text(f"<plist>{SECRET}")
    (env.launchd / "com.bradgross.broken2.plist.disabled").write_bytes(b"\xff\x00garbage " + SECRET.encode())
    rc, out = run(env, capsys, "--force")
    snap = env.mdir / snaps(env)[0]
    assert rc == 0 and ", 2 unreadable -> " in out
    assert not list((snap / "launchd").glob("*broken*"))
    for p in snap.rglob("*"):
        if p.is_file():
            assert SECRET.encode() not in p.read_bytes(), p


# ----------------------------------------------------------------- restore targets / review group

@pytest.mark.parametrize("evil", [
    "launchd/com.evil.plist", "launchd/com.bradgross.x.sh", "launchd/com.bradgross.x.plist.disabled.bak",
    "claude/settings.json", "claude/commands/sub/x.md", "claude/commands/x.sh", "claude/other.md",
])
def test_restore_refuses_unexpected_targets(env, capsys, evil):
    run(env, capsys, "--force")
    snap = env.mdir / snaps(env)[0]
    m = json.loads((snap / "MANIFEST.json").read_text())
    m["files"].append({"path": evil, "bytes": 1, "sha256": "0" * 64, "json_ok": None})
    (snap / "MANIFEST.json").write_text(json.dumps(m))
    (env.state / "alerts.json").unlink()
    rc, out = run(env, capsys, "--restore", "latest", "--apply")
    assert rc == 2 and "refus" in out.lower() and not (env.state / "alerts.json").exists()


def test_restore_dry_run_groups_launchd_and_claude_for_review(env, capsys):
    run(env, capsys, "--force")
    wipe(env)
    rc, out = run(env, capsys, "--restore", "latest")
    assert rc == 0
    head = out.index("review before apply")
    assert out.index("would restore  state/brief-state.json") < head
    assert out.index("would restore  manifest/.processed.json") < head
    for rel in ("claude/CLAUDE.md", "claude/commands/morning-brief.md",
                "launchd/com.bradgross.transcript-analyzer.plist", "launchd/com.bradgross.old-job.plist.disabled"):
        assert out.index(f"would restore  {rel}") > head, rel
    assert out.rindex("restore 2026") > out.index("would restore  launchd/")
    assert not (env.launchd / "com.bradgross.morning-brief.plist").exists()


# ----------------------------------------------------------------- concurrent runners

def test_two_runners_in_the_same_second_do_not_collide(env, monkeypatch):
    monkeypatch.setattr(bk, "_utcnow", lambda: NOW)
    real_copy, results, fired = bk.shutil.copy2, [], []

    def reentrant(src, dst, *a, **k):
        if not fired:
            fired.append(1)
            results.append(bk.run_backup(force=True))   # a second runner starts mid-copy
        return real_copy(src, dst, *a, **k)
    monkeypatch.setattr(bk.shutil, "copy2", reentrant)
    results.append(bk.run_backup(force=True))
    assert [r.status for r in results] == ["ok", "ok"], results
    names = snaps(env)
    assert len(names) == 2 and not any(n.endswith(".partial") for n in names)
    assert results[0].snapshot != results[1].snapshot
    for n in names:
        assert (env.mdir / n / "MANIFEST.json").is_file()


def test_partial_name_is_unique_per_runner(env, monkeypatch):
    monkeypatch.setattr(bk, "_utcnow", lambda: NOW)
    seen = []
    real_rename = bk.os.rename
    monkeypatch.setattr(bk.os, "rename", lambda a, b: (seen.append(Path(a).name), real_rename(a, b))[1])
    bk.run_backup(force=True)
    assert len(seen) == 1 and seen[0].endswith(".partial")
    assert seen[0] != NOW.strftime(STAMP) + ".partial" and str(os.getpid()) in seen[0]


def test_fresh_foreign_partial_is_left_alone_stale_removed(env, capsys):
    env.mdir.mkdir(parents=True)
    stale = env.mdir / f"20261201T000000Z.{os.getpid()}-0.partial"
    fresh = env.mdir / "20261202T000000Z.99999-0.partial"
    for p in (stale, fresh):
        p.mkdir()
        (p / "x").write_text("x")
    old = time.time() - 7200
    os.utime(stale, (old, old))
    run(env, capsys, "--force")
    assert not stale.exists() and (fresh / "x").exists()


# ----------------------------------------------------------------- bad snapshot dirs

def test_bad_and_future_snapshot_dirs_cannot_wedge_backup(env, capsys):
    env.mdir.mkdir(parents=True)
    bad, future = env.mdir / "20261345T000000Z", env.mdir / "20991231T000000Z"
    for d in (bad, future):
        d.mkdir()
        (d / "MANIFEST.json").write_text('{"version": 1, "files": []}')
    rc, out = run(env, capsys)                       # not forced: must not say "too soon" off the future dir
    assert rc == 0 and "-> " in out and "failed" not in out
    rc, out = run(env, capsys)
    assert rc == 0 and "failed" not in out and "2099" not in out
    real = [n for n in snaps(env) if n not in (bad.name, future.name)]
    assert len(real) == 1 and bad.is_dir() and future.is_dir()
    assert bk.describe_last_backup().endswith(f"({real[0]})")
    rc, out = run(env, capsys, "--restore", "latest")
    assert rc == 0 and f"restore {real[0]}:" in out


def test_retention_never_touches_bad_or_future_dirs(env):
    kept = mk(env, NOW - timedelta(hours=1))
    bad, future = env.mdir / "20261345T000000Z", env.mdir / "20991231T000000Z"
    for d in (bad, future):
        d.mkdir()
    assert bk.apply_retention(env.mdir, NOW, keep_daily=1) == []
    assert bad.is_dir() and future.is_dir() and (env.mdir / kept).is_dir()
    assert bk._snapshots(env.mdir, NOW) == [kept]


def test_snapshot_up_to_an_hour_ahead_is_tolerated(env):
    near = mk(env, NOW + timedelta(minutes=30))
    far = mk(env, NOW + timedelta(hours=2))
    assert bk._snapshots(env.mdir, NOW) == [near] and far not in bk._snapshots(env.mdir, NOW)


# ----------------------------------------------------------------- cheap, safe "last backup"

def test_describe_last_backup_does_not_stat_every_snapshot(env, monkeypatch):
    for i in range(40):
        mk(env, NOW - timedelta(days=i))
    calls = []
    for meth in ("is_dir", "is_symlink", "stat"):
        orig = getattr(Path, meth)
        monkeypatch.setattr(Path, meth, lambda self, _o=orig, _m=meth, **k: (calls.append(_m), _o(self, **k))[1])
    assert "Last backup: " in bk.describe_last_backup(NOW)
    assert len(calls) <= 2, calls


def test_describe_last_backup_failure_is_unknown(env, monkeypatch):
    def boom(*a, **k):
        raise PermissionError("nope")
    monkeypatch.setattr(bk, "_snapshots", boom)
    assert bk.describe_last_backup(NOW) == "Last backup: unknown"
