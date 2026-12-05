# control — a live console inside a running job

`control` opens a **two-way channel into a running Actions job** and lets an operator outside GitHub
run arbitrary commands in it and see the output immediately. It is the difference between "run the
steps that were written before the job started" and "look around in the job while it runs".

```yaml
- uses: easydev-org/easyactions/control@main
  with:
    relay-url: wss://relay.example.com/ws
    # NO token needed to be a control target. This step returns at once; the agent runs in the
    # background for the rest of the job. Add `- run: sleep 3600` after it if you want the job to wait
    # for an operator.
    max-seconds: "3600"
```

Then, from anywhere, an OPERATOR (who does need the token) drives it:

```sh
python3 control_cli.py \
  --url wss://relay.example.com/ws \
  --token "$CONTROL_RELAY_TOKEN" \
  --session <run_id>-<run_attempt>
# or one-shot:
python3 control_cli.py ... --exec "df -h" --exec "nvidia-smi"
```

## How it works, and why it is a relay

A GitHub-hosted runner has **no stable inbound address**: you cannot dial it. But it *can* dial out.
So the runner's step connects OUT to a relay and holds the WebSocket open; an operator connects to
the same relay and joins the **same session id**; the relay forwards frames between the two sockets.
That is a reverse tunnel at the application layer, and it needs nothing opened on the runner.

```
  operator ──wss──▶  relay (k8s svc, <name>.<ns>.example.com)  ◀──wss── runner (this action)
                          forwards frames between the pair
```

The relay is a small Go service (WebSocket, one runner + one operator per session, token-authenticated).
It lives in the `action-relay` deployment; the edge Caddy publishes `<svc>.<ns>.example.com` to any
Service, with `flush_interval -1` so a long-lived WebSocket survives the proxy.

## The frame protocol

The relay forwards frames **verbatim** — it never parses the payload — so the two ends own the protocol:

| direction | frame |
|---|---|
| operator → runner | `{"type":"cmd","id":"1","line":"df -h","cwd":"/optional"}` |
| runner → operator | `{"type":"out","id":"1","stdout":"...","exit":0}` |
| runner → operator | `{"type":"ready","pid":123,"cwd":"/home/runner/work/..."}` |
| runner → operator | `{"type":"bye"}` |
| relay → either | `{"type":"attached","role":"..."}`, `{"type":"state","data":{"runner":true}}` |

## Binding a service to a public subdomain (the `proxy` mode)

Besides driving a job, the same relay can **publish a service running inside the job** at a public name.
`serve_ws.py` connects OUT as a proxy runner for a name, then forwards every public request the relay
sends it to a LOCAL target:

```sh
# inside the job (or a step): bind localhost:8080 as  https://svca.relay.example.com/
python3 control/lib/serve_ws.py wss://relay.example.com/ws "$CONTROL_RELAY_TOKEN" svca http://localhost:8080
# then, from anywhere:
curl https://svca.relay.example.com/
```

The relay finds the runner by the first Host label (`svca`) and tunnels the request down that runner's
WebSocket. ONE tunnel + ONE relay carry MANY such bindings — each is just another WebSocket, so hundreds
of runners can each publish their own subdomain without their own tunnel.

(Visitor subdomains terminate TLS at the edge box's Caddy with a free Let's Encrypt `*.relay` certificate,
NOT at Cloudflare — Cloudflare's free SSL does not cover two-label names. See the `action-relay` repo.)

## Why a hand-rolled WebSocket client

A hosted runner has `python3` but not `websocket-client`, and a `pip install` is a network dependency
plus a minute for a protocol this small. The client here is ~120 lines of standard library: a masked
frame out, an unmasked frame in, ping→pong, close. No third-party imports on either end.

## The safety caps

- `max-seconds` bounds how long the console may stay open, so a forgotten session cannot hold a
  runner until the job timeout. It is enforced with `timeout`, whose TERM makes the script send `bye`.
- The relay requires the token; a missing/wrong token is a 401 and a close, so a stranger who learns
  the URL cannot hijack a session.

## Who needs the token: connect is open, operate needs the secret

The relay is built so **anyone may CONNECT, only the operator may OPERATE**:

| role | token | meaning |
|---|---|---|
| `runner` (control) | **not needed** | A job that wants to be driven. Anyone can add the action with just `relay-url`; the relay lets any job dial out, so no secret is handed around. On its own it can do nothing — it only runs what an authorised operator sends. |
| `runner` + `proxy` | **required** | Publishing a name on our public domain (`<name>.relay.example.com`) is privileged. |
| `operator` | **required** | The role that sends commands (the power to run anything in a job). No token, no operator connection. |

So an adopting repo only needs the **public relay URL**; the **secret stays with us**. Measured:

```
runner          token=false -> ACCEPTED
operator        token=false -> REJECTED
operator        token=true  -> ACCEPTED
runner+proxy    token=false -> REJECTED
runner+proxy    token=true  -> ACCEPTED
```

## Where the relay lives

`action-relay` (Go, `github.com/gorilla/websocket`) runs on the edge box (`192.0.2.1`, systemd), with
a Cloudflare tunnel for `relay.example.com` (runner side) and Caddy + a free LE `*.relay` certificate for
`<name>.relay.example.com` (visitor side). See the `action-relay` repo's `deploy/`. The operator token is
`/etc/action-relay.env` on the box and the repository secret `CONTROL_RELAY_TOKEN` wherever an operator
runs.
