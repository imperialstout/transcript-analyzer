#!/usr/bin/env python3
"""One-way snapshots of the machine-local state that exists nowhere else (card R1).

    python bin/backup_state.py [--force] [--dry-run] [--keep-daily N] [--min-interval-hours H]
    python bin/backup_state.py --list
    python bin/backup_state.py --restore NAME|latest [--machine M] [--apply] [--force-overwrite]

Snapshots land in <BACKUP_DIR or $DRIVE_BASE/_state-backup>/<machine>/<YYYYMMDDTHHMMSSZ>/:
state/ (the *.json files in STATE_DIR), manifest/.processed.json, config/ (prog_order.json and
env.redacted: the .env with secret values blanked), claude/ (~/.claude commands + CLAUDE.md) and
launchd/ (com.bradgross.* plists and .plist.disabled, env values blanked). Never read: ~/.plaud, google-*.json, or anything else.

Backups are write-only: nothing reads them back except --restore, which never overwrites
without --force-overwrite and never writes over .env. A missing Drive mount is a skip (exit 0),
so a scheduled caller is never failed by it. Output carries counts only.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import plistlib
import re
import shutil
import socket
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import NamedTuple

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from analyzer import config, paths  # noqa: E402
from analyzer.config import CONFIG  # noqa: E402

# Machine-local sources/targets. Module-level so tests can point them at tmp dirs.
CONFIG_DIR = Path("~/.config/transcript-analyzer").expanduser()
CLAUDE_DIR = Path("~/.claude").expanduser()
LAUNCHD_DIR = Path("~/Library/LaunchAgents").expanduser()

VERSION = 1
_SNAP_RE = re.compile(r"^\d{8}T\d{6}Z$")
_PARTIAL_RE = re.compile(r"^\d{8}T\d{6}Z(?:\.\d+-\d+)?\.partial$")
_STAMP = "%Y%m%dT%H%M%SZ"
_PARTIAL_MAX_AGE_S = 600  # a fresher .partial may belong to a concurrent run
_STATE_EXCLUDE = ("corpus-snapshot-*", "speaker-eval-*", "*.bak*", "*backup*", "*.corrupt-*")
_FUTURE_SLACK = timedelta(hours=1)
# Case-insensitive substrings of a key name (`-` and `.` read as `_`). Over-blanking is safe;
# under-blanking leaks. *_KEY is covered separately so *_PROMPT_KEY (a prompt id) survives.
_SECRET_WORDS = ("API_KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "HEADERS",
                 "PRIVATE", "AUTH", "URL")
_KEY_CHARS = r"[A-Za-z_][A-Za-z0-9_.\-]*"
# prefix (indent, comment marks, export), optional quote, key, same quote, `=`
_ENV_LINE = re.compile(rf"^(\s*(?:#+\s*)?(?:export\s+)?)([\"']?)({_KEY_CHARS})\2\s*=")
_COMMENT_KEY = re.compile(rf"({_KEY_CHARS})\s*[=:]")
_LAUNCHD_GLOBS = ("com.bradgross.*.plist", "com.bradgross.*.plist.disabled")
_LAUNCHD_TARGET = re.compile(r"^com\.bradgross\.[A-Za-z0-9._-]+\.plist(?:\.disabled)?$")
_REVIEW_HEADS = ("launchd", "claude")
_ENV_RESTORED = ".env.restored"


class Refused(Exception):
    pass


class Result(NamedTuple):
    status: str  # ok | skipped | unavailable | dry-run
    message: str
    snapshot: str = ""


class _Item(NamedTuple):
    rel: str
    src: Path | None = None
    data: bytes | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------ destination

def machine_id() -> str:
    raw = os.environ.get("BACKUP_MACHINE_ID") or socket.gethostname().split(".")[0]
    return re.sub(r"[^A-Za-z0-9._-]", "_", raw).lstrip(".") or "machine"


def backup_root() -> Path:
    env = os.environ.get("BACKUP_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    return Path(config._DRIVE_BASE).expanduser() / "_state-backup"


def _available(root: Path) -> bool:
    return root.parent.is_dir()


def _snapshots(machine_dir: Path, now: datetime | None = None) -> list[str]:
    """Valid snapshot dir names, ascending. One scandir pass (d_type, no per-entry stat: this
    may be a Drive mount). Names that match the pattern but are not real timestamps, or are
    more than an hour ahead of `now`, are ignored so a stray dir can't wedge the backup."""
    now = now or _utcnow()
    names = []
    try:
        with os.scandir(machine_dir) as it:
            for e in it:
                if not _SNAP_RE.match(e.name):
                    continue
                try:
                    if not e.is_dir(follow_symlinks=False) or _when(e.name) - now > _FUTURE_SLACK:
                        continue
                except (OSError, ValueError):
                    continue
                names.append(e.name)
    except OSError:
        return []
    return sorted(names)


def _when(name: str) -> datetime:
    return datetime.strptime(name, _STAMP).replace(tzinfo=timezone.utc)


def _is_secret_key(name: str) -> bool:
    u = re.sub(r"[-.]", "_", name).upper()
    if any(w in u for w in _SECRET_WORDS):
        return True
    return u.endswith("_KEY") and not u.endswith("_PROMPT_KEY")


# ------------------------------------------------------------------ collection

def _closes(text: str, quote: str) -> bool:
    i = 0
    while i < len(text):
        if quote == '"' and text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            return True
        i += 1
    return False


def redact_env(text: str) -> str:
    """Blank the value of every secret-named key, commented-out ones included. A blanked value
    that opens a quote not closed on its line also drops the continuation lines. Comment lines
    lose everything after any secret-named `KEY=` / `KEY:` (so `# old: ...API_KEY=sk-...` is safe)."""
    out = []
    open_quote = ""
    for line in text.splitlines():
        if open_quote:
            if _closes(line, open_quote):
                open_quote = ""
            continue
        m = _ENV_LINE.match(line)
        if m and _is_secret_key(m.group(3)):
            quote = m.group(2)
            out.append(f"{m.group(1)}{quote}{m.group(3)}{quote}=")
            rest = line[m.end():].lstrip()
            if rest[:1] in ("'", '"') and not _closes(rest[1:], rest[0]):
                open_quote = rest[0]
            continue
        if line.lstrip().startswith("#"):
            for c in _COMMENT_KEY.finditer(line):
                if _is_secret_key(c.group(1)):
                    line = line[:c.end()]
                    break
        out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def redact_plist(data: bytes) -> bytes:
    """Blank secret-named EnvironmentVariables values. Raises on anything that isn't a plist.
    Unchanged plists are returned byte-for-byte."""
    plist = plistlib.loads(data)
    env_vars = plist.get("EnvironmentVariables") if isinstance(plist, dict) else None
    changed = False
    if isinstance(env_vars, dict):
        for k, v in env_vars.items():
            if _is_secret_key(str(k)) and v != "":
                env_vars[k] = ""
                changed = True
    return plistlib.dumps(plist, fmt=plistlib.FMT_XML, sort_keys=False) if changed else data


def _collect() -> tuple[list[_Item], int]:
    """Everything to back up. The int counts sources that could not be read."""
    items: list[_Item] = []
    unreadable = 0

    def add(rel: str, src: Path):
        if src.is_file():
            items.append(_Item(rel, src=src))

    sd = paths.state_dir()
    try:
        for p in sorted(sd.iterdir()):
            n = p.name.lower()
            if p.is_file() and n.endswith(".json") and not any(fnmatch.fnmatch(n, g) for g in _STATE_EXCLUDE):
                items.append(_Item(f"state/{p.name}", src=p))
    except OSError:
        pass
    add("manifest/.processed.json", Path(CONFIG.manifest_path))
    add("config/prog_order.json", CONFIG_DIR / "prog_order.json")
    env_file = CONFIG_DIR / ".env"
    if env_file.is_file():
        try:
            data = redact_env(env_file.read_text(encoding="utf-8-sig")).encode("utf-8")
            items.append(_Item("config/env.redacted", data=data))
        except (OSError, UnicodeDecodeError):
            unreadable += 1
    add("claude/CLAUDE.md", CLAUDE_DIR / "CLAUDE.md")
    try:
        for p in sorted((CLAUDE_DIR / "commands").glob("*.md")):
            add(f"claude/commands/{p.name}", p)
    except OSError:
        pass
    try:
        launchd = sorted({p for g in _LAUNCHD_GLOBS for p in LAUNCHD_DIR.glob(g)})
    except OSError:
        launchd = []
    for p in launchd:
        if not p.is_file():
            continue
        try:
            items.append(_Item(f"launchd/{p.name}", data=redact_plist(p.read_bytes())))
        except Exception:  # unreadable or not a plist: never copy it verbatim
            unreadable += 1
    return items, unreadable


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_ok(rel: str, data: bytes):
    if not rel.endswith(".json"):
        return None
    try:
        json.loads(data.decode("utf-8"))
        return True
    except (ValueError, UnicodeDecodeError):
        return False


def _hash_sources(items: list[_Item]) -> tuple[dict[str, str], int]:
    hashes: dict[str, str] = {}
    bad = 0
    for it in items:
        try:
            hashes[it.rel] = _sha(it.data if it.data is not None else it.src.read_bytes())
        except OSError:
            bad += 1
    return hashes, bad


def _read_manifest(snap: Path) -> dict | None:
    try:
        m = json.loads((snap / "MANIFEST.json").read_text(encoding="utf-8"))
        return m if isinstance(m, dict) else None
    except (OSError, ValueError):
        return None


# ------------------------------------------------------------------ retention

def apply_retention(machine_dir: Path, now: datetime, keep_daily: int = 30) -> list[str]:
    """Keep the last 24h plus the newest snapshot of each of the last `keep_daily` UTC days."""
    names = _snapshots(machine_dir, now)
    keep: set[str] = set()
    newest_of_day: dict = {}
    first_day = now.date() - timedelta(days=max(keep_daily, 0) - 1)
    for n in names:  # ascending, so the last one per day wins
        dt = _when(n)
        if now - dt <= timedelta(hours=24):
            keep.add(n)
        if dt.date() >= first_day:
            newest_of_day[dt.date()] = n
    keep.update(newest_of_day.values())
    deleted = []
    for n in names:
        if n not in keep:
            try:
                shutil.rmtree(machine_dir / n)
                deleted.append(n)
            except OSError:
                pass
    return deleted


def _clean_partials(machine_dir: Path) -> None:
    try:
        for p in machine_dir.iterdir():
            if _PARTIAL_RE.match(p.name) and p.is_dir() and not p.is_symlink() \
                    and time.time() - p.stat().st_mtime > _PARTIAL_MAX_AGE_S:
                shutil.rmtree(p, ignore_errors=True)
    except OSError:
        pass


# ------------------------------------------------------------------ backup

def _age(delta: timedelta) -> str:
    s = delta.total_seconds()
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)}m ago"
    if s < 48 * 3600:
        return f"{int(s // 3600)}h ago"
    return f"{int(s // 86400)}d ago"


def run_backup(*, force: bool = False, dry_run: bool = False, keep_daily: int = 30,
               min_interval_hours: float = 6.0) -> Result:
    root = backup_root()
    if not _available(root):
        return Result("unavailable", "backup: skipped: backup dir unavailable")
    machine_dir = root / machine_id()
    now = _utcnow()

    if not dry_run:
        root.mkdir(exist_ok=True)
        machine_dir.mkdir(exist_ok=True)
        _clean_partials(machine_dir)

    latest = (_snapshots(machine_dir, now) or [""])[-1]
    if latest and not force and now - _when(latest) < timedelta(hours=min_interval_hours):
        return Result("skipped", f"backup: skipped: too soon (latest {latest} is {_age(now - _when(latest))})")

    items, unreadable = _collect()
    hashes, bad = _hash_sources(items)
    unreadable += bad
    items = [i for i in items if i.rel in hashes]
    if not items:
        return Result("skipped", "backup: skipped: nothing to back up")

    if latest and not force:
        prev = _read_manifest(machine_dir / latest)
        if prev and isinstance(prev.get("files"), list):
            try:
                if {f["path"]: f["sha256"] for f in prev["files"]} == hashes:
                    return Result("skipped", f"backup: skipped: unchanged since {latest}")
            except (KeyError, TypeError):
                pass

    stamp = now
    while (machine_dir / stamp.strftime(_STAMP)).exists():
        stamp += timedelta(seconds=1)
    name = stamp.strftime(_STAMP)

    if dry_run:
        return Result("dry-run", f"backup: dry-run: {len(items)} files would be written -> {name}", name)

    n = 0
    while True:  # mkdir (no exist_ok) claims the name, so concurrent runners never share a partial
        partial = machine_dir / f"{name}.{os.getpid()}-{n}.partial"
        try:
            partial.mkdir()
            break
        except FileExistsError:
            n += 1
    files = []
    for it in items:
        dest = partial / it.rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if it.data is not None:
            dest.write_bytes(it.data)
        else:
            shutil.copy2(it.src, dest)
        data = dest.read_bytes()
        files.append({"path": it.rel, "bytes": len(data), "sha256": _sha(data), "json_ok": _json_ok(it.rel, data)})
    (partial / "MANIFEST.json").write_text(json.dumps({
        "version": VERSION, "machine": machine_id(), "created_at": now.isoformat(), "files": files,
    }, indent=1), encoding="utf-8")
    while True:  # another runner may have taken this second between the check above and now
        try:
            if (machine_dir / name).exists():
                raise FileExistsError(name)
            os.rename(partial, machine_dir / name)
            break
        except OSError:
            if not (machine_dir / name).exists():
                raise
            stamp += timedelta(seconds=1)
            name = stamp.strftime(_STAMP)

    try:
        apply_retention(machine_dir, now, keep_daily)
    except Exception:
        pass
    invalid = sum(1 for f in files if f["json_ok"] is False)
    extra = f", {unreadable} unreadable" if unreadable else ""
    return Result("ok", f"backup: {len(files)} files, {sum(f['bytes'] for f in files)} bytes, "
                        f"{invalid} json invalid{extra} -> {name}", name)


def describe_last_backup(now: datetime | None = None) -> str:
    """One read-only line for the UI settings page."""
    try:
        root = backup_root()
        if not _available(root):
            return "Last backup: unavailable (backup dir not mounted)"
        now = now or _utcnow()
        names = _snapshots(root / machine_id(), now)
        if not names:
            return "Last backup: none yet"
        return f"Last backup: {_age(now - _when(names[-1]))} ({names[-1]})"
    except Exception:
        return "Last backup: unknown"


# ------------------------------------------------------------------ list / restore

def list_snapshots() -> list[str]:
    root = backup_root()
    if not _available(root) or not root.is_dir():
        return ["backup: backup dir unavailable"] if not _available(root) else ["backup: no snapshots"]
    me = machine_id()
    lines = []
    machines = sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
    for m in sorted(machines, key=lambda x: (x != me, x)):
        lines.append(f"{m}{' (this machine)' if m == me else ''}")
        for n in _snapshots(root / m):
            man = _read_manifest(root / m / n)
            if man and isinstance(man.get("files"), list):
                try:
                    lines.append(f"  {n}  {len(man['files'])} files  {sum(int(f['bytes']) for f in man['files'])} bytes")
                    continue
                except (KeyError, TypeError, ValueError):
                    pass
            lines.append(f"  {n}  ? files  ? bytes")
    return lines or ["backup: no snapshots"]


def _target(rel: str) -> Path:
    """Map a manifest path to its restore target; refuse anything unexpected."""
    if not isinstance(rel, str) or not rel or "\\" in rel or "\x00" in rel or rel.startswith("/"):
        raise Refused
    parts = PurePosixPath(rel).parts
    if any(p in ("..", ".", "") for p in parts) or len(parts) < 2:
        raise Refused
    head, tail = parts[0], parts[1:]
    if head == "state" and len(tail) == 1:
        return paths.state_dir() / tail[0]
    if rel == "manifest/.processed.json":
        return Path(CONFIG.manifest_path)
    if rel == "config/prog_order.json":
        return CONFIG_DIR / "prog_order.json"
    if rel == "config/env.redacted":
        return CONFIG_DIR / _ENV_RESTORED
    if rel == "claude/CLAUDE.md":
        return CLAUDE_DIR / "CLAUDE.md"
    if head == "claude" and len(tail) == 2 and tail[0] == "commands" and re.fullmatch(r"[^/]+\.md", tail[1]):
        return CLAUDE_DIR / "commands" / tail[1]
    if head == "launchd" and len(tail) == 1 and _LAUNCHD_TARGET.match(tail[0]):
        return LAUNCHD_DIR / tail[0]
    raise Refused


def restore(name: str, machine: str | None, apply: bool, force_overwrite: bool, out) -> int:
    root = backup_root()
    if not _available(root) or not root.is_dir():
        out("restore: backup dir unavailable")
        return 1
    machine = machine or machine_id()
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", machine):
        out("restore: invalid machine name")
        return 2
    mdir = root / machine
    if name == "latest":
        names = _snapshots(mdir)
        if not names:
            out(f"restore: snapshot not found (no snapshots for {machine})")
            return 2
        name = names[-1]
    elif not _SNAP_RE.match(name) or name not in _snapshots(mdir):
        out("restore: snapshot not found")
        return 2
    snap = mdir / name
    man = _read_manifest(snap)
    if not man or not isinstance(man.get("files"), list):
        out("restore: snapshot MANIFEST unreadable")
        return 2

    plan = []
    try:
        for f in man["files"]:
            plan.append((f["path"], _target(f["path"]), f["sha256"]))
    except (Refused, KeyError, TypeError):
        out("restore: refusing: manifest contains an unsafe or unknown path; nothing was changed")
        return 2

    stamp = _utcnow().strftime(_STAMP)
    counts = {"restore": 0, "identical": 0, "differs": 0, "error": 0}
    wrote_env = False
    review: list[str] = []
    for rel, target, sha in plan:
        # launchd/ and claude/ restore executable config and instructions: a dry run lists them
        # apart so they get a deliberate look before --apply.
        say = review.append if (not apply and rel.split("/")[0] in _REVIEW_HEADS) else out
        src = snap / rel
        try:
            if not src.is_file() or snap.resolve() not in src.resolve().parents:
                raise OSError
            data = src.read_bytes()
        except OSError:
            say(f"missing in snapshot  {rel}")
            counts["error"] += 1
            continue
        if _sha(data) != sha:
            say(f"checksum mismatch  {rel}")
            counts["error"] += 1
            continue
        exists = target.exists()
        if exists:
            try:
                same = _sha(target.read_bytes()) == sha
            except OSError:
                same = False
            if same:
                say(f"exists (identical)  {rel}")
                counts["identical"] += 1
                continue
            if not force_overwrite:
                say(f"exists (differs)  {rel}")
                counts["differs"] += 1
                continue
        if not apply:
            say(f"would restore  {rel}" + (" (overwrite, old kept)" if exists else ""))
            counts["restore"] += 1
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if exists:
            os.replace(target, target.with_name(f"{target.name}.pre-restore-{stamp}"))
        tmp = target.with_name(target.name + ".restore-tmp")
        shutil.copy2(src, tmp)
        os.replace(tmp, target)
        say(f"{'replaced' if exists else 'restored'}  {rel}")
        counts["restore"] += 1
        wrote_env = wrote_env or rel == "config/env.redacted"
    if review:
        out("review before apply (launchd/ and claude/ are restorable with --apply):")
        for line in review:
            out(f"  {line}")
    verb = "restored" if apply else "would restore"
    out(f"restore {name}: {counts['restore']} {verb}, {counts['identical']} identical, "
        f"{counts['differs']} differ (skipped), {counts['error']} errors")
    if wrote_env:
        out(f"restore: wrote {CONFIG_DIR / _ENV_RESTORED}: secrets were blanked in the backup; "
            "fill in the API keys and tokens, then move it to .env")
    if not apply:
        out("restore: dry run; add --apply to write")
    return 1 if counts["error"] else 0


# ------------------------------------------------------------------ CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="backup_state.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--force", action="store_true", help="ignore the throttle")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--keep-daily", type=int, default=30, metavar="N")
    ap.add_argument("--min-interval-hours", type=float, default=6.0, metavar="H")
    ap.add_argument("--list", action="store_true", help="list snapshots for every machine")
    ap.add_argument("--restore", metavar="NAME", help="snapshot name or 'latest' (dry run unless --apply)")
    ap.add_argument("--machine", help="restore from another machine's snapshots")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force-overwrite", action="store_true")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        return int(e.code or 0)
    if (args.apply or args.force_overwrite or args.machine) and not args.restore:
        ap.print_usage(sys.stderr)
        print("backup_state.py: --apply/--force-overwrite/--machine need --restore", file=sys.stderr)
        return 2
    if args.force_overwrite and not args.apply:
        print("backup_state.py: --force-overwrite needs --apply", file=sys.stderr)
        return 2

    try:
        if args.list:
            for line in list_snapshots():
                print(line)
            return 0 if _available(backup_root()) else 1
        if args.restore:
            return restore(args.restore, args.machine, args.apply, args.force_overwrite, print)
        res = run_backup(force=args.force, dry_run=args.dry_run, keep_daily=args.keep_daily,
                         min_interval_hours=args.min_interval_hours)
        print(res.message)
        return 0
    except Exception as e:  # never traceback into a scheduled log; the type is enough
        print(f"backup: failed ({type(e).__name__})")
        return 1


if __name__ == "__main__":
    sys.exit(main())
