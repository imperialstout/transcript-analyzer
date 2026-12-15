"""/files row actions menu ("⋯") and the /files/download route.

Synthetic fixtures only; everything lives under the per-test tmp Workcall.
"""

import builtins
import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import pytest

from analyzer import file_tags, ui

ROOT = "2026-12-05T09-00-00 - Siemens Sync - 2026-12-05 [ANALYZED].txt"
ROOT_SRC = "Siemens Sync.txt"
ARCH = "2026-11-20T09-00-00 - Archived Sync - 2026-11-20 [ANALYZED].txt"
ARCH_SRC = "Archived Sync.txt"
NOSRC = "2026-12-04T09-00-00 - Orphan Sync - 2026-12-04 [ANALYZED].txt"
NOSRC_SRC = "Orphan Sync.txt"
DOC = "2026-12-03T09-00-00 - Design Doc - 2026-12-03 [ANALYZED].md"
DOC_SRC = "Design Doc.md"
ACCENT = "2026-12-02T09-00-00 - Réunion hebdo - 2026-12-02 [ANALYZED].txt"
ACCENT_SRC = "Réunion hebdo.txt"
PERS = "2026-12-01T09-00-00 - Career Chat - 2026-12-01 [ANALYZED].txt"
PERS_SRC = "Career Chat.txt"

AID = {k: file_tags.analysis_id(k) for k in (ROOT_SRC, ARCH_SRC, NOSRC_SRC, DOC_SRC, ACCENT_SRC, PERS_SRC)}


def _doc(**fm) -> str:
    lines = ["---", "meeting_date: 2026-12-01", "participants: [Alice Example]"]
    lines += [f"{k}: {v}" for k, v in fm.items()]
    lines += ["---", "", "## Summary", "Synthetic."]
    return "\n".join(lines) + "\n"


def _entry(name: str, day: str, mode="transcript") -> dict:
    return {
        "output_filename": name, "shareable_filename": None, "category": "STANDUP",
        "prompt_key": "STANDUP", "model": "claude-sonnet-4-6", "cost_usd": 0.1,
        "analyzed_at": f"{day}T09:30:00Z", "duration_seconds": 5, "mode": mode,
    }


@pytest.fixture
def client(workcall):
    app = ui.create_app()
    app.testing = True
    return app.test_client()


@pytest.fixture
def tree(workcall):
    w = workcall
    arch = w.analyzed / "_Archive" / "2026-11"
    pers = w.analyzed / "_Personal"
    arch.mkdir(parents=True)
    pers.mkdir(parents=True)
    (w.analyzed / ROOT).write_text(_doc(), encoding="utf-8")
    (arch / ARCH).write_text(_doc(), encoding="utf-8")
    (w.analyzed / NOSRC).write_text(_doc(), encoding="utf-8")
    (w.analyzed / DOC).write_text(_doc() + "# Doc analysis\n", encoding="utf-8")
    (w.analyzed / ACCENT).write_text(_doc(), encoding="utf-8")
    (pers / PERS).write_text(_doc(), encoding="utf-8")

    src = w.processed / "2026-12"
    src.mkdir(parents=True)
    (src / ROOT_SRC).write_text("raw siemens transcript\n", encoding="utf-8")
    (src / ARCH_SRC).write_text("raw archived transcript\n", encoding="utf-8")
    (src / ACCENT_SRC).write_text("raw réunion\n", encoding="utf-8")
    psrc = w.processed / "_Personal" / "2026-12"
    psrc.mkdir(parents=True)
    (psrc / PERS_SRC).write_text("raw personal\n", encoding="utf-8")
    dsrc = w.docs_processed / "2026-12"
    dsrc.mkdir(parents=True)
    (dsrc / DOC_SRC).write_text("# raw doc\n", encoding="utf-8")

    w.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    w.manifest_path.write_text(json.dumps({
        ROOT_SRC: _entry(ROOT, "2026-12-05"),
        ARCH_SRC: _entry(ARCH, "2026-11-20"),
        NOSRC_SRC: _entry(NOSRC, "2026-12-04"),
        DOC_SRC: _entry(DOC, "2026-12-03", mode="document"),
        ACCENT_SRC: _entry(ACCENT, "2026-12-02"),
        PERS_SRC: _entry(PERS, "2026-12-01"),
    }), encoding="utf-8")
    file_tags.set(AID[PERS_SRC], scope="personal")
    ui._PARTICIPANTS_CACHE.clear()
    return w


def _row_html(html: str, needle: str) -> str:
    for m in re.finditer(r"<tr [^>]*>", html):
        if needle in m.group(0):
            start = m.start()
            return html[start : html.index("</tr>", start)]
    raise AssertionError(f"no <tr> carrying {needle!r}")


def _menu(row: str) -> str:
    m = re.search(r'<div[^>]*role="menu".*?</div>\s*</td>', row, re.S)
    assert m, row
    return m.group(0)


def _labels(menu: str) -> list[str]:
    return [re.sub(r"<[^>]+>|\s+", " ", t).strip()
            for t in re.findall(r'role="menuitem"[^>]*>(.*?)</(?:a|button)>', menu, re.S)]


def _qs(location: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlparse(location).query).items()}


def _dl(client, src, kind):
    return client.get(f"/files/download?aid={AID[src]}&kind={kind}")


# --- menu rendering -------------------------------------------------------------------

class TestMenu:
    def test_normal_row_items_in_order(self, client, tree):
        row = _row_html(client.get("/files").get_data(as_text=True), ROOT)
        btn = re.search(r'<button[^>]*aria-haspopup="menu"[^>]*>', row)
        assert btn and 'aria-expanded="false"' in btn.group(0)
        assert re.search(r'aria-label="[^"]+"', btn.group(0))
        labels = _labels(_menu(row))
        assert labels[:4] == ["Download transcript", "Open transcript", "Download analysis", "Edit tags…"]
        assert [l.split()[0] for l in labels[4:]] == ["siemens", "internal", "other-client", "personal"]

    def test_download_links_use_aid_not_paths(self, client, tree):
        menu = _menu(_row_html(client.get("/files").get_data(as_text=True), ROOT))
        assert f'href="/files/download?aid={AID[ROOT_SRC]}&kind=transcript"' in menu
        assert f'href="/files/download?aid={AID[ROOT_SRC]}&kind=analysis"' in menu
        assert "/files/download?path" not in menu

    def test_open_transcript_keeps_open_file_link(self, client, tree):
        menu = _menu(_row_html(client.get("/files").get_data(as_text=True), ROOT))
        assert re.search(r'role="menuitem"[^>]*href="/open-file\?back=files&path=[^"]*Siemens%20Sync\.txt"', menu)

    def test_current_scope_marked_and_disabled(self, client, tree):
        menu = _menu(_row_html(client.get("/files").get_data(as_text=True), ROOT))
        cur = re.search(r'<button[^>]*data-to="siemens"[^>]*>', menu).group(0)
        assert "disabled" in cur and 'aria-current="true"' in cur
        other = re.search(r'<button[^>]*data-to="internal"[^>]*>', menu).group(0)
        assert "disabled" not in other

    def test_archived_row(self, client, tree):
        row = _row_html(client.get("/files?loc=archived").get_data(as_text=True), ARCH)
        labels = _labels(_menu(row))
        assert "Download analysis" in labels and "Download transcript" in labels

    def test_no_transcript_row(self, client, tree):
        labels = _labels(_menu(_row_html(client.get("/files").get_data(as_text=True), NOSRC)))
        assert "Download transcript" not in labels and "Open transcript" not in labels
        assert labels[0] == "Download analysis"
        assert any(l.startswith("internal") for l in labels)

    def test_missing_analysis_offers_no_download(self, client, tree):
        # The server refuses (no analysis => no scope proof), so the menu must not offer it.
        (tree.analyzed / ROOT).unlink()
        row = _row_html(client.get("/files").get_data(as_text=True), ROOT_SRC)
        assert "/files/download" not in row
        assert "Open transcript" in _labels(_menu(row))
        assert _dl(client, ROOT_SRC, "transcript").status_code == 404

    def test_redacted_personal_row_has_no_menu(self, client, tree):
        html = client.get("/files").get_data(as_text=True)
        row = _row_html(html, f'data-aid="{AID[PERS_SRC]}"')
        assert "(personal item)" in row
        assert "aria-haspopup" not in row and 'role="menu"' not in row
        assert "/files/download" not in row and "data-to=" not in row

    def test_personal_filter_row_offers_scope_only(self, client, tree):
        row = _row_html(client.get("/files?scope=personal").get_data(as_text=True), PERS)
        menu = _menu(row)
        assert "/files/download" not in menu and "/open-file" not in menu
        cur = re.search(r'<button[^>]*data-to="personal"[^>]*>', menu).group(0)
        assert "disabled" in cur
        assert re.search(r'<button[^>]*data-to="siemens"[^>]*>', menu)

    def test_tags_error_hides_scope_group_and_form(self, client, tree):
        tree.config.file_tags_path.write_text("{not json", encoding="utf-8")
        html = client.get("/files").get_data(as_text=True)
        row = _row_html(html, ROOT)
        assert "data-to=" not in row
        assert "/files/set-scope" not in html

    def test_scope_select_removed_and_siemens_badge_hidden(self, client, tree):
        row = _row_html(client.get("/files").get_data(as_text=True), ROOT)
        assert '<select name="to"' not in row
        assert "ta-badge-scope-" not in row

    def test_menu_has_model_cost_shareable_info(self, client, tree):
        row = _row_html(client.get("/files").get_data(as_text=True), ROOT)
        menu = re.search(r'<div class="ta-menu".*?</div>\s*<div role="group" aria-label="Change scope"', row, re.S) or re.search(r'<div class="ta-menu".*', row, re.S)
        assert menu
        for label in ("Model", "Cost", "Shareable"):
            assert f"<span>{label}</span>" in menu.group(0)

    def test_shared_scope_form_carries_filters(self, client, tree):
        html = client.get("/files?loc=archived&scope=siemens").get_data(as_text=True)
        form = re.search(r'<form id="files-scope-form" method="post" action="/files/set-scope".*?</form>', html, re.S)
        assert form, "shared scope form missing"
        f = form.group(0)
        assert '<input type="hidden" name="aid" value="">' in f
        assert '<input type="hidden" name="to" value="">' in f
        assert '<input type="hidden" name="loc" value="archived">' in f
        assert '<input type="hidden" name="scope" value="siemens">' in f

    def test_menu_ids_unique(self, client, tree):
        html = client.get("/files?loc=all").get_data(as_text=True)
        ids = re.findall(r'<div[^>]*role="menu"[^>]*id="([^"]+)"', html) + \
            re.findall(r'<div[^>]*id="([^"]+)"[^>]*role="menu"', html)
        assert ids and len(ids) == len(set(ids))


# --- set-scope via the shared menu form --------------------------------------------------

class TestSetScopeFromMenu:
    def test_tag_change_redirect_keeps_filters(self, client, tree):
        r = client.post("/files/set-scope", data={"aid": AID[ARCH_SRC], "to": "internal", "loc": "archived", "scope": "siemens"})
        q = _qs(r.headers["Location"])
        assert urlparse(r.headers["Location"]).path == "/files"
        assert (q["ft"], q["loc"], q["scope"]) == ("ok", "archived", "siemens")
        assert file_tags.load_strict()[AID[ARCH_SRC]]["scope"] == "internal"

    def test_personal_goes_to_confirm(self, client, tree):
        r = client.post("/files/set-scope", data={"aid": AID[ROOT_SRC], "to": "personal", "loc": "root", "scope": "siemens"})
        assert urlparse(r.headers["Location"]).path == "/files/scope-confirm"
        q = _qs(r.headers["Location"])
        assert (q["loc"], q["scope"]) == ("root", "siemens")
        assert (tree.analyzed / ROOT).exists()

    def test_unpersonal_goes_to_confirm(self, client, tree):
        r = client.post("/files/set-scope", data={"aid": AID[PERS_SRC], "to": "siemens", "scope": "personal"})
        assert urlparse(r.headers["Location"]).path == "/files/scope-confirm"
        assert _qs(r.headers["Location"])["scope"] == "personal"


# --- download route ----------------------------------------------------------------------

class TestDownload:
    def test_transcript_happy_path(self, client, tree):
        r = _dl(client, ROOT_SRC, "transcript")
        assert r.status_code == 200
        assert r.data == b"raw siemens transcript\n"
        assert r.mimetype == "text/plain"
        cd = r.headers["Content-Disposition"]
        assert cd.startswith("attachment")
        assert 'filename="Siemens Sync.txt"' in cd

    def test_analysis_happy_path_archived(self, client, tree):
        r = _dl(client, ARCH_SRC, "analysis")
        assert r.status_code == 200
        assert r.data == _doc().encode()
        assert r.headers["Content-Disposition"].startswith("attachment")
        assert "Archived Sync" in r.headers["Content-Disposition"]

    def test_markdown_mimetype(self, client, tree):
        r = _dl(client, DOC_SRC, "analysis")
        assert r.status_code == 200 and r.mimetype == "text/markdown"
        r = _dl(client, DOC_SRC, "transcript")
        assert r.status_code == 200 and r.data == b"# raw doc\n" and r.mimetype == "text/markdown"

    def test_non_ascii_filename_rfc5987(self, client, tree):
        r = _dl(client, ACCENT_SRC, "transcript")
        assert r.status_code == 200
        cd = r.headers["Content-Disposition"]
        assert "filename*=UTF-8''" + quote("Réunion hebdo.txt") in cd
        cd.encode("latin-1")  # header must be transportable

    def test_nosniff(self, client, tree):
        assert _dl(client, ROOT_SRC, "analysis").headers.get("X-Content-Type-Options") == "nosniff"

    def test_unknown_aid_404(self, client, tree):
        assert client.get("/files/download?aid=deadbeef0000&kind=analysis").status_code == 404

    def test_missing_transcript_404(self, client, tree):
        assert _dl(client, NOSRC_SRC, "transcript").status_code == 404

    @pytest.mark.parametrize("kind", ["", "bogus", "../analysis", "path"])
    def test_bad_kind_404(self, client, tree, kind):
        assert client.get(f"/files/download?aid={AID[ROOT_SRC]}&kind={kind}").status_code == 404

    @pytest.mark.parametrize("aid", ["", "../../etc/passwd", "/etc/passwd", "_Personal/x"])
    def test_raw_path_aid_rejected(self, client, tree, aid):
        r = client.get("/files/download", query_string={"aid": aid, "kind": "analysis"})
        assert r.status_code == 404

    def test_path_param_ignored(self, client, tree):
        r = client.get("/files/download", query_string={"path": str(tree.analyzed / ROOT), "kind": "analysis"})
        assert r.status_code == 404

    @pytest.mark.parametrize("bad", ["../secret.txt", "/SECRET_ABS", "_Personal/" + PERS, "..", "a\\b.txt"])
    def test_manifest_output_with_separators_refused(self, client, tree, bad):
        secret = tree.root / "secret.txt"
        secret.write_text("SECRET", encoding="utf-8")
        bad = bad.replace("/SECRET_ABS", str(secret))
        m = json.loads(tree.manifest_path.read_text())
        m["Evil.txt"] = _entry(bad, "2026-12-06")
        tree.manifest_path.write_text(json.dumps(m), encoding="utf-8")
        for kind in ("analysis", "transcript"):
            r = client.get(f"/files/download?aid={file_tags.analysis_id('Evil.txt')}&kind={kind}")
            assert r.status_code == 404
            assert b"SECRET" not in r.data and b"Synthetic" not in r.data

    def test_manifest_key_with_traversal_refused(self, client, tree):
        (tree.processed / "secret.txt").write_text("SECRET", encoding="utf-8")
        m = json.loads(tree.manifest_path.read_text())
        key = "../_Processed/secret.txt"
        m[key] = _entry(ROOT, "2026-12-06")
        tree.manifest_path.write_text(json.dumps(m), encoding="utf-8")
        r = client.get(f"/files/download?aid={file_tags.analysis_id(key)}&kind=transcript")
        assert r.status_code == 404 and b"SECRET" not in r.data

    def test_symlink_escape_refused(self, client, tree, tmp_path):
        outside = tmp_path / "outside.txt"
        outside.write_text("OUTSIDE", encoding="utf-8")
        os.symlink(outside, tree.analyzed / "Link [ANALYZED].txt")
        os.symlink(outside, tree.processed / "2026-12" / "Link.txt")
        m = json.loads(tree.manifest_path.read_text())
        m["Link.txt"] = _entry("Link [ANALYZED].txt", "2026-12-06")
        tree.manifest_path.write_text(json.dumps(m), encoding="utf-8")
        for kind in ("analysis", "transcript"):
            r = client.get(f"/files/download?aid={file_tags.analysis_id('Link.txt')}&kind={kind}")
            assert r.status_code == 404 and b"OUTSIDE" not in r.data

    @pytest.mark.parametrize("kind", ["analysis", "transcript"])
    def test_quarantined_personal_refused_like_unknown(self, client, tree, kind):
        r = _dl(client, PERS_SRC, kind)
        unknown = client.get(f"/files/download?aid=deadbeef0000&kind={kind}")
        assert r.status_code == 404
        assert r.data == unknown.data
        assert b"raw personal" not in r.data and b"Career" not in r.data

    @pytest.mark.parametrize("kind", ["analysis", "transcript"])
    def test_manual_personal_tag_refused_before_move(self, client, tree, kind):
        file_tags.set(AID[ROOT_SRC], scope="personal")
        r = _dl(client, ROOT_SRC, kind)
        assert r.status_code == 404 and b"raw siemens" not in r.data

    @pytest.mark.parametrize("kind", ["analysis", "transcript"])
    def test_model_personal_scope_refused(self, client, tree, kind):
        (tree.analyzed / ROOT).write_text(_doc(scope="personal"), encoding="utf-8")
        assert _dl(client, ROOT_SRC, kind).status_code == 404

    def test_personal_in_processed_root_ignored(self, client, tree):
        # A personal raw source must never resolve, even if the manifest key matches it.
        assert _dl(client, PERS_SRC, "transcript").status_code == 404

    @pytest.mark.parametrize("kind", ["analysis", "transcript"])
    def test_unreadable_sidecar_fails_closed(self, client, tree, kind):
        tree.config.file_tags_path.write_text("{not json", encoding="utf-8")
        r = _dl(client, ROOT_SRC, kind)
        assert r.status_code == 503
        assert b"raw siemens" not in r.data and b"Synthetic" not in r.data
        assert "Content-Disposition" not in r.headers

    def test_read_error_clean_500(self, client, tree, monkeypatch):
        real_open = builtins.open

        def boom(file, *a, **kw):
            if str(file).endswith(ROOT_SRC):
                raise OSError(11, "Resource deadlock avoided")
            return real_open(file, *a, **kw)

        monkeypatch.setattr(builtins, "open", boom)
        r = _dl(client, ROOT_SRC, "transcript")
        assert r.status_code == 500
        body = r.get_data(as_text=True)
        assert "Traceback" not in body and "raw siemens" not in body
        assert "Content-Disposition" not in r.headers
