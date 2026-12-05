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
- **No stop verb**: the console is long-lived. The agent runs until the job ends (or `max-seconds`); ending the connection is not a request to the other side.

## What this repo provides, and what it does not

This repository is the **runner side only**: the `control` action, which connects a job to the relay and
runs the commands it is sent. It has **no token input** and connects unauthenticated - whoever runs that
workflow could otherwise extract a token and act as the operator.

The tools that **operate** the relay - the operator CLI that sends commands, and the proxy binder that
publishes a job's service under a public name - are not here. They require the token and live with
whoever runs the relay, because holding them is holding control.

## Requirements and design

Runs on a stock GitHub-hosted runner with `python3`; a control step returns at once and its agent lives
for the rest of the job. The transport, hosting and edge details are not part of this action - they live
with whoever runs the relay.
