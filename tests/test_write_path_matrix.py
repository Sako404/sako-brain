"""Every write path, classified by how it judges the link targets in the text
it writes — generated from the tool registry, so a new write tool cannot
appear without a row here. Each row is then checked by behaviour, not by
reading the code: an invalid target ([[None]]) is refused and a target the
caller cannot see is reported as a warning in the tool's result. All
content is synthetic."""
from __future__ import annotations

import contextlib
import io
import subprocess
import unittest
from unittest.mock import patch

from brain import mcp_bridge, mcp_server, memoryqueue, writepolicy
from brain.remote_gateway import scopes
from tests.helpers import TempVault

NEW_TEXT = "new_text"            # the text is new: scan_write_text, refuse + warn
EDIT = "edit"                    # judged on what the edit adds (textedit / update_section)
NO_LINK_TEXT = "no_link_text"    # writes no body text a link could be in
RESCANNED = "rescanned"          # writes text queued earlier: judged again on accept

# tool -> (class, argument that carries the text, other arguments)
MATRIX = {
    "remember": (NEW_TEXT, "text", {"type": "fact", "title": "T"}),
    "create_memory_note": (NEW_TEXT, "text", {"type": "knowledge", "title": "T"}),
    "update_memory": (NEW_TEXT, "append_text", {"id": "knowledge-n"}),
    "queue_memory": (NEW_TEXT, "candidate_fact", {}),
    "reject_queued_memory": (NEW_TEXT, "note", None),
    "write_handoff": (NEW_TEXT, "next_action", {"project_id": "project-x"}),
    "create_decision": (NEW_TEXT, "context", {"title": "T"}),
    "create_timeline_event": (NEW_TEXT, "what_happened", {"title": "T", "valid_from": "2026-01-01"}),
    "close_project": (NEW_TEXT, "summary", None),
    "update_project_section": (EDIT, "content", None),
    "replace_text": (EDIT, "new_text", None),
    "accept_queued_memory": (RESCANNED, None, None),
    "create_project": (NO_LINK_TEXT, None, None),
    "update_project_status": (NO_LINK_TEXT, None, None),
    "update_project_path": (NO_LINK_TEXT, None, None),
    "reconcile_backlog": (NO_LINK_TEXT, None, None),
    "file_inbox_note": (NO_LINK_TEXT, None, None),
}


def call(config, name, **arguments):
    """One tool call through the in-process server's own dispatcher, so the
    warnings it collects are part of the result exactly as a client sees."""
    with contextlib.redirect_stderr(io.StringIO()):  # the CLI-facing copy of each warning
        return mcp_server.handle_request(config, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                  "params": {"name": name, "arguments": arguments}})


class TestMatrix(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()
        self.vault.write_note("60_KNOWLEDGE", "n.md", id="knowledge-n", type="knowledge", body="Text.")
        mcp_server.tool_create_project(self.config, id="project-x", name="X",
                                       path=str(self.vault.projects_root / "x"))

    def tearDown(self):
        self.vault.cleanup()

    def test_every_write_tool_is_classified(self):
        self.assertEqual(set(MATRIX), set(scopes.WRITE_TOOLS))

    def _new_text_rows(self):
        for name, (kind, field, extra) in MATRIX.items():
            if kind == NEW_TEXT and extra is not None:
                yield name, field, extra

    def test_new_text_paths_refuse_an_invalid_target(self):
        for name, field, extra in self._new_text_rows():
            with self.subTest(tool=name):
                resp = call(self.config, name, **extra, **{field: "See [[None]]."})
                self.assertIn("error", resp)
                self.assertIn("invalid", resp["error"]["message"])

    def test_new_text_paths_warn_about_a_target_nobody_can_see(self):
        for name, field, extra in self._new_text_rows():
            with self.subTest(tool=name):
                resp = call(self.config, name, **extra, **{field: "See [[knowledge-nowhere]]."})
                self.assertNotIn("error", resp, resp)
                text = resp["result"]["content"][0]["text"]
                self.assertIn("knowledge-nowhere", text)
                self.assertIn('"warnings"', text)

    def test_existing_target_gives_no_warning(self):
        resp = call(self.config, "remember", type="fact", title="T", text="See [[knowledge-n]].")
        self.assertNotIn('"warnings"', resp["result"]["content"][0]["text"])

    def test_hidden_target_warns_exactly_like_a_missing_one(self):
        self.vault.write_note("60_KNOWLEDGE", "h.md", id="knowledge-hidden", type="knowledge",
                              owner_principal="principal:ania")
        texts = []
        for target in ("knowledge-hidden", "knowledge-absent"):
            resp = call(self.config, "remember", type="fact", title=f"T {target}",
                        text=f"See [[{target}]].")
            texts.append(resp["result"]["content"][0]["text"].count("points at no note you can see"))
        self.assertEqual(texts, [1, 1])

    def test_closing_and_rejecting_refuse_an_invalid_target(self):
        resp = call(self.config, "close_project", id="project-x", summary="Done, see [[None]].")
        self.assertIn("error", resp)
        entry = memoryqueue.add(self.config, candidate_fact="A fact.")
        resp = call(self.config, "reject_queued_memory", id=entry.id, note="dup of [[None]]")
        self.assertIn("error", resp)

    def test_accepting_an_old_queued_entry_judges_it_again(self):
        # Queued before the rule existed: written straight to the queue.
        entry = memoryqueue.add(self.config, candidate_fact="Decided, see [[None]].")
        resp = call(self.config, "accept_queued_memory", id=entry.id)
        self.assertIn("error", resp)
        self.assertEqual([e.status for e in memoryqueue.list_all(self.config)
                          if e.id == entry.id], ["pending"])

    def test_edit_paths_refuse_what_the_edit_adds(self):
        resp = call(self.config, "update_project_section", id="project-x", section="Current state",
                    mode="append", content="Now [[None]].")
        self.assertIn("error", resp)
        resp = call(self.config, "replace_text", id="knowledge-n", old_text="Text.",
                    new_text="[[None]]", dry_run=True)
        self.assertIn("error", resp)

    def test_section_update_warns_like_the_others(self):
        resp = call(self.config, "update_project_section", id="project-x", section="Current state",
                    mode="append", content="Now see [[knowledge-nowhere]].")
        self.assertIn('"warnings"', resp["result"]["content"][0]["text"])


class TestBridgeCarriesWarnings(unittest.TestCase):
    """The bridge (Claude Code, Codex and the remote gateway) runs the CLI,
    which prints each warning on stderr; the bridge must return them in the
    result under the same key as the in-process server."""

    def _proc(self, stdout, stderr="", rc=0):
        return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)

    def test_warning_lines_become_a_warnings_list(self):
        stderr = (writepolicy.WARNING_PREFIX + "wikilink [[x]] points at no note you can see\n"
                  "some other diagnostic\n")
        with patch.object(mcp_bridge, "_run_brain",
                          side_effect=lambda argv, stdin_data=None: (
                              mcp_bridge._collect_stderr_warnings(stderr),
                              self._proc('{"created_path": "a.md"}', stderr))[1]):
            result = mcp_bridge._execute_tool("remember", {"type": "fact", "title": "T", "text": "x"})
        self.assertEqual(result["warnings"], ["wikilink [[x]] points at no note you can see"])
        self.assertEqual(result["created_path"], "a.md")

    def test_no_warnings_key_when_there_are_none(self):
        with patch.object(mcp_bridge, "_run_brain",
                          return_value=self._proc('{"created_path": "a.md"}')):
            result = mcp_bridge._execute_tool("remember", {"type": "fact", "title": "T", "text": "x"})
        self.assertNotIn("warnings", result)

    def test_run_brain_collects_warnings_from_a_successful_cli_call(self):
        stderr = writepolicy.WARNING_PREFIX + "wikilink [[x]] points at no note you can see\n"
        done = self._proc('{"created_path": "a.md"}', stderr)
        with patch("subprocess.run", return_value=done):
            result = mcp_bridge._execute_tool("remember", {"type": "fact", "title": "T", "text": "x"})
        self.assertEqual(result["warnings"], ["wikilink [[x]] points at no note you can see"])

    def test_real_subprocess_path_collects_from_stderr(self):
        token = mcp_bridge._CALL_WARNINGS.set([])
        try:
            mcp_bridge._collect_stderr_warnings(writepolicy.WARNING_PREFIX + "one\nnoise\n")
            self.assertEqual(mcp_bridge._CALL_WARNINGS.get(), ["one"])
        finally:
            mcp_bridge._CALL_WARNINGS.reset(token)


class TestDecisionId(unittest.TestCase):
    """2026-12-13 root cause of [[None]]: a caller read `id` from the
    create_decision result, which had only `created_path`."""

    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()

    def tearDown(self):
        self.vault.cleanup()

    def test_result_carries_the_id_and_keeps_created_path(self):
        from brain import frontmatter
        r = mcp_server.tool_create_decision(self.config, title="Pick a thing")
        self.assertIn("created_path", r)
        note = frontmatter.parse_file(self.config.brain_root / r["created_path"])
        self.assertEqual(r["id"], note.id)


if __name__ == "__main__":
    unittest.main()
