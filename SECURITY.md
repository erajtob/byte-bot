# Security policy

byte-bot is early Beta software with a deliberately narrow authority boundary.

## Report a vulnerability privately

Do **not** put vulnerability details, credentials, private agent output, local paths,
or exploit material in a public issue.

For the public repository, use **GitHub private vulnerability reporting** from the
repository's **Security** tab. If that private reporting option is not visible, do
not disclose sensitive details in an issue or discussion. The project must have a
verified private reporting route before a public Beta is approved.

No response-time or bounty SLA is promised.

## Supported versions

Until the first tagged public Beta exists, there is no released version with a
security-support commitment. After release, this file will list the versions that
receive security fixes.

## Security boundary

byte-bot is observational by default.

- Telegram text is data, never shell authority.
- Telegram cannot execute arbitrary commands or control agents/infrastructure.
- Legacy local commands are exact owner-configured argv and use shell=False;
  they remain trusted local code rather than sandboxed input.
- Native adapters use fixed read-only observation paths. OpenCode compatibility is
  contract-checked; version-specific adapters such as Codex fail closed outside their
  admitted versions.
- Network responses, journals, source files, command output, CI output, model output,
  and Telegram messages are treated as untrusted data.
- Secrets are kept out of configuration where practical and are never intentionally
  printed by diagnostics. For managed OpenCode V2, Byte borrows the existing
  same-user private service credential only in memory and does not copy it into Byte
  configuration/state.

For the design assumptions and residual risks, see
[docs/threat-model.md](docs/threat-model.md).
