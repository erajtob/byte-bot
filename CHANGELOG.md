# Changelog

## Unreleased

No unreleased changes yet.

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
