# control — a live console inside a running job

`control` opens a **two-way channel into a running Actions job** and lets an operator outside GitHub
run arbitrary commands in it and see the output immediately. It is the difference between "run the
steps that were written before the job started" and "look around in the job while it runs".

## Using it

The workflow must be **manual** (`workflow_dispatch`) and must declare a **required `name` input**: the
action reads that input and refuses to run on any other event, or with an empty name. So a schedule or
push can never open a console, and a dispatch cannot forget the name.

```yaml
on:
  workflow_dispatch:
    inputs:
      name: { description: "console name the operator joins", required: true }

# ...
- uses: easydev-org/easyactions/control@main
  with:
    relay-url: ${{ secrets.CONTROL_RELAY_URL }}   # the cftunnel address you were given (a secret)
    max-seconds: "3600"
```

Do **not** pass `name:` in `with:` - it is taken from the dispatch input, so a person must type it each
time. This step **returns at once**: it starts a small agent in the background that stays connected for
the rest of the job, while your own steps keep running. Add `- run: sleep 3600` after it if you want the
job to wait for the operator.

- **A name is owned by the first agent that claims it.** A different agent claiming it **fails the step
  and stops the job** - a taken name never silently runs with no console. The same agent reconnecting
  keeps it.
- **Stop early**: dispatch the same workflow and call the action with `stop: "true"`.

## Binding a service to a public name (optional)

The same channel can publish a service running inside the job at a public hostname. You are given the
base (the same cftunnel address's host family); ask the operator for a name.

```sh
# inside the job: bind localhost:8080 under a name you were assigned
python3 control/lib/serve_ws.py "$CONTROL_RELAY_URL" "$CONTROL_RELAY_TOKEN" <name> http://localhost:8080
```

## The runner-side action takes NO secret

The `control` **action** runs on the side that is *driven*, so it must never hold a token: whoever runs
that workflow could otherwise extract it and act as an operator. The action has **no token input** and
connects to the relay unauthenticated (the relay admits a runner without one). A job only needs the
**address** and a **name**.

| | token |
|---|---|
| the `control` **action** (runner side) | **never** - it has no token input at all |
| the **operator** CLI (`control_cli.py`) | required - it sends the commands |
| `serve_ws.py` (proxy binder) | required - publishing a public name is privileged |

So an adopting repository needs only the **cftunnel address** (a secret) and a **name**; the operator
token never leaves the operator.


## Requirements and design

Runs on a stock GitHub-hosted runner with `python3`; a control step returns at once and its agent lives
for the rest of the job. The transport, hosting and edge details are not part of this action - they live
with whoever runs the relay.
