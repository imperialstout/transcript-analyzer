"""/speakers page and POST routes (synthetic data only; queue lives under tmp_path)."""
import json
import threading
from urllib.parse import parse_qs, urlparse

import pytest

from analyzer import file_tags, speaker_queue as sq, ui
from test_resolve_speakers import KEY, OTHER, SHARE, env, meta  # noqa: F401  (fixtures)
from test_speaker_queue import qpath, scan, tier_b  # noqa: F401

AID = file_tags.analysis_id(KEY)
HOSTILE = '"><script>alert(1)</script>'


@pytest.fixture
def client(workcall, qpath):
    return ui.create_app().test_client()


def flash_of(resp):
    assert resp.status_code == 302
    q = parse_qs(urlparse(resp.headers["Location"]).query)
    return q.get("flash", [""])[0], q.get("ft", [""])[0]


def test_empty_state_renders_and_explains(client):
    r = client.get("/speakers")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "Never scanned" in html and "Run a scan" in html
    assert 'action="/speakers/scan"' in html and "2026-10-01" in html
    assert "FAIL" in html and 'href="/speakers"' in html


def test_populated_page_shows_proposal_and_gate(env, client, qpath):
    env.add()
    scan(env, qpath)
    html = client.get("/speakers").get_data(as_text=True)
    assert OTHER in html and "Speaker 1" in html and "calendar-2p" in html
    assert f"2026-12-11 · {AID}".replace("·", "&middot;") in html or AID in html
    for verdict in ("right", "wrong", "unsure"):
        assert f'name="verdict" value="{verdict}"' in html
    assert "Judged <strong>0</strong> of <strong>1</strong>" in html
    assert "Proposals to review (1)" in html


def test_manual_row_has_chips_and_assign(env, client, qpath):
    tier_b(env)
    env.add()
    scan(env, qpath)
    html = client.get("/speakers").get_data(as_text=True)
    assert "Unresolved labels (1)" in html and 'data-name="Pat Kim"' in html
    assert 'value="assign"' in html and 'value="leave"' in html


def test_hostile_snippet_and_name_are_escaped(env, client, qpath):
    env.add()
    scan(env, qpath)
    data = sq.load(qpath)
    data["items"][0]["snippets"] = f"Speaker 1: {HOSTILE}"
    data["items"][0]["proposed"] = HOSTILE
    sq.save(data, qpath)
    html = client.get("/speakers").get_data(as_text=True)
    assert HOSTILE not in html and "&lt;script&gt;" in html


def test_personal_scope_item_is_hidden(env, client, qpath):
    env.add()
    scan(env, qpath)
    env.w.config.file_tags_path.write_text(json.dumps({AID: {"scope": "personal"}}), encoding="utf-8")
    html = client.get("/speakers").get_data(as_text=True)
    assert OTHER not in html and "Proposals to review (0)" in html


def test_unreadable_sidecar_hides_queue_with_reason(env, client, qpath):
    env.add()
    scan(env, qpath)
    env.w.config.file_tags_path.write_text("{bad", encoding="utf-8")
    html = client.get("/speakers").get_data(as_text=True)
    assert OTHER not in html and "unreadable" in html


def test_decide_right_writes_and_flashes_without_names(env, client, qpath):
    f = env.add()
    scan(env, qpath)
    r = client.post("/speakers/decide", data={"aid": AID, "label": "Speaker 1", "verdict": "right", "name": OTHER})
    msg, ft = flash_of(r)
    assert ft == "ok" and AID in msg and OTHER not in msg
    assert meta(f)["speakers"] == {"Speaker 1": OTHER}
    assert meta(f.with_name(SHARE))["speakers"] == {"Speaker 1": OTHER}
    html = client.get("/speakers").get_data(as_text=True)
    assert "Decided (1)" in html and 'action="/speakers/undo"' in html


def test_decide_wrong_uses_actual_name(env, client, qpath):
    f = env.add()
    scan(env, qpath)
    r = client.post("/speakers/decide", data={
        "aid": AID, "label": "Speaker 1", "verdict": "wrong", "name": OTHER, "actual": "Jordan Park"})
    assert flash_of(r)[1] == "ok"
    assert meta(f)["speakers"] == {"Speaker 1": "Jordan Park"}


def test_decide_unsure_then_still_listed(env, client, qpath):
    env.add()
    scan(env, qpath)
    client.post("/speakers/decide", data={"aid": AID, "label": "Speaker 1", "verdict": "unsure"})
    html = client.get("/speakers").get_data(as_text=True)
    assert "Proposals to review (1)" in html and "Unsure" in html


def test_bad_aid_label_and_verdict_rejected(env, client, qpath):
    f = env.add()
    scan(env, qpath)
    before = f.read_bytes()
    for data in (
        {"aid": "../../etc/passwd", "label": "Speaker 1", "verdict": "right"},
        {"aid": AID, "label": "Speaker 9", "verdict": "right"},
        {"aid": AID, "label": "Speaker 1", "verdict": "bogus"},
        {},
    ):
        msg, ft = flash_of(client.post("/speakers/decide", data=data))
        assert ft == "err" and msg
    assert flash_of(client.post("/speakers/assign", data={"aid": "zz", "label": "x", "name": "A B"}))[1] == "err"
    assert flash_of(client.post("/speakers/undo", data={"aid": "zz", "label": "x"}))[1] == "err"
    assert f.read_bytes() == before


def test_unreadable_sidecar_refuses_decide(env, client, qpath):
    f = env.add()
    scan(env, qpath)
    env.w.config.file_tags_path.write_text("{bad", encoding="utf-8")
    before = f.read_bytes()
    msg, ft = flash_of(client.post("/speakers/decide", data={"aid": AID, "label": "Speaker 1", "verdict": "right"}))
    assert ft == "err" and "unreadable" in msg and f.read_bytes() == before


def test_assign_leave_and_undo_routes(env, client, qpath):
    tier_b(env)
    f = env.add()
    scan(env, qpath)
    assert flash_of(client.post("/speakers/assign", data={"aid": AID, "label": "Speaker 1", "name": "Pat Kim"}))[1] == "ok"
    assert meta(f)["speakers"] == {"Speaker 1": "Pat Kim"}
    assert flash_of(client.post("/speakers/undo", data={"aid": AID, "label": "Speaker 1"}))[1] == "ok"
    assert "speakers" not in meta(f)
    assert flash_of(client.post("/speakers/assign", data={
        "aid": AID, "label": "Speaker 1", "action": "leave"}))[1] == "ok"
    assert file_tags.load_strict()[AID]["speakers"] == {"Speaker 1": ""}


def test_scan_route_launches_resolver_queue_job(client, monkeypatch):
    calls = []
    monkeypatch.setattr(ui, "_run_job", lambda cmd, mode: calls.append((cmd, mode)))
    monkeypatch.setattr(ui, "_job", None)
    r = client.post("/speakers/scan", data={"since": "2026-10-05", "fetch_missing": "1"})
    assert r.status_code == 302
    for t in threading.enumerate():
        if t is not threading.current_thread() and t.daemon:
            t.join(timeout=2)
    (cmd, mode), = calls
    assert mode == "speakers-scan" and "--queue" in cmd and "--fetch-missing" in cmd
    assert cmd[cmd.index("--since") + 1] == "2026-10-05" and cmd[2].endswith("resolve_speakers.py")
    assert "--apply" not in cmd


def test_scan_route_rejects_bad_date_and_busy(client, monkeypatch):
    monkeypatch.setattr(ui, "_run_job", lambda *a: None)
    monkeypatch.setattr(ui, "_job", None)
    assert flash_of(client.post("/speakers/scan", data={"since": "nope"}))[1] == "err"
    monkeypatch.setattr(ui, "_job", {"mode": "daily", "output": "", "done": False, "returncode": None, "new_count": 0})
    assert flash_of(client.post("/speakers/scan", data={"since": "2026-10-01"}))[1] == "err"


def test_nav_has_speakers_link_with_badge(env, client, qpath):
    env.add()
    scan(env, qpath)
    html = client.get("/speakers").get_data(as_text=True)
    assert 'href="/speakers" class="active"' in html and 'aria-label="1 to review"' in html


# ------------------------------------------------------------------ review fixes (P7 review)

def test_right_never_uses_the_actual_field(env, client, qpath):
    f = env.add()
    scan(env, qpath)
    r = client.post("/speakers/decide", data={
        "aid": AID, "label": "Speaker 1", "verdict": "right", "name": OTHER, "actual": "Jordan Park"})
    assert flash_of(r)[1] == "ok"
    assert meta(f)["speakers"] == {"Speaker 1": OTHER}
    assert file_tags.load_strict().get(AID) is None


def test_name_inputs_are_clearly_labelled(env, client, qpath):
    env.add()
    scan(env, qpath)
    html = client.get("/speakers").get_data(as_text=True)
    assert "name (used by Right)" in html and "Actual name (used by Wrong" in html


def test_repeated_buttons_have_row_specific_aria_labels_without_names(env, client, qpath):
    env.add()
    scan(env, qpath)
    html = client.get("/speakers").get_data(as_text=True)
    for lbl in ("Right for proposal 1", "Wrong for proposal 1", "Unsure for proposal 1"):
        assert f'aria-label="{lbl}"' in html
    client.post("/speakers/decide", data={"aid": AID, "label": "Speaker 1", "verdict": "right", "name": OTHER})
    html = client.get("/speakers").get_data(as_text=True)
    assert 'aria-label="Undo decision for item 1"' in html
    import re
    for m in re.findall(r'aria-label="([^"]*)"', html):
        assert OTHER not in m and "Speaker 1" not in m


def test_manual_row_buttons_have_aria_labels(env, client, qpath):
    tier_b(env)
    env.add()
    scan(env, qpath)
    html = client.get("/speakers").get_data(as_text=True)
    import re
    assert re.search(r'aria-label="Assign name for unresolved label [ab]1"', html)
    assert re.search(r'aria-label="Leave unresolved label [ab]1 unresolved"', html)


def test_undo_form_posts_kind_and_route_uses_it(env, client, qpath):
    f = env.add()
    scan(env, qpath)
    client.post("/speakers/decide", data={"aid": AID, "label": "Speaker 1", "verdict": "wrong"})
    client.post("/speakers/assign", data={"aid": AID, "label": "Speaker 1", "name": "Jordan Park"})
    html = client.get("/speakers").get_data(as_text=True)
    assert 'name="kind" value="manual"' in html
    r = client.post("/speakers/undo", data={"aid": AID, "label": "Speaker 1", "kind": "manual"})
    assert flash_of(r)[1] == "ok" and "speakers" not in meta(f)


def test_quarantined_file_hidden_and_not_counted(env, client, qpath):
    f = env.add()
    scan(env, qpath)
    (env.w.analyzed / "_Personal").mkdir()
    f.rename(env.w.analyzed / "_Personal" / f.name)
    env.w.config.file_tags_path.write_text(json.dumps({AID: {"scope": "personal"}}), encoding="utf-8")
    html = client.get("/speakers").get_data(as_text=True)
    assert OTHER not in html and "Proposals to review (0)" in html
    assert "to review" not in html.split("Proposals to review")[0]
    assert ui._speakers_open_count() == 0


def test_bad_name_flash_is_generic(env, client, qpath):
    env.add()
    scan(env, qpath)
    msg, ft = flash_of(client.post("/speakers/decide", data={
        "aid": AID, "label": "Speaker 1", "verdict": "wrong", "actual": "Jordan\nPark"}))
    assert ft == "err" and "Jordan" not in msg


def test_global_submit_guard_defers_disabling_buttons():
    # A button disabled inside the submit event is dropped from the form data (verdict lost).
    src = open(ui.__file__, encoding="utf-8").read()
    guard = src.split("document.addEventListener('submit'", 1)[1].split("});", 1)[0]
    assert "setTimeout" in guard and guard.index("setTimeout") < guard.index("btn.disabled = true")


def test_decision_redirect_anchors_to_flash(client):
    r = client.post("/speakers/decide", data={"aid": "x", "label": "y", "verdict": "bogus"})
    assert r.headers["Location"].endswith("#sp-flash")


def test_unresolved_section_is_collapsed_and_splits_workable_rows(env, client, qpath):
    tier_b(env)
    env.add()
    scan(env, qpath)
    html = client.get("/speakers").get_data(as_text=True)
    assert '<details class="ta-card" aria-labelledby="sp-man-h">' in html
    assert "optional; not part of the gate" in html


def test_every_candidate_chip_targets_an_existing_input(env, client, qpath):
    import re
    tier_b(env)
    env.add()
    data = scan(env, qpath)
    for it in data["items"]:
        if it.get("kind") == "manual":
            it["snippets"], it["suggestions"] = "x", ["Pat Kim", "Lee Roy", "Ann Bee"]
    sq.save(data, qpath)
    html = client.get("/speakers").get_data(as_text=True)
    targets = re.findall(r'data-target="([^"]+)"', html)
    assert len(targets) >= 3
    for t in targets:
        assert f'id="{t}"' in html


# ------------------------------------------------------------------ P7b learning

def test_review_proposal_shows_escaped_confusion_note(env, client, qpath):
    env.add()
    data = scan(env, qpath)
    data["items"][0].update(review=True, confused_with=[HOSTILE])
    sq.save(data, qpath)
    html = client.get("/speakers").get_data(as_text=True)
    assert "Needs review" in html and "previously confused with" in html
    assert HOSTILE not in html and "&lt;script&gt;" in html


def test_plain_proposal_has_no_confusion_note(env, client, qpath):
    env.add()
    scan(env, qpath)
    html = client.get("/speakers").get_data(as_text=True)
    assert "previously confused with" not in html and "Needs review" not in html


def _learn_twice(env, qpath, name):
    from analyzer import speaker_memory as smem
    smem.record_variant("Jordan Parke", name)
    smem.record_variant("Jordan Parke", name)


def test_rolodex_card_lists_paste_ready_line_and_writes_nothing(env, client, qpath):
    env.add()
    scan(env, qpath)
    _learn_twice(env, qpath, "Jordan Park")
    rolodex = env.w.config.rolodex_path
    assert not rolodex.exists()
    html = client.get("/speakers").get_data(as_text=True)
    assert "Suggested rolodex additions (1)" in html
    assert "- Jordan Park (also heard as: Jordan Parke)" in html
    assert str(rolodex) in html and "Nothing is written automatically" in html
    assert 'class="ta-btn ta-btn-sm ta-btn-secondary ta-spk-copy"' in html
    copy_js = html.split("querySelectorAll('.ta-spk-copy')", 1)[1].split("</script>", 1)[0]
    assert "navigator.clipboard" in copy_js and "fetch(" not in copy_js
    assert not rolodex.exists()


def test_rolodex_card_skips_names_already_in_rolodex(env, client, qpath):
    env.add()
    scan(env, qpath)
    _learn_twice(env, qpath, "Jordan Park")
    env.w.config.rolodex_path.write_text("### Jordan Park\n- **Plaud variants:** Jordan Parke\n", encoding="utf-8")
    html = client.get("/speakers").get_data(as_text=True)
    assert "Suggested rolodex additions (0)" in html


def test_rolodex_card_escapes_hostile_names(env, client, qpath):
    env.add()
    scan(env, qpath)
    from analyzer import speaker_memory as smem
    smem.record_variant(HOSTILE, "Jordan Park")
    smem.record_variant(HOSTILE, "Jordan Park")
    html = client.get("/speakers").get_data(as_text=True)
    assert HOSTILE not in html and "&lt;script&gt;" in html


def test_rolodex_card_hidden_when_queue_is_hidden(env, client, qpath):
    env.add()
    scan(env, qpath)
    _learn_twice(env, qpath, "Jordan Park")
    env.w.config.file_tags_path.write_text("{bad", encoding="utf-8")
    html = client.get("/speakers").get_data(as_text=True)
    assert "sidecar unreadable" in html
    assert "Suggested rolodex additions" not in html and "Jordan Park" not in html
