"""get_operational_state() — brain state V1.

Follows the accepted design (Brain: project-sako-brain-sako-os-audit §16-18,
decision-2026-09-26-sako-brain-brain-state-design-accepted): deterministic,
read-only, compositional. These tests lock exactly that contract, not just
that the function runs.
"""
from __future__ import annotations

import dataclasses
import inspect
import json
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from brain import identity, indexer, memoryqueue, state
from brain.systemdstatus import TimerStatus
from brain.handoff import HandoffSections, write as write_handoff
from tests.helpers import TempVault


class TestOperationalStateEmptyVault(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()

    def tearDown(self):
        self.vault.cleanup()

    def test_empty_vault_returns_valid_envelope(self):
        result = state.get_operational_state(self.config)
        self.assertEqual(result.schema_version, 1)
        self.assertTrue(result.brain_version)
        for name, status in result.sources.items():
            self.assertTrue(status.ok, f"{name} unexpectedly failed: {status.error}")
        self.assertEqual(result.projects.entries, [])
        self.assertEqual(result.decisions.open, [])
        self.assertEqual(result.memory_queue.entries, [])
        self.assertEqual(result.handoffs.project_ids, [])
        self.assertEqual(result.doctor.problem_count, 0)
        self.assertEqual(result.timeline_recent.entries, [])

    def test_is_json_serializable(self):
        result = state.get_operational_state(self.config)
        json.dumps(dataclasses.asdict(result))  # must not raise

    def test_schema_version_is_stable(self):
        result = state.get_operational_state(self.config)
        self.assertEqual(result.schema_version, 1)


class TestOperationalStateProjects(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()
        self.config.registry_path.write_text(
            "projects:\n"
            "  - id: project-alpha\n"
            "    name: Alpha\n"
            "    path: /tmp/does-not-need-to-exist\n"
            "    status: active\n"
            "  - id: project-beta\n"
            "    name: Beta\n"
            "    path: /tmp/does-not-need-to-exist-either\n"
            "    status: completed\n"
        )

    def tearDown(self):
        self.vault.cleanup()

    def test_aggregates_projects_by_status(self):
        result = state.get_operational_state(self.config)
        self.assertEqual(result.projects.by_status, {"active": 1, "completed": 1})
        ids = sorted(e.id for e in result.projects.entries)
        self.assertEqual(ids, ["project-alpha", "project-beta"])

    def test_reports_current_state_updated_per_project(self):
        from brain import projectops
        self.vault.write_note("30_PROJECTS/ACTIVE", "project-alpha.md", id="project-alpha",
                               type="project", status="active", body="## Current state\n\n")
        projectops.update_section(self.config, "project-alpha", "Current state", "replace", "Up.")
        result = state.get_operational_state(self.config)
        updated = result.projects.current_state_updated
        self.assertTrue(updated["project-alpha"])
        self.assertIsNone(updated["project-beta"])  # no visible record

    def test_json_serializable_with_unquoted_yaml_dates_in_registry(self):
        # Regression: a real registry with unquoted created:/updated: dates
        # (YAML auto-types these as datetime.date) used to crash
        # dataclasses.asdict()-based JSON serialization here — found by
        # running brain state against a real vault for the first time.
        self.config.registry_path.write_text(
            "projects:\n"
            "  - id: project-alpha\n"
            "    name: Alpha\n"
            "    path: /tmp/does-not-need-to-exist\n"
            "    status: active\n"
            "    created: 2026-01-15\n"
            "    updated: 2026-02-01\n"
        )
        result = state.get_operational_state(self.config)
        json.dumps(dataclasses.asdict(result))  # must not raise


class TestOperationalStateDecisions(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()

    def tearDown(self):
        self.vault.cleanup()

    def test_only_proposed_decisions_are_open(self):
        self.vault.write_note("40_DECISIONS", "decision-a.md", id="decision-a", type="decision",
                               status="proposed", title="Decision A")
        self.vault.write_note("40_DECISIONS", "decision-b.md", id="decision-b", type="decision",
                               status="decided", title="Decision B")
        indexer.rebuild(self.config)
        result = state.get_operational_state(self.config)
        open_ids = [d["id"] for d in result.decisions.open]
        self.assertEqual(open_ids, ["decision-a"])
        self.assertEqual(result.decisions.counts_by_status, {"proposed": 1, "decided": 1})

    def test_restricted_proposed_decision_omitted_by_default(self):
        path = self.vault.root / "40_DECISIONS" / "decision-restricted.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "---\nid: decision-restricted\ntype: decision\nstatus: proposed\n"
            "sensitivity: restricted\n---\n\n# Restricted decision\n"
        )
        indexer.rebuild(self.config)
        result = state.get_operational_state(self.config)
        self.assertEqual(result.decisions.open, [])
        self.assertEqual(result.sensitivity_omitted["decisions"], 1)
        # Structural count is not sensitive content — it is not filtered.
        self.assertEqual(result.decisions.counts_by_status, {"proposed": 1})

    def test_restricted_proposed_decision_included_when_requested(self):
        path = self.vault.root / "40_DECISIONS" / "decision-restricted.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "---\nid: decision-restricted\ntype: decision\nstatus: proposed\n"
            "sensitivity: restricted\n---\n\n# Restricted decision\n"
        )
        indexer.rebuild(self.config)
        result = state.get_operational_state(self.config, include_restricted=True)
        open_ids = [d["id"] for d in result.decisions.open]
        self.assertEqual(open_ids, ["decision-restricted"])

    def test_decisions_empty_before_index_built(self):
        self.vault.write_note("40_DECISIONS", "decision-a.md", id="decision-a", type="decision",
                               status="proposed", title="Decision A")
        # Deliberately not calling indexer.rebuild().
        result = state.get_operational_state(self.config)
        self.assertEqual(result.decisions.open, [])
        self.assertTrue(result.sources["decisions"].ok)


class TestOperationalStateMemoryQueue(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()

    def tearDown(self):
        self.vault.cleanup()

    def test_restricted_entry_omitted_by_default(self):
        memoryqueue.add(self.config, candidate_fact="a normal fact")
        memoryqueue.add(self.config, candidate_fact="a restricted fact", sensitivity="restricted")
        result = state.get_operational_state(self.config)
        self.assertEqual(result.memory_queue.pending_count, 2)
        self.assertEqual(len(result.memory_queue.entries), 1)
        self.assertEqual(result.sensitivity_omitted["memory_queue"], 1)

    def test_restricted_entry_included_when_requested(self):
        memoryqueue.add(self.config, candidate_fact="a restricted fact", sensitivity="restricted")
        result = state.get_operational_state(self.config, include_restricted=True)
        self.assertEqual(len(result.memory_queue.entries), 1)


class TestOperationalStateHandoffs(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()
        self.config.registry_path.write_text(
            "projects:\n"
            "  - id: project-alpha\n"
            "    name: Alpha\n"
            "    path: /tmp/does-not-need-to-exist\n"
            "    status: active\n"
        )
        self.vault.write_note('30_PROJECTS/ACTIVE', 'project-alpha.md',
                              id='project-alpha', type='project', status='active')

    def tearDown(self):
        self.vault.cleanup()

    def test_bare_project_id_list_only(self):
        write_handoff(self.config, "project-alpha", HandoffSections(attempted="did a thing"))
        result = state.get_operational_state(self.config)
        self.assertEqual(result.handoffs.project_ids, ["project-alpha"])
        # No age/staleness/priority field exists — guards against smuggling
        # a new "stale handoff" definition in later. `active_project_ids` is
        # the same list filtered by two registry fields, not new metadata.
        field_names = {f.name for f in dataclasses.fields(result.handoffs)}
        self.assertEqual(field_names, {"project_ids", "active_project_ids"})


class TestOperationalStateDoctor(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()

    def tearDown(self):
        self.vault.cleanup()

    def test_blocking_matches_gitops_constant(self):
        # Two notes sharing an id trips check_duplicate_ids, which IS in
        # gitops.BLOCKING_CHECKS.
        self.vault.write_note("60_KNOWLEDGE", "a.md", id="knowledge-dup", type="knowledge")
        self.vault.write_note("60_KNOWLEDGE", "b.md", id="knowledge-dup", type="knowledge")
        result = state.get_operational_state(self.config)
        self.assertGreaterEqual(result.doctor.problem_count, 1)
        self.assertGreaterEqual(result.doctor.blocking_count, 1)
        checks = {p.check for p in result.doctor.problems}
        self.assertIn("duplicate_ids", checks)


class TestOperationalStateTimeline(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()

    def tearDown(self):
        self.vault.cleanup()

    def _write_timeline_note(self, note_id, event_date, sensitivity=None):
        path = self.vault.root / "50_TIMELINE" / f"{note_id}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        sens_line = f"sensitivity: {sensitivity}\n" if sensitivity else ""
        path.write_text(
            f"---\nid: {note_id}\ntype: event\nvalid_from: {event_date}\n{sens_line}---\n\n# {note_id}\n"
        )

    def test_window_filters_by_date(self):
        recent = (date.today() - timedelta(days=1)).isoformat()
        old = (date.today() - timedelta(days=30)).isoformat()
        self._write_timeline_note("event-recent", recent)
        self._write_timeline_note("event-old", old)
        indexer.rebuild(self.config)
        result = state.get_operational_state(self.config, timeline_window_days=14)
        ids = [e.id for e in result.timeline_recent.entries]
        self.assertIn("event-recent", ids)
        self.assertNotIn("event-old", ids)

    def test_restricted_timeline_note_omitted_via_canonical_join(self):
        recent = (date.today() - timedelta(days=1)).isoformat()
        self._write_timeline_note("event-restricted", recent, sensitivity="restricted")
        indexer.rebuild(self.config)
        result = state.get_operational_state(self.config)
        ids = [e.id for e in result.timeline_recent.entries]
        self.assertNotIn("event-restricted", ids)
        self.assertEqual(result.sensitivity_omitted["timeline_recent"], 1)

    def test_restricted_timeline_note_included_when_requested(self):
        recent = (date.today() - timedelta(days=1)).isoformat()
        self._write_timeline_note("event-restricted", recent, sensitivity="restricted")
        indexer.rebuild(self.config)
        result = state.get_operational_state(self.config, include_restricted=True)
        ids = [e.id for e in result.timeline_recent.entries]
        self.assertIn("event-restricted", ids)

    def test_unindexed_timeline_entry_is_omitted_not_assumed_safe(self):
        recent = (date.today() - timedelta(days=1)).isoformat()
        self._write_timeline_note("event-unindexed", recent)
        # File exists on disk (list_timeline() sees it) but the index was
        # never built, so its sensitivity cannot be verified — must not be
        # shown on the assumption it is probably fine.
        result = state.get_operational_state(self.config)
        ids = [e.id for e in result.timeline_recent.entries]
        self.assertNotIn("event-unindexed", ids)
        self.assertEqual(result.sensitivity_omitted["timeline_recent"], 1)


class TestOperationalStatePartialFailure(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()

    def tearDown(self):
        self.vault.cleanup()

    def test_malformed_integrity_manifest_does_not_crash_whole_call(self):
        integrity_dir = self.config.integrity_dir
        integrity_dir.mkdir(parents=True, exist_ok=True)
        (integrity_dir / "manifest-20260101-000000.json").write_text("{not valid json")
        result = state.get_operational_state(self.config)
        self.assertFalse(result.sources["integrity_ref"].ok)
        self.assertIsNotNone(result.sources["integrity_ref"].error)
        # Every other section still ran fine — one bad collector must not
        # take the rest of the envelope down with it.
        self.assertTrue(result.sources["projects"].ok)
        self.assertTrue(result.sources["doctor"].ok)
        self.assertTrue(result.sources["decisions"].ok)

    def test_valid_integrity_manifest_is_read(self):
        integrity_dir = self.config.integrity_dir
        integrity_dir.mkdir(parents=True, exist_ok=True)
        (integrity_dir / "manifest-20260101-000000.json").write_text(json.dumps({
            "generated_at": "2026-01-01T00:00:00", "total_notes": 42,
            "note_count_by_type": {}, "manifest": {},
        }))
        result = state.get_operational_state(self.config)
        self.assertTrue(result.sources["integrity_ref"].ok)
        self.assertEqual(result.integrity_ref.total_notes, 42)

    def test_no_saved_manifest_is_not_an_error(self):
        result = state.get_operational_state(self.config)
        self.assertTrue(result.sources["integrity_ref"].ok)
        self.assertIsNone(result.integrity_ref.total_notes)


class TestOperationalStateSystemd(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()

    def tearDown(self):
        self.vault.cleanup()

    def test_unavailable_user_manager_reports_not_checked_without_degrading(self):
        with patch.object(state, "user_manager_available", return_value=False), \
             patch.object(state, "timer_status") as timer_status:
            result = state.get_operational_state(self.config)
        self.assertEqual(result.systemd.manager, "unavailable")
        self.assertEqual(result.systemd.timers, [])
        timer_status.assert_not_called()
        self.assertTrue(result.sources["systemd"].ok)

    def test_available_user_manager_lists_each_timer(self):
        fake = TimerStatus("synthetic.timer", "enabled", "active")
        with patch.object(state, "user_manager_available", return_value=True), \
             patch.object(state, "timer_status", return_value=fake):
            result = state.get_operational_state(self.config)
        self.assertEqual(result.systemd.manager, "available")
        self.assertEqual(result.systemd.timers, [fake] * len(state.TIMER_UNITS))

    def test_section_default_is_unknown_when_not_collected(self):
        self.assertEqual(state.SystemdSection().manager, "unknown")


class TestOperationalStateDeterminism(unittest.TestCase):
    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()
        self.config.registry_path.write_text(
            "projects:\n"
            "  - id: project-alpha\n"
            "    name: Alpha\n"
            "    path: /tmp/does-not-need-to-exist\n"
            "    status: active\n"
        )
        self.vault.write_note("40_DECISIONS", "decision-a.md", id="decision-a", type="decision",
                               status="proposed", title="Decision A")
        indexer.rebuild(self.config)

    def tearDown(self):
        self.vault.cleanup()

    def test_two_calls_produce_identical_output_except_generated_at(self):
        first = dataclasses.asdict(state.get_operational_state(self.config))
        second = dataclasses.asdict(state.get_operational_state(self.config))
        first.pop("generated_at")
        second.pop("generated_at")
        self.assertEqual(first, second)


class TestOperationalStateScopeGuards(unittest.TestCase):
    """Enforce the aggregate's no-network/no-AI boundary statically."""

    def test_module_never_references_ai_or_slow_network_calls(self):
        source = inspect.getsource(state)
        forbidden = (
            "import assistant", "ollama_demo", "backup.is_initialized",
            "backup.latest_snapshot", "import backup", "requests.", "urllib.",
        )
        for token in forbidden:
            self.assertNotIn(token, source, f"brain/state.py must not reference {token!r}")


class TestOperationalStateAdminGate(unittest.TestCase):
    """Stage 2 (multi-user visibility): `brain state` mixes operational/
    infra data (systemd, integrity manifest, doctor findings) with content
    that has no visibility filtering of its own once pulled in here (open
    decisions via raw SQL, the pending memory queue — no owner_principal
    field to filter by at all yet) — admin-only, same gate as `brain
    doctor`, reached the same way over the SSH dispatcher's read mode."""

    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()

    def tearDown(self):
        self.vault.cleanup()

    def _as(self, principal_id: str):
        return dataclasses.replace(self.config, acting_principal=principal_id)

    def test_no_principal_records_at_all_gets_full_state(self):
        result = state.get_operational_state(self.config)
        self.assertNotIn("state", result.sources)

    def test_admin_principal_gets_full_state(self):
        identity.create_principal(self.config, display_name="Marcin", role="admin",
                                   principal_id="principal-marcin")
        result = state.get_operational_state(self._as("principal-marcin"))
        self.assertNotIn("state", result.sources)

    def test_non_admin_principal_gets_empty_envelope(self):
        identity.create_principal(self.config, display_name="Marcin", role="admin",
                                   principal_id="principal-marcin")
        identity.create_principal(self.config, display_name="Ania", role="",
                                   principal_id="principal-ania")
        memoryqueue.add(self.config, candidate_fact="a private fact about ania")
        result = state.get_operational_state(self._as("principal-ania"))
        self.assertIn("state", result.sources)
        self.assertFalse(result.sources["state"].ok)
        self.assertEqual(result.memory_queue.entries, [])
        self.assertEqual(result.decisions.open, [])
        self.assertEqual(result.doctor.problems, [])

    def test_explicit_principal_id_argument_overrides_config(self):
        identity.create_principal(self.config, display_name="Marcin", role="admin",
                                   principal_id="principal-marcin")
        identity.create_principal(self.config, display_name="Ania", role="",
                                   principal_id="principal-ania")
        result = state.get_operational_state(self.config, principal_id="principal-ania")
        self.assertIn("state", result.sources)


class TestOperationalStateBacklog(unittest.TestCase):
    """The success test from the task record: an open item living only in a
    backlog document must be reachable from `brain state` without the agent
    knowing which file to read — so the document is surfaced by tag, with a
    freshness flag against the newest handoff."""

    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()

    def tearDown(self):
        self.vault.cleanup()

    def _backlog(self, updated="2026-10-20", **kw):
        kw.setdefault("status", "current")
        kw.setdefault("type", "document")
        self.vault.write_note("30_PROJECTS", "_next-actions.md", id="document-next-actions",
                               updated=updated, tags=["backlog", "next-actions"],
                               title="Cross-project next actions", **kw)

    def _handoff(self, project, updated):
        self.vault.write_note("30_PROJECTS/ACTIVE", f"project-{project}-handoff.md",
                               id=f"handoff-project-{project}", type="document",
                               status="current", updated=updated, tags=["handoff"])

    def test_backlog_document_surfaced_by_tag(self):
        self._backlog()
        indexer.rebuild(self.config)
        result = state.get_operational_state(self.config)
        self.assertTrue(result.sources["backlog"].ok)
        self.assertEqual(len(result.backlog.entries), 1)
        entry = result.backlog.entries[0]
        self.assertEqual(entry["id"], "document-next-actions")
        self.assertEqual(entry["updated"], "2026-10-20")
        self.assertTrue(entry["path"].endswith("_next-actions.md"))
        self.assertFalse(entry["stale"])  # no handoff to compare with

    def test_stale_when_older_than_newest_handoff(self):
        self._backlog(updated="2026-10-14")
        self._handoff("alpha", "2026-10-10")
        self._handoff("beta", "2026-10-21")
        indexer.rebuild(self.config)
        result = state.get_operational_state(self.config)
        self.assertEqual(result.backlog.newest_handoff, "2026-10-21")
        self.assertTrue(result.backlog.entries[0]["stale"])

    def test_not_stale_when_updated_with_newest_handoff(self):
        self._backlog(updated="2026-10-21")
        self._handoff("beta", "2026-10-21")
        indexer.rebuild(self.config)
        result = state.get_operational_state(self.config)
        self.assertFalse(result.backlog.entries[0]["stale"])

    def test_tag_match_is_exact_not_substring(self):
        self.vault.write_note("10_KNOWLEDGE", "k.md", id="knowledge-x", type="document",
                               status="current", tags=["backlog-ideas"])
        indexer.rebuild(self.config)
        result = state.get_operational_state(self.config)
        self.assertEqual(result.backlog.entries, [])

    def test_archived_backlog_not_surfaced(self):
        self._backlog(status="archived")
        indexer.rebuild(self.config)
        result = state.get_operational_state(self.config)
        self.assertEqual(result.backlog.entries, [])

    def test_restricted_backlog_omitted_by_default(self):
        path = self.vault.root / "30_PROJECTS" / "_next-actions.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "---\nid: document-next-actions\ntype: document\nstatus: current\n"
            "updated: 2026-10-20\ntags: [backlog]\nsensitivity: restricted\n---\n\n# Backlog\n"
        )
        indexer.rebuild(self.config)
        result = state.get_operational_state(self.config)
        self.assertEqual(result.backlog.entries, [])
        self.assertEqual(result.sensitivity_omitted["backlog"], 1)
        result = state.get_operational_state(self.config, include_restricted=True)
        self.assertEqual(len(result.backlog.entries), 1)


if __name__ == "__main__":
    unittest.main()


class TestOperationalStateAuditFixes20261220(unittest.TestCase):
    """Regression for the TRON Daily Brief audit of 2026-12-20: a consumer
    could not tell a test record from a real project, could not see a
    decision's dates or tags, and read a clean doctor as "all systems
    clean". Every field below is additive; nothing existing changes."""

    def setUp(self):
        self.vault = TempVault()
        self.config = self.vault.config()
        self.config.registry_path.write_text(
            "projects:\n"
            "  - id: project-alpha\n"
            "    name: Alpha\n"
            "    path: /tmp/a\n"
            "    status: active\n"
            "  - id: project-done\n"
            "    name: Done\n"
            "    path: /tmp/b\n"
            "    status: completed\n"
            "  - id: project-e2e\n"
            "    name: E2E fixture\n"
            "    path: /tmp/c\n"
            "    status: archived\n"
            "    category: test\n"
            "  - id: project-live-test\n"
            "    name: Active test fixture\n"
            "    path: /tmp/d\n"
            "    status: active\n"
            "    category: Test\n"
        )
        for pid, folder, status in (("project-alpha", "ACTIVE", "active"),
                                    ("project-done", "COMPLETED", "completed"),
                                    ("project-e2e", "ARCHIVE", "archived"),
                                    ("project-live-test", "ACTIVE", "active")):
            self.vault.write_note(f"30_PROJECTS/{folder}", f"{pid}.md", id=pid,
                                  type="project", status=status)

    def tearDown(self):
        self.vault.cleanup()

    def test_test_records_listed_and_excluded_from_production_counts(self):
        result = state.get_operational_state(self.config)
        self.assertEqual(sorted(result.projects.test_ids), ["project-e2e", "project-live-test"])
        # Nothing hidden: the full counts and entries are unchanged.
        self.assertEqual(result.projects.by_status, {"active": 2, "completed": 1, "archived": 1})
        self.assertEqual(len(result.projects.entries), 4)
        self.assertEqual(result.projects.by_status_excluding_test, {"active": 1, "completed": 1})

    def test_active_handoffs_leave_out_test_and_inactive_projects(self):
        for pid in ("project-alpha", "project-done", "project-e2e", "project-live-test"):
            write_handoff(self.config, pid, HandoffSections(attempted="x"))
        result = state.get_operational_state(self.config)
        self.assertEqual(sorted(result.handoffs.project_ids),
                         ["project-alpha", "project-done", "project-e2e", "project-live-test"])
        self.assertEqual(result.handoffs.active_project_ids, ["project-alpha"])

    def test_open_decisions_carry_dates_tags_and_projects(self):
        self.vault.write_note("40_DECISIONS", "decision-sec.md", id="decision-sec",
                              type="decision", status="proposed", title="Rotate a credential",
                              created="2026-10-21", updated="2026-10-21",
                              tags=["security", "credential"], projects=["project-alpha"])
        indexer.rebuild(self.config)
        result = state.get_operational_state(self.config)
        [d] = result.decisions.open
        self.assertEqual(d["created"], "2026-10-21")
        self.assertEqual(d["updated"], "2026-10-21")
        self.assertEqual(d["tags"], ["security", "credential"])
        self.assertEqual(d["projects"], ["project-alpha"])
        # The fields an older consumer reads are still there.
        for key in ("id", "title", "status", "source", "confidence"):
            self.assertIn(key, d)

    def test_doctor_scope_is_the_vault_not_the_infrastructure(self):
        result = state.get_operational_state(self.config)
        self.assertEqual(result.doctor.scope, "brain_vault")

    def test_schema_version_unchanged_and_serializable(self):
        result = state.get_operational_state(self.config)
        self.assertEqual(result.schema_version, 1)
        json.dumps(dataclasses.asdict(result))
