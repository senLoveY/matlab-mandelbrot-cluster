import argparse
import base64
import errno
import ipaddress
import json
import socket
import struct
import subprocess
import sys
import time
import zlib
from array import array
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from uuid import uuid4

LEASE_SECONDS = 12
ONLINE_SECONDS = 4
DEFAULT_PORT = 8080
MANDELBROT_SIZE = 2400
MANDELBROT_ROWS = 40
MANDELBROT_ITERATIONS = 20
MANDELBROT_EPSILON = 0.001
MANDELBROT_REQUEST_LIMIT = 1_048_576
PANEL = Path(__file__).with_name("panel.html")


def network_command(*args, timeout=1):
    try:
        return subprocess.run(
            args, check=True, capture_output=True, text=True, errors="replace", timeout=timeout
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def mac_ipv4_candidates():
    interfaces = [
        name
        for _, name in socket.if_nameindex()
        if name.startswith("en") and name[2:].isdigit()
    ]
    # Prefer the default network interface and skip virtual bridges and VPN tunnels.
    for line in network_command("/sbin/route", "-n", "get", "default").splitlines():
        key, _, interface = line.strip().partition(":")
        if key == "interface" and interface.strip() in interfaces:
            interfaces.remove(interface.strip())
            interfaces.insert(0, interface.strip())
            break
    for interface in interfaces:
        yield network_command("/usr/sbin/ipconfig", "getifaddr", interface)


def windows_ipv4_candidates():
    # Prefer the connected adapter with a gateway, then other connected adapters.
    command = (
        "Get-NetIPConfiguration -ErrorAction Stop | "
        "Sort-Object @{Expression={if ($_.IPv4DefaultGateway) { 0 } else { 1 }}}, InterfaceIndex | "
        "ForEach-Object { $_.IPv4Address.IPAddress }"
    )
    yield from network_command(
        "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command, timeout=7
    ).splitlines()
    # A UDP connect selects the IPv4 source address without sending a datagram.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            yield probe.getsockname()[0]
    except OSError:
        pass
    try:
        for *_, address in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            yield address[0]
    except OSError:
        pass


def detect_lan_address():
    if sys.platform == "darwin":
        candidates = mac_ipv4_candidates()
    elif sys.platform == "win32":
        candidates = windows_ipv4_candidates()
    else:
        return None

    for candidate in candidates:
        try:
            address = ipaddress.IPv4Address(candidate.strip())
        except ipaddress.AddressValueError:
            continue
        if address.is_private and not (
            address.is_loopback or address.is_link_local or address.is_unspecified
        ):
            return str(address)
    return None


def png_chunk(kind, data):
    checksum = zlib.crc32(data, zlib.crc32(kind))
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)


def render_mandelbrot(strips, size):
    # An indexed PNG keeps the preview compact while retaining every pixel.
    palette = bytearray()
    for level in range(256):
        palette.extend(
            (
                min(255, level * 255 // 96),
                min(255, max(0, (level - 96) * 255 // 96)),
                min(255, max(0, (level - 192) * 255 // 63)),
            )
        )
    scanlines = bytearray()
    for strip in reversed(strips):
        values = array("d")
        values.frombytes(strip)
        if sys.byteorder == "big":
            values.byteswap()
        # Positive imaginary coordinates appear above negative coordinates.
        for start in range(len(values) - size, -1, -size):
            scanlines.append(0)
            scanlines.extend(
                round(value * 255) if 0 <= value <= 1 else 0
                for value in values[start : start + size]
            )
    return b"\x89PNG\r\n\x1a\n" + b"".join(
        (
            png_chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 3, 0, 0, 0)),
            png_chunk(b"PLTE", palette),
            png_chunk(b"IDAT", zlib.compress(scanlines)),
            png_chunk(b"IEND", b""),
        )
    )


class Scheduler:
    def __init__(self):
        self.lock = Lock()
        self.preview_lock = Lock()
        self.blocks = []
        self.workers = {}
        self.requeues = 0
        self.started_at = None
        self.completed_at = None
        self.run_id = None
        self.preview_image = None
        self.benchmark = None

    def expire(self, now):
        for block in self.blocks:
            if block["state"] == "running" and block["expires"] <= now:
                block.update(state="waiting", worker=None, ticket=None)
                self.requeues += 1

    def start(self, now, reference=None):
        if any(block["state"] != "done" for block in self.blocks):
            return {"started": False}
        if reference is None:
            self.benchmark = None
        else:
            online = [
                name
                for name, (seen, _) in self.workers.items()
                if now - seen < ONLINE_SECONDS
            ]
            if len(online) != 2 or reference not in online:
                return {
                    "started": False,
                    "error": "Connect exactly two workers and select one.",
                }
            partner = next(name for name in online if name != reference)
            self.benchmark = {
                "participants": (reference, partner),
                "one": None,
                "two": None,
                "accepted_first": {},
            }
        self.reset_run()
        return {"started": True}

    def reset_run(self):
        starts = range(1, MANDELBROT_SIZE + 1, MANDELBROT_ROWS)
        self.blocks = [
            {
                "id": index,
                "first": first,
                "last": min(first + MANDELBROT_ROWS - 1, MANDELBROT_SIZE),
                "state": "waiting",
                "worker": None,
            }
            for index, first in enumerate(starts, start=1)
        ]
        self.requeues = 0
        self.started_at = None
        self.completed_at = None
        self.run_id = uuid4().hex
        self.preview_image = None

    def claim(self, worker, now, address):
        self.workers[worker] = (now, address)
        if self.benchmark is not None:
            participants = self.benchmark["participants"]
            eligible = (
                participants[:1] if self.benchmark["one"] is None else participants
            )
            if worker not in eligible:
                return {"task": None}
        for block in self.blocks:
            if block["state"] == "running" and block["worker"] == worker:
                return {"task": self.task(block)}
        for block in self.blocks:
            if block["state"] == "waiting":
                block.update(
                    state="running",
                    worker=worker,
                    expires=now + LEASE_SECONDS,
                    ticket=uuid4().hex,
                )
                if self.started_at is None:
                    self.started_at = now
                return {"task": self.task(block)}
        return {"task": None}

    def task(self, block):
        task = {key: block[key] for key in ("id", "first", "last", "ticket")}
        # Previously copied workers use this field to select the Mandelbrot calculation.
        task.update(
            mode="mandelbrot",
            size=MANDELBROT_SIZE,
            iterations=MANDELBROT_ITERATIONS,
            epsilon=MANDELBROT_EPSILON,
        )
        return task

    def finish(self, worker, payload):
        ticket = payload.get("ticket")
        if not isinstance(ticket, str):
            raise ValueError("Missing assignment ticket")
        block = next(
            (
                b
                for b in self.blocks
                if b.get("ticket") == ticket and b["worker"] == worker
            ),
            None,
        )
        if block is None:
            accepted = self.benchmark is not None and (
                self.benchmark["accepted_first"].get(ticket) == worker
            )
            return {"accepted": accepted}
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
            if self.benchmark is not None:
                self.finish_benchmark_phase()
        return {"accepted": True}

    def finish_benchmark_phase(self):
        run = {
            "elapsedSeconds": self.completed_at - self.started_at,
            "blocks": {
                name: sum(block["worker"] == name for block in self.blocks)
                for name in self.benchmark["participants"]
            },
        }
        if self.benchmark["one"] is None:
            self.benchmark["one"] = run
            self.benchmark["accepted_first"] = {
                block["ticket"]: block["worker"] for block in self.blocks
            }
            self.reset_run()
        else:
            self.benchmark["two"] = run

    def benchmark_status(self, now):
        if self.benchmark is None:
            return None
        one = self.benchmark["one"]
        two = self.benchmark["two"]
        return {
            "reference": self.benchmark["participants"][0],
            "one": one,
            "two": two,
            "phase": "complete" if two else "two" if one else "one",
            "activeSeconds": (
                now - self.started_at
                if self.started_at is not None and not two
                else None
            ),
        }

    def status(self, now):
        return {
            "workers": [
                {
                    "name": name,
                    "address": address,
                    "lastSeenSeconds": round(now - seen, 1),
                    "online": now - seen < ONLINE_SECONDS,
                    "done": sum(
                        b["state"] == "done" and b["worker"] == name
                        for b in self.blocks
                    ),
                }
                for name, (seen, address) in sorted(self.workers.items())
            ],
            "blocks": [
                {key: block[key] for key in ("id", "first", "last", "worker", "state")}
                for block in self.blocks
            ],
            "requeues": self.requeues,
            "previewUrl": f"/preview/{self.run_id}.png" if self.complete() else None,
            "benchmark": self.benchmark_status(now),
        }

    def results(self):
        complete = self.complete()
        return {
            "complete": complete,
            "size": MANDELBROT_SIZE,
            "iterations": MANDELBROT_ITERATIONS,
            "epsilon": MANDELBROT_EPSILON,
            "elapsedSeconds": self.completed_at - self.started_at if complete else None,
        }

    def complete(self):
        return bool(self.blocks) and all(b["state"] == "done" for b in self.blocks)

    def preview(self, path):
        with self.preview_lock:
            with self.lock:
                run_id = self.run_id
                if path != f"/preview/{run_id}.png" or not self.complete():
                    return None
                if self.preview_image is not None:
                    return self.preview_image
                strips = tuple(block["values"] for block in self.blocks)
            image = render_mandelbrot(strips, MANDELBROT_SIZE)
            with self.lock:
                if self.run_id == run_id:
                    self.preview_image = image
            return image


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
        if self.path.startswith("/preview/"):
            image = scheduler.preview(self.path)
            if image is None:
                self.send_json(404, {"error": "Image unavailable"})
            else:
                self.send_body(200, "image/png", image)
            return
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
        if self.path not in ("/start", "/benchmark", "/claim", "/finish"):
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
            if self.path == "/benchmark":
                reference = payload.get("reference")
                if not isinstance(reference, str) or not reference:
                    raise ValueError("Select the reference worker")
            elif self.path != "/start":
                worker = payload.get("worker")
                if not isinstance(worker, str) or not 1 <= len(worker) <= 64:
                    raise ValueError("Expected a worker name")
            with scheduler.lock:
                now = time.monotonic()
                scheduler.expire(now)
                if self.path == "/start":
                    result = scheduler.start(now)
                elif self.path == "/benchmark":
                    result = scheduler.start(now, reference)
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


def open_server(bind_address, port):
    if port is not None:
        return ThreadingHTTPServer((bind_address, port), Handler)
    try:
        return ThreadingHTTPServer((bind_address, DEFAULT_PORT), Handler)
    except OSError as error:
        if (error.errno not in (errno.EACCES, errno.EADDRINUSE)
                and getattr(error, "winerror", None) not in (10013, 10048)):
            raise
    print(f"Port {DEFAULT_PORT} is unavailable. Selecting a free port.",
          file=sys.stderr, flush=True)
    return ThreadingHTTPServer((bind_address, 0), Handler)


def main():
    parser = argparse.ArgumentParser(
        description="Dispatch Mandelbrot blocks to MATLAB workers."
    )
    parser.add_argument(
        "--bind", help="IPv4 address to listen on (default: detect the LAN address on macOS or Windows)"
    )
    parser.add_argument(
        "--port", type=int, help=f"TCP port (default: {DEFAULT_PORT} or a free port if unavailable)"
    )
    args = parser.parse_args()
    bind_address = args.bind or detect_lan_address()
    if bind_address is None:
        print(
            "No LAN address detected. The server will listen on this computer only. "
            "Use --bind to select a LAN address manually.",
            file=sys.stderr,
            flush=True,
        )
        bind_address = "127.0.0.1"
    try:
        server = open_server(bind_address, args.port)
    except OSError as error:
        parser.exit(1, f"Could not listen on {bind_address}: {error}\n"
                       "Check the local address or try --port 0.\n")
    with server:
        server.scheduler = Scheduler()
        host, port = server.server_address
        if host == "0.0.0.0":
            host = detect_lan_address() or "127.0.0.1"
        url = f"http://{host}:{port}"
        print(f"Panel: {url}", flush=True)
        print(f'MATLAB 1st Node:     worker("{url}", "first", 0)', flush=True)
        if not ipaddress.IPv4Address(host).is_loopback:
            print(f'MATLAB 2nd Node:     worker("{url}", "second", 0)', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
