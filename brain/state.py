"""`brain state` — a deterministic, read-only operational-state aggregator.

Composes *existing* domain functions (registry, validate, timeline, handoff,
memoryqueue, systemdstatus, the integrity module's own manifest, and one new
minimal index query for decisions) into a single envelope. It never invents
business logic of its own: no new definition of "stale", "blocked" or
"important" is introduced here, and no section duplicates logic that already
lives in `cli.py` or elsewhere — see `count_by_type`/`count_inbox_pending` in
`indexer.py`, extracted for exactly this reason.

Hard rules this module must never break:
- Deterministic only. No AI calls, network calls or unrelated service calls.
- Read-only. Never writes to the vault, the index, or anything else.
- Never crashes as a whole: every section is collected independently, and a
  single failing section degrades to an empty/default value plus a `sources`
  entry recording why — it never takes the rest of the envelope down with it.
- `sensitivity: restricted` content is filtered the same way `context.py`
  already does (`include_restricted`, counted rather than silently dropped),
  wherever a canonical relation to a note's sensitivity exists. `decisions`
  and `memory_queue` carry their own `sensitivity` field directly.
  `timeline_recent` has no such field on `TimelineEntry` itself, but its `id`
  is the same id the index keys notes by (see `timeline.list_timeline`,
  which sets `TimelineEntry.id = note.id`) — so sensitivity is looked up via
  that canonical join, not guessed. An entry whose id cannot be found in the
  index (not yet indexed, or blank) is treated as unverifiable and omitted,
  never assumed safe.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from . import __version__
from . import backlog
from . import visibility
from . import frontmatter
from . import gitops
from . import validate
from .handoff import HANDOFF_TAG, list_projects_with_handoffs
from .indexer import connect
from .memoryqueue import PendingEntry, list_pending
from .paths import Config
from .projectops import read_current_state
from .registry import ProjectEntry, load_registry
from .update import note_paths_snapshot
from .systemdstatus import TIMER_UNITS, TimerStatus, timer_status, user_manager_available
from .timeline import TimelineEntry, list_timeline
from .validate import Problem, is_admin_principal

SCHEMA_VERSION = 1


@dataclass
class SourceStatus:
    ok: bool
    error: str | None = None


@dataclass
class ProjectsSection:
    by_status: dict = field(default_factory=dict)
    entries: list = field(default_factory=list)  # list[ProjectEntry]
    # id -> date the record's `Current state` was last written ("" = never,
    # None = no visible record). Where a project stands lives in that
    # section; an empty or old date means it may not reflect recent work.
    current_state_updated: dict = field(default_factory=dict)
    # Registry entries whose category is `test` (acceptance fixtures and the
    # like). They stay in `entries` and `by_status` — nothing is hidden or
    # deleted — and are listed here so a consumer can leave them out of
    # production statistics. `by_status_excluding_test` is that count.
    test_ids: list = field(default_factory=list)
    by_status_excluding_test: dict = field(default_factory=dict)


@dataclass
class DecisionsSection:
    # list[dict]: id/title/status/source/confidence, plus created/updated
    # (frontmatter dates, "" when absent), tags and projects (lists) — the
    # raw facts a consumer needs to judge age and topic. No priority or
    # staleness is computed here.
    open: list = field(default_factory=list)
    counts_by_status: dict = field(default_factory=dict)


@dataclass
class MemoryQueueSection:
    pending_count: int = 0
    entries: list = field(default_factory=list)  # list[PendingEntry], sensitivity-filtered


@dataclass
class HandoffsSection:
    project_ids: list = field(default_factory=list)
    # The subset of project_ids whose registry status is `active` and whose
    # category is not `test`. project_ids itself is unchanged.
    active_project_ids: list = field(default_factory=list)


@dataclass
class BacklogSection:
    # Documents tagged `backlog` (status current): the cross-project lists an
    # agent reads at session start. Only where they are and how fresh — the
    # content stays in the note, read it by id. Each entry carries `status`
    # (VERIFIED / NEEDS_RECONCILIATION / UNKNOWN, see backlog.py), `basis`
    # ("reconciliation" once `brain backlog reconcile` has run on it,
    # "updated_date" before that: the earlier rule, older than the newest
    # handoff), `reconciled_through`, and `changes` (ids of the records that
    # changed since). `stale` stays for existing consumers: true for any
    # status other than VERIFIED, so UNKNOWN is never read as in step.
    newest_handoff: str = ""
    entries: list = field(default_factory=list)  # list[dict]: id/title/path/updated/stale/status/basis/reconciled_through/changes


@dataclass
class DoctorSection:
    # What these counts cover: the Brain vault, its index and its own
    # configuration. Never the health of the services or hosts the notes
    # describe — zero problems here is not evidence that anything runs.
    scope: str = "brain_vault"
    problem_count: int = 0
    blocking_count: int = 0
    problems: list = field(default_factory=list)  # list[Problem]


@dataclass
class TimelineSection:
    window_days: int = 14
    entries: list = field(default_factory=list)  # list[TimelineEntry], sensitivity-filtered


@dataclass
class SystemdSection:
    # "available" | "unavailable" (no user manager on the host running this,
    # so timers were not checked and the list is empty) | "unknown" (not collected)
    manager: str = "unknown"
    timers: list = field(default_factory=list)  # list[TimerStatus]


@dataclass
class IntegrityRefSection:
    generated_at: str | None = None
    total_notes: int | None = None


@dataclass
class OperationalState:
    schema_version: int
    generated_at: str
    brain_version: str
    vault_root: str
    sources: dict  # dict[str, SourceStatus]
    projects: ProjectsSection
    decisions: DecisionsSection
    memory_queue: MemoryQueueSection
    handoffs: HandoffsSection
    backlog: BacklogSection
    doctor: DoctorSection
    timeline_recent: TimelineSection
    systemd: SystemdSection
    integrity_ref: IntegrityRefSection
    sensitivity_omitted: dict  # dict[str, int | None] — None = not verifiable this run


def _collect_projects(config: Config) -> ProjectsSection:
    entries = load_registry(config)
    by_status: dict[str, int] = {}
    by_status_excluding_test: dict[str, int] = {}
    test_ids: list[str] = []
    current_state_updated: dict[str, str | None] = {}
    for e in entries:
        status = e.status or "unknown"
        by_status[status] = by_status.get(status, 0) + 1
        if is_test_project(e):
            test_ids.append(e.id)
        else:
            by_status_excluding_test[status] = by_status_excluding_test.get(status, 0) + 1
        state = read_current_state(config, e.id)
        current_state_updated[e.id] = None if state is None else state["updated"]
    return ProjectsSection(by_status=by_status, entries=entries,
                           current_state_updated=current_state_updated,
                           test_ids=test_ids, by_status_excluding_test=by_status_excluding_test)


def is_test_project(entry: ProjectEntry) -> bool:
    """A registry entry is a test record when its category is `test`. The
    registry's own field, set when the record is created — no guessing from
    names or paths."""
    return (entry.category or "").strip().lower() == "test"


def _split_list(value: str | None) -> list[str]:
    return [part for part in (value or "").split(",") if part]


def _collect_decisions(config: Config, include_restricted: bool) -> tuple[DecisionsSection, int]:
    """The one section with no existing function to reuse — established
    style (a small, direct query against the index, as `cmd_status` and
    `context.py` already do), filtering only on the canonical, documented
    status vocabulary (`proposed`/`decided`/`superseded`), never a new one."""
    if not config.db_path.exists():
        return DecisionsSection(), 0
    conn = connect(config)
    try:
        rows = conn.execute(
            "SELECT id, title, status, sensitivity, source, confidence, created, updated, "
            "tags, projects FROM notes WHERE type = 'decision' ORDER BY updated DESC"
        ).fetchall()
    finally:
        conn.close()

    section = DecisionsSection()
    omitted = 0
    for row in rows:
        status = row["status"] or ""
        section.counts_by_status[status] = section.counts_by_status.get(status, 0) + 1
        if status != "proposed":
            continue
        sensitivity = row["sensitivity"] or "normal"
        if sensitivity == "restricted" and not include_restricted:
            omitted += 1
            continue
        section.open.append({
            "id": row["id"], "title": row["title"], "status": status,
            "source": row["source"] or "", "confidence": row["confidence"] or "",
            "created": row["created"] or "", "updated": row["updated"] or "",
            "tags": _split_list(row["tags"]), "projects": _split_list(row["projects"]),
        })
    return section, omitted


def _collect_memory_queue(config: Config, principal_id: str,
                          include_restricted: bool) -> tuple[MemoryQueueSection, int]:
    all_pending = list_pending(config, principal_id)
    section = MemoryQueueSection(pending_count=len(all_pending))
    omitted = 0
    for entry in all_pending:
        if entry.sensitivity == "restricted" and not include_restricted:
            omitted += 1
            continue
        section.entries.append(entry)
    return section, omitted


def _collect_handoffs(config: Config) -> HandoffsSection:
    """Deliberately bare: no age, no staleness, no priority. `handoff.py`
    exposes nothing beyond the project-id list today, and inventing that
    metadata here would be exactly the new business logic this module must
    not introduce. `active_project_ids` only filters that list by two
    registry fields (status, category)."""
    project_ids = list_projects_with_handoffs(config)
    registry = {e.id: e for e in load_registry(config)}
    active = [pid for pid in project_ids
              if (entry := registry.get(pid)) is not None
              and entry.status == "active" and not is_test_project(entry)]
    return HandoffsSection(project_ids=project_ids, active_project_ids=active)


def _parse_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _collect_backlog(config: Config, include_restricted: bool) -> tuple[BacklogSection, int]:
    """Backlog documents are found by tag, never by a fixed id or path. A
    document reconciled with `brain backlog reconcile` is compared with the
    fingerprints of what it summarises (backlog.py); one never reconciled
    keeps the earlier rule, its `updated` date against the newest handoff.
    Restricted records contribute only a date, never their content."""
    if not config.db_path.exists():
        return BacklogSection(), 0
    conn = connect(config)
    try:
        rows = conn.execute(
            "SELECT id, type, status, title, path, updated, sensitivity, tags FROM notes "
            "WHERE ',' || tags || ',' LIKE '%,backlog,%' OR ',' || tags || ',' LIKE '%,' || ? || ',%' "
            "ORDER BY id", (HANDOFF_TAG,),
        ).fetchall()
    finally:
        conn.close()

    def _visible(row) -> bool | None:
        """True / False, or None when the record cannot be read (then its
        visibility, and so whether it counts, is unknown)."""
        try:
            meta = frontmatter.parse_file(config.brain_root / row["path"]).meta
        except (OSError, UnicodeDecodeError, frontmatter.FrontmatterError):
            return None
        return visibility.can_view(config, config.acting_principal, meta)

    # Only handoffs the caller may see move the date rule (never reconciled
    # documents): another principal's private handoff must not show through.
    # An unreadable handoff is neither: a backlog older than it is UNKNOWN.
    handoff_dates, unreadable_dates = [], []
    for row in rows:
        if HANDOFF_TAG not in (row["tags"] or "").split(","):
            continue
        d = _parse_date(row["updated"])
        if d is None:
            continue
        seen = _visible(row)
        if seen is None:
            unreadable_dates.append(d)
        elif seen:
            handoff_dates.append(d)
    newest_unreadable = max(unreadable_dates) if unreadable_dates else None
    newest_handoff = max(handoff_dates) if handoff_dates else None

    section = BacklogSection(newest_handoff=newest_handoff.isoformat() if newest_handoff else "")
    omitted = 0
    current: dict[str, tuple] = {}   # owner -> (inputs, error), read once per owner, only when needed
    viewer = config.acting_principal
    for row in rows:
        if "backlog" not in (row["tags"] or "").split(","):
            continue
        if row["type"] != "document" or row["status"] != "current":
            continue
        if (row["sensitivity"] or "normal") == "restricted" and not include_restricted:
            omitted += 1
            continue
        updated = _parse_date(row["updated"])
        try:
            meta = frontmatter.parse_file(config.brain_root / row["path"]).meta
        except (OSError, frontmatter.FrontmatterError):
            meta = None
        if meta is not None and not visibility.can_view(config, viewer, meta):
            continue       # a backlog document the caller cannot see is not listed at all
        if meta is None:
            status = {"status": backlog.UNKNOWN, "basis": "reconciliation", "reconciled_through": "",
                      "changes": [], "error": "backlog document unreadable"}
        else:
            owner = backlog._owner_if_private(meta)
            inputs, error = None, None
            if owner is not None and (backlog.RECONCILED_INPUTS in meta or backlog.RECONCILED_THROUGH in meta):
                if owner not in current:
                    try:
                        current[owner] = (backlog.current_inputs(config, owner), None)
                    except Exception as exc:  # noqa: BLE001 — reported as UNKNOWN, never as in step
                        # Type only: the message may name another principal's record.
                        current[owner] = (None, f"inputs could not be read ({type(exc).__name__})")
                inputs, error = current[owner]
            status = backlog.assess(config, meta, updated, newest_handoff, inputs, error, viewer=viewer,
                                    newest_unreadable_handoff=newest_unreadable)
        section.entries.append({
            "id": row["id"], "title": row["title"], "path": row["path"],
            "updated": row["updated"] or "",
            "stale": status["status"] != backlog.VERIFIED,
            **status,
        })
    return section, omitted


def _collect_doctor(config: Config) -> DoctorSection:
    problems = validate.run_all(config)
    blocking = [p for p in problems if p.check in gitops.BLOCKING_CHECKS]
    return DoctorSection(problem_count=len(problems), blocking_count=len(blocking), problems=problems)


def _collect_timeline(config: Config, window_days: int, include_restricted: bool) -> tuple[TimelineSection, int]:
    """Sensitivity is checked via the canonical relation `TimelineEntry.id ==
    notes.id` (the same id `timeline.list_timeline` reads off the parsed
    note) — not a new interpretation, the same join `context.py` already
    does to resolve a search hit's sensitivity. An id the index cannot find
    (not yet indexed, or blank) is unverifiable and is omitted, never
    assumed 'normal'."""
    entries = list_timeline(config)
    cutoff = date.today() - timedelta(days=window_days)
    windowed = []
    for e in entries:
        try:
            entry_date = date.fromisoformat(e.date)
        except ValueError:
            continue
        if entry_date >= cutoff:
            windowed.append(e)

    if not config.db_path.exists():
        # Nothing is verifiable without the index — omit every windowed
        # entry rather than assume any of them are safe to show.
        return TimelineSection(window_days=window_days, entries=[]), len(windowed)

    sensitivity_by_id: dict[str, str] = {}
    ids = [e.id for e in windowed if e.id]
    if ids:
        conn = connect(config)
        try:
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"SELECT id, sensitivity FROM notes WHERE id IN ({placeholders})", ids
            ).fetchall()
        finally:
            conn.close()
        sensitivity_by_id = {row["id"]: (row["sensitivity"] or "normal") for row in rows}

    visible = []
    omitted = 0
    for e in windowed:
        sensitivity = sensitivity_by_id.get(e.id)
        if sensitivity is None or (sensitivity == "restricted" and not include_restricted):
            omitted += 1
            continue
        visible.append(e)

    return TimelineSection(window_days=window_days, entries=visible), omitted


def _collect_systemd() -> SystemdSection:
    # Not a source failure: the collector ran, the host just has nothing to
    # ask. Reporting it as ok=False would flag every server-side snapshot as
    # degraded; listing each unit as unknown reads like a broken timer.
    if not user_manager_available():
        return SystemdSection(manager="unavailable")
    return SystemdSection(manager="available",
                          timers=[timer_status(unit) for unit in TIMER_UNITS])


def _collect_integrity_ref(config: Config) -> IntegrityRefSection:
    """Reads the newest saved `brain integrity` manifest, if any. Never
    recomputes hashes — that stays `brain integrity`'s job."""
    integrity_dir = config.integrity_dir
    if not integrity_dir.exists():
        return IntegrityRefSection()
    manifests = sorted(integrity_dir.glob("manifest-*.json"))
    if not manifests:
        return IntegrityRefSection()
    # Filenames are `manifest-YYYYMMDD-HHMMSS.json` — lexicographic sort is
    # chronological sort.
    payload = json.loads(manifests[-1].read_text(encoding="utf-8"))
    return IntegrityRefSection(
        generated_at=payload.get("generated_at"),
        total_notes=payload.get("total_notes"),
    )


def get_operational_state(config: Config, *, include_restricted: bool = False,
                           timeline_window_days: int = 14,
                           principal_id: str | None = None) -> OperationalState:
    """Deterministic snapshot of Brain's own current state. Composition only
    — see the module docstring for the hard rules this function must hold to.
    Never raises: a failing section degrades to its default value and is
    recorded in `sources`, so one bad collector cannot take down the rest.

    Stage 2 (multi-user visibility): admin-only, same gate and same
    rationale as `brain doctor` (validate.run_all, reused directly rather
    than duplicated) — this dashboard mixes operational/infra state
    (systemd timers, the integrity manifest, doctor's own findings) with
    content that currently has no visibility filtering at all once pulled
    in here (open decisions via a raw SQL query). The pending memory queue
    is filtered to the caller's own visible entries (v0.22.0). Reachable
    over the SSH dispatcher's read mode like `brain doctor`, so a
    non-admin caller must not get any of this just by asking `brain
    state`. A non-admin caller gets an otherwise-empty envelope with
    `sources["state"]` explaining why.
    """
    if principal_id is None:
        principal_id = config.acting_principal
    sources: dict[str, SourceStatus] = {}
    sensitivity_omitted: dict[str, int | None] = {
        "decisions": None, "memory_queue": None, "timeline_recent": None,
        "backlog": None,
    }

    if not is_admin_principal(config, principal_id):
        sources["state"] = SourceStatus(
            ok=False, error="brain state requires an admin principal — "
                            "contact the vault admin if you believe there's a real problem.")
        return OperationalState(
            schema_version=SCHEMA_VERSION,
            generated_at=datetime.now().isoformat(timespec="seconds"),
            brain_version=__version__, vault_root=str(config.brain_root), sources=sources,
            projects=ProjectsSection(), decisions=DecisionsSection(),
            memory_queue=MemoryQueueSection(), handoffs=HandoffsSection(),
            backlog=BacklogSection(),
            doctor=DoctorSection(), timeline_recent=TimelineSection(window_days=timeline_window_days),
            systemd=SystemdSection(), integrity_ref=IntegrityRefSection(),
            sensitivity_omitted=sensitivity_omitted,
        )

    try:
        with note_paths_snapshot(config):
            projects = _collect_projects(config)
        sources["projects"] = SourceStatus(ok=True)
    except Exception as exc:  # noqa: BLE001 — isolate this section only
        projects = ProjectsSection()
        sources["projects"] = SourceStatus(ok=False, error=str(exc))

    try:
        decisions, sensitivity_omitted["decisions"] = _collect_decisions(config, include_restricted)
        sources["decisions"] = SourceStatus(ok=True)
    except Exception as exc:  # noqa: BLE001
        decisions = DecisionsSection()
        sources["decisions"] = SourceStatus(ok=False, error=str(exc))

    try:
        memory_queue, sensitivity_omitted["memory_queue"] = _collect_memory_queue(config, principal_id, include_restricted)
        sources["memory_queue"] = SourceStatus(ok=True)
    except Exception as exc:  # noqa: BLE001
        memory_queue = MemoryQueueSection()
        sources["memory_queue"] = SourceStatus(ok=False, error=str(exc))

    try:
        handoffs = _collect_handoffs(config)
        sources["handoffs"] = SourceStatus(ok=True)
    except Exception as exc:  # noqa: BLE001
        handoffs = HandoffsSection()
        sources["handoffs"] = SourceStatus(ok=False, error=str(exc))

    try:
        backlog, sensitivity_omitted["backlog"] = _collect_backlog(config, include_restricted)
        sources["backlog"] = SourceStatus(ok=True)
    except Exception as exc:  # noqa: BLE001
        backlog = BacklogSection()
        sources["backlog"] = SourceStatus(ok=False, error=str(exc))

    try:
        doctor = _collect_doctor(config)
        sources["doctor"] = SourceStatus(ok=True)
    except Exception as exc:  # noqa: BLE001
        doctor = DoctorSection()
        sources["doctor"] = SourceStatus(ok=False, error=str(exc))

    try:
        timeline_recent, sensitivity_omitted["timeline_recent"] = _collect_timeline(
            config, timeline_window_days, include_restricted,
        )
        sources["timeline_recent"] = SourceStatus(ok=True)
    except Exception as exc:  # noqa: BLE001
        timeline_recent = TimelineSection(window_days=timeline_window_days)
        sources["timeline_recent"] = SourceStatus(ok=False, error=str(exc))

    try:
        systemd = _collect_systemd()
        sources["systemd"] = SourceStatus(ok=True)
    except Exception as exc:  # noqa: BLE001
        systemd = SystemdSection()
        sources["systemd"] = SourceStatus(ok=False, error=str(exc))

    try:
        integrity_ref = _collect_integrity_ref(config)
        sources["integrity_ref"] = SourceStatus(ok=True)
    except Exception as exc:  # noqa: BLE001
        integrity_ref = IntegrityRefSection()
        sources["integrity_ref"] = SourceStatus(ok=False, error=str(exc))

    return OperationalState(
        schema_version=SCHEMA_VERSION,
        generated_at=datetime.now().isoformat(timespec="seconds"),
        brain_version=__version__,
        vault_root=str(config.brain_root),
        sources=sources,
        projects=projects,
        decisions=decisions,
        memory_queue=memory_queue,
        handoffs=handoffs,
        backlog=backlog,
        doctor=doctor,
        timeline_recent=timeline_recent,
        systemd=systemd,
        integrity_ref=integrity_ref,
        sensitivity_omitted=sensitivity_omitted,
    )
