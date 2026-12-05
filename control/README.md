# control — run the ghactrl agent inside a job

`control` runs **ghactrl-agent** in this job: it connects OUT to a `ghactrl-server`, adopts the job's
registered git identity, serves a live control console to an operator, and can publish a local service
under `<jobname>.<visitor domain>`. The step returns at once; the agent runs for the rest of the job.

## Using it

The workflow must be **manual** and must declare three dispatch inputs — a `ghactrl-cli dispatch`
fills them (it mints the secret from the server first):

```yaml
on:
  workflow_dispatch:
    inputs:
      jobname: { required: true, type: string }  # console name + subdomain
      secret:  { required: true, type: string }  # one-time secret, ~10 min, single use
      server:  { required: true, type: string }  # wss://<relay>/ws

# ...
- uses: easydev-org/easyactions/control@main
  with:
    release: v0.0.1                 # the ghactrl release to take the agent binary from
    proxy-target: ""                # optional: http://localhost:8080 to publish
```

Do **not** pass `jobname/secret/server` through `with:` — the action reads them from the DISPATCH
INPUTS, so a push or schedule can never start a console and the secret cannot be hardcoded. The action
refuses any non-dispatch event, or an empty jobname/secret/server.

The step returns immediately; add `- run: sleep 3600` after it if you want the job to stay open while
the operator works (otherwise the job ends and the agent stops).

## Driving it (operator)

The operator uses `ghactrl-cli` (in the `ghactrl` repo), holding the server's operator key — **not** the
one-time secret:

```sh
ghactrl-cli dispatch --target myrepo --job myjob --user agent-A   # mints secret + dispatches
ghactrl-cli operator --job myjob --exec "df -h"                   # run a command
ghactrl-cli operator --job myjob --setproxy http://localhost:8080 # publish / re-point the service
```

## Why the agent binary is downloaded, not Python

`ghactrl-agent` is one static Go binary per platform. The action picks
`ghactrl-agent-<os>-<arch>` from the ghactrl release for `$RUNNER_OS/$RUNNER_ARCH`, so the SAME action
runs on Linux, macOS and Windows runners. The only platform difference is the shell the agent uses to
run an operator's line; everything else (WebSocket, git identity, HTTP forwarding) is identical.

## What this repo does NOT provide

The **server** (`ghactrl-server`), the **operator CLI** (`ghactrl-cli`), and the deployment tooling all
live in the `ghactrl` repo. This repo is only the runner-side action that downloads and runs the agent.
