"""Tiny stdlib HTTP receiver used by the Compose demo."""

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = self.rfile.read(length)
        if self.path == "/slow":
            time.sleep(6)
        if self.path == "/error503":
            self.send_response(503)
            self.end_headers()
            return
        if self.path == "/bad":
            body = b"not-json"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        try:
            notification_id = json.loads(payload).get("notification_id")
        except (ValueError, AttributeError):
            notification_id = None
        if self.path not in ("/", "/ok", "/slow") or not notification_id:
            self.send_response(400)
            self.end_headers()
            return
        body = json.dumps(
            {"accepted": True, "notification_id": notification_id}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Notification-Id", notification_id)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format, *_args):
        return


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
