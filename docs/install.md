# Install byte-bot

## Install

Paste one command:

~~~bash
curl -fsSL https://raw.githubusercontent.com/erajtob/byte-bot/main/install.sh | sh
~~~

When it finishes, the installer prints exactly how to start Byte. On most systems:

~~~bash
byte-bot
~~~

The first screen is just **Set up**, **Demo**, or **Quit**.

## Update

~~~bash
byte-bot update
~~~

Byte updates itself from the official Python package index. If its Linux user service
is running, Byte stops it for the update and starts it again afterward.

Byte installs for your user account only. It does not use sudo or change your shell
startup files. If `uv` is not already installed, the installer verifies and installs
the pinned `uv` bootstrap first.

## Source install

If you prefer to run from source:

~~~bash
git clone https://github.com/erajtob/byte-bot.git
cd byte-bot
uv sync --frozen
~~~

In a source checkout, run the commands below as `uv run byte-bot ...`.

## First launch

Run Byte with no arguments:

~~~bash
byte-bot
~~~

First launch is intentionally small:

~~~text
[Enter] Set up
d       Demo
q       Quit
~~~

With a supported local agent such as OpenCode present, **Set up** shows what Byte found
and asks for one `Y/n` confirmation. Byte then configures local read-only monitoring,
starts its own Linux/WSL user service, and opens the dashboard. It never asks for an
OpenCode port or password.

Projects are optional organization, not a setup requirement. Add one later from the
dashboard with **Add project**, or from the shell:

~~~bash
byte-bot project add .
byte-bot project add ~/src/my-project
~~~

The shell provides normal path tab-completion. The dashboard uses a directory picker,
so project paths are never typed into an onboarding prompt. The large **Add project**
button appears only before the first configured project; the `a` shortcut remains
available afterwards.

After setup, plain `byte-bot` opens the dashboard directly. Press `q` or `Ctrl+C` to
quit. The dashboard shows whether Telegram is configured; press `t` to start the same
private hidden-token pairing flow without leaving Byte.

### OpenCode 1.x and 2.x

Byte observes an already-running OpenCode service; it never starts or reconfigures
OpenCode.

For OpenCode 2.x, start its normal managed background service however you normally do:

~~~bash
opencode service start
~~~

Run `byte-bot` and choose **Set up**. Byte reads OpenCode's existing private same-user
service registration, so there is no Byte port/password prompt and the managed service
may use whichever loopback port OpenCode registered.

For OpenCode 1.x, keep Web or the headless server on the documented compatibility
endpoint:

~~~bash
opencode web --hostname 127.0.0.1 --port 49375
# or: opencode serve --hostname 127.0.0.1 --port 49375
~~~

Existing configs with an explicit numeric-loopback `base_url` continue to work.
Advanced/custom explicit endpoints can still be configured by hand.

For a hand-written starting point, see
[examples/project-config.json](../examples/project-config.json). Paths in that file
are placeholders and must be replaced with your own absolute paths.

## Run and check status

After setup:

~~~bash
byte-bot
~~~

opens the dashboard. On Linux/WSL, setup also installs and starts Byte's user service,
so a separate foreground collector is not required.

Plain-text status remains available:

~~~bash
byte-bot status
byte-bot live
~~~

`byte-bot run` remains useful for foreground debugging. The live command uses an
alternate-screen terminal view; press Ctrl-C to leave it.

## Optional: Telegram

Create a personal bot through Telegram's official BotFather, then run:

~~~bash
byte-bot setup --telegram
~~~

Enter the bot token only at the hidden local prompt. The setup flow validates the
bot, pairs one private chat/user, previews the fields that may be disclosed, and asks
for local confirmation before enabling the transport.

Supported chat commands read cached observations only:

/status, /projects, /agents, /checks, /blockers, /events, /log, /help

They cannot turn Telegram text into shell commands or agent actions.

## Optional: Linux user service

On a Linux system with a functioning user systemd manager:

~~~bash
byte-bot service install
byte-bot service start
byte-bot service status
~~~

The service is user-scoped and does not require sudo. Persistence after logout still
depends on your user-manager policy; byte-bot does not silently change linger
settings.

## Diagnostics

~~~bash
byte-bot doctor
~~~

doctor is read-only. doctor --network additionally checks configured Telegram
connectivity.

## Remove

If a user service is installed:

~~~bash
byte-bot service stop
byte-bot service remove
~~~

Stop foreground runs with Ctrl-C, then uninstall Byte:

~~~bash
curl -fsSL https://raw.githubusercontent.com/erajtob/byte-bot/main/install.sh \
  | sh -s -- uninstall
~~~

Removing Byte keeps your config, Telegram pairing data, and cached state. Service
removal also preserves them. Inspect the paths reported by doctor and remove only the
byte-bot-owned files you deliberately want to reset. Never use blanket deletion
commands against monitored project directories.
