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
| OpenCode | Experimental rolling compatibility | Existing numeric-loopback service; fixed GET routes with fail-closed contract validation |
| Codex CLI | Experimental, 0.155.1 only | Reads an existing exec --json capture; byte-bot never launches Codex |
| Telegram | Optional | One paired private chat/user; cached read-only status and notifications |

## OpenCode HTTP contract

The native OpenCode adapter contacts only an explicitly configured numeric loopback
origin. It uses fixed observation requests for server version and active-session
state, plus a bounded `GET /api/session/:id` metadata request for at most 16 active
sessions per collection. It rejects redirects, bounds response bytes, validates
session IDs, and enforces a total deadline on every request.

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
OpenCode sessions. The synthetic unassigned group is local-only: Telegram cached
queries and notification allowlists continue to expose only explicitly configured and
allowlisted project IDs.

OpenCode may append an ordinary access-log entry when these GET requests are served.
byte-bot does not start/restart OpenCode or read its live SQLite database.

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

This was dogfooded against the installed 2.0.7 service on 2026-09-20: a real active
session produced `reading files · DONE` in the normalized agents view while the native
projected message contained file paths, tool output and reasoning text that did not
appear in byte-bot state or rendering. The earlier permission dogfood similarly
exposed only `waiting for permission` while the native pending object contained a
private resource pattern.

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
