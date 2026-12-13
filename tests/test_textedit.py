"""textedit.replace_text — exact, hash-guarded, owner-only text replacement
in a note body, and its CLI (`brain edit`) and MCP (`replace_text`)
surfaces. All content is synthetic."""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import json
import multiprocessing
import os
import unittest
from unittest.mock import patch

from brain import cli, commandpolicy, frontmatter, mcp_server, textedit, writepolicy
from brain.remote_gateway import scopes
from brain.update import AmbiguousNoteIdError, UpdateError
from tests.helpers import TempVault


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def audit_text(config):
    return "".join(p.read_text() for p in config.logs_dir.glob("brain-audit-*.log"))


class Base(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()
        self.path = self.vault.write_note(
            "60_KNOWLEDGE", "n.md", id="knowledge-n", type="knowledge",
            body="First line with [[example]].\nSecond line.\nSecond line.\n")

    def tearDown(self):
        self.vault.cleanup()

    def edit(self, old, new, **kw):
        kw.setdefault("if_match", sha(self.path))
        return textedit.replace_text(self.config, "knowledge-n", old, new, **kw)


class TestReplace(Base):
    def test_dry_run_writes_nothing_and_returns_hash_and_diff(self):
        before = self.path.read_bytes()
        r = textedit.replace_text(self.config, "knowledge-n", "[[example]]", "`[[example]]`", dry_run=True)
        self.assertFalse(r.applied)
        self.assertEqual(r.before_sha256, sha(self.path))
        self.assertIn("+First line with `[[example]]`.", r.diff)
        self.assertEqual(self.path.read_bytes(), before)

    def test_apply_requires_if_match(self):
        with self.assertRaises(textedit.TextEditError):
            textedit.replace_text(self.config, "knowledge-n", "First", "1st")

    def test_stale_if_match_is_refused(self):
        stale = sha(self.path)
        self.path.write_text(self.path.read_text() + "edit by someone else\n")
        with self.assertRaises(textedit.TextEditError) as ctx:
            self.edit("First", "1st", if_match=stale)
        self.assertIn("changed since it was last read", str(ctx.exception))

    def test_apply_replaces_once_and_reports_hashes(self):
        r = self.edit("[[example]]", "`[[example]]`")
        self.assertTrue(r.applied)
        self.assertEqual(r.after_sha256, sha(self.path))
        self.assertIn("`[[example]]`", self.path.read_text())

    def test_zero_matches_refused(self):
        with self.assertRaises(textedit.TextEditError):
            self.edit("not there", "x")

    def test_multiple_matches_refused_by_default(self):
        with self.assertRaises(textedit.TextEditError) as ctx:
            self.edit("Second line.", "2nd line.")
        self.assertIn("2 time(s)", str(ctx.exception))

    def test_expected_count_replaces_every_occurrence(self):
        self.edit("Second line.", "2nd line.", expected_count=2)
        self.assertEqual(self.path.read_text().count("2nd line."), 2)

    def test_frontmatter_is_never_matched_or_rewritten(self):
        raw = self.path.read_text()
        prefix = raw[: raw.index("# Title")]
        with self.assertRaises(textedit.TextEditError):
            self.edit("knowledge-n", "knowledge-other")  # only in frontmatter
        self.edit("Second line.\nSecond line.", "Lines.")
        self.assertTrue(self.path.read_text().startswith(prefix))

    def test_crlf_and_mode_are_preserved(self):
        self.path.write_bytes(self.path.read_bytes().replace(b"\n", b"\r\n"))
        os.chmod(self.path, 0o640)
        self.edit("First line", "Opening line")
        data = self.path.read_bytes()
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o640)

    def test_inverse_edit_restores_identical_bytes(self):
        original = self.path.read_bytes()
        r = self.edit("[[example]]", "`[[example]]`")
        textedit.replace_text(self.config, "knowledge-n", "`[[example]]`", "[[example]]",
                              if_match=r.after_sha256)
        self.assertEqual(self.path.read_bytes(), original)

    def test_audit_records_hashes_without_text(self):
        self.edit("[[example]]", "`[[example]]`")
        log = audit_text(self.config)
        self.assertIn("event=note.text_replace", log)
        self.assertIn("id=knowledge-n", log)
        self.assertNotIn("example", log)

    def test_index_follows_the_edit(self):
        self.edit("Second line.\nSecond line.", "Distinctiveword here.")
        from brain import search
        hits = search.search(self.config, "Distinctiveword")
        self.assertTrue(any("knowledge-n" in str(h) for h in hits))

    def test_empty_and_identical_inputs_refused(self):
        for old, new in (("", "x"), ("First", "First")):
            with self.assertRaises(textedit.TextEditError):
                self.edit(old, new)

    def test_secret_in_new_text_refused(self):
        with self.assertRaises(writepolicy.WritePolicyError):
            self.edit("First", "password = hunter2hunter2")

    def test_secret_assembled_by_joining_text_is_refused(self):
        self.path.write_text(self.path.read_text() + "AKIAABCDEFGH IJKLMNOP\n")
        with self.assertRaises(writepolicy.WritePolicyError):
            self.edit("GH IJ", "GHIJ")

    def test_existing_secret_elsewhere_does_not_block(self):
        self.path.write_text(self.path.read_text() + "AKIAABCDEFGHIJKLMNOP\n")
        self.edit("First line", "Opening line")


class TestLinks(Base):
    def test_cannot_introduce_invalid_link(self):
        with self.assertRaises(writepolicy.WritePolicyError):
            self.edit("[[example]]", "[[None]]")
        self.assertIn("[[example]]", self.path.read_text())

    def test_existing_invalid_link_does_not_block_and_can_be_repaired(self):
        self.path.write_text(self.path.read_text() + "Bad [x](./undefined.md) here.\n")
        self.edit("First line", "Opening line")  # unrelated edit still works
        self.edit("[x](./undefined.md)", "[[knowledge-n]]")
        self.assertNotIn("undefined", self.path.read_text())

    def test_unresolved_target_is_a_warning_not_a_refusal(self):
        r = self.edit("[[example]]", "[[knowledge-future]]")
        self.assertTrue(r.applied)
        self.assertEqual(len(r.warnings), 1)

    def test_warnings_do_not_reveal_hidden_notes(self):
        self.vault.write_note("60_KNOWLEDGE", "hidden.md", id="knowledge-hidden", type="knowledge",
                              owner_principal="principal:ania")
        hidden = textedit.replace_text(self.config, "knowledge-n", "[[example]]", "[[knowledge-hidden]]",
                                       dry_run=True)
        absent = textedit.replace_text(self.config, "knowledge-n", "[[example]]", "[[knowledge-absent]]",
                                       dry_run=True)
        self.assertEqual(len(hidden.warnings), 1)
        self.assertEqual(hidden.warnings, absent.warnings)

    def test_warnings_never_probe_paths_outside_the_vault(self):
        outside = self.vault.state_dir / "probe.txt"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("x")
        rel = os.path.relpath(outside, self.path.parent)
        exists = textedit.replace_text(self.config, "knowledge-n", "[[example]]", f"[x]({rel})", dry_run=True)
        missing = textedit.replace_text(self.config, "knowledge-n", "[[example]]", f"[x]({rel}.nope)",
                                        dry_run=True)
        self.assertEqual(len(exists.warnings), 1)
        self.assertEqual(exists.warnings, missing.warnings)


class TestHistory(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()

    def tearDown(self):
        self.vault.cleanup()

    def _edit(self, note_id, path, old, new, **kw):
        return textedit.replace_text(self.config, note_id, old, new, if_match=sha(path), **kw)

    def test_handoff_needs_a_technical_correction(self):
        p = self.vault.write_note("30_PROJECTS/ACTIVE", "project-x-handoff.md", id="handoff-project-x",
                                  type="document", tags=["handoff"], body="Mentions [[example]] once.")
        with self.assertRaises(textedit.TextEditError):
            self._edit("handoff-project-x", p, "[[example]]", "`[[example]]`")
        r = self._edit("handoff-project-x", p, "[[example]]", "`[[example]]`",
                       technical_correction="escape-link-example")
        self.assertTrue(r.protected)
        self.assertIn("event=note.technical_correction", audit_text(self.config))
        self.assertIn("reason=escape-link-example", audit_text(self.config))

    def test_technical_correction_cannot_change_words(self):
        p = self.vault.write_note("50_TIMELINE", "e.md", id="event-x", type="event",
                                  body="It happened on Monday.")
        with self.assertRaises(textedit.TextEditError) as ctx:
            self._edit("event-x", p, "Monday", "Tuesday", technical_correction="fix-day")
        self.assertIn("not the words", str(ctx.exception))

    def test_technical_correction_may_change_a_link_target(self):
        p = self.vault.write_note("50_TIMELINE", "e.md", id="event-x", type="event",
                                  body="See [notes](./undefined.md).")
        self._edit("event-x", p, "[notes](./undefined.md)", "[notes](./e.md)",
                   technical_correction="repair-link-target")

    def test_archive_section_is_protected_but_text_above_is_not(self):
        p = self.vault.write_note("30_PROJECTS/ACTIVE", "project-x.md", id="project-x", type="project",
                                  status="active",
                                  body="## Current state\n\nNow [[a]].\n\n## Archive\n\nThen [[b]].\n")
        self._edit("project-x", p, "Now [[a]]", "Now `[[a]]`")
        with self.assertRaises(textedit.TextEditError):
            self._edit("project-x", p, "Then [[b]]", "Then `[[b]]`")
        self._edit("project-x", p, "Then [[b]]", "Then `[[b]]`", technical_correction="escape-example")

    def test_text_after_the_archive_section_is_not_history(self):
        p = self.vault.write_note("30_PROJECTS/ACTIVE", "project-x.md", id="project-x", type="project",
                                  status="active",
                                  body="## Archive\n\nOld [[b]].\n\n## Update (2026-01-02)\n\nNew tpyo.\n")
        r = self._edit("project-x", p, "tpyo", "typo")
        self.assertFalse(r.protected)

    def test_project_title_is_refused(self):
        p = self.vault.write_note("30_PROJECTS/ACTIVE", "project-x.md", id="project-x", type="project",
                                  status="active", title="Old Name", body="Text.")
        with self.assertRaises(textedit.TextEditError) as ctx:
            self._edit("project-x", p, "# Old Name", "# New Name")
        self.assertIn("project update --name", str(ctx.exception))

    def test_reason_code_is_validated(self):
        p = self.vault.write_note("50_TIMELINE", "e.md", id="event-x", type="event", body="[[a]]")
        for bad in ("", "Has Spaces", "x" * 41, "free text: anything"):
            with self.subTest(bad=bad), self.assertRaises(textedit.TextEditError):
                self._edit("event-x", p, "[[a]]", "`[[a]]`", technical_correction=bad)


class TestPermissions(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()
        self.path = self.vault.write_note(
            "60_KNOWLEDGE", "shared.md", id="knowledge-shared", type="knowledge",
            body="Shared text.", owner_principal="principal:marcin", audience=["principal:ania"])

    def tearDown(self):
        self.vault.cleanup()

    def test_audience_member_cannot_edit(self):
        other = dataclasses.replace(self.config, acting_principal="principal-ania")
        with self.assertRaises(UpdateError):
            textedit.replace_text(other, "knowledge-shared", "Shared", "Changed", if_match=sha(self.path))
        self.assertIn("Shared text.", self.path.read_text())
        self.assertIn("note.write.denied", audit_text(self.config))

    def test_stranger_cannot_even_learn_the_note_exists(self):
        stranger = dataclasses.replace(self.config, acting_principal="principal-nobody")
        with self.assertRaises(FileNotFoundError) as known:
            textedit.replace_text(stranger, "knowledge-shared", "Shared", "x", dry_run=True)
        with self.assertRaises(FileNotFoundError) as unknown:
            textedit.replace_text(stranger, "knowledge-absent", "Shared", "x", dry_run=True)
        self.assertEqual(str(known.exception).replace("knowledge-shared", "ID"),
                         str(unknown.exception).replace("knowledge-absent", "ID"))

    def test_duplicate_id_is_refused(self):
        self.vault.write_note("20_AREAS", "copy.md", id="knowledge-shared", type="knowledge", body="Shared text.")
        with self.assertRaises(AmbiguousNoteIdError):
            textedit.replace_text(self.config, "knowledge-shared", "Shared", "x", dry_run=True)

    def test_edit_is_a_write_command_and_a_write_tool(self):
        self.assertIn("edit", commandpolicy.WRITE)
        self.assertFalse(commandpolicy.is_allowed("read", ["edit", "x"])[0])
        self.assertTrue(commandpolicy.is_allowed("write", ["edit", "x"])[0])
        self.assertEqual(scopes.base_scope_for_tool("replace_text"), scopes.SCOPE_WRITE)
        self.assertTrue(scopes.tool_annotations("replace_text")["destructiveHint"])
        self.assertFalse(scopes.tool_annotations("update_memory")["destructiveHint"])


class TestAtomicity(Base):
    def test_failed_rename_leaves_original_and_no_temp_file(self):
        before = self.path.read_bytes()
        with patch("brain.textedit.os.replace", side_effect=OSError("disk gone")):
            with self.assertRaises(OSError):
                self.edit("First", "1st")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([p.name for p in self.path.parent.iterdir() if p.name.endswith(".tmp")], [])


def _race(root, state_dir, if_match, new, queue):
    from brain.paths import Config
    config = Config(brain_root=__import__("pathlib").Path(root),
                    state_dir=__import__("pathlib").Path(state_dir))
    try:
        textedit.replace_text(config, "knowledge-n", "First line", new, if_match=if_match)
        queue.put("ok")
    except textedit.TextEditError:
        queue.put("conflict")


class TestConcurrency(Base):
    def test_two_processes_with_the_same_hash_one_wins(self):
        start = sha(self.path)
        ctx = multiprocessing.get_context("spawn")
        queue = ctx.Queue()
        procs = [ctx.Process(target=_race, args=(str(self.vault.root), str(self.vault.state_dir),
                                                  start, f"Writer {i}", queue)) for i in range(2)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(60)
        results = sorted(queue.get(timeout=5) for _ in procs)
        self.assertEqual(results, ["conflict", "ok"])
        text = self.path.read_text()
        self.assertEqual(text.count("Writer "), 1)
        frontmatter.parse_file(self.path)  # still a valid note


class TestSurfaces(Base):
    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        env = dict(os.environ, BRAIN_ROOT=str(self.vault.root), BRAIN_STATE_DIR=str(self.vault.state_dir))
        env.pop("BRAIN_CALLER_PRINCIPAL", None)
        with patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_cli_dry_run_then_apply(self):
        rc, out, _ = self.run_cli(["edit", "knowledge-n", "--old", "[[example]]",
                                   "--new", "`[[example]]`", "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertFalse(payload["applied"])
        rc, out, _ = self.run_cli(["edit", "knowledge-n", "--old", "[[example]]", "--new",
                                   "`[[example]]`", "--if-match", payload["before_sha256"], "--json"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["applied"])

    def test_cli_refusals_exit_nonzero(self):
        rc, _, err = self.run_cli(["edit", "knowledge-n", "--old", "First", "--new", "1st"])
        self.assertEqual(rc, 1)
        self.assertIn("if_match is required", err)
        rc, _, _ = self.run_cli(["edit", "knowledge-absent", "--old", "a", "--new", "b", "--dry-run"])
        self.assertEqual(rc, 1)

    def test_bridge_passes_dash_leading_text_as_values(self):
        from brain import mcp_bridge
        argv, _ = mcp_bridge._t_replace_text({"id": "knowledge-n", "old_text": "-First",
                                               "new_text": "--x", "dry_run": True})
        self.path.write_text(self.path.read_text().replace("First line", "-First line"))
        rc, out, _ = self.run_cli(argv)
        self.assertEqual(rc, 0)
        self.assertIn("+--x line", json.loads(out)["diff"])

    def test_mcp_tool_uses_the_same_backend(self):
        r = mcp_server.tool_replace_text(self.config, "knowledge-n", "[[example]]", "`[[example]]`",
                                         dry_run=True)
        self.assertFalse(r["applied"])
        r = mcp_server.tool_replace_text(self.config, "knowledge-n", "[[example]]", "`[[example]]`",
                                         if_match=r["before_sha256"])
        self.assertTrue(r["applied"])
        self.assertIn("replace_text", mcp_server.TOOLS)


if __name__ == "__main__":
    unittest.main()
