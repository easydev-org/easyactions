#!/usr/bin/env python3
"""control_ws.py - the RUNNER side of the action-relay: connect out, execute, stream back.

= WHAT THIS IS =========================================================================

A GitHub Actions runner usually cannot be reached from outside (no stable inbound address), but it
CAN make an outbound connection. This script dials the relay's WebSocket as the `runner`, then runs a
loop: receive a `cmd` frame, execute the line in the job's working directory, and send an `out` frame
with the captured stdout+stderr and the exit code. An operator on the other side of the relay drives
it. That is what makes a live console possible through a workflow that was not written in advance.

= WHY A HAND-ROLLED WEBSOCKET CLIENT ===================================================

A hosted runner has python3 but not `websocket-client`, and `pip install` at step start is a network
dependency and a minute of time for a protocol this small. RFC 6455 CLIENT framing is a handful of
bytes: a masked frame out, an unmasked frame in, plus ping/pong and close. So this speaks it directly
with the standard library only.

= THE FRAME PROTOCOL (agreed with the relay and the operator) ==========================

  operator -> runner   {"type":"cmd","id":"<n>","line":"<shell line>","cwd":"<optional>"}
  runner -> operator   {"type":"out","id":"<n>","stdout":"...","exit":<code>}
  runner -> operator   {"type":"ready","pid":<n>}          once, on connect
  either -> either     {"type":"ping"} / the ws-level ping is answered by the pong below

  There is NO `bye`/`stop`/`shutdown` frame: the channel is long-lived, and leaving it is just closing
  the socket. Ending the console is not a request to the other side - it is the connection ending.

The relay forwards frames verbatim and does not parse them, so this protocol can grow.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import select
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse

# ---- a minimal RFC 6455 client -------------------------------------------------------------

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WS:
    def __init__(self, url: str, token: str):
        u = urllib.parse.urlparse(url)
        secure = u.scheme == "wss"
        host = u.hostname
        port = u.port or (443 if secure else 80)
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        raw = socket.create_connection((host, port), timeout=30)
        if secure:
            ctx = ssl.create_default_context()
            raw = ctx.wrap_socket(raw, server_hostname=host)
        self.sock = raw
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            "GET %s HTTP/1.1\r\n"
            "Host: %s\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n" % (path, host, key)
        )
        # ONLY SEND THE AUTH HEADER WHEN THERE IS A TOKEN. A CONTROL runner connects WITHOUT one (the
        # relay lets any job dial out so we can drive it; the token is required only of an OPERATOR or a
        # proxy binder). An empty "Bearer " header is noise; omit it.
        if token:
            req += "Authorization: Bearer %s\r\n" % token
        req += "\r\n"
        self.sock.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("relay closed during handshake")
            resp += chunk
        head = resp.split(b"\r\n\r\n", 1)[0].decode(errors="replace")
        if " 101 " not in head.split("\r\n")[0]:
            raise RuntimeError("websocket handshake failed: %s" % head.split("\r\n")[0])
        self._buf = resp.split(b"\r\n\r\n", 1)[1]
        self.send_lock = threading.Lock()
        # THE HANDSHAKE HAS A TIMEOUT; THE SESSION DOES NOT. `create_connection(..., timeout=30)` also
        # applied to every later recv, so an idle runner (no operator yet) raised 'read timed out' 30 s
        # after attaching and the console died. A long-lived channel must block until a frame arrives or
        # the peer closes, so the timeout is cleared once the handshake is done.
        self.sock.settimeout(None)

    # send one text frame, masked (client requirement)
    def send_text(self, text: str) -> None:
        data = text.encode()
        header = bytearray()
        header.append(0x81)  # FIN + text
        n = len(data)
        mask = os.urandom(4)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", n)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        with self.send_lock:
            self.sock.sendall(bytes(header) + masked)

    def send_pong(self, payload: bytes) -> None:
        header = bytearray([0x8A])  # FIN + pong
        n = len(payload)
        header.append(0x80 | n)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self.send_lock:
            self.sock.sendall(bytes(header) + masked)

    def close(self) -> None:
        try:
            with self.send_lock:
                self.sock.sendall(bytes([0x88, 0x80]) + os.urandom(4))
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("relay closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    # generator of (opcode, payload)
    def frames(self):
        while True:
            b0, b1 = self._read_exact(2)
            opcode = b0 & 0x0F
            fin = b0 & 0x80
            masked = b1 & 0x80
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            if masked:
                m = self._read_exact(4)
                payload = self._read_exact(length)
                payload = bytes(x ^ m[i % 4] for i, x in enumerate(payload))
            else:
                payload = self._read_exact(length)
            # a fragmented message is rare from the relay; treat FIN-less continuation simply
            if opcode == 0x9:  # ping
                self.send_pong(payload)
                continue
            if opcode == 0x8:  # close
                raise ConnectionError("relay closed the socket")
            if opcode in (0x1, 0x2, 0x0):
                yield opcode, payload


# ---- the command loop ---------------------------------------------------------------------

def run_line(line: str, cwd: str | None) -> tuple[str, int]:
    """Execute one line through the platform shell, capture combined output, return (text, code)."""
    try:
        proc = subprocess.run(
            line, shell=True, cwd=cwd or None,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=None,
        )
        return proc.stdout.decode(errors="replace"), proc.returncode
    except Exception as e:  # noqa: BLE001 - the operator must see why it died
        return "control: %s" % e, 127


def main(argv=None) -> int:
    argv = argv or sys.argv[1:]
    if len(argv) < 1:
        print("usage: control_ws.py <wss-url>   (session from $CONTROL_SESSION; this is the RUNNER side "
              "and never uses a token)", file=sys.stderr)
        return 2
    base_url = argv[0]
    # THE RUNNER SIDE NEVER USES A TOKEN. This script is the side that is DRIVEN, so it must not hold the
    # operator secret (someone we drive could extract it). The relay admits a runner without a token; an
    # operator CLI has its own token flag. A token argument here is ignored on purpose.
    token = ""
    session = os.environ.get("CONTROL_SESSION", "")
    # THE INSTANCE ID. It identifies THIS agent process across reconnects, so the relay lets the same
    # agent reclaim its own name but refuses a DIFFERENT agent claiming that name. It is stable for the
    # life of this process and unique per job-agent (the action sets it once per step).
    inst = os.environ.get("CONTROL_INST", "")
    role = "runner"
    sep = "&" if "?" in base_url else "?"
    url = "%s%srole=%s&session=%s&inst=%s" % (
        base_url, sep, role, urllib.parse.quote(session), urllib.parse.quote(inst))

    # RECONNECT FOREVER. The channel is the whole point, and the far end may drop an
    # idle socket; the runner side must come back rather than leave the job with no console. Each
    # reconnect re-joins the same session with the SAME inst, which the relay pairs with the operator
    # again and recognises as this agent (not a stranger stealing the name).
    backoff = 1
    while True:
        try:
            print("control: connecting to %s (session %s)" % (url, session), flush=True)
            ws = WS(url, token)
            ws.send_text(json.dumps({"type": "ready", "pid": os.getpid(), "cwd": os.getcwd()}))
            backoff = 1
            refused = _serve(ws)
            if refused:
                # THE NAME IS TAKEN. Do NOT reconnect - a different agent owns this name, and retrying
                # would only fight it. Exit non-zero so the step (and the job) stops here.
                print("control: REFUSED: %s" % refused, flush=True)
                return 3
        except (ConnectionError, OSError) as e:
            print("control: connection ended (%s); reconnecting in %ds" % (e, backoff), flush=True)
        except Exception:
            traceback.print_exc()
        time.sleep(backoff)
        backoff = min(backoff * 2, 30)


def _serve(ws):
    """Read command frames and execute them on one connection, until it closes.

    THE RELAY DECIDES whether this agent OWNS its name; the runner does not assume it. So 'attached' is
    printed only WHEN THE RELAY SAYS SO (the `attached` frame), never on the bare TCP connect - otherwise
    a refused agent would print 'attached' first and the action's gate would wrongly pass it. Returns a
    non-empty reason if the relay REFUSED (the name belongs to another agent).
    """
    try:
        for opcode, payload in ws.frames():
            try:
                msg = json.loads(payload.decode())
            except Exception:
                ws.send_text(json.dumps({"type": "out", "id": "", "stdout": "bad frame", "exit": 1}))
                continue
            t = msg.get("type")
            if t == "refused":
                return (msg.get("data") or {}).get("reason", "name already owned")
            if t == "attached":
                # THE RELAY ACCEPTED US AS THE OWNER OF THE NAME. This is the line the action's gate
                # waits for, so it must come only after this frame.
                print("control: attached; waiting for commands", flush=True)
                continue
            if t == "cmd":
                cid = msg.get("id", "")
                line = msg.get("line", "")
                cwd = msg.get("cwd") or None
                print("control: RUN [%s] %s" % (cid, line), flush=True)
                out, code = run_line(line, cwd)
                if len(out) > 2_000_000:
                    out = out[:2_000_000] + "\n...[truncated by control_ws]"
                ws.send_text(json.dumps({"type": "out", "id": cid, "stdout": out, "exit": code}))
                print("control: DONE [%s] exit=%d (%d bytes)" % (cid, code, len(out)), flush=True)
            elif t == "ping":
                ws.send_text(json.dumps({"type": "pong"}))
        return ""
    finally:
        # CLOSE ONLY. There is no `bye` frame: nothing parses one (the relay forwards verbatim, the
        # operator does not read it), and the agent has no "stop" semantics to announce. Closing the
        # socket is the whole of "this connection ended"; the reconnect loop in main() handles a drop.
        ws.close()


if __name__ == "__main__":
    sys.exit(main())
