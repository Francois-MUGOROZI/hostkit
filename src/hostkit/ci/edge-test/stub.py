"""Stand-in for every upstream nginx proxies to, and the client that probes nginx.

Runs inside the test container (Python standard library only):
  stub.py serve <port>...          answer any request with a JSON echo of what arrived
  stub.py probe <plan.json>        send every probe to nginx, print one line per probe
"""
import hashlib
import http.client
import json
import socket
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Request headers worth recording: what nginx tells the app about the client.
SEEN = ("host", "x-real-ip", "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host",
        "x-forwarded-port", "x-original-uri", "x-request-id", "connection", "upgrade")


class Echo(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _answer(self):
        n = int(self.headers.get("content-length") or 0)
        if n:
            self.rfile.read(n)
        seen = {h: self.headers.get(h) for h in SEEN if self.headers.get(h) is not None}
        if "x-request-id" in seen:
            seen["x-request-id"] = "<set>"
        body = json.dumps({"stub": f"{socket.gethostname()}:{self.server.server_port}",
                           "method": self.command, "path": self.path, "seen": seen}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        # nginx is expected to hide these two from the browser.
        self.send_header("X-Powered-By", "stub")
        self.send_header("Server", "stub")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = do_TRACE = _answer

    def log_message(self, *args):
        pass


def serve(ports):
    for p in ports[1:]:
        threading.Thread(target=ThreadingHTTPServer(("", int(p)), Echo).serve_forever, daemon=True).start()
    ThreadingHTTPServer(("", int(ports[0])), Echo).serve_forever()


class SNIConnection(http.client.HTTPSConnection):
    """HTTPS to the target, presenting `sni` (the site's name) in the handshake;
    the certificate is not verified (stand-ins in tests)."""

    def __init__(self, target, port, sni, **kw):
        super().__init__(target, port, context=ssl._create_unverified_context(), **kw)
        self.sni = sni

    def connect(self):
        http.client.HTTPConnection.connect(self)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.sni)


# Long policy headers are printed as a short id; the full values follow the probes.
LONG = ("content-security-policy", "content-security-policy-report-only", "permissions-policy")


def probe(plan_file):
    plan = json.load(open(plan_file))
    policies = {}

    def short(k, v):
        if k not in LONG:
            return f"{k}={v!r}"
        ref = "#" + hashlib.sha256(v.encode()).hexdigest()[:8]
        policies[ref] = (k, v)
        return f"{k}={ref}"

    for p in plan["probes"]:
        port = p.get("port", plan["port"])
        conn = (SNIConnection(plan["target"], port, p["host"], timeout=10) if p.get("tls")
                else http.client.HTTPConnection(plan["target"], port, timeout=10))
        headers = {"Host": p["host"], **plan.get("headers", {}), **p.get("headers", {})}
        body = p.get("body")
        try:
            conn.request(p["method"], p["path"], body=body, headers=headers)
            r = conn.getresponse()
            raw = r.read()
            hdrs = sorted((k.lower(), "<set>" if k.lower() in ("etag", "last-modified") else v)
                          for k, v in r.getheaders() if k.lower() not in ("date", "content-length"))
            line = f"{r.status} " + " ".join(short(k, v) for k, v in hdrs)
            if r.getheader("content-type") == "application/json":
                try:
                    echo = json.loads(raw)
                    if "stub" in echo:
                        up = f"{echo['stub'].split(':')[-1]} {echo['method']} {echo['path']} " + \
                             " ".join(f"{k}={v!r}" for k, v in sorted(echo["seen"].items()))
                        line += f" || upstream port={up}"
                except ValueError:
                    pass
            elif raw:
                line += f" || body={raw[:60]!r}"
        except (http.client.RemoteDisconnected, ConnectionResetError):
            line = "closed"
        except OSError as e:
            line = f"error {e.__class__.__name__}"
        finally:
            conn.close()
        print(f"{p['host']} {p['method']} {p['path']}{' ' + p['label'] if p.get('label') else ''} -> {line}", flush=True)
    if plan.get("policies", True):
        print("## policies")
        for ref, (k, v) in sorted(policies.items()):
            print(f"{ref} {k}: {v}")


if __name__ == "__main__":
    {"serve": lambda: serve(sys.argv[2:]), "probe": lambda: probe(sys.argv[2])}[sys.argv[1]]()
