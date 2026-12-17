"""bin/resolve_speakers.py: calendar-based speaker backfill (synthetic data only)."""
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from analyzer import calendar_reader, file_tags, frontmatter
from analyzer.calendar_reader import AttendeeDetail, CalendarEvent, CalendarFetch
from analyzer.speaker_pick import Pick

_spec = importlib.util.spec_from_file_location(
    "resolve_speakers", Path(__file__).resolve().parent.parent / "bin" / "resolve_speakers.py"
)
rs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rs)

UTC = timezone.utc
T0 = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)
ME = "Sam Lee"
OTHER = "Alex Rivera"
TITLE = "Zebra Quarterly Roadmap"          # must never appear in output
EMAIL = "alex.rivera@example.test"        # must never appear in output
KEY = "2026-12-11 Alex sync.txt"
PLAUD_KEY = "plaud:rec1"
OUT = "2026-12-11T14-30-00 - Alex sync - 2026-12-11 [ANALYZED].txt"
SHARE = OUT.replace("[ANALYZED]", "[SHAREABLE]")
BODY = (
    "## Summary\nSpeaker 1 asked about the cutover.\n\n"
    "Speaker 1: can we move the date?\nSam Lee: yes.\n"
)


def det(name, email="", is_self=False, status="accepted"):
    return AttendeeDetail(name=name, email=email, status=status, is_self=is_self)


def event(start=T0, minutes=30, *, title=TITLE, attendees=None, calendar="Work"):
    atts = attendees if attendees is not None else [
        det(ME, "sam.lee@example.test", is_self=True), det(OTHER, EMAIL),
    ]
    return CalendarEvent(
        title=title, start=start, end=start + timedelta(minutes=minutes), start_str="",
        end_str="", calendar=calendar, all_day=False, source="Exchange", attendee_details=atts,
    )


def analysis(*, scope=None, key=KEY, extra="", participants="[Sam Lee, Speaker 1]",
             unresolved="[Speaker 1]"):
    scope_line = f"scope: {scope}\n" if scope else ""
    return (
        f"---\nmeeting_date: 2026-12-11\nparticipants: {participants}\n"
        f"participants_unresolved: {unresolved}\nsource_file: {key}\n"
        f"analysis_id: {file_tags.analysis_id(key)}\nworkstream: SI RCA\n"
        f"meeting_type: working-session\n{scope_line}{extra}---\n\n{BODY}"
    )


class Env:
    def __init__(self, workcall, monkeypatch):
        self.w = workcall
        self.manifest = {}
        self.fetch = lambda s, e: CalendarFetch("ok", events=[event()])
        self.fetch_calls = []
        self.pick_calls = []
        self.pick_kws = []
        self.picks = []
        monkeypatch.setattr(calendar_reader, "fetch_events", self._fetch)
        monkeypatch.setattr(rs.speaker_pick, "pick_speakers", self._pick)
        workcall.set_config(self_name=ME)

    def _fetch(self, s, e):
        self.fetch_calls.append((s, e))
        return self.fetch(s, e)

    def _pick(self, transcript, labels, candidates, **kw):
        self.pick_calls.append((list(labels), list(candidates)))
        self.pick_kws.append(kw)
        return list(self.picks)

    def plaud(self, key=KEY, rec="rec1", start=T0, duration=1800):
        self.manifest[f"plaud:{rec}"] = {
            "mode": "plaud-sync", "source_filename": key,
            "start_at": start.isoformat(), "duration_secs": duration,
        }

    def add(self, text=None, *, name=OUT, key=KEY, share=True, archive=None):
        folder = self.w.analyzed / archive if archive else self.w.analyzed
        folder.mkdir(parents=True, exist_ok=True)
        text = text if text is not None else analysis(key=key)
        (folder / name).write_text(text, encoding="utf-8")
        entry = {"mode": "transcript", "output_filename": name}
        if share:
            (folder / name.replace("[ANALYZED]", "[SHAREABLE]")).write_text(
                text.replace("Sam Lee: yes.", "Sam Lee: yes (shareable)."), encoding="utf-8"
            )
            entry["shareable_filename"] = name.replace("[ANALYZED]", "[SHAREABLE]")
        self.manifest[key] = entry
        return folder / name

    def sidecar(self, speakers, key=KEY):
        self.w.config.file_tags_path.write_text(
            json.dumps({file_tags.analysis_id(key): {"speakers": speakers}}), encoding="utf-8"
        )

    def flush(self):
        self.w.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        self.w.manifest_path.write_text(json.dumps(self.manifest), encoding="utf-8")

    def run(self, *argv, capsys=None):
        self.flush()
        rc = rs.main(list(argv))
        return rc, (capsys.readouterr().out if capsys else "")


@pytest.fixture
def env(workcall, monkeypatch):
    e = Env(workcall, monkeypatch)
    e.plaud()
    return e


def meta(path):
    return frontmatter.parse(path.read_text(encoding="utf-8"))[0]


def body(path):
    return frontmatter.parse(path.read_text(encoding="utf-8"))[1]


APPLY = ("--apply", "--yes-backed-up")


def test_dry_run_writes_nothing(env, capsys):
    f = env.add()
    s = f.with_name(SHARE)
    before = (f.read_bytes(), s.read_bytes())
    rc, out = env.run(capsys=capsys)
    assert rc == 0
    assert (f.read_bytes(), s.read_bytes()) == before
    assert "DRY-RUN" in out and "calendar: ok" in out
    assert "A=1" in out and "calendar-2p=1" in out


def test_tier_a_two_person_resolves_and_stamps(env, capsys):
    f = env.add()
    rc, _ = env.run(*APPLY, capsys=capsys)
    assert rc == 0
    m = meta(f)
    assert m["speakers"] == {"Speaker 1": OTHER}
    assert m["speakers_source"] == {"Speaker 1": "calendar-2p"}
    assert m["participants_model"] == [ME, "Speaker 1"]
    assert OTHER in m["participants"]
    assert m["calendar_event"] == TITLE
    assert m["calendar_attendees"] == [OTHER]
    assert "calendar_start" in m
    assert env.pick_calls == []


def test_shareable_gets_speakers_but_no_calendar(env):
    f = env.add()
    env.run(*APPLY)
    sm = meta(f.with_name(SHARE))
    assert sm["speakers"] == {"Speaker 1": OTHER}
    assert not any(k in sm for k in ("calendar_event", "calendar_start", "calendar_attendees"))
    assert "calendar_event" in meta(f)
    assert "(shareable)" in body(f.with_name(SHARE))  # sibling's own body untouched


def test_body_bytes_unchanged(env):
    f = env.add()
    s = f.with_name(SHARE)
    bodies = (body(f), body(s))
    env.run(*APPLY)
    assert (body(f), body(s)) == bodies
    assert "Speaker 1" in body(f)


def test_idempotent_second_apply(env, capsys):
    f = env.add()
    env.run(*APPLY)
    snap = (f.read_bytes(), f.with_name(SHARE).read_bytes())
    rc, out = env.run(*APPLY, capsys=capsys)
    assert rc == 0
    assert (f.read_bytes(), f.with_name(SHARE).read_bytes()) == snap
    assert "unchanged (already resolved): 1" in out


@pytest.mark.parametrize("kind", ["B", "C", "none"])
def test_non_tier_a_writes_nothing(env, capsys, kind):
    if kind == "B":
        evs = [event(title="Alpha"), event(title="Beta", attendees=[det("Pat Kim", "pat@example.test")])]
    elif kind == "C":
        evs = [event(start=T0 - timedelta(minutes=35))]   # ended 5 min before recording
    else:
        evs = [event(start=T0 + timedelta(hours=5))]
    env.fetch = lambda s, e: CalendarFetch("ok", events=evs)
    f = env.add()
    before = (f.read_bytes(), f.with_name(SHARE).read_bytes())
    rc, out = env.run(*APPLY, "--verbose", capsys=capsys)
    assert rc == 0
    assert (f.read_bytes(), f.with_name(SHARE).read_bytes()) == before
    assert f"{kind}=1" in out
    assert "Alpha" not in out and "Beta" not in out and TITLE not in out  # titles never printed


def test_suggestions_are_names_only_under_verbose(env, capsys):
    env.fetch = lambda s, e: CalendarFetch("ok", events=[event(start=T0 - timedelta(minutes=35))])
    env.add()
    _, quiet = env.run(capsys=capsys)
    _, loud = env.run("--verbose", capsys=capsys)
    assert OTHER not in quiet
    assert OTHER in loud and TITLE not in loud and EMAIL not in loud


def test_personal_scope_file_skipped(env, capsys):
    f = env.add(analysis(scope="personal"))
    before = f.read_bytes()
    rc, out = env.run(*APPLY, capsys=capsys)
    assert rc == 0 and f.read_bytes() == before
    assert "personal: 1" in out
    assert env.fetch_calls == []


def test_personal_scope_via_sidecar_skipped(env):
    f = env.add()
    env.w.config.file_tags_path.write_text(
        json.dumps({file_tags.analysis_id(KEY): {"scope": "personal"}}), encoding="utf-8"
    )
    before = f.read_bytes()
    env.run(*APPLY)
    assert f.read_bytes() == before


def test_personal_calendar_skipped(env, capsys):
    env.w.set_config(personal_calendars=["Family"])
    env.fetch = lambda s, e: CalendarFetch("ok", events=[event(calendar="Family")])
    f = env.add()
    before = f.read_bytes()
    rc, out = env.run(*APPLY, "--verbose", capsys=capsys)
    assert rc == 0 and f.read_bytes() == before
    assert "calendar_personal: 1" in out
    assert OTHER not in out and TITLE not in out


def test_date_only_file_skipped(env, capsys):
    env.manifest.pop(PLAUD_KEY)
    f = env.add()
    before = f.read_bytes()
    rc, out = env.run(*APPLY, capsys=capsys)
    assert rc == 0 and f.read_bytes() == before
    assert "no_time: 1" in out
    assert env.fetch_calls == []


def test_plaud_without_start_counts_no_start(env, capsys):
    env.manifest[PLAUD_KEY].pop("start_at")
    env.add()
    _, out = env.run(capsys=capsys)
    assert "no_start: 1" in out and env.fetch_calls == []


def test_gemini_named_file_uses_filename_time(env, capsys):
    key = "Pipeline Sync 2026_12_11 14_00 UTC Notes by Gemini.txt"
    env.manifest.pop(PLAUD_KEY)
    f = env.add(analysis(key=key), key=key)
    rc, _ = env.run(*APPLY, capsys=capsys)
    assert rc == 0
    assert meta(f)["speakers"] == {"Speaker 1": OTHER}


def test_calendar_fetched_once_for_padded_range(env):
    env.add()
    key2 = "2026-12-14 Alex sync.txt"
    name2 = "2026-12-14T09-00-00 - Alex sync - 2026-12-14 [ANALYZED].txt"
    env.plaud(key=key2, rec="rec2", start=T0 + timedelta(days=3))
    env.add(analysis(key=key2).replace("2026-12-11", "2026-12-14"), name=name2, key=key2)
    env.run()
    assert len(env.fetch_calls) == 1
    lo, hi = env.fetch_calls[0]
    assert (lo.isoformat(), hi.isoformat()) == ("2026-12-10", "2026-12-15")


def test_calendar_denied_no_writes_nonzero(env, capsys):
    env.fetch = lambda s, e: CalendarFetch("denied", detail="calendar access not granted")
    f = env.add()
    before = f.read_bytes()
    rc, out = env.run(*APPLY, capsys=capsys)
    assert rc != 0 and f.read_bytes() == before
    assert "calendar: denied" in out


def test_sidecar_manual_speaker_wins(env):
    f = env.add()
    env.sidecar({"Speaker 1": "Jordan Park"})
    env.run(*APPLY)
    m = meta(f)
    assert m.get("speakers", {}).get("Speaker 1") != OTHER
    assert "calendar_event" not in m          # nothing resolved by calendar -> no stamp


def test_sidecar_blank_blocks_resolution(env, capsys):
    f = env.add()
    env.sidecar({"Speaker 1": ""})
    before = f.read_bytes()
    rc, out = env.run(*APPLY, capsys=capsys)
    assert rc == 0 and f.read_bytes() == before
    assert "blocked by manual override" in out


def test_three_person_uses_pick_and_no_llm_skips_it(env, capsys):
    third = det("Pat Kim", "pat.kim@example.test")
    attendees = [det(ME, is_self=True), det(OTHER, EMAIL), third]
    env.fetch = lambda s, e: CalendarFetch("ok", events=[event(attendees=attendees)])
    env.picks = [Pick("Speaker 1", OTHER, "evidence", "high")]
    f = env.add()

    before = f.read_bytes()
    env.run(*APPLY, "--no-llm")
    assert env.pick_calls == [] and f.read_bytes() == before

    rc, out = env.run(*APPLY, capsys=capsys)
    assert len(env.pick_calls) == 1
    assert meta(f)["speakers_source"] == {"Speaker 1": "calendar-llm"}
    assert meta(f)["speakers"] == {"Speaker 1": OTHER}


def test_tag_store_unreadable_aborts(env, capsys):
    f = env.add()
    env.w.config.file_tags_path.write_text("{not json", encoding="utf-8")
    before = f.read_bytes()
    rc, out = env.run(*APPLY, capsys=capsys)
    assert rc == 2 and f.read_bytes() == before
    assert "unreadable" in out and env.fetch_calls == []


def test_self_name_required(env, capsys):
    env.w.set_config(self_name="")
    env.add()
    rc, out = env.run(capsys=capsys)
    assert rc == 2 and "SELF_NAME" in out and env.fetch_calls == []


def test_apply_requires_backup(env, capsys, tmp_path):
    f = env.add()
    before = f.read_bytes()
    rc, _ = env.run("--apply", capsys=capsys)
    assert rc == 2 and f.read_bytes() == before and env.fetch_calls == []
    empty = tmp_path / "bk"
    empty.mkdir()
    assert env.run("--apply", "--backup-dir", str(empty))[0] == 2
    (empty / "x").write_text("x")
    assert env.run("--apply", "--backup-dir", str(empty))[0] == 0
    assert meta(f)["speakers"]


def test_since_and_limit_and_archive_and_skip_dirs(env, capsys):
    env.add()
    # archived analysis is included; _Personal / _Superseded are not
    key2, name2 = "2026-11-02 Old sync.txt", "2026-11-02T09-00-00 - Old sync - 2026-11-02 [ANALYZED].txt"
    env.plaud(key=key2, rec="rec2", start=T0 - timedelta(days=39))
    arch = env.add(analysis(key=key2).replace("2026-12-11", "2026-11-02"), name=name2, key=key2,
                   archive="_Archive/2026-11")
    for sub in ("_Personal", "_Superseded"):
        d = env.w.analyzed / sub
        d.mkdir()
        (d / OUT).write_text(analysis(), encoding="utf-8")
    env.fetch = lambda s, e: CalendarFetch("ok", events=[event(), event(start=T0 - timedelta(days=39))])
    _, out = env.run("--since", "2026-12-01", capsys=capsys)
    assert "scanned analyses:             2" in out and "before_since: 1" in out
    env.run("--since", "2026-12-01", *APPLY)
    assert "speakers" not in meta(arch)
    env.run(*APPLY)
    assert meta(arch)["speakers"] == {"Speaker 1": OTHER}
    assert "speakers" not in frontmatter.parse((env.w.analyzed / "_Personal" / OUT).read_text())[0]


def test_output_never_prints_titles_emails_or_content(env, capsys):
    env.add()
    _, loud = env.run("--verbose", capsys=capsys)
    assert file_tags.analysis_id(KEY) in loud and OTHER in loud
    _, out = env.run(*APPLY, capsys=capsys)
    for text in (out, loud):
        for secret in (TITLE, EMAIL, "cutover", "move the date", OUT):
            assert secret not in text
    assert OTHER not in out                       # names only under --verbose


def test_limit_caps_files_with_labels(env, capsys):
    env.add()
    key2, name2 = "2026-12-12 Two.txt", "2026-12-12T09-00-00 - Two - 2026-12-12 [ANALYZED].txt"
    env.plaud(key=key2, rec="rec2", start=T0 + timedelta(days=1))
    env.add(analysis(key=key2), name=name2, key=key2)
    env.fetch = lambda s, e: CalendarFetch("ok", events=[event(), event(start=T0 + timedelta(days=1))])
    _, out = env.run("--limit", "1", capsys=capsys)
    assert "over_limit: 1" in out and "labels resolved:              1" in out


def test_queue_flag_writes_queue_and_prints_counts_only(env, capsys, tmp_path):
    f = env.add()
    before = (f.read_bytes(), f.with_name(SHARE).read_bytes())
    q = tmp_path / "q" / "queue.json"
    rc, out = env.run("--queue", str(q), "--verbose", capsys=capsys)
    assert rc == 0 and "review queue: 1 proposals, 0 unresolved" in out
    assert (f.read_bytes(), f.with_name(SHARE).read_bytes()) == before   # still a dry run
    items = json.loads(q.read_text(encoding="utf-8"))["items"]
    assert [(i["label"], i["proposed"], i["kind"]) for i in items] == [("Speaker 1", OTHER, "proposal")]
    assert TITLE not in q.read_text(encoding="utf-8") and EMAIL not in q.read_text(encoding="utf-8")
    _, quiet = env.run("--queue", str(q), capsys=capsys)
    assert OTHER not in quiet and "cutover" not in quiet


def test_queue_flag_conflicts_with_apply(env, capsys, tmp_path):
    f = env.add()
    before = f.read_bytes()
    q = tmp_path / "queue.json"
    assert env.run("--queue", str(q), "--apply", "--yes-backed-up")[0] == 2
    assert f.read_bytes() == before and not q.exists() and env.fetch_calls == []


def test_queue_flag_requires_self_name(env, capsys, tmp_path):
    env.w.set_config(self_name="")
    env.add()
    q = tmp_path / "queue.json"
    rc, out = env.run("--queue", str(q), capsys=capsys)
    assert rc == 2 and "SELF_NAME" in out and not q.exists()


def test_report_entries_carry_unresolved_labels_for_queue(env):
    env.fetch = lambda s, e: CalendarFetch("ok", events=[event(start=T0 - timedelta(minutes=35))])
    env.add()
    env.flush()
    code, report = rs.run()
    (f,) = report["files"]
    assert f["unresolved"] == ["Speaker 1"] and f["meeting_date"] == "2026-12-11" and f["path"]


# ------------------------------------------------------------------ P7b: speaker memory in matching

from analyzer import speaker_memory  # noqa: E402

SERIES = speaker_memory.series_id(TITLE)
PAT = "Pat Kim"


def three(env):
    env.fetch = lambda s, e: CalendarFetch("ok", events=[event(attendees=[
        det(ME, "sam.lee@example.test", is_self=True), det(OTHER, EMAIL), det(PAT, "pat@example.test")])])


def test_extras_reach_picker_but_never_calendar_attendees(env):
    three(env)
    speaker_memory.record_assignment(SERIES, "Jordan Park", invitees=[])
    env.picks = [Pick("Speaker 1", PAT, "evidence", "high")]
    f = env.add()
    rc, _ = env.run(*APPLY)
    assert rc == 0
    assert "Jordan Park" in env.pick_calls[0][1]
    m = meta(f)
    assert m["speakers"] == {"Speaker 1": PAT}
    assert "Jordan Park" not in m["calendar_attendees"]


def test_confused_pick_is_review_and_apply_writes_nothing(env, capsys):
    three(env)
    speaker_memory.record_confusion(SERIES, OTHER, "Jordan Park")
    env.picks = [Pick("Speaker 1", OTHER, "evidence", "high")]
    f = env.add()
    before = (f.read_bytes(), f.with_name(SHARE).read_bytes())
    rc, out = env.run(*APPLY, capsys=capsys)
    assert rc == 0
    assert (f.read_bytes(), f.with_name(SHARE).read_bytes()) == before
    assert "needs review" in out and OTHER not in out and "Jordan Park" not in out and SERIES not in out


def test_confusion_blocks_two_person_rule_on_apply(env):
    speaker_memory.record_confusion(SERIES, PAT, "Jordan Park")
    f = env.add()
    before = f.read_bytes()
    env.flush()
    code, report = rs.run(apply=True)
    assert code == 0 and f.read_bytes() == before
    (entry,) = report["files"]
    assert entry["status"] == "review" and entry["resolved"] == {}
    assert entry["review"] == {"Speaker 1": OTHER} and entry["review_sources"] == {"Speaker 1": "calendar-2p"}


def test_no_memory_keeps_two_person_behaviour(env):
    f = env.add()
    env.run(*APPLY)
    assert meta(f)["speakers_source"] == {"Speaker 1": "calendar-2p"}


# ------------------------------------------------------------------ P7b: few-shot wiring

from analyzer import speaker_queue  # noqa: E402


def _queue_with_decision(path, *, aid="otheraid0001", series=SERIES, snippets="Speaker 2: go on, Pat"):
    speaker_queue.save({"version": 1, "scanned_at": None, "items": [{
        "id": aid, "label": "Speaker 2", "kind": "proposal", "path": "/nowhere.txt", "series": series,
        "proposed": PAT, "source": "calendar-llm", "verdict": "right", "decided_at": "2026-12-01T00:00:00",
        "correct_name": None, "snippets": snippets}]}, path)


def test_fewshot_examples_reach_picker(env, tmp_path):
    three(env)
    q = tmp_path / "q.json"
    _queue_with_decision(q)
    env.add()
    rc, _ = env.run("--queue", str(q))
    assert rc == 0
    (kw,) = env.pick_kws
    assert kw["examples"] == [{"label": "Speaker 2", "name": PAT, "snippet": "Speaker 2: go on, Pat"}]


def test_fewshot_knob_off_sends_no_examples(env, tmp_path):
    three(env)
    env.w.set_config(speaker_fewshot=False)
    q = tmp_path / "q.json"
    _queue_with_decision(q)
    env.add()
    env.run("--queue", str(q))
    assert not env.pick_kws[0].get("examples")


def test_fewshot_excludes_personal_decisions(env, tmp_path):
    three(env)
    q = tmp_path / "q.json"
    _queue_with_decision(q, aid="privateaid01")
    env.w.config.file_tags_path.write_text(json.dumps({"privateaid01": {"scope": "personal"}}), encoding="utf-8")
    env.add()
    env.run("--queue", str(q))
    assert not env.pick_kws[0].get("examples")


@pytest.mark.parametrize("raw,expected", [(None, "True"), ("0", "False"), ("false", "False"), ("1", "True")])
def test_speaker_fewshot_env_knob(tmp_path, raw, expected):
    # A fresh interpreter, so CONFIG is really built from the environment (HOME points
    # at an empty dir: no user .env can interfere).
    import os
    import subprocess
    import sys
    env = {k: v for k, v in os.environ.items() if k != "SPEAKER_FEWSHOT"}
    env["HOME"] = str(tmp_path)
    if raw is not None:
        env["SPEAKER_FEWSHOT"] = raw
    out = subprocess.run(
        [sys.executable, "-c", "from analyzer.config import CONFIG; print(CONFIG.speaker_fewshot)"],
        cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True, check=True,
    ).stdout.strip().splitlines()[-1]
    assert out == expected


def test_fewshot_pool_built_once_per_run_and_excludes_each_file(env, tmp_path, monkeypatch):
    three(env)
    key2, out2 = "2026-12-11 Alex sync two.txt", OUT.replace("Alex sync", "Alex sync two")
    aid2 = file_tags.analysis_id(key2)
    q = tmp_path / "q.json"
    _queue_with_decision(q, aid=aid2)
    env.add()
    env.add(name=out2, key=key2)
    env.plaud(key=key2, rec="rec2")
    calls = []
    real = speaker_queue.countable
    monkeypatch.setattr(speaker_queue, "countable", lambda d: calls.append(1) or real(d))
    rc, _ = env.run("--queue", str(q))
    assert rc == 0 and len(env.pick_kws) == 2
    assert len(calls) == 1
    assert sorted(len(kw["examples"]) for kw in env.pick_kws) == [0, 1]


def _health():
    from analyzer import calendar_health
    return calendar_health.load()


def test_denied_records_health_with_skipped_count(env, capsys):
    env.fetch = lambda s, e: CalendarFetch("denied", detail="calendar access not granted")
    env.add()
    rc, out = env.run("--no-llm", capsys=capsys)
    assert rc == 3 and "1 file skipped" in out
    q = _health()["query"]
    assert q["status"] == "denied" and q["files_skipped"] == 1 and q["source"] == "resolver"
    assert TITLE not in json.dumps(_health()) and OTHER not in json.dumps(_health())


def test_ok_run_records_event_count(env):
    env.add()
    env.run("--no-llm")
    q = _health()["query"]
    assert q["status"] == "ok" and q["events"] == 1 and q["files_waiting"] == 1


def test_nothing_to_resolve_is_idle_not_a_failure(env, capsys):
    rc, out = env.run(capsys=capsys)             # no analyses at all
    assert rc == 0 and "not queried (no file needed it)" in out
    d = _health()
    assert d["run"]["status"] == "idle" and d["query"] is None and env.fetch_calls == []


def test_idle_run_keeps_earlier_failure_visible(env):
    env.fetch = lambda s, e: CalendarFetch("timeout", detail="calendar_fetch exceeded 30s")
    f = env.add()
    env.run("--no-llm")
    f.unlink()
    env.run("--no-llm")                          # now nothing to resolve
    d = _health()
    assert d["run"]["status"] == "idle" and d["query"]["status"] == "timeout"
