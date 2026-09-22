# How byte-bot works

byte-bot has a small observation pipeline:

~~~text
projects + configured sources
            |
            v
        adapters
            |
            v
   normalized snapshot
      /           \
 terminal       notification policy
                    |
                    v
               Telegram
~~~

## Projects are configuration

A project is an organizational label plus optional configured roots and observation
sources. byte-bot does not require a project to import a library, run a server,
or adopt a byte-bot framework.

Machine/user-level native sources may observe sessions from several unrelated
workspaces at once. When a source provides verified workspace evidence, byte-bot
matches it to configured project roots deterministically. Sessions that do not match
remain visible locally under `Other / unassigned` instead of being forced into the
source's configured project. That local synthetic group is never added to Telegram
project allowlists automatically.

One instance can watch unrelated projects.

## Adapters only observe

Adapters turn bounded source evidence into a normalized status model. Built-in paths
include versioned structured files, exact configured command output, and narrowly
reviewed native agent observations.

An adapter does not receive authority to launch an agent, send prompts, approve work,
or mutate a repository.

## Status is cached

Collection happens locally. Terminal views and Telegram commands consume the cached
projection instead of running source commands on demand.

That separation keeps a remote status query from turning into execution authority and
makes stale/failed sources visible as health information.

## Telegram is a transport

Telegram is optional. Pairing binds a private chat and sender identity. Messages are
parsed as a small command vocabulary for cached read-only views.

The transport has no arbitrary shell, filesystem, GitHub, Docker, sudo,
infrastructure, or agent-execution capability.

## Future actions are separate

A future approval/action feature would need its own typed request IDs, allowed
choices, authentication, audit trail, lifecycle, and replay protection. It is not
implemented as arbitrary Telegram command execution.
