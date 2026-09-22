# Support and troubleshooting

byte-bot is an early Beta. Please include the byte-bot version/commit,
Python version, OS, and adapter version when reporting an ordinary bug. Use synthetic
or redacted data only.

## Common problems

| Symptom | Check |
|---|---|
| Status is empty or stale | Run `byte-bot doctor`; confirm the collector is running and inspect source health |
| OpenCode status degrades after an update | Run `byte-bot doctor`; Byte accepts version changes when the bounded API contract still matches and fails closed on incompatible shapes |
| Telegram pairing expired | Repeat `byte-bot setup --telegram`; never paste the token into an issue |
| Linux service will not start | Check `byte-bot service status` and your user-systemd availability |
| Permission refusal | Fix ownership/permissions locally; do not make secrets world-readable |
| A field says unknown | Confirm that the selected source actually provides evidence for that field |

For install, service, and removal commands, see [Install & use](install.md). For
agent/version limits, see [Compatibility](compatibility.md).

## Bugs vs. vulnerabilities

Ordinary reproducible bugs belong in the public
[issue tracker](https://github.com/erajtob/byte-bot/issues), with sensitive values
removed.

Security vulnerabilities follow [SECURITY.md](../SECURITY.md). Do not put exploit
details, credentials, private transcripts, or raw sensitive logs in a public issue.
