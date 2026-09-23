<p align="center">
  <img src="docs/assets/byte-wordmark.svg" alt="byte-bot wordmark" width="760">
</p>

<p align="center">
  <a href="https://github.com/erajtob/byte-bot/actions/workflows/ci.yml"><img src="https://github.com/erajtob/byte-bot/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status"></a>
  <a href="https://github.com/erajtob/byte-bot/actions/workflows/security.yml"><img src="https://github.com/erajtob/byte-bot/actions/workflows/security.yml/badge.svg?branch=main" alt="Security checks status"></a>
  <a href="https://pypi.org/project/byte-bot/"><img src="https://img.shields.io/pypi/v/byte-bot.svg?label=PyPI" alt="PyPI version"></a>
</p>

<p align="center">
  <sub><a href="https://github.com/erajtob/byte-bot/actions/workflows/security.yml">Security suite: Gitleaks · Bandit · Semgrep · pip-audit · Trivy</a></sub>
</p>

# byte-bot

**See what your coding agents are doing — and know when they need you.**

Byte is a small, local dashboard for coding agents. It watches supported agents
without controlling them, gives you one terminal view, and can optionally send the same
status to a private Telegram chat.

<p align="center">
  <img src="docs/assets/dashboard-demo.svg" alt="Synthetic byte-bot dashboard activity demo" width="1000">
</p>

*The dashboard above uses synthetic demo data.*

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/erajtob/byte-bot/main/install.sh | sh
```

## Run

```bash
byte-bot
```

First launch is just **Set up**, **Demo**, or **Quit**. With OpenCode already running, setup is one confirmation and opens the dashboard. Projects are optional and can be added later from the TUI or with `byte-bot project add <path>`.

Already installed?

```bash
byte-bot update
```

**Beta status:** Linux-first. macOS has a foreground path but is not Beta-verified yet;
Windows is not Beta-supported yet.

## What you can see

- active supported agent sessions, grouped by project when Byte can prove the workspace;
- a short current-activity line such as reading files, editing, running a command, or thinking;
- model and usage information when the source provides it;
- permission or input blockers that need you;
- whether status is fresh or stale, and when a source could not be read.

Byte does not store or display private chain-of-thought, prompt bodies, command output,
or raw tool arguments as status.

## Telegram (optional)

<p align="center">
  <img src="docs/assets/telegram-preview.svg" alt="Synthetic byte-bot Telegram preview" width="760">
</p>

Pair Byte with one private Telegram chat to check status away from the terminal and receive
quiet notifications when an agent needs attention.

Telegram does **not** become a shell. It cannot change configured commands, start agents,
control Docker or sudo, browse the filesystem, or turn chat text into command input.

## Supported today

| Source | What Byte currently supports |
| --- | --- |
| OpenCode 1.x + 2.x | Active sessions, projects, model/usage, current activity, and permission/input waits |
| Codex CLI 0.155.1 | Passive observation of an existing `exec --json` capture |
| Structured project sources | Status and events provided by a project adapter |
| Local status commands | Exact read-only commands you configure, with timeouts |

OpenCode is not pinned to one release number. Byte supports the current 1.x Web/server
contract and the 2.x managed-service contract by checking the small read-only data
shapes it relies on. For managed V2, Byte discovers the already-running local service
from OpenCode's private same-user registration, so users do not configure a port or
copy an OpenCode password into Byte. If an admitted contract becomes incompatible,
Byte marks the source degraded instead of guessing.

## Read-only by design

byte-bot v0.1 only observes:

- Telegram cannot run arbitrary commands or control your agents;
- Byte only runs the exact local status commands you configure, with timeouts;
- there is no hosted Byte account; optional Telegram uses outbound connections only.

For the technical details, read [Security](SECURITY.md),
[How it works](docs/how-it-works.md), and [Compatibility](docs/compatibility.md).

## More

- [Install, update, and remove](docs/install.md)
- [Setup and configuration](docs/install.md#first-launch)
- [Support and troubleshooting](docs/support.md)
- [How it works](docs/how-it-works.md)
- [Contributing](CONTRIBUTING.md)

byte-bot stays project-agnostic and does not require any particular workload.

## License

[MIT](LICENSE).
