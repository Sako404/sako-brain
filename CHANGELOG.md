# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/) — with the pre-1.0 caveat that the
command line and configuration format may change between minor versions.

## Unreleased

### Fixed

- `brain integration doctor` no longer reports a registered project whose
  path lives on another host (for example a dataset on the Brain server) as
  missing. The client config takes an optional `remote_project_paths` list of
  absolute path prefixes; live project paths under them are listed as "not
  checked on this host", as the server's own `brain doctor` does for every
  project path. Paths outside them are checked as before. Re-running
  `brain setup` keeps the key from the config it replaces.

## 0.28.0 — backlog reconciliation replaces "older than the newest handoff"

### Changed

- A backlog document's freshness in `brain state` is now based on what it
  summarises, not on dates. `brain backlog reconcile <id>` records
  `reconciled_through` and a short fingerprint of each input: every
  handoff's latest "Unresolved issues" and "Next logical action", every
  project record's "Next actions" and "Problems / limitations", and every
  open (`proposed`) decision. Restricted records contribute only their
  `updated` date. Each backlog entry gains `status` (`VERIFIED`,
  `NEEDS_RECONCILIATION`, `UNKNOWN`), `basis`, `reconciled_through` and
  `changes` (ids of the records that changed). Implements option (c) of
  decision-2026-12-13 on the stale rule. Before this, every handoff made
  the backlog stale, whether or not it changed anything open, and any
  write to the document cleared it, whether or not anyone had checked it.
  That made TRON's Daily Brief check report a problem after normal agent
  sessions.
- Compatible: `stale` stays (true for every status but `VERIFIED`, so
  `UNKNOWN` is never read as up to date), `schema_version` stays 1, and a
  document never reconciled keeps the old date rule (`basis:
  updated_date`) until its first reconciliation.
- `backlog` is a WRITE command in the dispatcher's command policy.

### Added

- MCP tool `reconcile_backlog` (also through the bridge; scope
  `brain.write`). `dry_run: true` returns the status and the records
  changed since the last reconciliation, writing nothing. Otherwise
  `reviewed` must be exactly that list, `inputs_digest` must be the dry
  run's (so a record that changed again after it was read is refused),
  no changed record may have become invisible, and there must be an
  intact earlier reconciliation to compare with; anything else is
  refused with nothing written. CLI: `brain backlog reconcile <id>
  --dry-run`, then `--reviewed=<id>,... --inputs-digest=<digest>`. Same
  access rules as `reconcile`.
- `/session-close` and `/handoff`: after significant changes to next
  actions, unresolved issues or decisions, check with a dry run whether
  the backlog needs reconciling; never reconcile without reading what it
  lists.

### Fixed

- `brain remember` (and the handoff `source` field) wrote free-text
  frontmatter values unquoted: a source containing ": " or "#" made the
  note invalid YAML, unreadable and unindexed. Values are now quoted when
  YAML needs it (`frontmatter.yaml_value`).

### Security (review of PR #93, fixed before any release)

- Reconciliation inputs are only the records the reconciling principal may
  see (`visibility.can_view` on each record's live frontmatter); another
  principal's records contribute nothing, not even their id. Only the
  owner of a backlog document may reconcile it, and only while no one else
  can read it (empty `audience`); a reconciled document cannot be shared
  or given to another owner. `brain state` lists only backlog documents
  the caller can see, names a change only if the caller can see that
  record now (the rest are counted in `changes_not_shown`), and moves the
  date rule only with handoffs the caller can see. Errors carry the
  exception type, never a message that could name an unseen record.
- Once a document has any reconciliation marker, missing, null or
  malformed `reconciled_through` / `reconciled_inputs` is `UNKNOWN`, never
  the date rule and never `VERIFIED`.

## 0.27.1 — `brain project update --set category=...` also updates the registry

- `category` is a registry field as well as a record field; `brain state` reads it from the registry (for example to keep `category: test` records out of production counts). Setting it with `--set` changed only the record, so the two disagreed silently. Found on production on 2026-12-20 while marking `project-mcp-bridge-livetest` as a test record. Regression test in `tests/test_review_regressions.py`.

## 0.27.0 — `brain state` shows when and what each decision is about, and keeps test records out of production counts

### Added

- `brain state` carries more raw facts, all additive (`schema_version` stays
  1): open decisions now include `created`, `updated`, `tags` and `projects`;
  `projects.test_ids` and `projects.by_status_excluding_test` separate
  registry entries with category `test` from production counts without
  hiding them; `handoffs.active_project_ids` lists handoffs of active,
  non-test projects; `doctor.scope` is `brain_vault`, stating that a clean
  doctor describes the vault, not the services the notes describe.
- `brain doctor` advisory `superseded_pending_decision`: a `proposed`
  decision titled as waiting for a GO, when a later `decided` decision shares
  a project and a tag with it. Reported for review only; never blocking,
  never changes a record.

## 0.26.0 — Correct note text in place, and links that can never be valid are refused

### Added

- The `session-close` skill accounts for what the session itself started:
  processes, listening ports, temporary environments and permissions, and
  unfinished operations. It stops only processes proven to be its own, in a
  way that a reused pid cannot redirect to another process, lists the rest,
  and asks for preview servers to listen on loopback only. Stored resources
  such as container images and volumes are removed only when proven to be the
  session's own, never by a bulk clean-up. Skill text only; no command,
  schema or permission changes.

- `brain edit` (MCP: `replace_text`) replaces exact text in one note's body,
  the first way to correct existing body text in place. The text must occur
  exactly once unless a count is given; a real write needs `--if-match`, the
  sha256 of the note as last read, checked under the vault write lock; a dry
  run shows the diff and returns that hash. The frontmatter is never
  searched, and its bytes are kept except `updated`, which a substantive
  edit sets to today. Only the owner may edit, and an id held by two files
  is refused. A durable audit `.started` record precedes the atomic file
  replacement; `.completed` confirms it and `.failed` records caught failures
  with the observed outcome. Phases share an operation id and before/after
  hash prefixes. A lone `.started` after process death is unresolved: inspect
  the file hashes before retrying. A confirmation failure after replacement
  returns `applied: true` and an audit warning. An index that could not be updated is reported
  (`index_updated: false`), never silent.
- Handoffs, timeline events and every `## Archive` section are history:
  `brain edit` refuses them unless `--technical-correction <reason-code>` is
  given, and that option is an administrative one — accepted only in a
  shell on the vault's own machine (the SSH dispatcher refuses it, the MCP
  tool does not offer it). A technical correction may add or remove
  backticks and nothing else; the note keeps every link and the code
  formatting of all other text, and its `updated` date is left alone. The
  audit log records `note.technical_correction.started/completed/failed`
  with the reason code. New handoff sessions cannot change the code formatting
  of earlier sessions. All managed project sections require the existing
  section-update path, preserving archiving and dates even after a type change.
- New text is refused when it carries a link that can never be valid: an
  empty target, or a generator's missing-value placeholder (`[[None]]`,
  `./undefined.md`, `null`, `NaN`). Edits are judged on what they add, so a
  bad link already in a note never blocks an unrelated change or its own
  repair. Accepting a queued memory entry judges its text again under the
  current rules, title included. Every write judges the note body as it
  will be stored, not only each field on its own: a code fence opened in
  one field and closed in another cannot hide a link from the check, and no
  write may change or hide the text of an `## Archive` section.
- Editing a record whose sensitivity is restricted needs the same
  confirmation as any restricted write (`--confirm-restricted`, MCP
  `confirm_restricted`), and over the remote gateway the `brain.restricted`
  scope. Whether a note is history is decided by its id (`handoff-`,
  `event-`), which no write changes; the title of a handoff or event is
  not changed in place.
- A wikilink to a note the caller cannot see is accepted with a warning, on
  every write path: on stderr from the CLI, and as `warnings` in the result
  of every MCP tool (in-process server, bridge and remote gateway alike).
  Warnings are computed only from notes the caller can see, so they never
  reveal that a hidden note exists.
- Relative Markdown links receive the same visibility-safe warnings at their
  actual destination, including after filing an inbox note. Queue entries
  report deferred path resolution; acceptance checks the destination.
- Secret exemptions compare both pattern and matched value, with multiplicity.
  An unchanged old match permits unrelated edits; another credential of the
  same category is refused. Values never enter refusal messages or audit logs.
- `brain decision create --json` and the `create_decision` tool also return
  the new decision's `id` (`created_path` is unchanged). A caller that read
  a missing `id` wrote `[[None]]` into a record on 2026-12-10.
- Agent guidance (AGENTS template, the Claude Code skills that write, the
  Codex snippet and the remote gateway's instructions): link only to an id
  you have; show link syntax in backticks.

### Changed

- `brain doctor` and the write path share one definition of a link
  (`brain/links.py`). Link syntax inside code spans, fenced code blocks or
  escaped with a backslash is no longer reported as a broken link. Markdown
  links with an empty target (`[label]()`), which the previous pattern
  could not see, are now reported, and placeholder targets are reported with
  that reason. An unclosed `[[` is plain text. Link targets written
  `<like this>`, with a title, percent-encoded or with balanced parentheses
  are read as CommonMark reads them, and `note.md#section` is checked as
  `note.md`. The definition is tested against markdown-it-py (a test-only
  dependency); the known differences are listed in the module.

## 0.25.1 — Remote gateway instructions describe how to use expert knowledge notes

### Changed

- The remote gateway's MCP server instructions (returned in `initialize`)
  gain one paragraph on expert knowledge notes, for vaults that keep them:
  knowledge notes tagged `kb:standard`, `kb:playbook` or `kb:checklist`.
  Clients are told to fetch only the notes relevant to the task with
  `get_context` and `list_notes` filtered by tag and status, to treat
  `status: current` as approved and `open` as a draft they must name as
  such, to skip `superseded` notes, and not to read `is_current` as
  approval. They should cite the stable rule IDs and sources the notes
  give, and keep law apart from guidance, quality standards and
  hypotheses. A decision for the specific project wins unless it would
  break the law or a security requirement. They should do the work with
  their own tools, not copy the notes into their own configuration, and
  offer `queue_memory` for missing knowledge rather than writing or
  approving a note themselves. The earlier instructions are unchanged.
  No tool, schema, permission, endpoint or search behaviour changes.

## 0.25.0 — `brain context` matches projects and events by whole words, and filters by type and tag

### Fixed

- `brain context` / `get_context` listed projects and timeline events whose
  id, name, alias or title merely *contained* a query word: "a" is inside
  many names, so a question such as "Design a website for a client" listed
  nearly every registered project and the ten newest events, while
  "Jaki jest status TRON?" listed no project at all ("tron?" was compared
  with the punctuation). Words are now compared whole, ignoring case,
  diacritics and punctuation, without English or Polish function words. A
  project named outright (its whole name, an alias or its id slug) is listed
  without the projects that only share a word with the question; otherwise a
  shared word of three or more letters still matches, as before. Timeline
  events for a named project are those that name it, narrowed to the ones
  that also share the question's other words when there are any; an unnamed
  question needs one shared word if it has one subject word, two otherwise.
  Words that ask about state ("status", "next", "dalej") never pick a project
  or an event on their own.
- A question with no subject words left (only function words, auxiliary
  verbs or single letters, e.g. "what is it?", "jak to zrobić?") returns an
  empty context instead of arbitrary notes. Polish function words, Polish
  auxiliary verbs and one-character tokens are dropped from the question
  before the note search; English questions reach the search as before.
  `brain search` is unchanged.
- A note is returned only if its title, aliases, text or tags contain the
  question's subject words: all of a one-word question, at least two of a
  longer one, compared as whole words. The search's loosest tier returns a
  note for any single word or shared stem, so "pogoda w Londynie jutro"
  listed every note that says "jutro" and "recipe for pancakes" every note
  that says "recipient".

### Added

- `brain context --type T` / `--tag G`, and `type` / `tag` on the
  `get_context` MCP tool: the same exact type and tag filters as
  `brain list`, applied inside the search so every relevance tier sees only
  matching notes. With `--type`, the projects section is kept only for type
  `project` and the timeline only for type `event`; `--tag` leaves both
  empty. The response keeps the same five keys.

## 0.24.1 — A queued note with an unknown type no longer crashes accept

### Fixed

- `brain memory add` and `queue_memory` refuse a proposed type outside the
  vault's note types and name the allowed ones. They used to queue it, and
  accept then failed with a traceback.
- `brain memory accept` and `accept_queued_memory` write an entry already
  queued with an unknown type as a `fact`, and the entry keeps the type that
  was proposed. A vault without the `fact` type gets a plain refusal and the
  entry stays pending.

## 0.24.0 — Remove an alias, change a note's title, and doctor reads frontmatter

### Added

- `brain project update <id> --remove-alias old` removes an alias from the
  record and the registry entry together.
- `brain update <id> --title "New title"` rewrites a note's heading, which is
  where titles live. For a project, use `brain project update --name`.

### Changed

- `brain doctor`'s `secret_pattern` check now also scans frontmatter, naming the
  field and never the value. It may flag notes written earlier; remove and
  rotate those.
- `--set title=` is refused on every note type and points to `--title`. It
  reported success while the title stayed unchanged. Re-setting a value the
  field already holds stays allowed.

These commands are CLI only; no MCP tool changes.

## 0.23.1 — Vendor tokens are refused, and `--set` cannot fake a rename

### Fixed

- The write policy and `brain doctor` now recognise tokens that stand on their
  own: GitHub, Slack, Stripe live keys, Google, Anthropic, OpenAI, GitLab, npm,
  Hugging Face and JSON Web Tokens. Before, a pasted token was only caught next
  to a word like `api_key=` or `Bearer`, so these reached the vault unnoticed.
  `brain doctor` may now flag notes written earlier; remove and rotate those.
- On a project record, `--set name=`, `--set title=` and `--set-json aliases=`
  are refused and point to `--name` and `--add-alias`. They reported success
  while the listing, the title and alias lookups stayed unchanged.

## 0.23.0 — Rename a project

### Added

- `brain project update <id> --name "New name" --add-alias new-name` renames a
  project and adds aliases. Both reach the record and the registry entry
  together, or neither does, so listings, search titles and project lookups
  agree. The id stays the same. An alias used by another project is refused.
  CLI only for now; no MCP tool.

## 0.22.1 — Search keeps the question's subject and matches whole aliases

### Fixed

- The relaxed tiers that drop one search term at a time now drop the
  term found in the most notes first, so the rarest word, usually the
  subject, is kept longest. "How does the Brain backup work?" put a
  session-close decision first ("Brain" and "work" as in "workflow" in
  its title) because "backup" was dropped before the others.
- A note whose whole alias is one of the query's terms is promoted like a
  note whose whole title is: "fcc status" and "Jaki jest status fcc?" now
  put the project aliased `fcc` first. The index keeps each alias in a new
  `note_aliases` table; an index built by an older version compares
  titles only until its next `brain index`. Server-side: run `brain index`
  once after upgrading.

## 0.22.0 — The pending-memory queue works from remote clients

### Added

- Pending-memory entries now carry `owner_principal` (whoever queued
  them) and `audience`, read through the same visibility check as notes.
  A caller lists only the entries it may see, and only an entry's owner
  can accept or reject it; being in its audience grants reading only. An
  entry queued before 0.22.0 has no owner field and belongs to the
  default owner (`principal:marcin` on a standard install), the same
  fail-closed default an un-migrated note gets. An accepted entry becomes
  a note owned by the same principal with the same audience.
- `brain memory` goes through the SSH dispatcher: `pending` and `review`
  in read mode, `add`, `accept` and `reject` in write mode. Until now the
  dispatcher refused it from every key, so neither the desktop client nor
  the remote gateway could reach the queue at all.
- MCP tools `list_queued_memory` (read), `accept_queued_memory` and
  `reject_queued_memory` (write), and `queue_memory` in the MCP bridge, so
  claude.ai and other remote clients can queue and their owner can review.
  `queue_memory` and `brain memory add` take `--audience`/`audience`.
- `brain memory` subcommands take `--json`; `pending` and `review` count
  restricted entries instead of listing them unless `--include-restricted`.
- The remote gateway's server instructions say when to queue instead of
  writing, and that accepting is the user's call.

### Changed

- Queueing and accepting a `restricted` entry need `--confirm-restricted`
  (`confirm_restricted=true` over MCP, plus the `brain.restricted` scope
  through the gateway), like every other restricted write.
- `brain memory add` and `reject --note` run the secret-pattern scan the
  MCP tool already ran.
- Every change to the queue file holds an exclusive lock in the state
  directory, so concurrent remote writers can no longer lose an entry.

Server- and client-side: deploy the server, then upgrade clients for the
CLI flags and the updated `remember` skill.

## 0.21.7 — A Polish title keeps its letters in the new note's id

### Fixed

- Ids made from a title (`remember`, `note create`, `decision create`,
  `timeline add`, memory accept, principal and group ids) dropped every
  non-ASCII letter and split the word there: "słownym" became `s-ownym`,
  "dowodów" `dowod-w`. Accented letters now keep their base letter
  (`slownym`, `dowodow`), including ones Unicode does not decompose
  (ł, ø, đ, ß → ss, æ → ae). Letters with no Latin base still become a
  separator. Only new ids change; existing notes keep the id in their
  file. Server-side.

## 0.21.6 — A search that finds nothing is retried in other words

### Changed

- `brain-recall` and `find` skills: when a search finds nothing relevant,
  retry in the notes' other language, with the base form of an inflected
  word ("dysk" for "dysku") and with synonyms or the technical term,
  before saying the Brain has nothing. `brain search` matches words, not
  meaning, and its stemmer handles English only, so a Polish question or
  a paraphrase could miss a note that is there. Client-side: re-run
  `brain integration install claude-code` after upgrading.

## 0.21.5 — A two-word question finds the note named by one of its words

### Fixed

- `brain search` / `search_memory`: with two or more terms, a note whose
  whole title is one of the terms (case-insensitive) now comes right
  after the title tiers, before the content tiers. Live, "What is the
  status of TRON?" (status, TRON) and "What did we decide about
  Vaultwarden?" did not put the notes titled "TRON" and "Vaultwarden"
  first; now they do, and "Jaki jest status TRON?" too — no word list,
  so it does not depend on the question's language. A word inside a
  longer title still does not count ("next" does not promote
  "Nextcloud ..."). Checked read-only against the live index; 10 notes
  there have a one-word title. Server-side.

## 0.21.4 — A question finds its subject, not its incidental words

### Fixed

- `brain search` / `search_memory`: for a query of three or more terms,
  a new tier after the title tier takes notes whose title holds every
  term but one (tried once per term, shortest title first), before the
  content tiers. Live, "Where did Family Command Center finish?" put a
  RomM handoff first: no title holds "finish", so the content tier ranked
  long notes mentioning the project in one place and "finish" in another
  above the project record. Now the project record is first. Two-term
  queries are not relaxed this way (one title word is too loose: "next"
  matches "Nextcloud"). Checked read-only against the live index.
  Server-side.

## 0.21.3 — Search finds a note by its aliases

### Fixed

- A note's `aliases` were never indexed, so searching for one (e.g. `fcc`
  for Family Command Center, `next-actions` for the backlog) could not
  find the note by that name. The index's full-text `title` column now
  holds the title plus every alias, so an alias matches the way the title
  does, title tier included. Results still show, and order the title
  tier by, the title alone. No schema change: an existing index keeps
  working and picks aliases up note by note as they are written, or all
  at once with `brain index`. Server-side; run `brain index` after
  deploying.

## 0.21.2 — Among title matches, the shortest title comes first

### Fixed

- The title tier added in 0.21.1 ordered its hits by `bm25()`, which has
  the same whole-row length penalty, and prefix matching lets `next`
  match "Nextcloud": live, "next actions" put the backlog 4th behind
  three short Nextcloud notes. The title tier now orders by title length
  first (the shortest title holding every term is the note most about
  the query), then `bm25()`. Checked read-only against the live index:
  "next actions", "Family Command Center", "TRON", "Smoke and Steel" and
  "Vaultwarden" now each put the note named that way first. Server-side.

## 0.21.1 — Search puts a note whose title has every query word first

### Fixed

- `brain search` / `search_memory` has a new first tier: notes whose
  title contains every content term of the query. FTS5's `bm25()`
  normalizes by the length of the whole row, title and body together, so
  the title weight could not hold up a long note: a ~25 KB backlog titled
  "Cross-project next actions" ranked 12th for "next actions", behind
  short handoffs that only had the words in a heading, and fell outside
  a limit of 8. Ordering after the title tier is unchanged. Server-side
  fix; the client does not need it.

## 0.21.0 — `brain state` points at the backlog and says when it is stale

### Added

- `brain state` / `get_operational_state` has a `backlog` section: every
  `document` tagged `backlog` with status `current` (id, title, path,
  `updated`) and a `stale` flag, set when the document was last updated
  before the newest handoff (`newest_handoff`). Found by tag, never by a
  fixed id or path; content stays in the note, so the snapshot does not
  grow with the document. Restricted backlog documents are filtered like
  the other sections (`sensitivity_omitted["backlog"]`). Before this, a
  cross-project next-actions list was invisible to "what's open": items
  living only there never reached the snapshot.
- `brain state` (text) lists the backlog documents and marks a stale one.
- Agent guidance (`AGENTS.md` template, Codex snippet, `brain-recall`
  skill, `docs/STATE_AUDIT_PROCEDURE.md`, the MCP tool description): read
  every listed backlog document before reporting what is open, and report
  a stale one. The server and the client both need this release.

## 0.20.4 — `/session-close` gets commits in remote-less repos off the machine

### Changed

- The `/session-close` skill has a step 4b: for a repo touched this
  session that has no git remote and got commits, it runs the on-demand
  off-machine backup the user's own instructions or Claude memory name,
  and confirms it succeeded. With none named it does not invent one; the
  closing report's GIT STATUS says the commits have no off-machine copy.
  Client-only; the server does not need this release.

## 0.20.3 — A captured idea starts `open`

### Changed

- `brain remember --type idea` (MCP `remember`, inbox capture) writes the
  note with `status: open`, as `brain note create --type idea` already
  did. Ideas captured from chat (e.g. Matrix) now land on the owner's
  review list (`brain list --status open`, `/session-close`) without a
  separate triage step. Captures of every other type still start with no
  status.

## 0.20.2 — `/session-close` reports notes waiting for the user

### Changed

- The `/session-close` skill runs `brain list --status open` and adds an
  `OPEN NOTES` line to its closing report: how many notes wait for the
  user, with their titles when there are five or fewer. It only reports;
  it never changes or triages them. Client-only; the server does not need
  this release.

## 0.20.1 — Project listing and `brain state` no longer rescan the vault per project

### Fixed

- Every read path that filters the registry by visibility (`brain
  projects`, `project show`, `get_project`, `project_context`) and the
  projects section of `brain state` looked each project's record up with
  a full scan of the vault, one scan per project. On a real Brain with 30
  projects and about 300 notes `brain projects` took 13 s and `brain
  state` 15–27 s, past the 20 s that `brain integration doctor` allows
  for `canonical_brain_connectivity`, so that check failed. Those paths
  now scan the vault once per call (`update.note_paths_snapshot`) and
  get the same answers; on a synthetic vault of the same size the
  registry filter went from 3.6 s to 0.14 s.

## 0.20.0 — A review lifecycle for notes, and an `idea` type

### Added

- A note type `idea`, for proposals and "maybe later" that are neither a
  decision nor a fact. `brain note create --type idea` (MCP
  `create_memory_note`) files it in the knowledge directory and starts it
  as `open`; `brain note file` moves an inbox idea there too. Ideas are
  found by type: `brain list --type idea`.
- One status lifecycle shared by `fact`, `knowledge`, `document` and
  `idea`: no status (a fresh capture nobody has looked at), `open` (waits
  for its owner to answer, decide or confirm), `current` (reviewed and
  kept), `promoted` (became a project or decision), `superseded` and
  `archived` (history). `brain list --status open` is an owner's review
  list, and visibility already limits it to notes that owner may see.
  AGENTS.md and the `remember` skill describe it.

### Changed

- `fact` accepts the whole lifecycle instead of only `current` and
  `superseded`, and `knowledge` and `document` statuses are now checked
  against it (`invalid_status`, advisory, never blocking). A vault that
  uses other words for those types can keep them with `status_by_type:`
  in `config.yaml` (an empty list means any status).

## 0.19.2 — Doctor reports a project record with no status

### Added

- `brain doctor` has a new non-blocking check, `project_status_missing`:
  a note with `type: project` and no status. `invalid_status` only judged
  a status that was present, so such a record dropped out of every
  status-driven view unnoticed; on a real Brain it was a ChatGPT handoff
  saved as a project. Fix a real project with `brain project update <id>
  --status <status>`, anything else by correcting its type.

## 0.19.1 — `project show` stops claiming a client path is missing

### Fixed

- On the canonical server, `brain project show` printed `path exists:
  False` for every project, and `get_project`/`project_context` returned
  `path_exists: false`, because the server checked a desktop path it can
  never see. It now prints `path exists: not checked on this host …` and
  returns `path_exists: null` (unknown, not missing). In a local vault
  both still report the real answer.

### Added

- `brain doctor` has a new check, `project_path_mismatch`: a project
  record whose `path:` differs from its registry entry, which only a hand
  edit of one of them can cause. It needs no access to the directory, so
  it runs on the server too; it closes the gap left by
  `project_paths_present`, which reads only the registry. Fix with
  `brain project update <id> --path <path>`, which writes both.
- The `/brain-doctor` skill also runs `brain integration doctor` when the
  Brain is remote, so a missing project directory is reported in the same
  place as the rest of the doctor's findings.

## 0.19.0 — Project paths are checked on the client, not reported as server noise

### Changed

- On the canonical server (`BRAIN_REMOTE_PROJECT_PATHS=1`), `brain doctor`
  no longer reports `project_path_unverifiable`. The server can never see
  desktop project paths, so every registered project produced two
  findings (registry entry and record) that said nothing about the vault:
  60 of 72 problems on a real Brain. Doctor now prints one line instead,
  `Not checked on this host: N project path(s) …`, and does not count it
  as a problem. A non-admin caller does not get that line. The check name
  `project_path_unverifiable` is gone; `missing_project_dirs` in a local
  vault is unchanged.

### Added

- `brain integration doctor` has a new check, `project_paths_present`,
  run when a remote Brain is configured: every active, planned or on-hold
  project's registered path must exist on this client, and a missing one
  is named. Archived and completed projects are not checked, since their
  directory may be gone on purpose. Server and client both need this
  release: the server for the doctor change, the client for the new check.

## 0.18.2 — `integration doctor` sees skill links left on an old version

### Fixed

- `brain integration doctor` has a new check, `claude_skills_current`: it
  fails when an installed skill symlink points anywhere other than this
  package's copy of the skill, typically a venv from an earlier version
  that keeps serving that version's instructions after an upgrade. Fix
  with `brain integration install claude-code --force`. The existing
  `claude_skills_installed` check only counted links, so it reported OK
  while all 15 pointed at an old version. Client-only; the server does
  not need this release.

## 0.18.1 — Keep a record's intro out of a new Current state

### Fixed

- When a record had no `## Current state`, 0.18.0 inserted the header
  right after the title, so an intro line between the title and the first
  section became the new section's content, and the replace that created
  it moved that line to `## Archive` as "Current state (replaced …)". The
  section is now inserted just before the first `## ` header (at the end
  when there is none), and the intro stays where it was. Records already
  affected keep the moved line in their archive; nothing was deleted.

## 0.18.0 — One dated place for where a project stands

### Added

- `## Current state` is where a project stands. `brain project
  section-update <id> --section "Current state" --mode replace` dates it
  in the new frontmatter field `current_state_updated`, and a record
  without the section gets it as its first section.
- A replace never loses text: whatever it overwrites, in any allowlisted
  section, moves to `## Archive` at the end of the record under
  `### <section> (replaced <date>)`.
- `brain project show` (text and `--json`), the MCP tools `get_project`
  and `project_context`, and `brain state` (`projects.current_state_updated`)
  return the section and its date.
- `brain doctor` reports, as advisory problems, an active, planned or
  on-hold project whose `Current state` is empty
  (`project_current_state_missing`) or older than its latest handoff
  (`project_current_state_stale`).
- The `project-update`, `session-close`, `handoff`, `resume` and
  `brain-recall` skills, the Codex snippet, the vault `AGENTS.md` template
  and the state-audit procedure now say to replace `Current state` with
  the whole current picture rather than append dated state blocks, and to
  read it first.

## 0.17.0 — Mark a timeline event superseded

### Added

- `brain timeline add --supersedes <event-id>` and the matching
  `supersedes` argument of the MCP tool `create_timeline_event`. The new
  event records the id it replaces; the old event is marked
  `status: superseded` and gets a forward link, its body otherwise
  untouched. Only the owner of the old event may mark it, and the target
  must be an event. `brain timeline`, its JSON output and `brain state`
  (`timeline_recent`) now carry `status` and `superseded_by` per entry, so
  a reader no longer reports a fixed problem as current from the old
  event's title. The `timeline` and `session-close` skills say when to use
  it.

## 0.16.0 — File an inbox capture where its type belongs

### Added

- `brain note file <id> [--area <name>]` and the MCP tool `file_inbox_note`.
  They move a note out of the inbox to where its type belongs, the same
  destination `note create` would pick: person, knowledge and document to
  their fixed directories, a fact to an existing area, an event to the
  timeline. Content, id and frontmatter are not changed. The note must sit
  directly in the inbox, only its owner may move it, an existing file at
  the destination is never overwritten, decisions and projects are refused
  (they have their own commands), and every move is written to the audit
  log as `note.move`. Over SSH it needs the write identity; the remote
  gateway puts it under `brain.write`.

## 0.15.2 — `--version` and `--help` answer locally on a remote client

### Fixed

- `brain --version` and `brain --help` on a client set up for a remote
  canonical Brain answer locally instead of going over SSH, where the
  dispatcher refused them. `--version` reports this client's version.
  A subcommand's `--help` still goes to the server.

## 0.15.1 — Doctor no longer checks a separate dispatcher script

### Removed

- The `dispatcher_deployment_info` doctor check. It reported the hash of a
  separately deployed dispatcher script so a deploy could spot an outdated
  copy. The dispatcher now ships in the package, so `brain_version` already
  identifies it.

### Changed

- docs/SERVER_SETUP.md and the README show the forced command as
  `python3 -I -m brain.dispatch`. `-I` keeps Python from importing out of
  the directory the command starts in and from reading `PYTHON*`
  environment variables.

## 0.15.0 — The SSH dispatcher ships in the package

### Added

- `python -m brain.dispatch`, the SSH forced-command dispatcher for a
  server-hosted canonical Brain. It used to be a separate script outside
  the package, so a server needed a copy nobody else had, and it could
  drift from the package it served. Every setting is now a flag in the
  key's `authorized_keys` line (`--mode`, `--vault`, `--state-dir`,
  `--principal`, `--client`, `--delegation`, `--remote-project-paths`).
  Nothing about one deployment is written into the code.
- `--delegation none|optional|mandatory` decides per key whether it may
  act as another principal, in place of a list of client names written
  into the script. A key that does not say gets `none`.
- `brain/commandpolicy.py`, the one list of which command may be run by
  which kind of key. The dispatcher enforces it and the client uses it to
  choose its read or write key. A test fails if a CLI command is missing
  from it, if the client would present a key the dispatcher refuses, or if
  a bundled skill uses a command no key may run.
- docs/SERVER_SETUP.md: setting up the server side, the modes, acting for
  another person, and moving from a separately deployed dispatcher.

### Changed

- `brain memory` is sent under the read key instead of the write key. The
  dispatcher refuses it from every key either way, because the queue has
  no per-person visibility yet. The refusal now says so ("single-principal
  only") instead of "not an allowed write subcommand".
- The bundled `remember` skill no longer tells an agent to queue a fact
  when the Brain is remote, where the queue is unavailable. It asks the
  user whether to save the fact instead.

### Upgrade notes

- Existing servers keep working until their `authorized_keys` lines are
  changed: the old script is untouched. docs/SERVER_SETUP.md describes
  moving one key at a time.

## 0.14.10 — Project status and path change only through the project commands

### Changed

- `brain update` and the MCP tool `update_memory` refuse to change `status`
  or `path` on a project record, with a pointer to `brain project update
  --status` / `--path` (MCP: `update_project_status` / `update_project_path`).
  Changing them there touched only the record's frontmatter and left the
  registry, and for status the record's folder, out of sync. Setting the
  current value again is still accepted, and other fields are unaffected.

## 0.14.9 — Change a project path in the record and registry together

### Added

- `brain project update --path <dir>` and the MCP tool `update_project_path`
  change a project's working-directory path in its record and its registry
  entry together, under the same write lock and rollback journal as a status
  change. Previously only the record's frontmatter could be changed, which
  left the registry (read by `get_project`, `project sync` and `/resume`)
  naming the old path. The path must be absolute, without `..`, and outside
  the vault; it is not checked for existence, because the host running Brain
  usually cannot see the project's directory. Re-running it when both
  already agree is a no-op.

### Changed

- `brain project update --set path=...` is refused with a pointer to
  `--path`, the same way `--set status=...` already points to `--status`.

## 0.14.8 — Honest systemd state on hosts without a user manager

### Fixed

- `brain state` and MCP `get_operational_state` no longer list each backup
  timer as `unknown/unknown` with `manager-query-failed` when the host has
  no systemd user manager, such as a server container. The `systemd`
  section gains a `manager` field (`available`, `unavailable` or
  `unknown`); when it is `unavailable` the timer list is empty and the
  text output says the timers were not checked. `sources.systemd.ok` stays
  true, because the collector ran and nothing failed.

## 0.14.7 — Review follow-ups to 0.14.6

### Fixed

- The stdio MCP server (`brain mcp`) now audits write-policy and role-policy
  refusals as `write.refused`, like the CLI does. It applies those policies
  in-process, so its refusals previously left no audit trace. The detail is
  the tool name, a reason code and the target id, never the refused text.
- `brain decision create --supersedes` takes the shared write lock. Marking
  the old decision superseded rewrites that record, and a concurrent append
  to it could otherwise be lost.
- `list_notes` with `limit=0` (a count-only call) no longer returns a
  `next_offset` equal to its own offset, which sent a client paging by
  `next_offset` into an endless loop. The CLI no longer suggests
  `--limit <total>` for the whole list when the total exceeds the per-call
  maximum; it suggests paging instead.
- A directory symlink to in-vault content that the scan does not otherwise
  reach makes `brain list` and `list_notes` report `source_complete: false`.
  Directory links are still never traversed. Links to already-scanned
  content, to outside the vault, or to protected identity state change
  nothing.

## 0.14.6 — State reporting and record integrity

### Added

- `brain list` and MCP `list_notes`: deterministic metadata filtering over
  canonical Markdown, independent of the search index. Filters cover type,
  status, project and tag; results report visible totals and pagination.
- Separate `source_complete` and `page_complete` fields. `complete` is true
  only when the verified source and the returned entries are both complete.
- A shared state-audit procedure with synthetic examples, loaded through
  tool descriptions, packaged client instructions and the AGENTS template.
- Admin diagnostics for misplaced handoffs, invalid ACLs and excluded links.
  Status/body conflicts remain advisory and never modify records or block
  snapshots automatically.

- Write-policy refusals are audited as `write.refused`, with the command,
  target id and a short reason code (`secret_pattern:<label>`,
  `restricted_unconfirmed`, `role_restricted_denied`, `role_audience_denied`)
  and never the refused text. Previously only ACL denials left an audit
  trace.

### Fixed

- `update_memory` through the MCP bridge and remote gateway no longer loses
  fields. Repeated `--set` flags now accumulate instead of keeping only the
  last one, which had silently dropped every other field of a multi-field
  update, including `sensitivity=restricted`. List and other non-string
  values travel through the new `brain update --set-json KEY=JSON` flag and
  are written as real YAML lists, not as their Python repr string.
- Refuse ambiguous write targets, including orphaned handoffs, while allowing
  ACL-filtered reads of visible copies. Hidden aliases and missing records
  receive neutral refusals. These refusals reach the CLI as an error message
  rather than a traceback: `handoff write`, `project close`,
  `project section-update` and `decision create --supersedes`.
- `brain project close` reports `index_updated` and `handoff_moved` the same
  way `project update --status` does, and warns when only the search index
  is behind.
- A status change that re-runs on a record already carrying the target
  status, but missing `updated:`, now stamps the date instead of failing and
  rolling the move back.
- Coordinate project, registry, generic update, handoff and migration writes
  with one reentrant process lock. Status changes move handoffs with their
  projects and roll back recoverable failures without manufacturing copies.
- Check ownership of every document a status change will modify before the
  first write. A project's owner cannot move another principal's handoff.
- Require project visibility before creating or updating a handoff; never
  copy hidden registry metadata into a caller-owned document.
- Handle directory access errors without claiming complete discovery.
  Unknown visibility makes the source unverified but exposes no document
  paths or counts. Known ACL denials remain invisible to aggregates.
- Validate listing metadata after authorization. Invalid tags, projects or
  scalar field types mark a visible record unreadable without stopping the
  remaining listing or expanding visibility.
- Protect the identity tree against resolved aliases in ordinary memory
  reads, writes and cached search. Outside, broken and looping links remain
  excluded, and directory symlinks are not traversed.
- Decode UTF-8 BOM notes and preserve header ACL evidence when a body cannot
  be decoded. Raw captures prevent a claim of metadata completeness.
- Return a sanitized JSON-RPC error when gateway capability discovery fails;
  retry discovery on the next request. Normalize systemd diagnostics without
  treating an unavailable manager as proof that a unit is absent.

### Validation and compatibility

- CI installs the optional gateway dependencies and reports environmental
  skips from the same test run. Gateway coverage is required in CI.
- Documentation and code examples describe fictional data, not deployment
  records. Previously published history and artifacts require separate
  handling; changing current source does not erase earlier publication.
- A malformed or unavailable parent project record now prevents handoff
  writes. Source completeness is not a transactional snapshot or proof that
  excluded/denied records do not exist.
- Writers must share a state directory. File locks are advisory; external
  edits and power loss are outside the exception-recovery guarantee.


## 0.14.5 — 2026-10-07 — Fresh-note-visibility investigation: observability fix, no freshness bug found

An operator session reported fresh Matrix-captured notes sometimes appearing
"not found" through `read_memory`/`search_memory` moments after a successful
write, suspecting an indexing/freshness lag. Investigated end to end,
reproduced with controlled immediate-after-write probes against both the
`remember` and `note create` write paths: **no freshness/indexing bug
exists**. `indexer.index_note()` already runs synchronously inside every
write primitive (fixed in an earlier release — see `test_write_index_
consistency.py`), and the exact-id read path (`visibility.
read_visible_note_text`) never consults the index at all — it resolves via
a live Markdown scan every time. Read-after-write was proven immediate in
every reproduction.

The actual cause: the reported "not found" notes were owned by a different
principal with an empty `audience` (i.e. private) — `can_view()` correctly
denied the caller (an admin principal, not the owner), exactly as designed.
`read_visible_note_text` raises the identical bare `FileNotFoundError`
whether a note genuinely doesn't exist, fails to parse, or is denied by
ACL — a deliberate, correct anti-enumeration property for callers — but it
left zero server-side trace of *which* of those three happened, which is
what made a correct ACL denial indistinguishable from a real regression of
the freshness bug the earlier release had already fixed.

### Added

- `read_visible_note_text` now logs one of three distinct audit events
  server-side before raising — `note.read.missing` (no file resolves to
  that id), `note.read.malformed` (file exists, frontmatter doesn't parse),
  `note.read.denied` (file exists and parses, but the caller's principal is
  neither owner nor audience) — so a future investigation can tell these
  apart from the audit log alone, without guessing.

### Unaffected

- The exception raised and its message are byte-for-byte unchanged in every
  case — no caller, authorized or not, can learn anything new from this
  release. The anti-enumeration property (denied vs. missing being
  indistinguishable *to the caller*) is explicitly preserved; only the
  server's own operator-facing audit log gained the distinction.
- No index/storage architecture change. No new dependency. No change to
  `can_view`/ACL semantics.

## 0.14.4 — 2026-10-07 — Remote-MCP per-client audit provenance

Brain-core's audit log previously recorded every gateway-mediated request
under the same delegator identity (`client=remote-gateway-read` or
`-write`), regardless of which actual OAuth client (ChatGPT, Claude.ai,
Hermes, ...) made the call. Principal-level ownership/ACL was never
affected by this — it was a provenance/audit-quality gap only. Closes it
with a narrow propagation fix, not a new auth system.

### Added

- The validated OAuth token's own `client_id` (and, when the client
  registered one, its `client_name`) now travels from
  `oauth.validate_token()` through the gateway's `/mcp` handler,
  `mcp_bridge.acting_as()`, the SSH delegation prefix, and
  `brain-dispatch.py` (in `sako-brain-tooling`), ending up as distinct
  `client_id`/`client_name` fields in the Brain-core audit log —
  alongside a new `delegator` field that preserves the SSH identity
  (`remote-gateway-read`/`-write`) that actually connected, so neither
  loses visibility to the other. `client_name` is never consulted for
  authorization anywhere in this chain — display metadata only, looked up
  server-side from the client's own DCR registration record, never taken
  from the MCP request body.
- `brain/audit.py`'s `caller_provenance()` helper centralizes this
  fallback logic (real OAuth client_id when present, the connecting SSH
  identity otherwise) so every write-audit call site gets it uniformly.

### Unaffected

- Every non-Remote-MCP caller (desktop, Claude Code, Codex, local SSH,
  example-service) — these new fields are simply absent for them, exactly as before.
- Scope/principal/ACL enforcement, token refresh, and revocation — all
  untouched; this release only adds provenance fields to what was already
  logged.

## 0.14.3 — 2026-10-06 — P1: fix OAuth tokens surviving with an empty principal_id

Fixes a real production issue found while onboarding real family principals: Marcin's own long-standing ChatGPT/Claude.ai connector tokens had an empty `principal_id`, causing gateway-delegation writes to fail. Root-caused end to end (see docs/decision record); not an architecture change.

### Fixed

- **`storage.py`**: new one-time `_migrate_legacy_tokens()` backfills any
  existing `''` `principal_id` on `tokens`/`authorization_codes` to
  `principal-marcin` — every pre-Stage-1 identity has always implicitly
  been principal-marcin, same convention as the existing legacy
  owner-password migration. Fixes already-issued refresh tokens with
  zero reconnect needed.
- **`oauth.py`**: `_issue_tokens()` now refuses outright to create a
  token with no principal bound (covers both `exchange_code` and
  `refresh`); `validate_token()` refuses to honor one that somehow has
  no principal anyway. Permanent guards against this exact gap ever
  being reachable again. `principal.status` enforcement is unchanged —
  stays exclusively the dispatcher's job.
- Documented connecting a local MCP-capable agent (e.g. Hermes Agent)
  over Remote MCP, alongside the existing ChatGPT/Claude.ai sections.

## 0.14.2 — 2026-10-02 — Fail-closed role policy

Security fix requested after reviewing the v0.14.1 hardening report, before any real family credentials could be created. **No family access is activated by this release.**

### Fixed

- **Role policy now fails closed on resolution failure.** An active,
  non-admin principal whose role could not resolve a policy (typo,
  deleted policy record, malformed record, deployment drift) previously
  fell back to the fully-permissive default — a configuration error could
  silently become a privilege expansion. `policy_for_principal()` now
  returns a strict `FAIL_CLOSED_POLICY` (no restricted writes, no sharing
  beyond private) in every such case. The only remaining permissive
  fallback is the same one `validate.is_admin_principal` already relies
  on: a vault with zero principal records at all (never bootstrapped
  multi-user).
- **Creation/activation-time enforcement**: `brain principal create`
  (new `--status` flag; default unchanged) and every transition into
  `status=active` (`set-status`, `set-role`) now refuse outright when the
  assigned role has no valid policy at that moment — closing the window
  where a credential could exist before its authorization is valid.
  Enables a safe staged creation order: create disabled → assign role →
  configure its policy → set up groups → activate → only then issue a
  gateway credential.

## 0.14.1 — 2026-10-02 — Pre-onboarding hardening: owner-only writes, status leak, dispatcher drift, role policy

Hardening requested before any real family principal (`principal-ania`,
`principal-wiktor`, `principal-marcel`) is created. **No family access is
activated by this release.**

### Added

- **Owner-only write semantics, locked**: `visibility.is_owner()` is now
  checked on every path that modifies an *existing* record (`update_memory`
  generalized from sharing-fields-only to any field/append change; project
  status/section updates; a decision's own supersede-marking; a handoff's
  next-session append) — audience membership grants read, never edit/
  update/delete. No editors/collaboration subsystem added.
- **`brain status` aggregate counts are now visibility-filtered** per
  acting principal (`count_by_type`, `count_inbox_pending`) — a non-owner
  can no longer infer hidden record volume from raw counts.
- **`brain/rolepolicy.py`** — minimal, generic role-policy enforcement.
  Two capabilities only: `can_write_restricted` and `audience_allowlist`
  (which audience targets a role may name when sharing its own records).
  Stored as role-policy records under `90_SYSTEM/identity/`, same
  local-CLI-only isolation as principals/groups. The engine has zero
  hardcoded role names — a role policy is deployment configuration, keyed
  purely by whatever string is in a principal's own `role` field. A role
  with no explicit policy gets the fully-permissive default (pure
  addition; nothing already working changes unless an admin narrows it).
  New `brain role-policy set/show/list/delete` command tree.
- **Dispatcher deployment-drift visibility**: `brain doctor` surfaces a
  deployed SSH dispatcher script's hash + timestamp (written by the
  server's own init script at container start) for comparison against
  source — closes the exact gap behind a real 2026-10-02 incident where
  the dispatcher script silently lagged a tested, merged change.
- **`memoryqueue.py`'s no-multi-user-exposure invariant** recorded
  explicitly and verified already true (stdio-only local MCP server,
  never reachable via the SSH dispatcher).

### Confirmed, no code change needed

- `role=="admin"` carries no routine content read/write bypass anywhere —
  consulted in exactly one place (`validate.is_admin_principal`, gating
  `brain doctor`/`brain state` only). Regression tests added.
- The MCP bridge (`mcp_bridge.py`) already has full `TRANSLATORS` coverage
  for every advertised tool except the one documented, deliberate
  exclusion (`queue_memory`) — audited directly against
  `mcp_server.TOOLS` with a new permanent contract test, since the
  existing one only checked internal self-consistency against a synthetic
  fixture.

## 0.14.0 — 2026-10-02 — Private + Shared Logical Spaces (Stage 2, multi-user)

Visibility enforcement for Stage 1's identity foundation. Logical spaces
— private and shared — are a query-time projection over ONE canonical
Brain, never per-user vaults/indexes/installations. **No family access is
activated by this release**; existing records migrate to
`owner_principal: principal:marcin`, `audience: []` with no automatic
sharing and no content-based inference.

### Added

- **`brain/visibility.py`** — the one shared authorization chokepoint
  every read path calls: candidate ids/ranking → live authoritative
  visibility check (never the SQLite index, which stays discovery/
  ranking-only) → allowed candidates only → materialize title/snippet/
  content. `owner_principal`/`audience` frontmatter fields, in a
  type-prefixed reference form (`principal:<name>`, `group:<name>`)
  distinct from this project's internal record ids.
- **Every read path wired**: search (overfetches raw candidates so
  filtering still fills the requested limit), direct get/read (`brain
  get`, the MCP `read_memory` tool — raises an identical "not found"
  whether a note doesn't exist or merely isn't visible), project
  registry/project context, timeline, handoffs. `brain doctor` and `brain
  state` are admin-only (both mix vault-wide integrity/operational data
  with content that had no filtering of its own — confirmed live as a
  real leak during this stage's own audit); a vault with no principal
  records at all still gets full output, so this is a new gate, not a
  new restriction on existing single-user usage.
- **New records default to private ownership of the authenticated
  principal**, with an optional explicit `audience` — every creation
  path (`remember`, `note create`, `project create`, `decision create`,
  `timeline add`, `handoff write`), `--audience` wired through the CLI
  and the corresponding MCP tool for all six. Only a record's current
  owner may change its own `owner_principal`/`audience` afterward
  (`brain update --audience`) — write access to a record's other fields
  never implied authority to reshare it.
- **`brain migrate-stage2-owner-principal`** (`--apply`/`--json`, dry-run
  by default) — backfills existing records. Local-only (never added to
  the SSH dispatcher's allowlists). Tested per the mandatory migration-
  safety protocol the v0.13.0 incident established: fresh vault, a
  realistic pre-existing one (mixed note types, some already migrated,
  one genuinely unparseable), idempotency, a mixed/partially-migrated
  starting state, dry-run writing nothing, and a full index rebuild
  afterward.
- **Remote MCP gateway delegation**: the gateway's two SSH identities are
  shared across every OAuth principal, so visibility needed a way for a
  specific request to assert who it's acting for. Dispatcher-level
  delegation (`--acting-principal <id> --` prefix, honored only from the
  two gateway identities, independently re-validated against the live
  principal registry, fails closed with no fallback to the vault owner)
  — enforcement stays server-side and authoritative; the gateway only
  asserts, never decides. `contextvars`-based per-request isolation on
  the gateway side (a plain module global would leak between concurrent
  OAuth principals under waitress's threaded serving). Proven end-to-end
  through the real HTTP/OAuth stack, not just unit-level.
- **Brain-core audit extended** to ordinary writes (`note.write`) and
  sharing changes (`note.sharing_change`, and `note.sharing_change.denied`
  for a non-owner's attempt) — Stage 1 only audited principal/group
  lifecycle.
- **25-item security acceptance suite** (`tests/test_security_acceptance_stage2.py`)
  mapping directly to every required proof: exact-id/search/context/
  registry/project-context/timeline leakage denied, MCP/CLI cannot
  bypass ACL, forged-principal/cross-principal-impersonation denied,
  revocation works, disabled-principal-denied-live (performed against
  production this stage, with a disposable principal — see canonical
  Brain), shared→private immediately blocks future reads, a stale index
  cannot broaden visibility, index rebuild and migration never broaden
  it, authz records stay protected from ordinary write/read, break-glass
  stays local-only (re-verified end-to-end after this stage's own
  authorization changes landed), audit attribution is correct and
  redaction-safe.

### Not yet covered by this release

- The memory/inbox queue's own direct commands (`brain memory ...`) have
  no `owner_principal` field yet — not an urgent live gap (not reachable
  via the SSH dispatcher or MCP under any mode today, same structural
  isolation as `brain principal`/`group`), but real remaining scope.
- Aggregate note-type/inbox counts in `brain status` are not
  visibility-filtered (low severity: counts only, no ids/content).

## 0.13.2 — 2026-10-01 — admin capability to remove a principal record

### Added

- `brain principal delete <id>` — permanently removes a principal record,
  for cleaning up a throwaway or mistaken one (e.g. a disposable test
  principal created during live verification). Unlike `set-status`, which
  every other lifecycle operation prefers, this is a genuine delete.
  Refuses to run if the principal is still a member of any group, so
  cleanup can never silently orphan a dangling audience reference.

938 tests passing (was 934).

## 0.13.1 — 2026-10-01 — fix gateway crash on an existing (pre-Stage-1) database

### Fixed

- `brain remote-gateway serve` (and anything else opening `Storage`)
  crashed outright against any database that predated v0.13.0 — i.e.
  every real deployed gateway. `CREATE INDEX idx_tokens_principal ON
  tokens(principal_id)` ran as part of the main schema script, before
  the migration step that adds that column to a pre-existing `tokens`
  table had run; `CREATE TABLE IF NOT EXISTS` is a no-op against a table
  that already exists, so the column genuinely wasn't there yet at that
  point for any real database, only for one built from nothing. v0.13.0's
  own tests didn't catch this because they only ever opened a `Storage`
  against a database that didn't have `tokens` pre-existing at all.
  Found live, redeploying against the real `mcp.sako.systems` gateway's
  actual database — reproduced locally against a database shaped
  identically to the real one (pre-existing tables, real client/token
  rows) before fixing the ordering. Fixed by creating that index after
  the column-migration step, not as part of the initial schema script.
  New regression coverage (`TestOpeningARealPreStage1DatabaseDoesNotCrash`)
  builds a database with every table already populated, the way every
  real deployment actually looks, specifically so a fresh-table
  assumption like this one can't hide again.

934 tests passing (was 929).

## 0.13.0 — 2026-10-01 — Identity + Authorization Foundation (Stage 1, multi-user)

First step of SAKO Brain multi-user support — identity/credential
plumbing only. **No family access is activated by this release**; every
existing identity becomes `principal-marcin` automatically, and nothing
in Brain's own content gains or loses visibility (that's Stage 2).

### Added

- **`brain principal`** / **`brain group`** — new CLI commands
  (`create`/`list`/`set-status`/`set-role`, and groups'
  `create`/`list`/`add-member`/`remove-member`) managing principal and
  group records. These are deliberately **not reachable via the SSH
  forced-command dispatcher under any mode** — no remote identity,
  including the ones Claude Code/Codex/the remote gateway use, can
  invoke them. Principal/group records live under `90_SYSTEM/identity/`,
  structurally outside every content directory `search`/`get`/`context`
  ever walk, so they can never surface through ordinary read paths —
  not a permission check, a fact about where the files are.
- **`brain principal break-glass-restore-admin`** — the one documented
  recovery path for a bad status/role change locking an admin out:
  unconditionally forces one principal back to `status=active` with a
  given role. Local-only by the same construction as every other
  principal command (never dispatcher-reachable); requires
  `--confirm-break-glass`; every call audited with a distinct,
  impossible-to-miss event name.
- **Remote MCP gateway, principal-aware**: OAuth tokens and
  authorization codes now bind `principal_id` alongside `client_id` —
  login is "sign in as a principal" (a principal field alongside the
  password), not a single shared owner password. `brain remote-gateway
  set-owner-password` gained `--principal` (defaults to
  `principal-marcin`, so nothing already configured needs resetting).
  New `brain remote-gateway revoke-principal` kills every token for one
  person across every client they've used, complementing the existing
  `revoke-client` (kill one compromised client without logging everyone
  else out) and `revoke-all` (kill switch). A gateway database from
  before this release migrates its single owner password to
  `principal-marcin`'s credential automatically, in place, the first
  time it's opened.
- **SSH dispatcher, principal-aware**: every forced command now also
  carries `--principal`/`--client` (fixed in `authorized_keys` at
  install time, exactly like the existing `--mode` — never anything the
  connecting client can send). Before executing anything, the dispatcher
  checks the named principal is `status: active` by reading the
  canonical vault's own principal record directly, in-process, every
  single connection — never cached — so disabling a principal takes
  effect on its very next connection regardless of whether its SSH key
  still exists or an OAuth token hasn't expired yet. `--principal`
  defaults to `principal-marcin`, so every pre-existing `authorized_keys`
  line keeps working unchanged.
- **Brain-core audit log** (`brain/audit.py`) — append-only,
  redaction-safe (principal/client/transport/event only, never a record
  body or a secret), logging principal/group lifecycle events. The
  gateway gained its own separate `audit_log` table for
  login/consent/token/revoke events — two logs because only each
  process can honestly write the one it's closest to, not two
  re-implementations of the same thing.

### Fixed

- `brain-mcp.marcinsakowski.com`, the pre-`mcp.sako.systems` rollback
  endpoint, decommissioned (Stage 0B) after re-confirming
  `mcp.sako.systems` was healthy and the ChatGPT/Claude.ai integration
  still valid. Only its TrueNAS app, Cloudflare Tunnel ingress rule, and
  DNS record were removed — its ZFS datasets (including the old OAuth
  database) were left on disk, not deleted. `marcinsakowski.com`'s other
  seven hostnames are unaffected, verified live.

## 0.12.3 — 2026-10-01 — write-to-index consistency (Stage 0A, multi-user groundwork)

### Fixed

- Every write primitive (`remember`, `update`, `project create/update/
  close/section-update`, `decision create` — including its superseded-
  record side-write, `timeline add`, `note create`, `memory accept`,
  `handoff write`) left the SQLite FTS5 search index untouched after
  writing, so a note existed on disk immediately but `search`/`context`/
  MCP `search_memory` wouldn't see it until a later, separate `brain
  index` ran. Found live during a staleness-test acceptance pass — a
  client read a record moments after writing it and got "not found".
  Fixed by having every write primitive incrementally index exactly the
  note(s) it touched (`indexer.index_note()`, factored out of
  `rebuild()`'s per-note logic so there is one implementation, not two)
  immediately after writing — never a full reindex per write.
- `brain get <id>` depended on the SQLite index to resolve id -> path
  (and refused with "Try `brain index` first" when it lagged), while
  `read_memory`'s in-process equivalent already resolved ids by walking
  Markdown directly. Unified: `brain get` now uses the same
  index-independent resolution, so direct reads by id never depend on
  indexing timing at all, structurally rather than by being fast enough.

The index remains exactly what it always was — a rebuildable cache,
never the authoritative copy of anything; this only shrinks the window
during which it can lag the Markdown that actually matters, and removes
one read path's dependency on it entirely.

## 0.12.2 — 2026-10-01 — owner-password CLI mistargeting + RFC 9728 path-aware metadata

### Fixed

- `brain remote-gateway set-owner-password` (and `list-clients`,
  `revoke-client`, `revoke-all`) called `Storage()` with no explicit
  path, which resolves the database location from whatever
  `XDG_STATE_HOME` happens to be in the *current* process's environment
  — not from the gateway's own configured `canonical_uri`/`db_path`.
  Run from an operator's desktop instead of the gateway host itself,
  this silently wrote (or read) a decoy local database while printing
  "Owner password set." — a false success against the wrong state while
  the real production gateway kept serving its old owner credential.
  Found via live production acceptance: a password set this way was
  rejected by the real `/authorize` login page. Fixed by routing every
  state-mutating command through `config_mod.load_config()`, exactly
  like `cmd_serve`/`create_app` already do, so these commands now print
  which gateway/database they are targeting and fail loudly
  (`GatewayConfigError`) instead of silently succeeding elsewhere.
- Added `GET /.well-known/oauth-protected-resource/mcp` alongside the
  existing bare `/.well-known/oauth-protected-resource` route. RFC 9728
  section 3.1 constructs the metadata URL by inserting the well-known
  path *before* the resource's own path component — for a resource at
  `/mcp` that is the suffixed form, not only the bare root. Observed
  live: a real ChatGPT connector attempt requested exactly this
  suffixed path and got a 404. Both routes now serve the identical
  document.

### Diagnosed, not code bugs

- ChatGPT's connector handshake (discovery + Dynamic Client
  Registration) was intermittently rejected by Cloudflare's zone-wide
  **AI Bots** blocking and **Bot Fight Mode** (both confirmed live via
  Cloudflare's own request analytics: `POST /register` and `POST /mcp`
  from OpenAI's infrastructure returning 403 before reaching the
  gateway at all, interleaved with other requests on the same path that
  succeeded). Both products are zone-wide on marcinsakowski.com's Free
  plan and, per Cloudflare's own documentation, cannot be scoped to a
  single hostname via a WAF custom rule on this plan — only disabling
  them zone-wide, or upgrading to a plan with Super Bot Fight Mode
  (which does support a narrow per-host *Skip* rule), resolves it. This
  is a deliberate security-posture / cost decision, not something this
  release changes unilaterally.

## 0.12.1 — 2026-09-30 — doctor HTTP client fix (Cloudflare Bot Fight Mode)

### Fixed

- `brain integration doctor remote` was rejected outright (Cloudflare
  error 1010, Bot Fight Mode) against the real production gateway
  deployed behind Cloudflare. Root cause, found by isolating each
  variable live: it was not the *absence* of a `User-Agent` — Python's
  own `urllib` default UA and plain `curl`'s default UA were both fine —
  it was setting a *distinctive, unrecognized custom* UA string
  (`sako-brain-doctor/<version>`) that got the request flagged as an
  unknown bot. Fixed by preferring to shell out to `curl` (whose own
  default UA already passes cleanly) and never adding a synthetic
  User-Agent override on either the curl or urllib fallback path.
  Verified live against the real deployed gateway after the fix: all
  checks pass through the production Cloudflare Tunnel.

## 0.12.0 — 2026-09-30 — REMOTE / WEB AI ACCESS

A single, vendor-neutral remote MCP gateway so ChatGPT web and Claude.ai
web can reach canonical Brain over HTTPS, live — without either ever
touching the vault filesystem, SSH, or bypassing Brain's own write
safety. Full write-up: canonical Brain decision
`decision-2026-09-30-sako-brain-v0-12-0-remote-web-ai-access`.

### Added

- **`brain remote-gateway`** — an optional, self-hosted component
  (`pip install sako-brain[remote-gateway]`) implementing:
  - A standards-compliant **OAuth 2.1 authorization server**: PKCE
    (S256-only), Dynamic Client Registration (RFC 7591), Protected
    Resource Metadata (RFC 9728), Authorization Server Metadata
    (RFC 8414), Resource Indicators (RFC 8707) for audience binding,
    refresh-token rotation, and revocation (RFC 7009-shaped). Every
    cryptographic primitive is stdlib (`secrets`, `hashlib`) — no
    hand-rolled cipher or signature scheme; see
    `remote_gateway/oauth.py`'s module docstring for the full reasoning.
  - A **Streamable HTTP MCP transport** (`POST /mcp`) that defers every
    tool call to the *existing* `brain.mcp_bridge.handle_request` —
    the same dispatch Claude Code and Codex already use — so this is a
    new transport around the existing capability surface, never a
    second implementation of Brain's tools. Critically, this reaches
    canonical Brain through the same SSH forced-command dispatcher every
    other client uses (via this process's own `brain setup`-configured
    identity) — the gateway never gets direct vault filesystem access.
  - Three OAuth scopes — `brain.read`, `brain.write`,
    `brain.restricted` — mapped to the 19 existing MCP tools by policy
    (`remote_gateway/scopes.py`), enforced as an *outer* gate in front
    of Brain's own unchanged writepolicy (secret scanning, restricted
    confirmation), never a replacement for it. `tools/list` is filtered
    to what the presented token can actually call.
  - A minimal owner-login + consent screen (`GET/POST /authorize`) —
    password hashed with `hashlib.scrypt`, a session cookie HMAC-signed
    with a server secret generated once into the gateway's own SQLite.
  - Vendor-neutral MCP server instructions (`initialize`'s
    `instructions` field) steering any compliant client — ChatGPT,
    Claude.ai, or a future one — toward querying Brain before answering
    when relevant, without per-vendor special-casing.
  - `brain remote-gateway init / serve / set-owner-password /
    list-clients / revoke-client / revoke-all` — the full operator
    surface, including a one-command kill-switch that cuts off every
    remote (ChatGPT/Claude.ai/etc.) token without touching Claude Code,
    Codex, or any other client using `brain setup`'s own SSH proxy.
- **`brain integration doctor remote --base-url <url>`** — checks a
  deployed gateway from a genuine external HTTP vantage point (HTTPS,
  reachability, protected-resource/authorization-server metadata,
  scopes advertised, PKCE method, fail-closed on missing/invalid
  tokens) using only stdlib `urllib` — no extra dependency needed just
  to check a remote deployment.
- New test suite (`tests/test_remote_gateway.py`, 35 tests): HTTP MCP
  transport, OAuth discovery, invalid/expired/wrong-audience tokens,
  missing/read/write/restricted scope enforcement, PKCE verification,
  one-time-use authorization codes, refresh-token rotation, revocation
  (single client and kill-switch), tool annotations, server
  instructions, an explicit regression guard proving the gateway never
  imports the direct-vault `mcp_server` module, and that a secret-shaped
  write still reaches the shared writepolicy layer unmodified.
- New packaging regression tests confirming `brain.remote_gateway`
  travels in the wheel, and that the core CLI still imports cleanly
  with zero hard dependency on the optional Flask/waitress extra.

### Notes

- Out of scope, deliberately untouched: Hermes, People, Tasks, Planner,
  Calendar, family multi-user, Matrix/example-service redesign, E2EE, mobile app, a
  general plugin/marketplace framework.
- 873 tests passing (was 836 at v0.11.1).

## 0.11.1 — 2026-09-30 — client write-identity fix for `brain index`

### Fixed

- `brain setup`'s client-side identity selection classified `index` as a
  read operation and sent it under the read identity, but the server
  dispatcher's `READ_ALLOWED` does not include `index` (only
  `WRITE_ALLOWED` does) — so every `brain index` call against a remote
  canonical Brain was refused, regardless of which identity was actually
  configured. Every shipped skill recommends running `brain index` after
  a write, so this affected the core day-to-day workflow. Found live
  during this session's own `/session-close` acceptance check, right
  after v0.11.0 shipped.

## 0.11.0 — 2026-09-30 — PUBLIC AGENT INTEGRATIONS & CLIENT SETUP

The public product can now be installed, configured, and wired into
Claude Code and Codex end-to-end by a new user with no access to any
private file — the last remaining pieces of day-to-day tooling that only
existed as hand-maintained files outside any repository. Full write-up:
canonical Brain decision `decision-2026-09-30-sako-brain-v0-11-0-public-agent-integrations-client-setup`.

### Added

- **`brain setup`** — configures this client to reach a remote canonical
  Brain over SSH: generates a brain-owned, strict SSH config (`ssh -F`,
  dedicated known_hosts, no host-key relaxation, no forwarding) plus
  `~/.config/sako-brain/client.toml`, and transparently proxies every
  command (other than `setup`/`integration`/`init`) over it — no external
  wrapper script required. `--show-host-key` helps verify a new server's
  host key out-of-band before trusting it.
- **`brain integration install claude-code` / `... codex`** — the
  official agent-integration installer. Symlinks 15 generic Claude Code
  skills into `~/.claude/skills/` and registers the MCP bridge in
  `~/.claude.json`; registers the MCP bridge in `~/.codex/config.toml`
  and merges a generic Brain-usage section into `~/.codex/AGENTS.md`
  between marker comments. Idempotent, merge-safe — never destroys a
  skill, MCP entry, or config section it did not itself create.
- **`brain integration doctor [claude-code|codex] [--json]`** — checks
  package version, client config, SSH config, canonical Brain
  connectivity, MCP bridge startup and advertised capabilities, skills
  installed, and both agents' registration. Prints no secret values.
- **`brain integration uninstall claude-code` / `... codex`** — removes
  only what the installer added.
- 15 generic Claude Code skills now ship inside the package itself
  (`brain/integrations/claude-code/skills/`), generalized from a
  previously private, per-deployment set: no assumption of a specific
  username, host, IP, SSH key name, or infrastructure provider survived
  the generalization — see the new skills↔CLI contract test below for
  the regression guard.
- A generic Codex `AGENTS.md` integration section and MCP registration
  snippet (`brain/integrations/codex/`).
- Skills, templates, and integration docs are packaged into both the
  wheel and the sdist and covered by a new packaging regression test
  (`tests/test_oss4_installed.py::TestInstalledResources::
  test_the_wheel_contains_every_shipped_skill_and_integration_doc`) —
  confirmed against a real built wheel, not just pyproject.toml
  declarations.
- **Skills↔CLI contract test** (`tests/test_skills_cli_contract.py`):
  every `brain <command>` and `--flag` a shipped skill references is
  checked against `cli.build_parser()` directly — authoritative, not a
  hand-kept list or a live subprocess call — plus a generic-content guard
  (no private host/IP/username pattern, no `BRAIN_LOCAL` fallback
  instruction, no direct-vault-edit instruction).
- **Fresh-machine acceptance**: a full clean-HOME, clean-venv acceptance
  suite (`tests/test_oss4_installed.py::
  TestInstalledClientSetupAndIntegrations`) proving `brain setup` and
  both `brain integration install` commands work with zero dependency on
  any specific user's home directory, `sako-brain-tooling`, or any
  pre-existing agent config.

### Changed

- 834 tests passing (was 786 at v0.10.1).

### Notes

- Skills are versioned with the Brain release that ships them — there is
  no separate skills repository or compatibility matrix.
- Out of scope, deliberately untouched: `queue_memory`, People, Tasks,
  Planner, Calendar, Hermes integration, example-service/Matrix redesign, E2EE,
  Remote/Web MCP, a general plugin framework.

## 0.10.1 — 2026-09-30 — CORE HARDENING / FINAL CLIENT ACCEPTANCE

Closes the two real gaps v0.10.0's own acceptance testing found: Codex
could not reach canonical Brain at all under its sandbox, and the CLI/
bridge write path had no secret-scan or restricted-confirmation
protection even though the in-process MCP server did. Full write-up:
canonical Brain decision `decision-2026-09-30-sako-brain-v0-10-1-core-hardening-final-client-acceptance`.

### Fixed

- **Codex acceptance.** Root cause was two independent, stacked issues,
  both confirmed by direct measurement, neither a Brain/bridge defect:
  (1) Codex's sandbox presents `/etc/ssh/ssh_config.d/20-systemd-ssh-proxy.conf`
  (pulled in by `/etc/ssh/ssh_config`'s own `Include`) as owned by
  `nobody:nobody`, mode `777` — a sandbox filesystem-virtualization
  artifact (the real file is `root:root`, `0644`) — which OpenSSH
  correctly refuses to trust. Fixed with a minimal, brain-owned
  `~/.config/sako-brain/ssh_config` (`ssh -F`, which replaces rather than
  supplements the system config per `ssh(1)`) pinned to the 3
  already-trusted host keys for the brain SSH proxy port — no blind
  trust-on-first-use, no system permission changes. (2) Codex's sandbox
  additionally blocks outbound sockets by default in every tier except
  with `sandbox_workspace_write.network_access=true` explicitly set —
  unrelated to (1), and **not changed globally**: the `sako-brain` MCP
  server process itself is not subject to this per-shell-command sandbox
  at all (proven: it worked with zero configuration changes, in every
  sandbox tier, throughout this investigation), so the actual, intended
  integration path was never blocked. `~/.codex/AGENTS.md` updated to
  prefer the MCP tool path explicitly.
- **Shared write security.** `mcp_server.py` had secret-pattern scanning
  and `sensitivity: restricted` confirmation; the CLI (and therefore
  `mcp_bridge.py`, which shells out to the CLI for every write tool) had
  neither — found in the v0.10.0 audit, closed here. New `writepolicy.py`
  is the one shared implementation both transports call:
  - Secret-pattern scanning is now unconditional on every free-text CLI
    write command (`remember`, `update`, `project create/update/close/
    section-update`, `decision create`, `timeline add`, `note create`,
    `handoff write`) — exactly the same `SECRET_PATTERNS` `brain doctor`
    already used.
  - A new `--confirm-restricted` CLI flag, required whenever
    `--sensitivity restricted` (or `--set sensitivity=restricted`) is
    used — on `remember`, `note create`, `decision create`, `timeline
    add`, `update`, `project update`. This is a real behavior change:
    "a human typed this command" is no longer treated as implicit
    confirmation, because the same CLI command is also how the bridge
    writes on an automated caller's behalf. `mcp_bridge.py` forwards the
    MCP tool call's own `confirm_restricted` argument to this flag —
    pure relay, the bridge never sets it on a caller's behalf and has no
    other way to reach Brain than this same CLI command, so it cannot
    bypass the policy by omission or otherwise.
  - Provenance: reviewed against the existing data model rather than
    adding new schema — a restricted note's own `sensitivity: restricted`
    frontmatter field, combined with the fact that writing it now
    unconditionally requires confirmation, already is the provenance
    record. No new field added.
- **Least privilege: `project show`.** `project show`/`discover`/`sync`
  are genuinely read-only (print a registry entry / propose unregistered
  candidates / gather+print live filesystem facts — none mutate
  anything) but were only reachable via the WRITE SSH identity, because
  the server dispatcher's allowlist bundles all of `project` together.
  `brain-dispatch.py` (now version-controlled in `sako-brain-tooling`,
  previously server-only with no history) gained `READ_ONLY_SUBCOMMANDS`
  — the mirror image of the existing `WRITE_ONLY_SUBCOMMANDS` mechanism
  — granting exactly these three `(top, sub)` pairs to the READ identity
  without touching `WRITE_ALLOWED` or opening any actual write
  subcommand. Negative tests confirm every real write subcommand stays
  refused under the read identity.
- **`project_context` alias bug**, found live during this pass's own
  Codex acceptance testing: the bridge's composed implementation used the
  caller's raw id for both of its two `brain` calls, but only the first
  (`project show`) resolves aliases — the second (`get`) does an exact
  note-id match, so calling `project_context` by alias 404'd on the
  record half even though the project itself was found. Fixed to reuse
  the first call's own resolved canonical id for the second.

### Notes

- `queue_memory` untouched, as instructed — not part of this pass.
- 785 tests passing (up from 734 at v0.10.0), covering: the new
  `writepolicy.py` module directly; CLI secret-scan and
  restricted-confirmation parity (positive + negative, per command); the
  bridge's `confirm_restricted`-forwarding per translator; real
  (non-mocked) end-to-end bridge integration against an actual `brain`
  CLI subprocess; and the previously-untested in-process MCP
  `create_timeline_event` restricted-confirmation path. Plus 25 dispatcher
  routing tests in `sako-brain-tooling` (a separate repo, not counted in
  this total).

## 0.10.0 — 2026-09-30 — CORE COMPLETE

The v0.10.0 push: Claude Code and Codex can now do the full day-to-day
Brain workflow (search/read, context/state, list/get project, project
context, timeline read/search, remember/create/update notes, decisions,
projects, handoffs, timeline events) entirely through the canonical
`brain` CLI/MCP bridge — no filesystem workarounds, no "not yet
supported". A full capability audit, ahead of implementation, is recorded
in canonical Brain's `decision-2026-09-30-sako-brain-v0-10-0-core-complete-capability-audit`.

### Added

- Stable `--json` output on 8 CLI commands that previously only printed
  human-readable text: `project show`, `project create`, `project close`,
  `project section-update`, `decision create`, `timeline` (bare list, now
  also takes `--query` for a substring filter) and `timeline add`, plus
  the generic `update`. Each shape matches the equivalent MCP tool's
  existing JSON contract exactly (verified by test and live).
- `mcp_bridge.py` translators for 9 more tools using those new `--json`
  contracts: `get_project`, `search_timeline`, `update_memory`,
  `create_decision`, `create_project`, `close_project`,
  `update_project_section`, `create_timeline_event`, and `project_context`
  (a deliberate exception — composes `project show` + `get`, two calls,
  rather than a 1:1 CLI mapping, and always returns `filesystem_facts:
  null` over the bridge: the canonical server cannot see a desktop
  project's git state, and returning stale/wrong facts would be worse
  than being honest that this bridge can't answer that part). Bridge
  coverage is now 17 of Brain's real MCP tools (up from 9 in 0.9.2).
- `registry.find_project()` — the one canonical project-identifier
  resolver (id or any declared alias), now used everywhere a project
  identifier is accepted: `project show`/`sync`/`update`/`close`/
  `section-update`, `handoff write`/`show`/`list`, and the equivalent MCP
  tools. Previously only some commands checked aliases and others
  silently required the exact registry id — the same name now works
  everywhere, or fails everywhere with the same clear message.
- `brain doctor`'s `missing_project_dirs` check now distinguishes a
  genuinely missing project directory from one this process simply cannot
  see from here: a new `Config.remote_project_paths` flag (set via
  `BRAIN_REMOTE_PROJECT_PATHS=1`, the same deployment-signal pattern as
  `BRAIN_ROOT`/`BRAIN_STATE_DIR`) makes the check report
  `project_path_unverifiable` instead of the misleading `missing_project_dirs`
  when running on a host that was never going to see desktop-local project
  paths in the first place (the canonical server, via the restricted SSH
  dispatcher). Neither check is blocking; this only fixes the label.
- `brain capabilities`'s CLI command enumeration now lists a command with
  an *optional* sub-subcommand (e.g. bare `timeline`, distinct from
  `timeline add`) as its own entry — previously invisible from
  self-description entirely, a real gap for any client trying to
  discover what's callable.

### Removed

- `get_project_path` MCP tool (and `BrainGatewayClient.get_project_path()`).
  A pure subset of `get_project`'s own `registry.path` field, with no real
  caller anywhere in this codebase — deprecated rather than bridged, per
  the audit's own "don't build parity for parity's sake" instruction.

### Fixed

- `mcp_bridge.py`'s own module docstring and this README's "MCP servers"
  section, both still describing 0.9.2's partial (9-tool) coverage.

### Notes

- `queue_memory` remains unsupported over the bridge, deliberately: the
  server dispatcher's security boundary doesn't allow `brain memory` at
  all (confirmed by reading the dispatcher directly), and extending that
  boundary "for parity" was explicitly out of this pass's scope.
- The CLI layer (unlike `mcp_server.py`'s in-process tool wrappers) does
  no secret-pattern scanning and no `sensitivity: restricted` confirmation
  gate — this was already true for every previously-bridged write tool
  (`remember`, `create_memory_note`, `update_project_status`), not
  introduced by this pass, but is now true for every bridged write tool.
  Flagged as a real, separate follow-up, not fixed here.

## 0.9.2 — 2026-09-30

Maintenance pass: no new Brain business capabilities. Prompted by a full
`mcp_bridge` parity audit (advertised MCP tools vs. what the bridge can
actually execute).

### Fixed

- `mcp_bridge.py`'s `tools/list` advertised all 20 of Brain's real MCP
  tools (from `brain capabilities`) while only 9 had a CLI translator
  wired up — a client could see, and attempt to call, 11 tools that would
  always fail with "not yet supported". `tools/list` now filters to
  exactly the tool names `TRANSLATORS` covers, restoring the bridge's own
  documented invariant: never advertise a tool `tools/call` cannot
  execute. Added regression coverage (`TestToolsListAdvertisedMatchesExecutable`
  in `tests/test_mcp_bridge.py`) asserting this for any shape `brain
  capabilities` returns, not just today's 9-vs-20 split.
- The remaining gap (4 read tools Claude/Codex would want —
  `get_project`, `get_project_path`, `project_context`,
  `search_timeline` — have no `--json` CLI output or, for the latter two,
  no single CLI command to shell out to at all) is not fixed in this pass;
  it needs a scoped decision on its own, not a rushed one bundled into a
  maintenance release. See the full advertised/mapping/read-write parity
  table from this audit for exact gaps.

### Documentation

- README: current release corrected 0.7.0 → 0.9.1 (now 0.9.2), all
  install-example wheel filenames corrected to match, and a new "MCP
  servers" section explains `mcp_server.py` (in-process, shipped 0.1.0)
  vs. `mcp_bridge.py` (subprocess/CLI-only, shipped 0.9.0) side by side —
  previously the Roadmap section mentioned only the former, making the
  latter's existence undiscoverable from the README.

## 0.9.1 — 2026-09-28

### Fixed

- `mcp_bridge.py`'s `write_handoff` tried to JSON-parse `brain handoff
  write`'s plain-text success line (that command has no `--json`, unlike
  every other write command the bridge calls) and failed on every real
  call. Found during Claude/Codex live acceptance. Parsed instead, same
  discipline `list_projects`/`read_memory` already use for CLI output with
  no JSON mode.

## 0.9.0 — 2026-09-28

### Added

- **`python3 -m brain.mcp_bridge`** — an MCP server that reaches Brain
  *exclusively* through the already-installed `brain` CLI executable, as a
  subprocess. Distinct from `mcp_server.py` (which calls Brain's Python
  business logic in-process against a locally resolved vault): this bridge
  is for the common case where the real vault is reached only through the
  `brain` client wrapper's own transparent proxy, and `mcp_server.py` run
  directly would either find no vault or silently serve a stale local
  copy. Zero new credentials, zero new server-side surface, zero direct
  vault access, zero business logic of its own — `tools/list` is derived
  live from `brain capabilities`, so its schema can never drift from a
  second hand-kept copy. Coverage in this first version: search, context,
  read, remember, note create, a controlled project-status update, and
  session handoffs (provenance defaults to the connected client's own
  name). Anything else returns a clear "not yet supported" error rather
  than guessing. Local-override env vars (`BRAIN_ROOT`, `BRAIN_LOCAL`,
  `BRAIN_STATE_DIR`, `BRAIN_VAULT`) are stripped from every subprocess
  call it makes.
- `--json` on `search`/`remember`/`note create`/`project update` — the
  stable, machine-readable contract the bridge needs, matching the shape
  each command's equivalent MCP tool already returns. Human-text output is
  unchanged when the flag is absent.

## 0.8.0 — 2026-09-28

### Added

- **`brain capabilities`** (JSON) — self-description for any client (Claude
  Code, Codex, a phone quick-capture flow, a future example-service-side agent):
  version, every CLI command (derived from the real parser, never a second
  hand-kept list), every MCP tool and its input schema (from the real
  `mcp_server.TOOLS`). Deliberately does not predict read-vs-write
  permission per command — that split is enforced server-side by the
  dispatcher, per connected identity; a disallowed command still gets a
  clear refusal naming the reason.
- `get_context()` now prefers a note's *current* dated section
  (`"## Session <date>"` from a handoff, or `"## Update (<date>)"` from
  `brain update --append-text`) over whichever window SQLite's `snippet()`
  happened to match, and sorts current-first. Read-time only — no storage
  change, no migration, no history rewritten. `ContextItem` gains `updated`
  and `snippet_from_latest_section`; `brain context` (text mode) now shows
  `[historical/superseded]` and `(updated <date>)` inline. Found during a
  cross-project Brain/example-service reconciliation: a plain search could surface an
  old handoff session's text over a newer, contradicting one purely because
  it scored better textually.

### Fixed

- Handoff frontmatter no longer hardcodes `source: claude-session`
  regardless of who actually wrote it. `brain handoff write` reads an
  optional `"source"` field from its JSON payload (default `"cli"`); the
  MCP `write_handoff` tool defaults it to the connected client's own
  reported name instead.
- README: "Current release" said 0.2.0, never updated across five releases;
  the Roadmap section claimed no MCP server existed, which has been wrong
  since v0.1.0 (2026-09-08, the first public release) — `brain/mcp_server.py`
  has shipped every release since.

## 0.7.0 — 2026-09-26

### Added

- **`brain project section-update <id> --section <name> --mode replace|append --content "..." [--if-match <sha256>]`**
  — closes the last direct-write gap: `/project-sync`'s named-body-section
  edit. Restricted to four allowlisted project-template sections
  (`Current state`, `Milestones`, `Problems / limitations`, `Next
  actions`) — `Decisions` is deliberately excluded (use `brain decision
  create` instead). The section's position is found by parsing the note's
  own `## ` headers server-side; the caller never supplies a path or line
  range. `--if-match` is an optional optimistic-concurrency guard: pass
  the sha256 of the section's content as last read, and the write is
  refused if it changed since — omit it for the normal single-agent case.
- New MCP tool `update_project_section`, same secret-scan policy as the
  rest.
- Migrated `/project-sync` onto it — every skill that writes now goes
  through a `brain` CLI primitive, no remaining direct-write exceptions.

## 0.6.1 — 2026-09-26

### Fixed

- **Security**: the SQLite FTS5 index (`brain.db`) was created with the
  process's default umask — commonly world-readable — the same class of
  bug `ensure_private_file()` already exists to fix for the MCP log files,
  just never applied to the index itself. The index holds full note
  bodies, restricted ones included, so this is a real information
  exposure on any multi-user or multi-tenant host. `indexer.connect()`
  (the one choke point every caller already goes through) now chmods the
  file to owner-only right after opening it. Found during a server
  hardening review — a deployed instance's real `brain.db` was confirmed
  world-readable before this fix, not just theorized.

## 0.6.0 — 2026-09-26

### Added

Capability-specific create primitives for the three remaining skills that
had none (`/remember`'s "obvious final home" path, `/import`, `/timeline`)
— extending, not replacing, the V2 write primitives from 0.5.0. Both new
primitives take semantic intent (type, title, content, metadata); neither
accepts a client-supplied filesystem path — the destination is always
derived from fixed, validated rules, never arbitrary input.

- **`brain note create --type <person|knowledge|document|fact> --title
  "..." [--text "..."] [--area <name>] [--doc-path <path>]`** — creates a
  note at its canonical destination from the matching `80_TEMPLATES/`
  file. `person`/`knowledge`/`document` each have exactly one fixed bucket
  (`10_PEOPLE/`, `60_KNOWLEDGE/`, `70_DOCUMENTS/`); `fact` has none — real
  facts live under whichever `20_AREAS/<area>/` they belong to — so it
  requires `--area`, validated against the vault's actual existing area
  subdirectories (never lets a caller invent a new one). Any other type,
  or a `fact` with no matching area, is refused with a pointer to `brain
  remember` (unchanged inbox capture) instead of guessing.
- **`brain timeline add --title "..." --date <YYYY-MM-DD> [--what-happened
  "..."] [--why-it-matters "..."] ...`** — creates
  `50_TIMELINE/event-<date>-<slug>.md` from the event template. `--date`
  sets `valid_from` (what sorts the timeline) and is the event's own date,
  not necessarily today.
- New MCP tools `create_memory_note`, `create_timeline_event` — same
  secret-scan/`confirm_restricted` policy as the rest.
- Migrated `/remember`, `/import`, `/timeline` onto these (plus the
  existing `brain update` for edits) — all skills that write now go
  through a `brain` CLI primitive rather than a direct file edit, except
  `/project-sync`'s one still-unaddressed case (a mid-body named-section
  edit, called out in that skill's own text).

## 0.5.0 — 2026-09-26

### Added

V2 write primitives — the structured-content counterparts to `brain update`
(0.4.0's plain field-set/append), extracted from what the `/decision` and
`/project-new`/`/project-update`/`/project-close` skills already do today via
direct `Write`/`Edit`. None builds a generic arbitrary-filesystem-write API:
each is a fixed, validated operation over a known template and directory.

- **`brain decision create --title ... [--context ...] [--decision ...] ...`**
  — creates `40_DECISIONS/decision-<date>-<slug>.md` from the decision
  template. `--supersedes <old-id>` marks the old decision `superseded` and
  links forward, without ever touching its Context/Reasoning — history stays
  intact.
- **`brain project create --id ... --name ... --path ...`** — adds a
  registry entry and creates the project record in the status folder
  matching its status. Never copies project source files — `path` is a
  reference only.
- **`brain project update <id> --status <new-status>`** — the one thing
  plain `brain update` cannot do: moves the record between
  `30_PROJECTS/<STATUS>/` folders and updates the registry entry's status in
  the same call, so the record's frontmatter, its physical folder, and the
  registry can never drift apart. `--set`/`--append-text` on the same
  command still go through the existing `update_memory()` for everything
  else; `--set status=...` is refused with a pointer to `--status`.
- **`brain project close <id> [--summary ...]`** — archives a project
  (`set-status` to `archived`) and, if given, appends a closing summary via
  the existing append-text primitive. Never invents the summary text.
- New MCP tools `create_decision`, `create_project`, `update_project_status`,
  `close_project` — thin wrappers over the same functions the CLI commands
  above call, with the same secret-scan/`confirm_restricted` policy as
  `remember`/`update_memory`/`write_handoff`.
- `_registry.yaml` writes (`brain project create`/`update`/`close`) never
  re-serialize the whole file — every entry other than the one being
  changed, and every comment, is left byte-identical. Verified against a
  copy of a real 26-entry registry, not just a test fixture.

## 0.4.0 — 2026-09-26

### Added

- **`brain update <id> [--set key=value ...] [--append-text "..."]`** — a
  CLI surface over the existing `update_mod.update_memory()`, the same
  function the MCP `update_memory` tool already calls. Sets frontmatter
  fields and/or appends a dated `## Update` section to the body; `id` and
  `created` are never mutated. No new logic — same trust model as
  `brain remember` (a human typing the command is the confirmation).
- **New MCP tool `write_handoff`** — a thin wrapper over the existing
  `handoff.write()`, the same function `brain handoff write` already calls,
  including its existing refusal on an all-blank payload. First step of a
  broader "skills move off direct `Write`/`Edit`, onto CLI/MCP" migration —
  see the project's private decision log for the full audit and the
  remaining (larger, not-yet-built) primitives.

## 0.3.1 — 2026-09-26

### Fixed

- **`registry.load_registry()` now coerces `created`/`updated` to `str`.**
  An unquoted date-like YAML scalar (`created: 2026-01-15`, the common,
  human-written style) is auto-typed by PyYAML as `datetime.date`, not
  `str`, even though `ProjectEntry.created`/`updated` are documented
  `str | None`. Nothing before `brain state` ever JSON-serialized a
  `ProjectEntry`, so this was never triggered — `dataclasses.asdict()` on a
  real registry raised `TypeError: Object of type date is not JSON
  serializable`. Found running `brain state --json` against a real vault
  for the first time.

## 0.3.0 — 2026-09-26

### Added

- **`brain state` / `brain state --json`** — a deterministic, read-only
  operational-state snapshot: projects, open decisions, the pending-memory
  queue, projects with a handoff, `brain doctor` problems, recent timeline
  entries (sensitivity-filtered), systemd timer status, and a reference to
  the last saved `brain integrity` manifest. Exposed identically through a
  new `get_operational_state` MCP tool — CLI and MCP call the same function.
  No AI, no network calls, no new "stale"/"blocked" semantics: every section
  composes an existing function's own data. `schema_version: 1`.
- `indexer.count_by_type()` and `indexer.count_inbox_pending()`, extracted
  from `brain status`'s own inline logic so `brain state` (and any future
  caller) can reuse it instead of duplicating it. `brain status`'s output is
  unchanged.
- `scripts/check-release-identity.sh`, installable as a `pre-commit`/
  `pre-push` hook, refusing to commit or push when the clone's repo-local
  git identity is missing or is not the approved public address. See
  Security below.

### Security

- **The seven commits that built this release
  (`b6508f3`..`1740846`) were authored and committed with a private email
  address** instead of the approved public identity, because this clone had
  no repo-local git identity set and silently inherited the global one.
  Already pushed and merged to `main` before the mistake was found.
  **Not remediated by rewriting history** — a force-push to already-public
  `main` was judged a worse outcome than the exposure of an email address
  (not a credential): it cannot guarantee removal from any existing clone,
  fork, or cache, and this project's own standing rule is to never rewrite
  published history. Left in place, recorded here and in the private
  decision log. `scripts/check-release-identity.sh` (above) exists so this
  cannot happen a third time — the first incident, 2026-09-08, was a tag's
  tagger metadata, remediated by recreating the tag before it saw any
  meaningful distribution.

## 0.2.0 — 2026-09-10

### Changed

- **`brain init` no longer creates `AGENTS.md`.** An agent rules file is a
  client concern, and the project stays neutral toward any particular agent,
  model or tooling. A vault without one is complete and passes `brain doctor`.
  **This is a deliberate breaking change to a default**, made while the project
  is pre-1.0.
- Whoever wants the file runs the command that already existed:
  `brain agents-doc --write`. It is unchanged, and it renders from the vault's
  own configuration exactly as before.
- `initialise()` and `initialise_demo()` now default `with_agents=False`. The
  parameter itself is unchanged, so a programmatic caller can still opt in.

### Deprecated

- `brain init --no-agents` is accepted and ignored. It has nothing left to
  switch off, and is kept deliberately so scripts written against 0.1.0 keep
  working unchanged. There is no plan to remove it.

### Documentation

- The project is introduced as **SAKO Brain — Structured Augmented Knowledge
  Orchestrator**, giving the name a standalone technical meaning alongside its
  origin.

## 0.1.0 — 2026-09-08

First public release. The project was developed privately before this point;
that history is not part of the public repository, so this changelog starts
here rather than reconstructing it.

### Vault and notes

- Markdown files with YAML frontmatter are the single source of truth. Every
  derived artefact is rebuildable from them.
- A vault is identified by one file, `90_SYSTEM/config.yaml`. Vault resolution
  is explicit — `--vault`, `BRAIN_ROOT`, an upward search, then a per-user
  default — and refuses rather than guessing.
- Directory layout, note types and per-type status vocabularies are
  configurable by **role**, so an existing notes folder can be adopted without
  renaming anything. The numbered-prefix layout is the shipped default.

### Commands

- `brain init` — create a vault: directories, a commented configuration,
  `AGENTS.md`, then a health check. Never overwrites; `--force` fills in only
  what is missing. `--no-agents` and `--git` for the optional parts.
- `brain init --demo` — a small synthetic example vault to explore.
- `brain index`, `search`, `context`, `get` — SQLite FTS5 full-text search over
  the vault, with JSON output for agents.
- `brain remember` — deterministic capture into the inbox.
- `brain projects`, `project` — project records and a registry, with discovery
  of candidate project directories.
- `brain timeline`, `handoff`, `memory` — dated events, session handoffs and a
  staged pending-memory queue.
- `brain doctor`, `integrity` — health checks (duplicate ids, broken links,
  invalid statuses, secret-like patterns, runtime-state placement, SQLite FTS5
  availability) and a point-in-time report with a file manifest.
- `brain agents-doc` — generate `AGENTS.md` from the vault's own configuration.
- `brain git`, `backup` — optional local version history and optional
  encrypted restic backups.

### Privacy and safety

- Runtime state — the search index, logs and integrity manifests — lives
  **outside** the vault, under the XDG state directory. The index contains full
  note bodies, and a churning SQLite file inside a synced folder is a hazard.
- Git metadata also lives outside the vault, leaving only a pointer file.
- Backup has no default destination: an unconfigured vault gets an explicit
  error naming the setting, never a fallback.
- `brain init` and the demo generator never overwrite a file they did not
  create, and never write a credential.

### Packaging

- Installable wheel and sdist. One runtime dependency: PyYAML.
- Console entry point `brain`. Requires Python 3.11 or newer.
- Linux is supported and tested; macOS is untested; Windows is unsupported.
