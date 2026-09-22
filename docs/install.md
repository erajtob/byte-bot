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

The first screen lets you try the demo or start guided setup.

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

The first-launch screen offers local setup, a synthetic demo, a short explanation of
what Byte can see, and the cached dashboard. Local setup previews what will be observed
before saving it. Discovery can suggest candidates, but it does not start agents or
automatically enroll them.

For scripts or users who prefer explicit commands, `byte-bot setup` goes
straight to the same local setup.

For a hand-written starting point, see
[examples/project-config.json](../examples/project-config.json). Paths in that file
are placeholders and must be replaced with your own absolute paths.

## Run and check status

Start the foreground collector:

~~~bash
byte-bot run
~~~

In another terminal:

~~~bash
byte-bot status
byte-bot live
~~~

The live command uses an alternate-screen terminal view. Press Ctrl-C to leave it.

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
