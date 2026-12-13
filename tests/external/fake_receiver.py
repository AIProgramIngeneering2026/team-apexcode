"""Управляемый локальный HTTP-получатель для внешних интеграционных тестов."""

import json
import socket
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeReceiver:
    def __init__(self):
        self._scenarios = deque()
        self._lock = threading.Lock()
        self.requests = []
        self.unique_notification_ids = set()
        self.accepted_messages = []
        self.duplicate_requests = 0
        self._server = None
        self._thread = None

    @property
    def url(self):
        if self._server is None:
            raise RuntimeError("receiver is not started")
        host, port = self._server.server_address
        return f"http://{host}:{port}/webhook"

    def enqueue(
        self, *, status=200, headers=None, body=None, delay=0, disconnect=False, garbage=False
    ):
        scenario = {
            "status": status,
            "headers": headers,
            "body": body,
            "delay": delay,
            "disconnect": disconnect,
            "garbage": garbage,
        }
        with self._lock:
            self._scenarios.append(scenario)

    def start(self):
        owner = self
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                record = {"method": self.command, "headers": dict(self.headers), "body": raw}
                with owner._lock:
                    owner.requests.append(record)
                    notification_id = self.headers.get("X-Notification-Id")
                    if notification_id:
                        if notification_id in owner.unique_notification_ids:
                            owner.duplicate_requests += 1
                        else:
                            owner.unique_notification_ids.add(notification_id)
                            owner.accepted_messages.append(record)
                    scenario = owner._scenarios.popleft() if owner._scenarios else None
                if scenario is None:
                    try:
                        payload = json.loads(raw)
                        nid = payload.get("notification_id", notification_id)
                    except Exception:
                        nid = notification_id
                    scenario = {"status": 200, "headers": {}, "body": json.dumps(
                        {"accepted": True, "notification_id": nid}).encode(),
                        "delay": 0, "disconnect": False, "garbage": False}
                if scenario["delay"]:
                    time.sleep(scenario["delay"])
                if scenario["disconnect"]:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
                if scenario["garbage"]:
                    self.connection.sendall(b"NOT-HTTP\r\n\r\n")
                    self.connection.close()
                    return
                body = scenario["body"]
                if body is None:
                    body = json.dumps(
                        {"accepted": True, "notification_id": notification_id}
                    ).encode()
                elif isinstance(body, str):
                    body = body.encode()
                self.send_response(scenario["status"])
                response_headers = {
                    "Content-Type": "application/json",
                    "X-Notification-Id": notification_id or "",
                }
                response_headers.update(scenario["headers"] or {})
                response_headers["Content-Length"] = str(len(body))
                for key, value in response_headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *_args):
                pass
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join(timeout=2)
            self._server = self._thread = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *_args):
        self.stop()
