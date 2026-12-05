#!/usr/bin/env python3
"""serve_ws.py - bind a LOCAL service to a relay subdomain, through an outbound WebSocket.

= WHAT IT DOES =========================================================================

It runs INSIDE a NAT'd runner (or any host with no inbound address), connects OUT to the relay as a
PROXY runner for a chosen name, and then forwards every public HTTP request the relay sends it to a
LOCAL target (e.g. http://localhost:8080). The public side sees  https://<name>.relay.<domain>/  as if
the service were on the internet.

    runner:  python3 serve_ws.py wss://relay.example.com/ws TOKEN NAME http://localhost:8080

    public:  curl https://<name>.relay.example.com/...

ONE relay + ONE tunnel carry MANY of these - the relay multiplexes by websocket, so hundreds of
runners can each bind their own subdomain without their own tunnel.

= THE FRAME (matches the relay) =========================================================

    relay -> here   {"type":"http","id":"7","method":"GET","path":"/x","headers":{...},"body":"<b64>"}
    here  -> relay  {"type":"httpresp","id":"7","status":200,"headers":{...},"body":"<b64>"}
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import sys
import traceback
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from control_ws import WS  # type: ignore  # noqa: E402


def forward(target: str, method: str, path: str, headers: dict, body: bytes):
    u = urllib.parse.urlparse(target)
    host = u.hostname
    port = u.port or (443 if u.scheme == "https" else 80)
    conn = http.client.HTTPSConnection(host, port, timeout=60) if u.scheme == "https" \
        else http.client.HTTPConnection(host, port, timeout=60)
    # the target's own base path (usually "") prepended, so the local service sees the real path
    full = (u.path.rstrip("/") if u.path and u.path != "/" else "") + path
    send = {}
    for k, v in headers.items():
        lk = k.lower()
        if lk in ("connection", "upgrade", "keep-alive", "proxy-connection", "transfer-encoding",
                  "te", "trailer", "host", "content-length"):
            continue
        send[k] = v
    send["Host"] = u.netloc
    try:
        conn.request(method, full, body=body or None, headers=send)
        r = conn.getresponse()
        data = r.read()
        rh = {}
        for k, v in r.getheaders():
            if k.lower() in ("transfer-encoding", "connection", "content-length", "keep-alive"):
                continue
            rh[k] = v
        return r.status, rh, data
    finally:
        conn.close()


def main(argv=None) -> int:
    argv = argv or sys.argv[1:]
    if len(argv) < 4:
        print("usage: serve_ws.py <wss-url> <token> <name> <local-target-url>", file=sys.stderr)
        return 2
    base_url, token, name, target = argv[0], argv[1], argv[2], argv[3]
    sep = "&" if "?" in base_url else "?"
    url = "%s%srole=runner&session=proxy-%s&proxy=%s" % (
        base_url, sep, urllib.parse.quote(name), urllib.parse.quote(name))

    import time
    backoff = 1
    while True:
        try:
            print("serve_ws: %s -> %s (via %s)" % (name, target, url), flush=True)
            ws = WS(url, token)
            print("serve_ws: bound; public at https://%s (see the relay visitor domain)" % name, flush=True)
            backoff = 1
            for opcode, payload in ws.frames():
                try:
                    msg = json.loads(payload.decode())
                except Exception:
                    continue
                if msg.get("type") != "http":
                    continue
                rid = msg.get("id", "")
                try:
                    body = base64.b64decode(msg.get("body") or "")
                    status, rh, data = forward(target, msg.get("method", "GET"),
                                               msg.get("path", "/"), msg.get("headers") or {}, body)
                    resp = {"type": "httpresp", "id": rid, "status": status, "headers": rh,
                            "body": base64.b64encode(data).decode()}
                except Exception as e:  # noqa: BLE001 - report the failure to the public caller
                    resp = {"type": "httpresp", "id": rid, "status": 502,
                            "headers": {"content-type": "text/plain"},
                            "body": base64.b64encode(("proxy error: %s" % e).encode()).decode()}
                ws.send_text(json.dumps(resp))
        except (ConnectionError, OSError) as e:
            print("serve_ws: connection ended (%s); reconnecting in %ds" % (e, backoff), flush=True)
        except Exception:
            traceback.print_exc()
        time.sleep(backoff)
        backoff = min(backoff * 2, 30)


if __name__ == "__main__":
    sys.exit(main())
