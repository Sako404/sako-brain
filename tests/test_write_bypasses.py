"""Regression tests for ways around the write rules found in review
(2026-12-13): every write is judged on the note body as it will be stored,
not on each field alone; history is decided by what no write can change;
the Archive and a project's title stay protected whatever an edit next to
them does. All content is synthetic."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import re
import unittest
from pathlib import Path

from brain import frontmatter, links, mcp_server, textedit, update, writepolicy
from brain.remote_gateway import scopes
from tests.helpers import TempVault


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def call(config, name, **arguments):
    with contextlib.redirect_stderr(io.StringIO()):
        return mcp_server.handle_request(config, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                  "params": {"name": name, "arguments": arguments}})


def active_none(path: Path) -> bool:
    body = frontmatter.parse_text(path.read_text(encoding="utf-8"), path).body
    return any(link.target == "None" for link in links.iter_links(body))


class Base(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()

    def tearDown(self):
        self.vault.cleanup()

    def notes(self) -> list[Path]:
        return [p for p in self.vault.root.rglob("*.md") if "90_SYSTEM" not in p.parts]


class TestFenceAcrossFields(Base):
    """`[[None]]` looks fenced in one field and is live once the fields are
    joined, because a fence opened in one field closes in the next."""

    def assert_refused_and_nothing_live(self, resp):
        self.assertIn("error", resp)
        self.assertIn("invalid link", resp["error"]["message"])
        self.assertFalse(any(active_none(p) for p in self.notes()))

    def test_decision(self):
        self.assert_refused_and_nothing_live(
            call(self.config, "create_decision", title="T", context="```", options="```\n[[None]]"))

    def test_timeline_event(self):
        self.assert_refused_and_nothing_live(
            call(self.config, "create_timeline_event", title="T", valid_from="2026-01-01",
                 what_happened="```", why_it_matters="```\n[[None]]"))

    def test_remember_title_and_text(self):
        self.assert_refused_and_nothing_live(
            call(self.config, "remember", type="knowledge", title="T\n```", text="```\n[[None]]"))

    def test_handoff(self):
        mcp_server.tool_create_project(self.config, id="project-x", name="X",
                                       path=str(self.vault.projects_root / "x"))
        self.assert_refused_and_nothing_live(
            call(self.config, "write_handoff", project_id="project-x", attempted="```",
                 changed="```\n[[None]]"))

    def test_two_section_updates(self):
        mcp_server.tool_create_project(self.config, id="project-x", name="X",
                                       path=str(self.vault.projects_root / "x"))
        call(self.config, "update_project_section", id="project-x", section="Current state",
             mode="replace", content="```")
        call(self.config, "update_project_section", id="project-x", section="Milestones",
             mode="replace", content="```\n[[None]]")
        self.assertFalse(any(active_none(p) for p in self.notes()))

    def test_two_appends(self):
        path = self.vault.write_note("60_KNOWLEDGE", "n.md", id="knowledge-n", type="knowledge",
                                     body="Text.")
        call(self.config, "update_memory", id="knowledge-n", append_text="```")
        call(self.config, "update_memory", id="knowledge-n", append_text="```\n[[None]]")
        self.assertFalse(active_none(path))


class TestArchiveBoundary(Base):
    BODY = "foo\n\n## Archive\n\nold words\n"

    def setUp(self):
        super().setUp()
        self.path = self.vault.write_note("60_KNOWLEDGE", "n.md", id="knowledge-n",
                                          type="knowledge", body=self.BODY)

    def edit(self, old, new):
        return textedit.replace_text(self.config, "knowledge-n", old, new, if_match=sha(self.path))

    def test_edit_ending_at_the_heading_cannot_break_it(self):
        before = self.path.read_bytes()
        with self.assertRaises(textedit.TextEditError) as ctx:
            self.edit("foo\n\n", "foo\n\nZ")
        self.assertIn("Archive", str(ctx.exception))
        self.assertEqual(self.path.read_bytes(), before)

    def test_fence_opened_above_cannot_hide_it(self):
        with self.assertRaises(textedit.TextEditError):
            self.edit("foo\n", "```\nfoo\n")

    def test_section_update_cannot_fence_it(self):
        mcp_server.tool_create_project(self.config, id="project-x", name="X",
                                       path=str(self.vault.projects_root / "x"))
        call(self.config, "update_project_section", id="project-x", section="Current state",
             mode="replace", content="first state")
        call(self.config, "update_project_section", id="project-x", section="Current state",
             mode="replace", content="second state")  # "first state" is now in the Archive
        resp = call(self.config, "update_project_section", id="project-x", section="Current state",
                    mode="replace", content="```")
        self.assertIn("error", resp)
        self.assertIn("Archive", resp["error"]["message"])
        record = next(p for p in self.notes() if "project-x" in p.read_text() and "handoff" not in p.name)
        with self.assertRaises(textedit.TextEditError):
            textedit.replace_text(self.config, "project-x", "first state", "forged",
                                  if_match=sha(record))

    def test_ordinary_edit_beside_it_still_works(self):
        r = self.edit("foo", "bar")
        self.assertTrue(r.applied)


class TestProjectTitle(Base):
    def test_edit_ending_at_the_title_cannot_rename(self):
        path = self.vault.write_note("30_PROJECTS/ACTIVE", "project-p.md", id="project-p",
                                     type="project", body="Intro text.")
        body = frontmatter.parse_text(path.read_text(), path).body
        title = re.search(r"(?m)^# .*$", body).group(0)
        rest = body[body.index(title) + len(title):][:8]
        before = path.read_bytes()
        with self.assertRaises(textedit.TextEditError) as ctx:
            textedit.replace_text(self.config, "project-p", rest, " Renamed" + rest, if_match=sha(path))
        self.assertIn("project update --name", str(ctx.exception))
        self.assertEqual(path.read_bytes(), before)


class TestHistoryIsFixed(Base):
    def test_event_stays_history_after_its_type_is_changed(self):
        path = self.vault.write_note("50_TIMELINE", "e.md", id="event-x", type="event",
                                     body="It happened on Monday.")
        update.update_memory(self.config, "event-x", set_fields={"type": "fact"})
        with self.assertRaises(textedit.TextEditError) as ctx:
            textedit.replace_text(self.config, "event-x", "Monday", "Tuesday", if_match=sha(path))
        self.assertIn("history", str(ctx.exception))

    def test_handoff_title_is_not_rewritten(self):
        path = self.vault.write_note("30_PROJECTS/ACTIVE", "h.md", id="handoff-project-x",
                                     type="document", tags=["handoff"], body="Session.")
        before = path.read_bytes()
        with self.assertRaises(update.UpdateError):
            update.update_memory(self.config, "handoff-project-x", title="Another title")
        self.assertEqual(path.read_bytes(), before)


class TestQueueTitleCut(Base):
    def test_cut_title_is_judged(self):
        fact = "x" * 70 + " `[[None]]`"
        queued = call(self.config, "queue_memory", candidate_fact=fact)
        entry_id = json.loads(queued["result"]["content"][0]["text"])["queued_id"]
        before = set(self.notes())
        resp = call(self.config, "accept_queued_memory", id=entry_id)
        self.assertIn("error", resp)
        self.assertEqual(set(self.notes()), before)


class TestAuditDetail(Base):
    def test_long_id_keeps_hashes_and_reason(self):
        long_id = "knowledge-" + "a" * 180
        path = self.vault.write_note("60_KNOWLEDGE", "long.md", id=long_id, type="knowledge",
                                     body="Some words.")
        textedit.replace_text(self.config, long_id, "Some", "Other", if_match=sha(path))
        log = "".join(p.read_text() for p in self.config.logs_dir.glob("brain-audit-*.log"))
        line = [ln for ln in log.splitlines() if "event=note.text_replace" in ln][-1]
        self.assertRegex(line, r"before=[0-9a-f]{16} after=[0-9a-f]{16} count=1")


class TestRestrictedRecord(Base):
    def setUp(self):
        super().setUp()
        self.path = self.vault.write_note("60_KNOWLEDGE", "r.md", id="knowledge-r", type="knowledge",
                                          body="Private words.")
        self.path.write_text(self.path.read_text().replace("sensitivity: normal", "sensitivity: restricted"))

    def test_needs_confirmation(self):
        before = self.path.read_bytes()
        with self.assertRaises(writepolicy.WritePolicyError):
            textedit.replace_text(self.config, "knowledge-r", "Private", "Other", if_match=sha(self.path))
        self.assertEqual(self.path.read_bytes(), before)
        r = textedit.replace_text(self.config, "knowledge-r", "Private", "Other", if_match=sha(self.path),
                                  confirm_restricted=True)
        self.assertTrue(r.applied)

    def test_confirmation_needs_the_restricted_scope(self):
        needed = scopes.required_scopes("replace_text", {"id": "knowledge-r", "confirm_restricted": True})
        self.assertIn(scopes.SCOPE_RESTRICTED, needed)

    def test_mcp_tool_offers_the_confirmation(self):
        schema = mcp_server.TOOLS["replace_text"][1]
        self.assertIn("confirm_restricted", schema["properties"])


class TestLineEnds(Base):
    def test_line_separator_cannot_hide_a_link(self):
        for text in ("intro ```\n[[None]]", "intro\x85```\n[[None]]", "```x`\n[[None]]"):
            with self.subTest(text=repr(text)):
                resp = call(self.config, "remember", type="knowledge", title="T", text=text)
                self.assertIn("error", resp)
                self.assertIn("invalid", resp["error"]["message"])
                self.assertIn("'None'", resp["error"]["message"])


class TestCodexSnippet(unittest.TestCase):
    def test_everything_is_inside_the_managed_block(self):
        text = (Path(__file__).resolve().parents[1] / "brain" / "integrations" / "codex"
                / "AGENTS_SNIPPET.md").read_text()
        self.assertEqual(text.split("<!-- sako-brain:end -->", 1)[1].strip(), "")
        self.assertIn("Write a link only", text.split("<!-- sako-brain:end -->", 1)[0])


if __name__ == "__main__":
    unittest.main()
