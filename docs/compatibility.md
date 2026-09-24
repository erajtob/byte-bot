# Compatibility

byte-bot makes support claims only where the repository has a specific,
tested observation contract.

| Area | Beta status | Important limit |
|---|---|---|
| Python | CI-tested on 3.12, 3.13, 3.14 | Textual 8.x is the human-TUI dependency; observation logic remains separate |
| Linux terminal | Primary Beta target | Foreground and user-systemd workflows |
| macOS | Not yet Beta-verified | Foreground path exists; acceptance evidence is still pending |
| Windows | Not Beta-supported | Local path logic exists; secret storage/service gates are not cleared |
| Structured files | Supported | snapshot-v1 and events-v1; journal activity may expose bounded typed `tool` labels, never prompts/arguments/output |
| Configured Git roots | Supported | Reads bounded `.git` metadata directly for worktree basename, branch and commit; does not invoke Git or claim clean/dirty state |
| Configured commands | Compatibility path | Exact local argv; the command itself must be reviewed as read-only |
| OpenCode 1.x + 2.x | Experimental rolling compatibility | Managed V2 auto-discovery plus explicit V1/custom loopback compatibility; fixed GET routes with fail-closed validation |
| Codex CLI | Experimental, 0.155.1 only | Reads an existing exec --json capture; byte-bot never launches Codex |
| Telegram | Optional | One paired private chat/user; cached read-only status and notifications |

## OpenCode HTTP contract

The native OpenCode adapter contacts only numeric loopback origins. For managed V2,
Byte reads OpenCode's private same-user service registration and validates the
registered URL, PID and version against authenticated `/api/info`. The connection
credential exists only in process memory for bounded observation requests; Byte does
not copy it into Byte config/state, logs, snapshots, diagnostics or Telegram.

The released V2 `service.json` contract and the newer split
`server.json` + private `password` contract are admitted separately with strict
private-file checks. Unknown, unsafe or stale shapes fail closed. Discovery never
starts/stops/restarts OpenCode and never scans ports.

Existing explicit numeric-loopback configs remain supported for unauthenticated
V1/custom servers. An older URL-only V2 source may recover through managed discovery
when that endpoint is unavailable/unauthorized. The obsolete Byte-local
`opencode.password` configuration is migrated once on 0.1.5 startup: Byte removes the
old credential reference and fixed V2 URL, validates the replacement managed config,
and deletes only the known Byte-local private credential file. Arbitrary external
credential files are never deleted or reused, and `password_file` is no longer accepted
as a runtime config field. When no managed registration exists, a new automatic source
retains the single documented V1
compatibility endpoint `http://127.0.0.1:49375`. V2 uses `/api/info` and
`/api/session/active`; when that active map is empty, Byte also admits the V1
`/session/status` map and normalizes `busy`/`retry` sessions to `RUNNING`.

Both lines use bounded compatibility metadata/message routes under `/api/session`.
For V1 pending input, Byte falls back from the unavailable per-session `/form` route
to the bounded global `/question` list and retains only whether an item belongs to the
validated session. It never retains question text or other request content. Requests
reject redirects, bound response bytes, validate session IDs, and enforce deadlines.

OpenCode's version string is recorded for diagnostics, but it is **not** the compatibility
gate. Byte checks the small response shapes it actually consumes. Additive upstream
fields are ignored rather than retained; missing or incompatible required fields fail
closed and degrade/stop that observation instead of being guessed. This lets routine
OpenCode releases keep working when the admitted read-only contract has not changed.

The admitted metadata contract supports current selected model/provider plus cumulative
session input/output/reasoning/cache-read/cache-write counters and OpenCode's cumulative
USD cost estimate. byte-bot does not infer a token total, context occupancy,
cache/input overlap, reasoning/output overlap, or per-request identity. Because session
counters can span model switches, cumulative usage is deliberately not attributed to
the currently selected model. Title, success and arbitrary blocker reasons remain
unknown unless another admitted source proves them. Pending permission/form state and
the coarse current-activity projection below are narrow contract-checked projections.

### Machine-level workspace grouping

An OpenCode source is treated as a machine/user-level source rather than belonging to
one configured project. For each validated session metadata response, byte-bot
matches `location.directory` against configured project roots using the longest
unambiguous root match. The upstream OpenCode `projectID` is validated as evidence
that the admitted workspace shape is present, but it is not treated as a byte-bot
project ID and is not stored as one.

Sessions whose workspace does not match a configured root remain visible locally in
`Other / unassigned`. Ambiguous matches also stay unassigned rather than being guessed.
The source's configured `project_id` is not used as a blanket fallback for all native
OpenCode sessions. The synthetic unassigned group remains unavailable to Telegram cached queries and
project selectors. Intervention notifications may cross that boundary only after
dropping the synthetic project identity and rendering a generic machine-scoped alert;
workspace identity and content remain local.

OpenCode may append an ordinary access-log entry when these GET requests are served.
byte-bot does not start/restart/reconfigure OpenCode, invoke `opencode api`, request
or rotate a server password, scan ports, or read its live SQLite database.

### Activity and intervention evidence

A 2026-09-20 review of the installed 2.0.7 server contract found useful native
events such as `session.execution.started`, `session.execution.succeeded`,
`session.execution.failed`, `session.tool.input.started`, `permission.asked` and
`form.created`. byte-bot still does **not** subscribe to `/api/event` or the
durable session log because both are mixed streams containing content-bearing text,
reasoning deltas and tool input/output.

For dashboard glanceability, the adapter instead makes one bounded newest-assistant
projection request per active session, at most 16 sessions per collection:
`GET /api/session/:id/message?limit=1&order=desc&type=assistant`. The response is
capped at 128 KiB and may contain private message/reasoning/tool bodies. Those bodies
are transient input only: byte-bot never copies text, reasoning, tool arguments,
tool output, paths, command strings, message IDs or unknown tool names into normalized
state. It inspects only structural part type plus an allowlisted tool name category and
its coarse state. The resulting cached activity is a fixed label such as `thinking`,
`reading-files`, `searching-code`, `editing`, `running-command`, `drafting-response`
or `using-tool`. Oversize or malformed activity responses fail closed to no activity
line and degrade source health rather than leaking content.

The same server exposes fixed read-only `GET /api/session/:id/permission` and
`GET /api/session/:id/form` list routes for pending intervention state. byte-bot
polls those fixed routes for a bounded number of active sessions. It validates
the response envelope, retains only presence as generic semantic state, and never stores
or renders permission resources, form text, request bodies, message IDs or other raw
fields. A matching session becomes `BLOCKED` with the generic label `waiting for
permission` or `waiting for input`; a later complete empty poll clears the intervention.
Malformed/partial intervention reads degrade source health and do not falsely clear an
earlier pending item. Intervention text takes precedence over the activity line while a
session is blocked.

Live compatibility checks now cover both OpenCode lines. On 2026-09-22/23,
an isolated OpenCode 1.18.32 Web/server process (whose health route reported server
version 1.18.31) exposed a real busy session as `RUNNING` with coarse activity and
no collection errors. The installed OpenCode 2.0.14 service exposed a real
configured-project session as `RUNNING`, including `thinking` and
`running-command`, with source health remaining `OK`.

During 0.1.5 hardening, an installed OpenCode 2.0.7 managed service on port 49374 was
also observed with no configured Byte URL or password file. Byte discovered the
private registration, authenticated transiently, grouped the active session correctly,
projected `thinking`, `reading-files`, `running-command` and
`drafting-response`, then returned it to `IDLE` with source health `OK`.
These are contract checks, not version pins.

Earlier privacy dogfood also confirmed that projected activity retained only fixed
labels while native messages contained paths, tool output and reasoning text, and that
permission waits exposed only `waiting for permission` rather than the private resource.

## Codex CLI 0.155.1

The Codex adapter reads only an already-produced exec --json capture selected in
local configuration. byte-bot never launches Codex to create it.

The adapter keeps a small lifecycle projection and deliberately discards prompt text,
assistant text, reasoning, commands, tool output, paths, and MCP arguments/results.
A saved capture is not treated as proof that a process is still live.

## Unknown means unknown

An installed executable or similar process name is not enough to claim native
compatibility. OpenCode version changes alone are not rejected; incompatible required
response shapes fail closed instead of being guessed into a status.
