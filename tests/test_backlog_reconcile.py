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

from brain import backlog, frontmatter, indexer, state, update, validate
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
        self.assertIn("OSError", e["error"])
        self.assertNotIn("disk gone", e["error"])   # details may name a record the caller cannot see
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


# ---- review of PR #93 (2026-12-21): access control and damaged metadata ----

class TestAccessControl(unittest.TestCase):
    """P1: reconciliation inputs are only records the reconciling owner may
    see (visibility.can_view on live frontmatter); their ids and
    fingerprints never reach a document, CLI output, MCP result or `brain
    state` that another principal reads."""

    def setUp(self):
        from brain import identity
        self.vault = TempVault()
        self.config = self.vault.config()
        identity.create_principal(self.config, display_name="Marcin", role="admin",
                                  principal_id="principal-marcin")
        identity.create_principal(self.config, display_name="Ania", principal_id="principal-ania")
        w = self.vault.write_note
        w("30_PROJECTS", "_next-actions.md", id=BACKLOG_ID, type="document", status="current",
          updated="2026-12-20", tags=["backlog"], body="1.\n",
          owner_principal="principal:marcin", audience=[])
        w("30_PROJECTS", "ania-backlog.md", id="document-ania-backlog", type="document",
          status="current", updated="2026-12-20", tags=["backlog"], body="1.\n",
          owner_principal="principal:ania", audience=[])
        w("30_PROJECTS", "shared-backlog.md", id="document-shared-backlog", type="document",
          status="current", updated="2026-12-20", tags=["backlog"], body="1.\n",
          owner_principal="principal:marcin", audience=["principal:ania"])
        w("40_DECISIONS", "decision-marcin-task.md", id="decision-marcin-task", type="decision",
          status="proposed", body="Marcin's task.", owner_principal="principal:marcin", audience=[])
        w("40_DECISIONS", "decision-ania-private.md", id="decision-ania-private", type="decision",
          status="proposed", body="Ania's private task.", owner_principal="principal:ania", audience=[])
        w("40_DECISIONS", "decision-ania-restricted.md", id="decision-ania-restricted",
          type="decision", status="proposed", body="secret body",
          owner_principal="principal:ania", audience=[])
        self._restrict("40_DECISIONS/decision-ania-restricted.md")
        w("30_PROJECTS/ACTIVE", "project-zeta-handoff.md", id="handoff-project-zeta",
          type="document", status="current", updated=LATER, tags=["handoff"],
          projects=["project-zeta"], body=session("2099-01-01", next_action="Ania's plan."),
          owner_principal="principal:ania", audience=[])
        indexer.rebuild(self.config)

    def tearDown(self):
        self.vault.cleanup()

    def _restrict(self, rel):
        path = self.vault.root / rel
        text = path.read_text()
        self.assertIn("sensitivity: normal", text)
        path.write_text(text.replace("sensitivity: normal", "sensitivity: restricted", 1))

    def _as(self, principal):
        return dataclasses.replace(self.config, acting_principal=principal)

    def _raw(self, rel):
        return (self.vault.root / rel).read_text()

    def _state_entries(self, principal="principal-marcin"):
        indexer.rebuild(self.config)
        return {e["id"]: e for e in state.get_operational_state(self._as(principal)).backlog.entries}

    def test_inputs_hold_only_records_the_principal_can_see(self):
        marcin = backlog.current_inputs(self.config, "principal-marcin")["decisions"]
        ania = backlog.current_inputs(self.config, "principal-ania")["decisions"]
        self.assertEqual(set(marcin), {"decision-marcin-task"})
        self.assertEqual(set(ania), {"decision-ania-private", "decision-ania-restricted"})
        self.assertTrue(ania["decision-ania-restricted"].startswith("restricted:"))
        self.assertNotIn("handoff-project-zeta", backlog.current_inputs(self.config, "principal-marcin")["handoffs"])

    def test_reconcile_stores_no_id_of_another_principals_records(self):
        backlog.reconcile(self._as("principal-marcin"), BACKLOG_ID)
        raw = self._raw("30_PROJECTS/_next-actions.md")
        for hidden in ("decision-ania-private", "decision-ania-restricted", "handoff-project-zeta"):
            self.assertNotIn(hidden, raw)
        self.assertIn("decision-marcin-task", raw)
        backlog.reconcile(self._as("principal-ania"), "document-ania-backlog")
        raw = self._raw("30_PROJECTS/ania-backlog.md")
        self.assertNotIn("decision-marcin-task", raw)
        self.assertNotIn("secret body", raw)

    def test_non_owner_and_shared_documents_are_refused_before_reading_inputs(self):
        with patch.object(backlog, "current_inputs", side_effect=AssertionError("read")):
            with self.assertRaises(FileNotFoundError):       # not visible to her at all
                backlog.reconcile(self._as("principal-ania"), BACKLOG_ID)
            with self.assertRaises(backlog.BacklogError):     # visible, not hers
                backlog.reconcile(self._as("principal-ania"), "document-shared-backlog")
            with self.assertRaises(backlog.BacklogError):     # his, but shared
                backlog.reconcile(self._as("principal-marcin"), "document-shared-backlog")
        self.assertNotIn("reconciled_inputs", self._raw("30_PROJECTS/shared-backlog.md"))

    def test_cli_refusal_for_another_principal_names_nothing(self):
        from tests.test_cli_update import run_cli as run_as
        rc, out = run_as(["backlog", "reconcile", "document-ania-backlog", "--json"], self.vault,
                         acting_principal="principal-marcin")
        self.assertEqual(rc, 1)
        self.assertNotIn("decision-ania", out)

    def test_state_lists_only_visible_backlogs_and_their_visible_changes(self):
        backlog.reconcile(self._as("principal-marcin"), BACKLOG_ID)
        backlog.reconcile(self._as("principal-ania"), "document-ania-backlog")
        self.vault.write_note("40_DECISIONS", "decision-ania-private.md", id="decision-ania-private",
                              type="decision", status="proposed", body="Changed.",
                              owner_principal="principal:ania", audience=[])
        entries = self._state_entries()
        self.assertNotIn("document-ania-backlog", entries)
        self.assertEqual(entries[BACKLOG_ID]["status"], "VERIFIED")
        self.assertNotIn("decision-ania", json.dumps(entries))

    def test_another_principals_handoff_date_does_not_move_the_date_rule(self):
        entries = self._state_entries()
        self.assertEqual(entries[BACKLOG_ID]["basis"], "updated_date")
        self.assertFalse(entries[BACKLOG_ID]["stale"])

    def test_an_unreadable_newer_handoff_makes_the_date_rule_unknown(self):
        path = self.vault.root / "30_PROJECTS" / "ACTIVE" / "project-zeta-handoff.md"
        indexer.rebuild(self.config)                     # indexed while readable...
        path.write_bytes(path.read_bytes().replace(b"Ania's plan.", b"\xff\xfe broken"))  # ...then not
        entries = {x["id"]: x for x in state.get_operational_state(self._as("principal-marcin")).backlog.entries}
        e = entries[BACKLOG_ID]
        self.assertEqual((e["status"], e["stale"], e["basis"]), ("UNKNOWN", True, "updated_date"))
        self.assertNotIn("zeta", json.dumps(e))
        from tests.test_cli_update import run_cli as run_as
        rc, out = run_as(["state"], self.vault, acting_principal="principal-marcin")
        line = next(l for l in out.splitlines() if l.strip().startswith(BACKLOG_ID))
        self.assertIn("UNKNOWN: a newer handoff could not be read", line)

    def test_hand_written_data_in_a_shared_document_is_unknown_and_names_nothing(self):
        path = self.vault.root / "30_PROJECTS" / "shared-backlog.md"
        path.write_text(path.read_text().replace(
            "tags:", "reconciled_through: '2026-12-21T00:00:00+00:00'\n"
                     "reconciled_inputs:\n  decisions:\n    decision-gone: abc\ntags:", 1))
        e = self._state_entries()["document-shared-backlog"]
        self.assertEqual((e["status"], e["stale"], e["changes"]), ("UNKNOWN", True, []))

    def test_a_record_no_longer_visible_is_counted_not_named(self):
        backlog.reconcile(self._as("principal-marcin"), BACKLOG_ID)
        self.vault.write_note("40_DECISIONS", "decision-marcin-task.md", id="decision-marcin-task",
                              type="decision", status="proposed", body="Marcin's task.",
                              owner_principal="principal:ania", audience=[])
        e = self._state_entries()[BACKLOG_ID]
        self.assertEqual((e["status"], e["changes"], e["changes_not_shown"]),
                         ("NEEDS_RECONCILIATION", [], 1))

    def test_a_reconciled_document_cannot_be_shared_or_given_away(self):
        backlog.reconcile(self._as("principal-marcin"), BACKLOG_ID)
        for fields in ({"audience": ["principal:ania"]}, {"owner_principal": "principal:ania"}):
            with self.subTest(fields=fields):
                with self.assertRaises(update.UpdateError):
                    update.update_memory(self._as("principal-marcin"), BACKLOG_ID, set_fields=fields)
        self.assertIn("audience: []", self._raw("30_PROJECTS/_next-actions.md"))
        update.update_memory(self._as("principal-marcin"), BACKLOG_ID, set_fields={"audience": []})

    def test_an_unreadable_record_of_another_principal_is_not_named_in_errors(self):
        (self.vault.root / "40_DECISIONS" / "decision-ania-private.md").write_text("---\n: [\n---\n")
        with self.assertRaises(backlog.BacklogError) as caught:
            backlog.reconcile(self._as("principal-marcin"), BACKLOG_ID)
        self.assertNotIn("ania", str(caught.exception))
        self.assertNotIn("reconciled_inputs", self._raw("30_PROJECTS/_next-actions.md"))

    # -- visibility changing after a reconciliation (GO 2026-12-21, item 1) --

    def _group_record(self):
        from brain import identity
        identity.create_group(self.config, display_name="Household", group_id="group-household")
        self.vault.write_note("40_DECISIONS", "decision-household.md", id="decision-household",
                              type="decision", status="proposed", body="Household task.",
                              owner_principal="principal:ania", audience=["group:household"])
        indexer.rebuild(self.config)

    def test_joining_a_group_after_reconcile_shows_the_new_records(self):
        from brain import identity
        self._group_record()
        backlog.reconcile(self._as("principal-marcin"), BACKLOG_ID)
        self.assertNotIn("decision-household", self._raw("30_PROJECTS/_next-actions.md"))
        self.assertEqual(self._state_entries()[BACKLOG_ID]["status"], "VERIFIED")
        identity.add_group_member(self.config, "group-household", "principal-marcin")
        e = self._state_entries()[BACKLOG_ID]
        self.assertEqual((e["status"], e["changes"]), ("NEEDS_RECONCILIATION", ["decision:decision-household"]))

    def test_leaving_a_group_after_reconcile_is_never_verified_and_names_nothing(self):
        from brain import identity
        self._group_record()
        identity.add_group_member(self.config, "group-household", "principal-marcin")
        backlog.reconcile(self._as("principal-marcin"), BACKLOG_ID)
        identity.remove_group_member(self.config, "group-household", "principal-marcin")
        e = self._state_entries()[BACKLOG_ID]
        self.assertEqual((e["status"], e["stale"], e["changes"], e["changes_not_shown"]),
                         ("NEEDS_RECONCILIATION", True, [], 1))
        from tests.test_cli_update import run_cli as run_as
        rc, out = run_as(["state"], self.vault, acting_principal="principal-marcin")
        line = next(l for l in out.splitlines() if l.strip().startswith(BACKLOG_ID))
        self.assertIn("1 record(s) deleted or not visible to you", line)
        self.assertNotIn("decision-household", line)

    def test_a_record_newly_shared_with_the_owner_is_a_change(self):
        backlog.reconcile(self._as("principal-marcin"), BACKLOG_ID)
        self.vault.write_note("40_DECISIONS", "decision-ania-private.md", id="decision-ania-private",
                              type="decision", status="proposed", body="Ania's private task.",
                              owner_principal="principal:ania", audience=["principal:marcin"])
        e = self._state_entries()[BACKLOG_ID]
        self.assertEqual(e["changes"], ["decision:decision-ania-private"])

    def test_a_changed_restricted_record_is_a_change_without_its_content(self):
        backlog.reconcile(self._as("principal-ania"), "document-ania-backlog")
        path = self.vault.root / "40_DECISIONS" / "decision-ania-restricted.md"
        path.write_text(path.read_text().replace("updated: '2026-01-01'", "updated: '2026-12-22'")
                        .replace("updated: 2026-01-01", "updated: 2026-12-22"))
        indexer.rebuild(self.config)
        meta = frontmatter.parse_file(self.vault.root / "30_PROJECTS" / "ania-backlog.md").meta
        current = backlog.current_inputs(self.config, "principal-ania")
        e = backlog.assess(self.config, meta, None, None, current, None, viewer="principal-ania")
        self.assertEqual(e["changes"], ["decision:decision-ania-restricted"])
        self.assertNotIn("secret body", json.dumps(current))

    def test_verified_states_whose_records_it_covers(self):
        backlog.reconcile(self._as("principal-marcin"), BACKLOG_ID)
        self.assertEqual(self._state_entries()[BACKLOG_ID]["covers_principal"], "principal-marcin")

    def test_cli_reconcile_reports_hidden_changes(self):
        from tests.test_cli_update import run_cli as run_as
        backlog.reconcile(self._as("principal-marcin"), BACKLOG_ID)
        self.vault.write_note("40_DECISIONS", "decision-marcin-task.md", id="decision-marcin-task",
                              type="decision", status="proposed", body="Marcin's task.",
                              owner_principal="principal:ania", audience=[])
        indexer.rebuild(self.config)
        rc, out = run_as(["backlog", "reconcile", BACKLOG_ID], self.vault, acting_principal="principal-marcin")
        self.assertEqual(rc, 0)
        self.assertIn("1 record(s) since deleted or no longer visible", out)
        self.assertNotIn("Nothing had changed", out)
        self.assertNotIn("decision-marcin-task", out)

    def test_assess_names_changes_only_for_the_viewer(self):
        stored = {"handoffs": {}, "projects": {}, "decisions": {"decision-ania-private": "old"}}
        meta = {"reconciled_through": "2026-12-21T00:00:00+00:00", "reconciled_inputs": stored,
                "owner_principal": "principal:ania", "audience": []}
        current = backlog.current_inputs(self.config, "principal-ania")
        for viewer, named in (("principal-ania", True), ("principal-marcin", False)):
            e = backlog.assess(self.config, meta, None, None, current, None, viewer=viewer)
            self.assertEqual("decision:decision-ania-private" in e["changes"], named)


class TestDamagedReconciliationIsUnknown(BacklogReconcileTestCase):
    """P2: once a reconciliation marker exists, missing, null or malformed
    data is UNKNOWN; never the date rule, never VERIFIED."""

    def _set(self, text_from, text_to):
        path = self.vault.root / "30_PROJECTS" / "_next-actions.md"
        body = path.read_text()
        self.assertIn(text_from, body)
        path.write_text(body.replace(text_from, text_to, 1))

    def _assert_unknown(self):
        e = self.entry()
        self.assertEqual((e["status"], e["stale"], e["basis"]), ("UNKNOWN", True, "reconciliation"))

    def _reconciled_text(self):
        self.reconcile()
        return (self.vault.root / "30_PROJECTS" / "_next-actions.md").read_text()

    def _strip_inputs(self, text):
        import re
        return re.sub(r"reconciled_inputs:\n(?:  .*\n)*", "", text)

    def test_inputs_deleted_through_kept(self):
        text = self._reconciled_text()
        (self.vault.root / "30_PROJECTS" / "_next-actions.md").write_text(self._strip_inputs(text))
        self._assert_unknown()

    def test_inputs_null(self):
        text = self._reconciled_text()
        (self.vault.root / "30_PROJECTS" / "_next-actions.md").write_text(
            self._strip_inputs(text).replace("reconciled_through:", "reconciled_inputs: null\nreconciled_through:", 1))
        self._assert_unknown()

    def test_through_deleted_inputs_kept(self):
        import re
        text = self._reconciled_text()
        (self.vault.root / "30_PROJECTS" / "_next-actions.md").write_text(
            re.sub(r"reconciled_through: .*\n", "", text))
        self._assert_unknown()

    def test_through_malformed(self):
        import re
        text = self._reconciled_text()
        (self.vault.root / "30_PROJECTS" / "_next-actions.md").write_text(
            re.sub(r"reconciled_through: .*\n", "reconciled_through: yesterday\n", text))
        self._assert_unknown()

    def test_fingerprint_not_a_string(self):
        meta = {"reconciled_through": "2026-12-21T00:00:00+00:00",
                "reconciled_inputs": {"decisions": {"decision-open-task": 5}}}
        e = backlog.assess(self.config, meta, None, None, {"handoffs": {}, "projects": {}, "decisions": {}}, None)
        self.assertEqual(e["status"], "UNKNOWN")

    def test_damaged_even_when_the_date_rule_would_say_verified(self):
        meta = {"reconciled_through": "2026-12-21T00:00:00+00:00", "reconciled_inputs": None,
                "updated": "2099-12-31"}
        import datetime as _dt
        e = backlog.assess(self.config, meta, _dt.date(2099, 12, 31), _dt.date(2026, 1, 1), None, "x")
        self.assertEqual(e["status"], "UNKNOWN")
class TestReviewedGuardAndMcpTool(BacklogReconcileTestCase):
    """MCP tool `reconcile_backlog` (2026-12-21): a backlog is never marked
    VERIFIED without the comparison. The caller must name exactly the
    changed records it reviewed; anything else writes nothing."""

    def setUp(self):
        super().setUp()
        self.reconcile()
        self.decision("decision-new-task", "proposed", "TASK.")
        self.handoff("alpha", [session("2026-12-21", next_action="Roll back alpha.")],
                     updated="2026-12-21")
        indexer.rebuild(self.config)
        self.changes = ["handoff:handoff-project-alpha", "decision:decision-new-task"]

    def tool(self, **kw):
        from brain import mcp_server
        return mcp_server.tool_reconcile_backlog(self.config, BACKLOG_ID, **kw)

    def test_dry_run_lists_changes_and_writes_nothing(self):
        before = self.entry()
        preview = self.tool(dry_run=True)
        digest = preview.pop("inputs_digest")
        self.assertRegex(digest, r"^[0-9a-f]{16}$")
        self.assertEqual(preview, {"status": "NEEDS_RECONCILIATION", "changes": self.changes,
                                   "first": False})
        self.assertEqual(self.entry()["reconciled_through"], before["reconciled_through"])

    def test_missing_partial_or_extra_reviewed_is_refused(self):
        digest = self.tool(dry_run=True)["inputs_digest"]
        for reviewed in (None, [], self.changes[:1], [*self.changes, "project:project-x"]):
            with self.subTest(reviewed=reviewed):
                with self.assertRaises(backlog.BacklogError):
                    self.tool(reviewed=reviewed, inputs_digest=digest)
                self.assertEqual(self.entry()["status"], "NEEDS_RECONCILIATION")

    def test_exact_reviewed_list_reconciles(self):
        digest = self.tool(dry_run=True)["inputs_digest"]
        result = self.tool(reviewed=list(reversed(self.changes)), inputs_digest=digest)
        self.assertEqual(result["changes"], self.changes)
        self.assertFalse(result["path"].startswith("/"))
        self.assertEqual(self.entry()["status"], "VERIFIED")

    def test_a_change_after_the_dry_run_is_refused(self):
        preview = self.tool(dry_run=True)
        self.project("alpha", project_body(next_actions="- new action", problems="- slow"))
        indexer.rebuild(self.config)
        with self.assertRaises(backlog.BacklogError):
            self.tool(reviewed=preview["changes"], inputs_digest=preview["inputs_digest"])
        self.assertEqual(self.entry()["status"], "NEEDS_RECONCILIATION")

    def test_a_listed_record_that_changes_again_after_the_dry_run_is_refused(self):
        preview = self.tool(dry_run=True)
        self.decision("decision-new-task", "proposed", "TASK, changed after it was read.")
        indexer.rebuild(self.config)
        self.assertEqual(self.tool(dry_run=True)["changes"], preview["changes"])   # same list...
        with self.assertRaises(backlog.BacklogError) as ctx:                       # ...still refused
            self.tool(reviewed=preview["changes"], inputs_digest=preview["inputs_digest"])
        self.assertIn("changed since the dry run", str(ctx.exception))
        self.assertEqual(self.entry()["status"], "NEEDS_RECONCILIATION")

    def test_missing_or_wrong_digest_is_refused(self):
        for digest in (None, "", "0" * 16):
            with self.subTest(digest=digest):
                with self.assertRaises(backlog.BacklogError):
                    self.tool(reviewed=self.changes, inputs_digest=digest)
        self.assertEqual(self.entry()["status"], "NEEDS_RECONCILIATION")

    def test_agent_path_refuses_when_a_changed_record_is_no_longer_visible(self):
        self.reconcile()                                  # decision-new-task now recorded
        (self.vault.root / "40_DECISIONS" / "decision-new-task.md").unlink()
        indexer.rebuild(self.config)
        preview = self.tool(dry_run=True)
        self.assertEqual((preview["changes"], preview["changes_not_shown"]), ([], 1))
        with self.assertRaises(backlog.BacklogError) as ctx:
            self.tool(reviewed=[], inputs_digest=preview["inputs_digest"])
        self.assertIn("no longer visible", str(ctx.exception))
        self.assertEqual(self.entry()["status"], "NEEDS_RECONCILIATION")

    def test_not_a_backlog_document_is_refused_in_dry_run_too(self):
        from brain import mcp_server
        with self.assertRaises(backlog.BacklogError):
            mcp_server.tool_reconcile_backlog(self.config, "decision-done", dry_run=True)

    def test_cli_dry_run_and_reviewed(self):
        rc, out = run_cli(["backlog", "reconcile", BACKLOG_ID, "--dry-run", "--json"], self.vault)
        preview = json.loads(out)
        self.assertEqual((rc, preview["changes"]), (0, self.changes))
        d = "--inputs-digest=" + preview["inputs_digest"]
        rc, _ = run_cli(["backlog", "reconcile", BACKLOG_ID, d, "--reviewed=" + self.changes[0]], self.vault)
        self.assertEqual(rc, 1)
        rc, _ = run_cli(["backlog", "reconcile", BACKLOG_ID, "--reviewed=" + ",".join(self.changes)],
                        self.vault)
        self.assertEqual(rc, 1)                                     # no digest
        rc, _ = run_cli(["backlog", "reconcile", BACKLOG_ID, d, "--reviewed=" + ",".join(self.changes)],
                        self.vault)
        self.assertEqual(rc, 0)
        self.assertEqual(self.entry()["status"], "VERIFIED")

    def test_agent_path_refuses_a_first_or_damaged_reconciliation(self):
        import re
        path = self.vault.root / "30_PROJECTS" / "_next-actions.md"
        text = path.read_text()
        fresh = re.sub(r"reconciled_inputs:\n(?:  .*\n)*", "", re.sub(r"reconciled_through: .*\n", "", text))
        for body in (fresh, re.sub(r"reconciled_through: .*\n", "reconciled_through: soon\n", text)):
            with self.subTest(body=body[:0]):
                path.write_text(body)
                indexer.rebuild(self.config)
                with self.assertRaises(backlog.BacklogError):
                    self.tool(reviewed=[])
                self.assertEqual(path.read_text(), body)          # nothing written

    def test_tool_applies_the_same_access_rules(self):
        from brain import identity, mcp_server
        identity.create_principal(self.config, display_name="Marcin", role="admin",
                                  principal_id="principal-marcin")
        identity.create_principal(self.config, display_name="Ania", principal_id="principal-ania")
        ania = dataclasses.replace(self.config, acting_principal="principal-ania")
        for kw in ({"dry_run": True}, {"reviewed": self.changes, "inputs_digest": "x"}):
            with self.subTest(kw=kw):
                with self.assertRaises(FileNotFoundError):
                    mcp_server.tool_reconcile_backlog(ania, BACKLOG_ID, **kw)

    def test_tool_is_a_write_tool_with_a_bridge_translation(self):
        from brain import mcp_bridge, mcp_server
        from brain.remote_gateway import scopes
        self.assertIn("reconcile_backlog", mcp_server.TOOLS)
        self.assertEqual(scopes.base_scope_for_tool("reconcile_backlog"), scopes.SCOPE_WRITE)
        tr = mcp_bridge.TRANSLATORS["reconcile_backlog"]
        self.assertEqual(tr({"id": BACKLOG_ID, "dry_run": True})[0][-1], "--dry-run")
        self.assertEqual(tr({"id": BACKLOG_ID, "reviewed": []})[0][-1], "--reviewed=")
        self.assertEqual(tr({"id": BACKLOG_ID, "reviewed": ["a", "b"], "inputs_digest": "ab12"})[0][-2:],
                         ["--inputs-digest=ab12", "--reviewed=a,b"])
        with self.assertRaises(ValueError):
            tr({"id": BACKLOG_ID})


if __name__ == "__main__":
    unittest.main()
