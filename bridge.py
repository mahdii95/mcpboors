"""Tiny stdio -> Streamable HTTP bridge for MCP servers. Standard library only.

Each configured MCP server runs as one long-lived child process (started on first use, restarted if it
dies). Clients POST JSON-RPC to /<token>/<name>; the bridge forwards requests to the child, matches the
answers by id and returns them as application/json. Only paths under the secret token are served; the
listener binds to 127.0.0.1 so it is reachable only through the local Cloudflare tunnel.
"""
import itertools
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CONF = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
TOKEN = CONF["token"]
PORT = int(CONF.get("port", 8787))
TIMEOUT = 150


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


class Child:
    def __init__(self, name, cmd, env):
        self.name, self.cmd, self.env = name, cmd, env
        self.proc = None
        self.lock = threading.Lock()
        self.wlock = threading.Lock()
        self.pending = {}
        self.ids = itertools.count(1)
        self.init_result = None
        self.tail = []

    def _reader(self, proc):
        for raw in proc.stdout:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            mid = msg.get("id") if isinstance(msg, dict) else None
            slot = self.pending.get(mid)
            if slot is not None and ("result" in msg or "error" in msg):
                slot["msg"] = msg
                slot["ev"].set()
        log(self.name, "child exited")

    def _stderr(self, proc):
        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                log(self.name, "stderr:", line[:300])
                self.tail = (self.tail + [line[:300]])[-5:]

    def _send(self, msg):
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        with self.wlock:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()

    def _call(self, method, params):
        iid = next(self.ids)
        slot = {"ev": threading.Event(), "msg": None}
        self.pending[iid] = slot
        try:
            self._send({"jsonrpc": "2.0", "id": iid, "method": method, "params": params})
            waited = 0
            while not slot["ev"].wait(1):
                waited += 1
                if self.proc.poll() is not None:
                    raise RuntimeError(f"{self.name} exited (code {self.proc.returncode}): " + " | ".join(self.tail[-3:]))
                if waited >= TIMEOUT:
                    raise TimeoutError(f"{self.name}: no answer to {method} in {TIMEOUT}s")
            return slot["msg"]
        finally:
            self.pending.pop(iid, None)

    def ensure(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return
            log(self.name, "starting:", " ".join(self.cmd))
            env = dict(os.environ, **self.env)
            self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, env=env, bufsize=0)
            threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()
            threading.Thread(target=self._stderr, args=(self.proc,), daemon=True).start()
            ans = self._call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                            "clientInfo": {"name": "tse-bridge", "version": "1.0"}})
            if "error" in ans:
                raise RuntimeError(f"{self.name} initialize failed: {ans['error']}")
            self.init_result = ans["result"]
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            log(self.name, "ready")

    def handle(self, msg):
        """Return the response dict for a request, or None for a notification."""
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:  # notification
            if method != "notifications/initialized":
                self.ensure()
                self._send(msg)
            return None
        self.ensure()
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": mid, "result": self.init_result}
        ans = self._call(method, msg.get("params") or {})
        out = {"jsonrpc": "2.0", "id": mid}
        if "error" in ans:
            out["error"] = ans["error"]
        else:
            out["result"] = ans.get("result")
        return out


CHILDREN = {name: Child(name, s["command"], s.get("env", {})) for name, s in CONF["servers"].items()}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _log_req(self, code):
        path = self.path.replace(TOKEN, "<token>")
        ua = (self.headers.get("User-Agent") or "")[:60]
        auth = "auth-header" if self.headers.get("Authorization") else ""
        log("REQ", self.command, path, "->", code, "|", ua, auth)

    def _child(self):
        parts = self.path.split("?")[0].strip("/").split("/")
        if len(parts) != 2 or parts[0] != TOKEN or parts[1] not in CHILDREN:
            return None
        return CHILDREN[parts[1]]

    def _reply(self, code, body=None, extra=None):
        self._log_req(code)
        data = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def do_GET(self):
        # No server-to-client stream; the spec allows 405 here.
        self._reply(405 if self._child() else 404)

    def do_HEAD(self):
        self._reply(405 if self._child() else 404)

    def do_OPTIONS(self):
        self._reply(204 if self._child() else 404, None, {"Allow": "POST, GET, DELETE, OPTIONS"})

    def do_DELETE(self):
        self._reply(200 if self._child() else 404)

    def do_POST(self):
        child = self._child()
        if child is None:
            return self._reply(404)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            msg = json.loads(self.rfile.read(n) or b"null")
        except ValueError:
            return self._reply(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
        batch = msg if isinstance(msg, list) else [msg]
        try:
            outs = [o for o in (child.handle(m) for m in batch if isinstance(m, dict)) if o is not None]
        except Exception as e:
            log(child.name, "error:", repr(e))
            first = next((m.get("id") for m in batch if isinstance(m, dict) and m.get("id") is not None), None)
            return self._reply(200, {"jsonrpc": "2.0", "id": first,
                                     "error": {"code": -32603, "message": f"Bridge error: {e}"}})
        extra = {}
        if any(isinstance(m, dict) and m.get("method") == "initialize" for m in batch):
            extra["Mcp-Session-Id"] = uuid.uuid4().hex
        if not outs:
            return self._reply(202, None, extra)
        self._reply(200, outs if isinstance(msg, list) else outs[0], extra)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        log("connection error from", client_address[0], repr(sys.exc_info()[1])[:120])


if __name__ == "__main__":
    srv = Server(("127.0.0.1", PORT), Handler)
    log(f"bridge listening on 127.0.0.1:{PORT} for", ", ".join(CHILDREN))
    srv.serve_forever()
