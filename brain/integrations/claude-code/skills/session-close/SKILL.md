---
name: session-close
description: Close out a work session — save all durable project/session state to canonical SAKO Brain, write the Brain handoff, check every repo touched this session, stop the temporary processes this session started, and report status. Use on any clear closure signal — "session close", "wrap up for today", "close the session", or the explicit /session-close command.
---

# /session-close

**Canonical Brain (via the `brain` CLI or an equivalent Brain MCP
capability, however this client has it configured) is the only
authoritative source this workflow reads from or writes to — for both
directions.** There is no local vault fallback and no direct filesystem
access to canonical data — never a source for current state (step 1's
"what changed" and step 2's Brain reads included) and never a write
target, not even as a fallback. Editing a skill definition on disk (this
skill's own file included) is normal tooling maintenance, not a Brain read
or write — it is not an exception to the no-fallback rule, just outside its
scope. Local Claude memory (`~/.claude/projects/*/memory/`) is never a
substitute for Brain either — see step 8. Do not invent a third place to
put state.

## 0. Confirm Brain is reachable before touching anything

Run `brain status` (or `brain doctor`). If it fails — SSH/network down,
server unreachable — **STOP here**. Report that session closure is
incomplete and why. Do not fall back to reading or writing any local vault
copy, and do not silently substitute local Claude memory for the Brain
writes this workflow would otherwise make. Wait for Brain to come back, or
for the user to say how to proceed.

## 1. Inspect what actually changed this session

Review the conversation and, for every project/repo touched: `git log`
against the session's start point, `git status`, and anything written to
Brain already mid-session (search/get to confirm). Build a concrete list —
files changed, commands run against production/infrastructure, decisions
made, problems found, things explicitly deferred. Don't guess; if
something is unclear, say so rather than inventing a tidy narrative.

## 2. Update canonical Brain: project state, decisions, next actions

For each project touched, using the existing skills/capabilities — never a
direct file edit, never a new `brain` capability:

- **New or changed decision** → `/decision` (`brain decision create`, or
  `--supersedes` for one that reverses an earlier call).
- **Where a touched project stands changed** → replace its `Current
  state` with the full current picture: `brain project section-update
  <id> --section "Current state" --mode replace --content "..."` (see
  `/project-update`). Every project with meaningful work this session
  gets this, in addition to the handoff: the handoff is the session log,
  `Current state` is what readers take as the truth. A problem found and
  fixed in the same session must not appear in it as open.
- **Project status/next-actions changed** → `/project-update`
  (`brain project update --status ...` for a status move, `--set` /
  `--append-text` for frontmatter or a dated note, `brain project
  section-update` for a specific section like "Next actions").
- **A cross-project backlog item is now stale** (shipped, superseded,
  no longer accurate) → append a dated correction via the same
  `--append-text` mechanism; per this vault's append-only discipline,
  correct by annotation, never rewrite an old row to look like it was
  always accurate.
- **Next actions, unresolved issues or decisions changed significantly
  this session** (in a handoff, a project record, or a decision created,
  decided or superseded) → check whether the backlog needs reconciling:
  `brain backlog reconcile <backlog-id> --dry-run` (MCP:
  `reconcile_backlog` with `dry_run: true`). It lists the records that
  changed since the last reconciliation. Read each, bring the backlog
  document up to date with a dated append, then reconcile with exactly
  that list and the dry run's digest: `--reviewed=<id>,<id>
  --inputs-digest=<digest>` (MCP: `reviewed`, `inputs_digest`). If it is
  refused because something changed since, run the dry run again. Never
  reconcile to clear the status without that comparison. A first
  reconciliation, one over damaged data (`UNKNOWN`), or one where changed
  records are no longer visible is the owner's own call after reading the
  whole document: say so in the closing report instead.
- **A problem logged as a timeline event is now fixed** (in this session
  or earlier) → `brain timeline add --supersedes <old-event-id> ...` with
  what was done and how it was verified. A line in the handoff or a
  project-record append is not enough: state readers (`brain state`,
  Daily Brief, other MCP clients) see the old event's title as current
  until it is marked superseded.
- If the only true statement is "nothing decision-worthy happened, just
  incremental progress," skip this step — don't manufacture a decision
  record for a session that didn't produce one.

If a needed mutation has no existing `brain` CLI/skill primitive for it:
**STOP and say so** — ask the user for a tooling decision. Do not hand-edit
a vault file to work around a missing capability.

## 3. Write/update the Brain handoff

Use `/handoff` for every project with **meaningful** work this session
(real progress, a decision, a blocker, a milestone — see `/handoff`'s own
"When to use"). Skip it for a trivial session. If a project has no handoff
yet, `brain handoff write --project <id>` creates the first one.

## 4. Check every repo touched this session

For each one: `git status --short` and recent `git log`. Note anything
uncommitted and why (in progress, deliberately held back, needs review).

## 4b. Repos with no remote: get the session's commits off this machine

For each repo touched this session, `git remote` tells whether it has a
remote. A repo with none that got commits this session holds them only on
this disk. If the user's own instructions (their CLAUDE.md or Claude
memory) name an on-demand off-machine backup for such repos, run it once
after step 5's commits and confirm it succeeded (its exit status or log,
not just that it started). If none is named, do not invent one: list
these repos in the closing report's GIT STATUS as "no remote, no
off-machine copy of today's commits".

## 4c. Stop what this session started

A preview server left running keeps serving files after everyone has
forgotten it. Before closing, account for everything this session started:

- **Processes and ports.** List listeners (`ss -ltnp` on Linux,
  `lsof -iTCP -sTCP:LISTEN -P` on macOS) and background jobs. A process is
  this session's own only with proof: this conversation started it and noted
  its pid and start time, or it carries this session's id. Claude Code puts
  `CLAUDE_CODE_SESSION_ID` in the environment of what it starts.

  On Linux, stop a process only with the script below, given the pids to
  check. A pid can be reused between a check and a `kill`; the script first
  pins the process, checks its session id, then signals the pinned process, so
  it cannot hit a newer one that got the same number. With `--stop` left out
  it only reports.

  ```bash
  python3 - --stop PID [PID ...] <<'EOF'
  import os, signal, sys
  session = os.environ.get("CLAUDE_CODE_SESSION_ID") or sys.exit("no session id: stop nothing")
  for pid in (int(a) for a in sys.argv[1:] if a != "--stop"):
      try:
          pinned = os.pidfd_open(pid)
          with open(f"/proc/{pid}/environ", "rb") as f:
              own = f"CLAUDE_CODE_SESSION_ID={session}".encode() in f.read().split(b"\0")
          if own and "--stop" in sys.argv:
              signal.pidfd_send_signal(pinned, signal.SIGTERM)
          print(pid, "own" if own else "not proven own: left alone")
      except OSError as e:
          print(pid, "left alone:", e.strerror)
  EOF
  ```

  Elsewhere, compare the pid, start time and command with what this session
  noted when it started the process, right before stopping it. Anything
  that does not match, or was not noted, is not proven own: ask.

  The id proves who started a process, not that nobody else uses it. Leave
  shared servers (a terminal multiplexer, a build daemon, a database) running
  unless the user says otherwise. Afterwards confirm the port is free.
- **Everyone else's.** Never stop a process whose owner or purpose is not
  established, another agent's included. List it and ask.
- **Keeping one running** needs the user's explicit yes in this session, with
  what it is for and when it ends. Put it in the handoff.
- **Temporary environments.** Containers, virtual machines, preview
  deployments, worktrees and tunnels this session created: same rule. Remove
  nothing that holds uncommitted work.
- **Images, volumes, caches and other stored resources.** Remove only what is
  proven to be this session's: noted when it was created, assigned by the
  user, or labelled with the session (`docker build --label
  session=$CLAUDE_CODE_SESSION_ID`). Having used something is not proof, and a
  missing name or tag does not mean unused. Name each resource. Anything that
  selects them by pattern or state (`docker ... prune`, a list piped into
  `rmi`) needs the user's yes first, with the list of what would go.
- **Temporary permissions.** Grants, allow rules, tokens or firewall openings
  added for this session: name each one. Withdraw only those the user said
  were temporary.
- **Unfinished operations.** Open pull requests, running builds or
  deployments, half-applied changes: report them.

Stopping a process does not delete its files. Leave directories alone unless
the user asks. If something of this session's own cannot be stopped or
identified, say so; it does not block the close, but it is not "clean".

While working, start preview and demo servers on loopback only, never on all
interfaces (`python3 -m http.server --bind localhost`, `--host localhost`).
Anything wider needs the user's yes first.

## 5. Commit only complete, in-scope work

If something is finished, tested, and within the scope of what was asked —
and not already committed — commit it (see this environment's own git
safety rules: no `--no-verify`, no force-push, no amending published
commits, stage specific files rather than `-A` when anything sensitive is
nearby). Never commit unrelated or accidental changes just to reach a
clean tree.

## 6. Report intentionally uncommitted work

If anything is left uncommitted on purpose, say exactly what and why — do
not silently leave it and call the tree clean.

## 7. Verify canonical Brain writes actually landed

For every write in steps 2–3, read it back — `brain get <id>`, `brain
handoff show <id>`, `brain project show <id>` — and confirm the content
matches intent. Run `brain index` after the batch. A write you haven't
confirmed isn't done yet; don't report it as saved until you've re-read
it.

## 7b. Count notes waiting for the user

Run `brain list --status open` (a complete listing by metadata, not a
search) and put the count in the closing report, with the titles when
there are five or fewer. These are notes the user marked, or that were
created, as waiting for them (an `idea` starts `open`). Report only: do
not change their status, triage them or suggest closing them, unless the
user asks. If the command fails, say so in the report; it does not make
the session close incomplete.

## 8. Only now, optionally: local Claude memory

Local memory (`~/.claude/projects/*/memory/`) may hold **only**: stable
user preferences, interaction/workflow preferences, and a short pointer to
an authoritative Brain record (id + one line of what it's about). It must
never hold an authoritative copy of project status, decisions, handoffs,
next actions, infrastructure state, security procedures, deployment
status, or any operational history that Brain step 2/3 already covers —
that's a second, silently-diverging copy of exactly the thing this
workflow exists to prevent. If in doubt whether something belongs in
local memory or Brain: it belongs in Brain, and at most a pointer goes
local.

## 9 & 10. No fallbacks, ever

Never read OR write Brain-covered data via any local vault copy because
Brain was briefly unreachable or a capability was missing (see step 0/2) —
not even "just this once, to check current status while the connection is
down." Never substitute local Claude memory for it either. Both are silent,
hard-to-notice ways to diverge from canonical state — the correct response
to any of these blockers is always: stop and report, not route around it.

## Closing report

End with a short status block:

```
BRAIN SAVED       — what was written/updated, confirmed read back
GIT STATUS        — per repo: clean, or exactly what's uncommitted and why;
                    for a repo with no remote, whether today's commits were backed up
PROCESSES         — own processes and ports: stopped, or kept with the user's
                    yes (what for, until when); others seen, not touched
HANDOFF           — which project(s), new or appended
OPEN ITEMS        — genuinely open/deferred, not busywork
OPEN NOTES        — N waiting (`brain list --status open`), titles if ≤ 5
SESSION CLOSED    — or "SESSION CLOSE INCOMPLETE: <reason>" per step 0/2
```

## Links

Write a link only to a note whose id you have. To *mention* link syntax —
an example, or a broken link you are reporting — put it in backticks
(`` `[[note-id]]` ``, `` `[label](./file.md)` ``); bare link syntax in prose
becomes a broken link. A write whose link target is empty or a missing
value (`None`, `undefined`) is refused; a link to a note nobody can see is
accepted and returned as a warning — read the warnings.
