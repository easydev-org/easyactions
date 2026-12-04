#!/usr/bin/env python3
"""control_cli.py - the OPERATOR side of the action-relay: drive a running job from outside GitHub.

= WHAT IT DOES =========================================================================

It joins the same relay session the `control` action's runner side joined, and gives you a prompt:
type a shell line, it is executed INSIDE the job, and its output is printed as it streams back. This
is the "live console" the action was built for: instead of only running steps that were written
before the job started, a person can look around, inspect a failure, or run a fix-up command, all
while the job is still running.

= THE SESSION ===========================================================================

The runner side uses `<github.run_id>-<github.run_attempt>` by default. Find that in the run's URL
(`.../actions/runs/<run_id>`) and the attempt from the re-run count. Pass it with --session.

= USAGE ================================================================================

  control_cli.py --url wss://action-relay.develop.example.com/ws --token "$TOK" --session 123-1
  control_cli.py ... --exec "df -h; nproc"        # run one line, print, exit
  control_cli.py ... --exec "df -h" --exec "id"   # several, in order

Interactive mode reads lines from stdin until EOF or `:quit`. A line beginning with `:` is a local
command (not sent): `:quit`, `:help`. Any other line is sent to the runner.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

# Reuse the exact WebSocket client the runner side uses, so there is one implementation of the wire.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "control", "lib"))
try:
    from control_ws import WS  # type: ignore
except Exception:  # when run from a flat checkout
    from control_ws import WS  # type: ignore


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True, help="wss://<relay>/ws")
    ap.add_argument("--token", required=True)
    ap.add_argument("--session", required=True, help="the run's session id (run_id-run_attempt)")
    ap.add_argument("--exec", action="append", default=[], dest="lines",
                    help="a line to run, in order; omit for interactive")
    a = ap.parse_args(argv)

    url = "%s%srole=operator&session=%s" % (a.url, "&" if "?" in a.url else "?", a.session)
    ws = WS(url, a.token)
    cid = 0
    pending = 0

    def send(line: str) -> None:
        nonlocal cid, pending
        cid += 1
        pending += 1
        ws.send_text(json.dumps({"type": "cmd", "id": str(cid), "line": line}))
        print("\033[36m$ %s\033[0m" % line, flush=True)

    def pump(until_idle: bool) -> None:
        """Read frames and print results; when until_idle, return once all sent commands answered."""
        nonlocal pending
        for opcode, payload in ws.frames():
            try:
                msg = json.loads(payload.decode())
            except Exception:
                continue
            t = msg.get("type")
            if t == "out":
                sys.stdout.write(msg.get("stdout", ""))
                code = msg.get("exit", 0)
                print("\033[90m[exit %s]\033[0m" % code, flush=True)
                pending -= 1
                if until_idle and pending <= 0:
                    return
            elif t == "state":
                print("\033[90m[runner %s]\033[0m" % ("connected" if msg.get("data", {}).get("runner")
                                                      else "NOT connected"), flush=True)
            elif t == "ready":
                print("\033[90m[runner ready pid=%s cwd=%s]\033[0m"
                      % (msg.get("pid"), msg.get("cwd")), flush=True)
            elif t == "bye":
                print("\033[90m[runner left]\033[0m", flush=True)
                return
            elif t == "attached":
                print("\033[90m[attached as operator]\033[0m", flush=True)

    try:
        if a.lines:
            for line in a.lines:
                send(line)
            pump(until_idle=True)
            return 0
        # interactive: a reader thread is overkill; we alternate send/pump per line
        print("control: session %s - type a shell line, :quit to leave" % a.session, flush=True)
        for line in sys.stdin:
            line = line.rstrip("\n")
            if not line:
                continue
            if line in (":quit", ":q"):
                break
            if line == ":help":
                print("  type a shell line and Enter to run it in the job; :quit to leave", flush=True)
                continue
            send(line)
            pump(until_idle=True)
        return 0
    finally:
        try:
            ws.send_text(json.dumps({"type": "bye"}))
        except Exception:
            pass
        ws.close()


if __name__ == "__main__":
    sys.exit(main())
