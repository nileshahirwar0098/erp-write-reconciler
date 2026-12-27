"""A proxy that stands between the reconciler and the ERP and breaks write requests on purpose.

Reads pass through. Each write request takes the next fault from the plan:

    None                 pass it through
    "drop_request"       close the connection; the ERP never sees the request
    "drop_answer"        let the ERP run it, then close the connection without answering
    "gateway_502"        let the ERP run it, then answer 502 as a gateway would
    ("slow_answer", s)   let the ERP run it now, answer s seconds later
    ("late", s)          hold the request s seconds, then let the ERP run it
    ("first", callable)  call something first (another user's edit, say), then pass it through

The proxy keeps a record of what it did with every write. The trials use that record, and their
own reads of the ERP, as the truth the reconciler's labels are checked against.
"""

from __future__ import annotations

import http.client
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOP = {
    "connection",
    "keep-alive",
    "transfer-encoding",
    "te",
    "upgrade",
    "proxy-authorization",
    "proxy-authenticate",
}


class FaultProxy:
    def __init__(self, upstream: str):
        target = urllib.parse.urlsplit(upstream)
        self.host, self.port = target.hostname, target.port or 80
        self.faults: list = []
        self.record: list[dict] = []
        self.reads_to_drop = 0
        self._lock = threading.Lock()
        self._busy = 0
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                proxy._read(self)

            def do_POST(self):
                proxy._write(self)

            do_PUT = do_DELETE = do_POST

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def plan(self, *faults) -> None:
        """Faults for the next write requests, in order."""
        with self._lock:
            self.faults = list(faults)

    def quiet(self, timeout: float = 60.0) -> bool:
        """Wait until no request is being held."""
        end = time.time() + timeout
        while time.time() < end:
            with self._lock:
                if self._busy == 0:
                    return True
            time.sleep(0.05)
        return False

    # Inside the handler threads

    def _forward(self, h: BaseHTTPRequestHandler, body: bytes | None) -> tuple[int, list, bytes]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=180)
        try:
            headers = {k: v for k, v in h.headers.items() if k.lower() not in HOP and k.lower() != "host"}
            headers["Host"] = f"{self.host}:{self.port}"
            conn.request(h.command, h.path, body=body, headers=headers)
            answer = conn.getresponse()
            return answer.status, answer.getheaders(), answer.read()
        finally:
            conn.close()

    @staticmethod
    def _reply(h: BaseHTTPRequestHandler, status: int, headers: list, body: bytes) -> None:
        try:
            h.send_response(status)
            for k, v in headers:
                if k.lower() not in HOP and k.lower() != "content-length":
                    h.send_header(k, v)
            h.send_header("Content-Length", str(len(body)))
            h.send_header("Connection", "close")
            h.end_headers()
            h.wfile.write(body)
        except OSError:
            pass  # the caller gave up and closed its end
        h.close_connection = True

    @staticmethod
    def _hang_up(h: BaseHTTPRequestHandler) -> None:
        h.close_connection = True
        try:
            h.connection.close()
        except OSError:
            pass

    def _read(self, h: BaseHTTPRequestHandler) -> None:
        with self._lock:
            drop = self.reads_to_drop > 0
            if drop:
                self.reads_to_drop -= 1
        if drop:
            return self._hang_up(h)
        try:
            self._reply(h, *self._forward(h, None))
        except OSError:
            self._reply(h, 502, [("Content-Type", "text/html")], b"<html>502 Bad Gateway</html>")

    def _write(self, h: BaseHTTPRequestHandler) -> None:
        length = int(h.headers.get("Content-Length") or 0)
        body = h.rfile.read(length) if length else None
        with self._lock:
            fault = self.faults.pop(0) if self.faults else None
            entry = {
                "n": len(self.record) + 1,
                "method": h.command,
                "path": urllib.parse.unquote(h.path),
                "fault": fault[0] if isinstance(fault, tuple) else fault,
                "forwarded": False,
                "status": None,
                "at": time.time(),
            }
            self.record.append(entry)
            self._busy += 1
        try:
            self._do(h, body, fault, entry)
        finally:
            with self._lock:
                self._busy -= 1

    def _do(self, h, body, fault, entry) -> None:
        kind = fault[0] if isinstance(fault, tuple) else fault
        if kind == "drop_request":
            return self._hang_up(h)
        if kind == "late":
            time.sleep(fault[1])
        if kind == "first":
            fault[1]()
        try:
            status, headers, answer = self._forward(h, body)
        except OSError as e:
            entry["error"] = f"{type(e).__name__}: {e}"
            return self._reply(h, 502, [("Content-Type", "text/html")], b"<html>502 Bad Gateway</html>")
        entry["forwarded"], entry["status"], entry["done"] = True, status, time.time()
        if kind == "drop_answer":
            return self._hang_up(h)
        if kind == "gateway_502":
            return self._reply(h, 502, [("Content-Type", "text/html")], b"<html>502 Bad Gateway</html>")
        if kind == "slow_answer":
            time.sleep(fault[1])
        self._reply(h, status, headers, answer)
