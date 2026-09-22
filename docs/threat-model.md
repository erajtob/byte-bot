# Threat model

This is a compact description of the Beta security boundary, not a security
certification.

## Trusted

- byte-bot's installed code.
- Local configuration chosen by the machine owner.
- Exact local command argv configured by that owner.

A configured command runs with the local user's permissions. It should be reviewed as
trusted code even though byte-bot invokes it with shell=False.

## Untrusted data

byte-bot treats these as data rather than authority:

- coding-agent output and model text;
- structured status files and journals;
- command stdout/stderr;
- CI/check output;
- Telegram messages and Telegram API responses;
- external HTTP responses.

Those inputs do not get to create new argv, imports, shell fragments, filesystem
queries, or control requests.

## Main risks and controls

| Risk | Beta control | Residual risk |
|---|---|---|
| Stranger talks to bot | Private chat + sender pairing | Compromise of the owner's Telegram account is outside the bot boundary |
| Pairing guess/replay | High-entropy expiring code + bounded attempts | Temporary denial of pairing is still possible |
| Token disclosure | Hidden prompt, separate private local file, sanitized errors | Same-user malware/root can still read local secrets |
| Hostile output | Length limits, deterministic parsing, terminal sanitization | A source may still lie semantically |
| Resource exhaustion | File/record/response/state caps and timeouts | Trusted local programs are not sandboxed |
| Remote command execution | Telegram only reads cached allowlisted views | Owner-configured local commands retain local authority |
| Network trickery | Fixed hosts/routes where applicable, redirect rejection, total deadlines | Remote services remain external trust dependencies |
| Data exfiltration | Explicit Telegram field/project allowlists | Anything deliberately disclosed to Telegram leaves the machine |

## Explicit non-goals

The Beta is not:

- a sandbox for hostile software running as the same OS user;
- a general remote shell;
- an agent orchestrator;
- an approval engine;
- a fleet/multi-user authorization system;
- proof that an upstream agent's status is truthful.

Security issues should be reported through [SECURITY.md](../SECURITY.md), not through
a public issue containing sensitive details.
