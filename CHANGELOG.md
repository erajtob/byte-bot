# Changelog

## Unreleased

No unreleased changes yet.

## 0.1.5 - 2026-09-23

OpenCode compatibility, simpler onboarding, and more reliable attention notifications.

- supports both OpenCode 1.x and 2.x observation contracts without version pinning;
- discovers an already-running managed OpenCode V2 service from OpenCode's own
  same-user private registration, including whichever numeric loopback port it
  registered;
- uses the registered OpenCode connection credential only in process memory for
  bounded read-only requests and never copies it into Byte config/state/logs;
- removes the obsolete Byte-owned OpenCode credential mechanism: first 0.1.5 startup
  migrates the old Byte-local `opencode.password` config to managed discovery and
  deletes that private credential file;
- keeps unauthenticated V1/custom explicit loopback configurations working while
  managed V2 follows OpenCode's registered loopback endpoint automatically;
- validates managed registration ownership, permissions, size, schema, loopback URL,
  PID and version and fails closed when the contract is unsafe or stale;
- replaces the old setup wizard with a minimal Set up / Demo / Quit first launch;
  projects are optional and can be added later from the dashboard or
  `byte-bot project add <path>`;
- starts Byte's own Linux/WSL user service during setup and safely recovers the
  same-user systemd bus when login shells omit its environment variables;
- adds a home-rooted project picker, keeps `a` as the compact add-project shortcut,
  and supports `q` or `Ctrl+C` to leave the dashboard;
- shows Telegram configured/not-configured status in the TUI and lets `t` launch
  the existing private hidden-token pairing flow;
- sends one generic machine-scoped alert when an unassigned local agent needs
  attention without exposing its workspace identity or content to Telegram;
- correlates a BLOCKED lifecycle change with its explicit blocker so one human
  interruption produces one push instead of duplicate "Byte needs you" alerts;
- never starts, stops, restarts, reconfigures or port-scans OpenCode.

## 0.1.4 - 2026-09-23

OpenCode Web presence patch from first external WSL Beta feedback.

- when no execution is active, reads one fixed newest-first bounded session list
  and shows the newest matching session per configured project as IDLE;
- keeps `/api/session/active` authoritative for RUNNING execution, and when that
  snapshot is empty uses the two newest projected messages to recognize structural
  in-progress assistant/tool activity and promote matching Web sessions to RUNNING;
- uses only valid OpenCode 1.18.32 message-list query fields (`limit`, `order`);
- ignores archived sessions and does not retain OpenCode session titles, prompts,
  message text, reasoning text, tool bodies, or raw content;
- verified against an official disposable OpenCode Web 1.18.32 server where an
  idle Web session is listed by `/api/session` but absent from
  `/api/session/active`.

## 0.1.3 - 2026-09-23

TestPyPI-only validation build superseded before production publication. It was
not released on production PyPI or as a GitHub release.

## 0.1.2 - 2026-09-22

Compatibility patch for current OpenCode servers.

- probes the bounded read-only health/version contracts used by OpenCode v1 and
  v2 when the legacy `/api/info` route is unavailable or returns non-JSON;
- verified against a disposable real OpenCode 1.18.32 server;
- preserves the existing legacy `/api/info` contract for older Byte setups;
- keeps authentication failures, unavailable servers, explicit unhealthy state,
  and unsupported response shapes fail-closed.

## 0.1.1 - 2026-09-22

First public Linux Beta.

Highlights:

- local multi-project status views;
- structured-file and bounded configured-command observation;
- optional private Telegram pairing, cached queries, and notifications;
- experimental OpenCode observation with rolling contract compatibility;
- passive Codex CLI 0.155.1 `exec --json` capture observation;
- Linux user-service helpers;
- Textual-powered terminal dashboard;
- pinned, official-PyPI install and update paths;
- self-update preserves the verified launcher directory, including installs that
  use a custom `BYTE_BOT_BIN_DIR`.

macOS foreground use is not yet Beta-verified. Windows is not Beta-supported.

## 0.1.0 - 2026-09-22

Initial package publication used to validate Trusted Publishing and the live
install/update release path. It was superseded before the Beta tag after the
release smoke test found that self-update could relocate launchers installed in
a non-default bin directory.
