import argparse
import base64
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from uuid import uuid4

LEASE_SECONDS = 12
MANDELBROT_SIZE = 2400
MANDELBROT_ROWS = 40
MANDELBROT_ITERATIONS = 20
MANDELBROT_EPSILON = 0.001
MANDELBROT_REQUEST_LIMIT = 1_048_576
PANEL = Path(__file__).with_name("panel.html")


class Scheduler:
    def __init__(self):
        self.lock = Lock()
        self.blocks = []
        self.workers = {}
        self.requeues = 0
        self.started_at = None
        self.completed_at = None

    def expire(self, now):
        for block in self.blocks:
            if block["state"] == "running" and block["expires"] <= now:
                block.update(state="waiting", worker=None, ticket=None)
                self.requeues += 1

    def start(self):
        if any(block["state"] != "done" for block in self.blocks):
            return {"started": False}
        starts = range(1, MANDELBROT_SIZE + 1, MANDELBROT_ROWS)
        self.blocks = [
            {"id": index, "first": first,
             "last": min(first + MANDELBROT_ROWS - 1, MANDELBROT_SIZE),
             "state": "waiting", "worker": None}
            for index, first in enumerate(starts, start=1)
        ]
        self.requeues = 0
        self.started_at = time.monotonic()
        self.completed_at = None
        return {"started": True}

    def claim(self, worker, now, address):
        self.workers[worker] = (now, address)
        for block in self.blocks:
            if block["state"] == "running" and block["worker"] == worker:
                return {"task": self.task(block)}
        for block in self.blocks:
            if block["state"] == "waiting":
                block.update(state="running", worker=worker,
                             expires=now + LEASE_SECONDS, ticket=uuid4().hex)
                return {"task": self.task(block)}
        return {"task": None}

    def task(self, block):
        task = {key: block[key] for key in ("id", "first", "last", "ticket")}
        # Previously copied workers use this field to select the Mandelbrot calculation.
        task.update(mode="mandelbrot", size=MANDELBROT_SIZE,
                    iterations=MANDELBROT_ITERATIONS, epsilon=MANDELBROT_EPSILON)
        return task

    def finish(self, worker, payload):
        ticket = payload.get("ticket")
        if not isinstance(ticket, str):
            raise ValueError("Missing assignment ticket")
        block = next((b for b in self.blocks if b.get("ticket") == ticket
                      and b["worker"] == worker), None)
        if block is None:
            return {"accepted": False}
        if block["state"] == "done":
            return {"accepted": True}
        pixels = payload.get("pixels")
        if not isinstance(pixels, str):
            raise ValueError("Expected a binary strip encoded as Base64")
        values = base64.b64decode(pixels, validate=True)
        rows = block["last"] - block["first"] + 1
        if len(values) != rows * MANDELBROT_SIZE * 8:
            raise ValueError("Unexpected Mandelbrot strip size")
        block.update(state="done", values=values)
        if self.complete():
            self.completed_at = time.monotonic()
        return {"accepted": True}

    def status(self, now):
        return {
            "workers": [{"name": name, "address": address, "lastSeenSeconds": round(now - seen, 1),
                         "done": sum(b["state"] == "done" and b["worker"] == name
                                     for b in self.blocks)}
                        for name, (seen, address) in sorted(self.workers.items())],
            "blocks": [{key: block[key] for key in
                        ("id", "first", "last", "worker", "state")}
                       for block in self.blocks],
            "requeues": self.requeues,
        }

    def results(self):
        complete = self.complete()
        return {"complete": complete, "size": MANDELBROT_SIZE,
                "iterations": MANDELBROT_ITERATIONS, "epsilon": MANDELBROT_EPSILON,
                "elapsedSeconds": self.completed_at - self.started_at if complete else None}

    def complete(self):
        return bool(self.blocks) and all(b["state"] == "done" for b in self.blocks)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def send_body(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, result):
        self.send_body(status, "application/json", json.dumps(result).encode("utf-8"))

    def do_GET(self):
        if self.path == "/":
            self.send_body(200, "text/html; charset=utf-8", PANEL.read_bytes())
            return
        scheduler = self.server.scheduler
        strips = None
        with scheduler.lock:
            now = time.monotonic()
            scheduler.expire(now)
            if self.path == "/status":
                result = scheduler.status(now)
            elif self.path == "/results":
                result = scheduler.results()
            elif self.path == "/matrix" and scheduler.complete():
                strips = tuple(block["values"] for block in scheduler.blocks)
                result = None
            else:
                result = None
        if strips is not None:
            self.send_body(200, "application/octet-stream", b"".join(strips))
            return
        self.send_json(200 if result is not None else 404, result)

    def do_POST(self):
        if self.path not in ("/start", "/claim", "/finish"):
            self.send_json(404, {"error": "Unknown endpoint"})
            return
        try:
            if self.headers.get_content_type() != "application/json":
                raise ValueError("Expected application/json")
            size = int(self.headers.get("Content-Length", "0"))
            scheduler = self.server.scheduler
            max_size = MANDELBROT_REQUEST_LIMIT if self.path == "/finish" else 8192
            if not 0 < size <= max_size:
                raise ValueError("Invalid request size")
            self.connection.settimeout(5)
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object")
            if self.path != "/start":
                worker = payload.get("worker")
                if not isinstance(worker, str) or not 1 <= len(worker) <= 64:
                    raise ValueError("Expected a worker name")
            with scheduler.lock:
                now = time.monotonic()
                scheduler.expire(now)
                if self.path == "/start":
                    result = scheduler.start()
                elif self.path == "/claim":
                    result = scheduler.claim(worker, now, self.client_address[0])
                else:
                    result = scheduler.finish(worker, payload)
        except (ValueError, TimeoutError, OverflowError) as error:
            self.send_json(400, {"error": str(error)})
            return
        self.send_json(200, result)

    def log_message(self, format_text, *args):
        # The panel already shows successful requests through worker and task status.
        if len(args) >= 2 and str(args[1]).startswith(("4", "5")):
            super().log_message(format_text, *args)


def main():
    parser = argparse.ArgumentParser(description="Dispatch Mandelbrot blocks to MATLAB workers.")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    with ThreadingHTTPServer((args.bind, args.port), Handler) as server:
        server.scheduler = Scheduler()
        print(f"Panel: http://{args.bind}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
