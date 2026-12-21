"""Backlog reconciliation (backlog.py): `reconciled_through` replaces "older
than the newest handoff" once a document has been reconciled.

Locks the requirements Marcin set on 2026-12-21: a handoff that changes
nothing open is not a reason to reconcile; a write to the backlog is not a
reconciliation; real changes to next actions, unresolved problems and open
decisions are found; VERIFIED / NEEDS_RECONCILIATION / UNKNOWN are kept
apart; nothing open or security-related is hidden; existing consumers
(`stale`) keep working.
"""
from __future__ import annotations

import dataclasses
import json
import unittest
from unittest.mock import patch

from brain import backlog, indexer, state, update, validate
from tests.helpers import TempVault
from tests.test_cli_state import run_cli

BACKLOG_ID = "document-next-actions"
# Later than any date a test run writes as `updated`: under the date rule
# every handoff dated LATER would make the backlog stale.
LATER = "2099-01-01"


def session(day, *, changed="did things", unresolved="(none noted)", next_action="(not noted)"):
    return (f"## Session {day}\n\n### What was attempted\n\nwork\n\n### What changed\n\n{changed}\n\n"
            f"### Current working state\n\nfine\n\n### Unresolved issues\n\n{unresolved}\n\n"
            f"### Next logical action\n\n{next_action}\n\n### Files materially changed\n\n- (none noted)\n\n"
            f"### Relevant Brain decisions\n\n- (none noted)\n")


def project_body(next_actions="", problems="", current="Runs."):
    return (f"## Current state\n\n{current}\n\n## Next actions\n\n{next_actions}\n\n"
            f"## Problems / limitations\n\n{problems}\n\n## Sources\n\n- x\n")


class BacklogReconcileTestCase(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()
        self.vault.write_note("30_PROJECTS", "_next-actions.md", id=BACKLOG_ID, type="document",
                               status="current", updated="2026-12-20", tags=["backlog"],
                               title="Cross-project next actions", body="1. Rotate CIFS.\n")
        self.handoff("alpha", [session("2026-12-20", next_action="Deploy alpha.")])
        self.project("alpha", project_body(next_actions="- deploy", problems="- slow"))
        self.decision("decision-open-task", "proposed", "Rotate the credential.")
        self.decision("decision-done", "decided", "Settled.")
        indexer.rebuild(self.config)

    def tearDown(self):
        self.vault.cleanup()

    # -- fixtures -------------------------------------------------------
    def handoff(self, name, sessions, updated="2026-12-20"):
        self.vault.write_note("30_PROJECTS/ACTIVE", f"project-{name}-handoff.md",
                               id=f"handoff-project-{name}", type="document", status="current",
                               updated=updated, tags=["handoff"], projects=[f"project-{name}"],
                               body="\n".join(sessions))

    def project(self, name, body):
        self.vault.write_note("30_PROJECTS/ACTIVE", f"project-{name}.md", id=f"project-{name}",
                               type="project", status="active", body=body)

    def decision(self, did, status, body, updated="2026-12-20"):
        self.vault.write_note("40_DECISIONS", f"{did}.md", id=did, type="decision",
                               status=status, updated=updated, body=body)

    def entry(self):
        indexer.rebuild(self.config)
        return state.get_operational_state(self.config).backlog.entries[0]

    def reconcile(self):
        return backlog.reconcile(self.config, BACKLOG_ID)


class TestLegacyBehaviour(BacklogReconcileTestCase):
    """A document never reconciled behaves exactly as before 0.28.0."""

    def test_never_reconciled_keeps_the_date_rule(self):
        e = self.entry()
        self.assertEqual((e["basis"], e["status"], e["stale"]), ("updated_date", "VERIFIED", False))
        self.handoff("beta", [session("2026-12-21", next_action="x")], updated="2026-12-21")
        e = self.entry()
        self.assertEqual((e["status"], e["stale"]), ("NEEDS_RECONCILIATION", True))
        self.assertEqual(e["changes"], [])
        self.assertEqual(e["reconciled_through"], "")


class TestNoFalseAlarms(BacklogReconcileTestCase):
    """Normal agent activity is not a reason to reconcile."""

    def setUp(self):
        super().setUp()
        self.reconcile()

    def test_reconciled_is_verified(self):
        e = self.entry()
        self.assertEqual((e["basis"], e["status"], e["stale"], e["changes"]),
                         ("reconciliation", "VERIFIED", False, []))
        self.assertRegex(e["reconciled_through"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00$")

    def test_new_handoff_with_the_same_open_items_is_not_a_change(self):
        self.handoff("alpha", [session("2026-12-21", changed="refactored everything",
                                       next_action="Deploy alpha."),
                               session("2026-12-20", next_action="Deploy alpha.")],
                     updated=LATER)
        self.assertEqual(self.entry()["status"], "VERIFIED")

    def test_reflowed_text_is_not_a_change(self):
        self.handoff("alpha", [session("2026-12-21", next_action="Deploy\n   alpha.  ")],
                     updated=LATER)
        self.assertEqual(self.entry()["status"], "VERIFIED")

    def test_new_project_and_handoff_with_nothing_open_are_not_a_change(self):
        self.handoff("gamma", [session("2026-12-21")], updated=LATER)
        self.project("gamma", project_body())
        self.assertEqual(self.entry()["status"], "VERIFIED")

    def test_project_current_state_alone_is_not_a_change(self):
        self.project("alpha", project_body(next_actions="- deploy", problems="- slow",
                                           current="Deployed, all green."))
        self.assertEqual(self.entry()["status"], "VERIFIED")

    def test_a_newly_decided_decision_is_not_a_change(self):
        self.decision("decision-new-decided", "decided", "Done and dusted.")
        self.assertEqual(self.entry()["status"], "VERIFIED")


class TestRealChangesFound(BacklogReconcileTestCase):
    def setUp(self):
        super().setUp()
        self.reconcile()

    def assertNeeds(self, *changes):
        e = self.entry()
        self.assertEqual((e["status"], e["stale"]), ("NEEDS_RECONCILIATION", True))
        self.assertEqual(e["changes"], list(changes))

    def test_changed_next_action(self):
        self.handoff("alpha", [session("2026-12-21", next_action="Roll back alpha.")],
                     updated="2026-12-21")
        self.assertNeeds("handoff:handoff-project-alpha")

    def test_new_unresolved_problem(self):
        self.handoff("alpha", [session("2026-12-21", unresolved="Backup fails nightly.",
                                       next_action="Deploy alpha.")], updated="2026-12-21")
        self.assertNeeds("handoff:handoff-project-alpha")

    def test_same_day_handoff_after_reconciliation_is_found(self):
        # The date rule missed this: same date as the backlog, so "not stale".
        self.handoff("alpha", [session("2026-12-20", next_action="Something new.")])
        self.assertNeeds("handoff:handoff-project-alpha")

    def test_project_next_actions_and_problems(self):
        self.project("alpha", project_body(next_actions="- deploy\n- migrate", problems="- slow"))
        self.assertNeeds("project:project-alpha")

    def test_new_open_decision(self):
        self.decision("decision-new-task", "proposed", "TASK: fix the gateway.")
        self.assertNeeds("decision:decision-new-task")

    def test_open_decision_resolved(self):
        self.decision("decision-open-task", "decided", "Rotated.")
        self.assertNeeds("decision:decision-open-task")

    def test_open_decision_content_changed(self):
        self.decision("decision-open-task", "proposed", "Rotate the credential. URGENT: still active.")
        self.assertNeeds("decision:decision-open-task")

    def test_writing_the_backlog_is_not_reconciling_it(self):
        self.decision("decision-new-task", "proposed", "TASK: fix the gateway.")
        indexer.rebuild(self.config)
        update.update_memory(self.config, BACKLOG_ID, append_text="Re-sorted.")
        self.assertEqual(self.entry()["status"], "NEEDS_RECONCILIATION")

    def test_reconciling_again_takes_the_change_in(self):
        self.decision("decision-new-task", "proposed", "TASK: fix the gateway.")
        indexer.rebuild(self.config)
        result = self.reconcile()
        self.assertEqual(result["changes"], ["decision:decision-new-task"])
        self.assertFalse(result["first"])
        self.assertEqual(self.entry()["status"], "VERIFIED")


class TestNothingHidden(BacklogReconcileTestCase):
    def test_restricted_records_count_by_date_and_never_leak_content(self):
        path = self.vault.root / "40_DECISIONS" / "decision-secret-incident.md"
        path.write_text("---\nid: decision-secret-incident\ntype: decision\nstatus: proposed\n"
                        "updated: 2026-12-20\nsensitivity: restricted\ntags: [security]\n---\n\n"
                        "# Incident\n\nThe exposed share is HUNTER-SHARE-ALPHA.\n")
        indexer.rebuild(self.config)
        self.reconcile()
        text = (self.vault.root / "30_PROJECTS" / "_next-actions.md").read_text()
        self.assertIn("decision-secret-incident: restricted:2026-12-20", text)
        self.assertNotIn("HUNTER", text)
        path.write_text(path.read_text().replace("updated: 2026-12-20", "updated: 2026-12-21"))
        self.assertEqual(self.entry()["changes"], ["decision:decision-secret-incident"])

    def test_damaged_reconciliation_data_is_unknown_and_stale(self):
        self.reconcile()
        update.update_memory(self.config, BACKLOG_ID, set_fields={"reconciled_inputs": "oops"})
        e = self.entry()
        self.assertEqual((e["status"], e["stale"]), ("UNKNOWN", True))
        self.assertIn("damaged", e["error"])

    def test_unreadable_inputs_are_unknown_not_verified(self):
        self.reconcile()
        indexer.rebuild(self.config)
        with patch.object(backlog, "current_inputs", side_effect=OSError("disk gone")):
            result = state.get_operational_state(self.config)
        e = result.backlog.entries[0]
        self.assertEqual((e["status"], e["stale"]), ("UNKNOWN", True))
        self.assertIn("disk gone", e["error"])
        self.assertTrue(result.sources["backlog"].ok)

    def test_reconcile_refuses_a_document_that_is_not_a_backlog(self):
        with self.assertRaises(backlog.BacklogError):
            backlog.reconcile(self.config, "decision-done")


class TestCompatibility(BacklogReconcileTestCase):
    def test_existing_fields_kept_and_json_serialisable(self):
        self.reconcile()
        indexer.rebuild(self.config)
        result = state.get_operational_state(self.config)
        payload = json.loads(json.dumps(dataclasses.asdict(result)))
        e = payload["backlog"]["entries"][0]
        for key in ("id", "title", "path", "updated", "stale"):
            self.assertIn(key, e)
        self.assertEqual(payload["schema_version"], 1)

    def test_doctor_stays_clean_after_reconcile(self):
        self.reconcile()
        indexer.rebuild(self.config)
        ours = [p for p in validate.run_all(self.config) if "_next-actions" in str(p)]
        self.assertEqual(ours, [])

    def test_cli_reconcile_and_state_output(self):
        rc, out = run_cli(["backlog", "reconcile", BACKLOG_ID], self.vault)
        self.assertEqual(rc, 0)
        self.assertIn("First reconciliation", out)
        rc, out = run_cli(["state"], self.vault)
        self.assertIn(f"{BACKLOG_ID}  updated", out)
        self.assertIn("VERIFIED, reconciled", out)
        self.decision("decision-new-task", "proposed", "TASK.")
        indexer.rebuild(self.config)
        rc, out = run_cli(["state"], self.vault)
        self.assertIn("NEEDS_RECONCILIATION since", out)
        self.assertIn("decision:decision-new-task", out)
        rc, out = run_cli(["backlog", "reconcile", BACKLOG_ID, "--json"], self.vault)
        self.assertEqual(json.loads(out)["changes"], ["decision:decision-new-task"])

    def test_cli_reconcile_refusal_exits_nonzero(self):
        rc, _ = run_cli(["backlog", "reconcile", "decision-done"], self.vault)
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
