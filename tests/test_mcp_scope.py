"""Phase 2 privacy guards on analyzer/mcp_server.py (synthetic fixtures only).

read_analysis must stay inside Analyzed/ (no traversal, no _Personal/) and must
refuse personal-scope files without echoing content; get_recent_analyses must
never list personal-scope files.
"""

from datetime import date

import pytest

mcp_server = pytest.importorskip("analyzer.mcp_server")

SECRET = "SECRET-BODY-DO-NOT-LEAK"


def _write(directory, title, scope=None, body="Normal body."):
    today = date.today().isoformat()
    fm = ["---", f"meeting_date: {today}", "workstream: SI RCA", "meeting_type: sync"]
    if scope:
        fm.append(f"scope: {scope}")
    fm += ["---", "", body]
    p = directory / f"{today}T09-00-00 - {title} - {today} [ANALYZED].txt"
    p.write_text("\n".join(fm), encoding="utf-8")
    return p


def _assert_refused(out):
    assert SECRET not in out
    assert out.startswith("File not found")


# ---- read_analysis ---------------------------------------------------------


def test_read_analysis_reads_a_normal_file(workcall):
    p = _write(workcall.analyzed, "Design Sync", scope="siemens")
    assert "Normal body." in mcp_server.read_analysis(p.name)


def test_read_analysis_reads_a_title_containing_dots(workcall):
    p = _write(workcall.analyzed, "Follow-up... next steps", scope="siemens")
    assert "Normal body." in mcp_server.read_analysis(p.name)


def test_read_analysis_rejects_parent_traversal(workcall):
    outside = workcall.root / "outside.txt"
    outside.write_text(SECRET, encoding="utf-8")
    _assert_refused(mcp_server.read_analysis("../outside.txt"))
    _assert_refused(mcp_server.read_analysis(".."))


def test_read_analysis_rejects_symlink_escaping_analyzed(workcall):
    outside = workcall.root / "outside.txt"
    outside.write_text(SECRET, encoding="utf-8")
    (workcall.analyzed / "link [ANALYZED].txt").symlink_to(outside)
    _assert_refused(mcp_server.read_analysis("link [ANALYZED].txt"))


def test_read_analysis_rejects_personal_subfolder(workcall):
    d = workcall.analyzed / "_Personal"
    d.mkdir()
    p = _write(d, "Dentist Call", body=SECRET)
    _assert_refused(mcp_server.read_analysis(f"_Personal/{p.name}"))


def test_read_analysis_rejects_absolute_path(workcall):
    outside = workcall.root / "outside.txt"
    outside.write_text(SECRET, encoding="utf-8")
    _assert_refused(mcp_server.read_analysis(str(outside)))


def test_read_analysis_refuses_personal_scope_in_root(workcall):
    p = _write(workcall.analyzed, "Dentist Call", scope="personal", body=SECRET)
    _assert_refused(mcp_server.read_analysis(p.name))


# ---- get_recent_analyses ---------------------------------------------------


def test_get_recent_analyses_excludes_personal(workcall):
    _write(workcall.analyzed, "Design Sync", scope="siemens")
    _write(workcall.analyzed, "Dentist Call", scope="personal")
    d = workcall.analyzed / "_Personal"
    d.mkdir()
    _write(d, "Therapy Session")
    out = mcp_server.get_recent_analyses(7)
    assert "Design Sync" in out
    assert "Dentist" not in out
    assert "Therapy" not in out
    assert "_Personal" not in out
