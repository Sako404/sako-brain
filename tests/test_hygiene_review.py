"""Behavioural regressions from the independent PR 89 audit. Synthetic data only."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import unittest
from unittest.mock import patch

from brain import audit, frontmatter, handoff, mcp_server, memoryops, projectops, textedit, update, writepolicy
from tests.helpers import TempVault


class ReviewCase(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()
        self.path = self.vault.write_note("60_KNOWLEDGE", "n.md", id="knowledge-n",
                                          type="knowledge", body="Original words.")

    def tearDown(self):
        self.vault.cleanup()

    def edit(self, old="Original", new="Changed", **kw):
        return textedit.replace_text(self.config, "knowledge-n", old, new,
                                    if_match=hashlib.sha256(self.path.read_bytes()).hexdigest(), **kw)

    def call(self, tool_name, **arguments):
        with contextlib.redirect_stderr(io.StringIO()):
            response = mcp_server.handle_request(self.config, {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments}})
        self.assertNotIn("error", response)
        return json.loads(response["result"]["content"][0]["text"])

    def log(self):
        return "".join(p.read_text() for p in self.config.logs_dir.glob("brain-audit-*.log"))

    def project(self):
        result = self.call("create_project", id="project-x", name="X",
                           path=str(self.vault.projects_root / "x"))
        return self.config.brain_root / result["created_path"]


class TestSecretIdentity(ReviewCase):
    def test_replacing_a_secret_by_same_category_is_refused_without_logging_values(self):
        old, new = "AKIA" + "A" * 16, "AKIA" + "B" * 16
        self.path.write_text(self.path.read_text() + old + "\n")
        before = self.path.read_bytes()
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                with self.assertRaises(writepolicy.WritePolicyError) as ctx:
                    self.edit(old, new, dry_run=dry_run)
                self.assertNotIn(old, str(ctx.exception) + self.log())
                self.assertNotIn(new, str(ctx.exception) + self.log())
                self.assertEqual(self.path.read_bytes(), before)

    def test_unchanged_secret_does_not_block_but_duplicating_it_does(self):
        token = "AKIA" + "A" * 16
        self.path.write_text(self.path.read_text() + token + "\n")
        self.edit()
        with self.assertRaises(writepolicy.WritePolicyError):
            self.edit("words.", "words. " + token)


class TestMarkdownWarnings(ReviewCase):
    def test_explicit_principal_controls_update_and_filing_warnings(self):
        self.vault.write_note("60_KNOWLEDGE", "own.md", id="knowledge-own", type="knowledge",
                              owner_principal="principal:ania")
        self.vault.write_note("00_INBOX", "filed.md", id="knowledge-filed", type="knowledge",
                              owner_principal="principal:ania", body="[private](../60_KNOWLEDGE/n.md)")
        token = writepolicy.collect_warnings()
        try:
            update.update_memory(self.config, "knowledge-own", principal_id="principal-ania",
                                 append_text="[private](./n.md)")
            memoryops.file_note(self.config, "knowledge-filed", principal_id="principal-ania")
        finally:
            warnings = writepolicy.collected_warnings(token)
        self.assertEqual(len(warnings), 2)
        self.assertTrue(all("no note you can see" in w for w in warnings))

    def test_every_note_write_warns_for_missing_markdown_target(self):
        self.project()
        text = "See [future](./missing.md)."
        rows = [
            ("remember", dict(type="knowledge", title="Inbox", text=text)),
            ("create_memory_note", dict(type="knowledge", title="Filed", text=text)),
            ("update_memory", dict(id="knowledge-n", append_text=text)),
            ("create_decision", dict(title="Decision", context=text)),
            ("create_timeline_event", dict(title="Event", valid_from="2026-01-01", what_happened=text)),
            ("write_handoff", dict(project_id="project-x", next_action=text)),
            ("update_project_section", dict(id="project-x", section="Current state", mode="replace", content=text)),
            ("close_project", dict(id="project-x", summary=text)),
        ]
        for name, args in rows:
            with self.subTest(tool=name):
                result = self.call(name, **args)
                self.assertTrue(result.get("warnings"), name)

    def test_markdown_resolution_uses_destination_and_visibility(self):
        self.vault.write_note("60_KNOWLEDGE", "hidden.md", id="knowledge-hidden", type="knowledge",
                              owner_principal="principal:ania")
        for target, count in (("n.md", 0), ("hidden.md", 1), ("absent.md", 1), ("../../outside.md", 1)):
            with self.subTest(target=target):
                result = self.call("create_memory_note", type="knowledge", title=target,
                                   text=f"[target](./{target})")
                self.assertEqual(len(result.get("warnings", [])), count)

    def test_queue_defers_path_resolution_and_accept_checks_actual_inbox(self):
        queued = self.call("queue_memory", candidate_fact="[future](./missing.md)")
        self.assertTrue(queued.get("warnings"))
        accepted = self.call("accept_queued_memory", id=queued["queued_id"], title="Accepted")
        self.assertTrue(accepted.get("warnings"))


class TestAuditOutcomes(ReviewCase):
    def test_success_has_durable_started_and_completed_records(self):
        with patch.object(audit.os, "fsync", wraps=os.fsync) if hasattr(audit, "os") else contextlib.nullcontext() as sync:
            self.edit()
        self.assertIn("event=note.text_replace.started ", self.log())
        self.assertIn("event=note.text_replace.completed ", self.log())
        self.assertIsNotNone(sync)
        self.assertGreaterEqual(sync.call_count, 2)

    def test_failed_replace_is_explicitly_unchanged(self):
        before = self.path.read_bytes()
        with patch.object(textedit, "_atomic_write", side_effect=OSError("synthetic failure")):
            with self.assertRaises(OSError):
                self.edit()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertIn("event=note.text_replace.started ", self.log())
        self.assertIn("event=note.text_replace.failed ", self.log())
        self.assertIn("outcome=unchanged", self.log())
        self.assertNotIn(".completed", self.log())

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX process interruption")
    def test_interruption_before_or_after_replace_is_pending_not_success(self):
        for after in (False, True):
            with self.subTest(after_replace=after):
                before = self.path.read_bytes()
                real_write = textedit._atomic_write
                pid = os.fork()
                if pid == 0:
                    def interrupt(path, text):
                        if after:
                            real_write(path, text)
                        os._exit(77)
                    with patch.object(textedit, "_atomic_write", side_effect=interrupt):
                        self.edit()
                    os._exit(78)
                _, status = os.waitpid(pid, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 77)
                self.assertEqual(self.path.read_bytes() != before, after)
                log = self.log()
                self.assertIn("event=note.text_replace.started ", log)
                self.assertNotIn(".completed", log)
                self.assertNotIn(".failed", log)
                # The last started record permits classifying the file after a crash.
                last = log.splitlines()[-1]
                digest = hashlib.sha256(self.path.read_bytes()).hexdigest()[:16]
                self.assertIn(("after=" if after else "before=") + digest, last)

    def test_confirmation_failure_reports_applied_file_and_incomplete_audit(self):
        real_log = audit.log_event
        def fail_confirmation(config, **kw):
            if kw["event"].endswith(".completed"):
                raise OSError("synthetic confirmation failure")
            return real_log(config, **kw)
        with patch.object(audit, "log_event", side_effect=fail_confirmation):
            result = self.edit()
        self.assertTrue(result.applied)
        self.assertTrue(any("audit" in w for w in result.warnings))
        self.assertIn("outcome=applied", self.log())
        self.assertIn("Changed words.", self.path.read_text())


class TestManagedSections(ReviewCase):
    def test_type_change_and_shadow_append_in_one_call_is_refused(self):
        p = self.vault.write_note("30_PROJECTS", "legacy.md", id="legacy", type="project",
                                  body="## Current state\nOriginal state.")
        before = p.read_bytes()
        with self.assertRaises(writepolicy.WritePolicyError):
            update.update_memory(self.config, "legacy", set_fields={"type": "knowledge"},
                                 append_text="## Current state\nForged")
        self.assertEqual(p.read_bytes(), before)

    def test_changing_type_does_not_disable_registered_project_protection(self):
        p = self.project()
        projectops.update_section(self.config, "project-x", "Current state", "replace", "Original state.")
        update.update_memory(self.config, "project-x", set_fields={"type": "knowledge"})
        with self.assertRaises(textedit.TextEditError):
            textedit.replace_text(self.config, "project-x", "Original state.", "Rewritten.",
                                  if_match=hashlib.sha256(p.read_bytes()).hexdigest())

    def test_append_cannot_insert_a_shadow_managed_section(self):
        self.project()
        with self.assertRaises(writepolicy.WritePolicyError):
            update.update_memory(self.config, "project-x", append_text="## Current state\nForged")

    def test_every_managed_section_uses_section_update_instead_of_text_edit(self):
        p = self.project()
        for section in projectops.PROJECT_SECTION_ALLOWLIST:
            with self.subTest(section=section):
                original = f"Unique {section}."
                projectops.update_section(self.config, "project-x", section, "replace", original)
                before = p.read_bytes()
                with self.assertRaises(textedit.TextEditError):
                    textedit.replace_text(self.config, "project-x", original, "Rewritten.",
                                          if_match=hashlib.sha256(before).hexdigest())
                self.assertEqual(p.read_bytes(), before)
                projectops.update_section(self.config, "project-x", section, "replace", "Next state.")
                self.assertIn(original, frontmatter.parse_file(p).body)

    def test_new_heading_cannot_shadow_a_managed_section(self):
        p = self.project()
        old = "\n\n## Current state"
        self.assertIn(old, p.read_text())
        with self.assertRaises(textedit.TextEditError):
            textedit.replace_text(self.config, "project-x", old,
                "\n\n## Current state\nForged\n\n## Current state", if_match=hashlib.sha256(p.read_bytes()).hexdigest())

    def test_project_title_insertion_review_regression(self):
        p = self.project()
        body = frontmatter.parse_file(p).body
        with self.assertRaises(textedit.TextEditError):
            textedit.replace_text(self.config, "project-x", "\n", "\n# New title\n",
                                  expected_count=body.count("\n"), if_match=hashlib.sha256(p.read_bytes()).hexdigest())

    def test_crlf_archive_review_regression(self):
        self.path.write_bytes(self.path.read_bytes().replace(b"\n", b"\r\n") + b"\r\n## Archive\r\nHistorical text.\r\n")
        before = self.path.read_bytes()
        with self.assertRaises(textedit.TextEditError):
            self.edit("Historical text.", "Forged text.")
        self.assertEqual(self.path.read_bytes(), before)


class TestHandoffHistory(ReviewCase):
    def test_new_session_cannot_turn_previous_sessions_into_code(self):
        self.project()
        self.call("write_handoff", project_id="project-x", changed="Historical words.")
        p = handoff.handoff_path(self.config, "project-x")
        before = p.read_bytes()
        with self.assertRaises(writepolicy.WritePolicyError):
            mcp_server.tool_write_handoff(self.config, project_id="project-x", next_action="```")
        self.assertEqual(p.read_bytes(), before)

    def test_balanced_code_in_new_session_keeps_history_unchanged(self):
        self.project()
        self.call("write_handoff", project_id="project-x", changed="Historical words.")
        p = handoff.handoff_path(self.config, "project-x")
        old = frontmatter.parse_file(p).body.split("## Session", 1)[1]
        self.call("write_handoff", project_id="project-x", next_action="```\nexample\n```")
        self.assertTrue(frontmatter.parse_file(p).body.endswith(old))
