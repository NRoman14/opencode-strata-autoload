"""Local OpenAI-compatible gateway: one Strata preset at a time, no prompt logging."""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import http.client
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

SERVICE = "opencode-strata-router"
VERSION = 1
PORT = 8765
BACKEND_PORT = 9090
IDLE_SECONDS = 600
WINDOWS_HIDDEN = 0x08000000 if os.name == "nt" else 0
LOG = logging.getLogger(SERVICE)


@dataclasses.dataclass(frozen=True)
class Route:
    variant: str
    context: int

    def __post_init__(self):
        if self.variant not in ("compact", "ud-q4") or self.context not in (64, 96, 128):
            raise ValueError("Variante o contexto no admitido")

    @property
    def preset(self):
        name = "Compact" if self.variant == "compact" else "UD-Q4_K_XL"
        return f"Qwen4 {name} {self.context}K"

    @property
    def model(self):
        return "qwen4-35b-a3b-" + ("compact" if self.variant == "compact" else "ud-q4_k_xl")


ROUTES = tuple(Route(variant, context) for variant in ("compact", "ud-q4") for context in (64, 96, 128))


class StrataBackend:
    def __init__(self, root: Path, port=BACKEND_PORT):
        self.root, self.port = root, port

    def cli(self, *arguments):
        environment = os.environ.copy()
        environment.pop("PYTHONHOME", None)
        environment.pop("PYTHONPATH", None)
        environment.update(PYTHONUTF8="1", PYTHONNOUSERSITE="1")
        result = subprocess.run([str(self.root / "python/python.exe"), str(self.root / "strata.py"),
                                 *arguments], cwd=self.root, env=environment, timeout=240,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, creationflags=WINDOWS_HIDDEN)
        if result.returncode:
            raise RuntimeError(f"Strata no completó la operación (código {result.returncode}); consultar sus registros")

    def cleanup(self):
        for route in ROUTES:
            self.stop(route)

    def stop(self, route):
        self.cli("launch", "--stop", "--preset", route.preset)

    def start(self, route):
        self.cli("launch", "--preset", route.preset, "--port", str(self.port),
                 "--access", "local", "--no-tui", "--yes")
        if not self.ready(route):
            raise RuntimeError("Strata no confirmó el modelo y contexto solicitados")

    def ready(self, route):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as response:
                health = json.load(response)
            return (health.get("loaded") is True and health.get("model") == route.model
                    and health.get("max_context") == route.context * 1024)
        except (OSError, ValueError):
            return False


class Coordinator:
    def __init__(self, backend, idle_seconds=IDLE_SECONDS, clock=time.monotonic):
        self.backend, self.idle_seconds, self.clock = backend, idle_seconds, clock
        self.lock = threading.Lock()
        self.active = None
        self.last_used = clock()
        self.phase = "unloaded"
        self.blocked = False

    def status(self):
        return {"service": SERVICE, "version": VERSION, "idle_seconds": self.idle_seconds,
                "active": dataclasses.asdict(self.active) if self.active else None,
                "phase": self.phase, "busy": self.lock.locked(), "blocked": self.blocked,
                "idle_for_seconds": round(max(0, self.clock() - self.last_used), 1)}

    def unload(self):
        # Caller must hold lock; a failed stop must never be followed by a new load.
        if self.blocked:
            self.backend.cleanup()
            self.blocked = False
            self.active = None
        if self.active:
            self.phase = "unloading"
            self.backend.stop(self.active)
            LOG.info("unloaded variant=%s context=%s", self.active.variant, self.active.context)
            self.active = None
        self.phase = "unloaded"

    @contextlib.contextmanager
    def lease(self, route):
        with self.lock:
            try:
                if self.blocked:
                    raise RuntimeError("La limpieza anterior no se confirmó; reiniciar el coordinador antes de cargar")
                if self.active != route or not self.backend.ready(route):
                    self.unload()
                    self.phase = "loading"
                    LOG.info("loading variant=%s context=%s", route.variant, route.context)
                    try:
                        self.backend.start(route)
                    except Exception:
                        try:
                            self.backend.stop(route)
                        except Exception:
                            self.blocked = True
                        raise
                    self.active = route
                self.phase = "serving"
                yield
            finally:
                self.last_used = self.clock()
                self.phase = "blocked" if self.blocked else ("idle" if self.active else "unloaded")

    def expire(self):
        if not self.lock.acquire(blocking=False):
            return False
        try:
            if self.active and self.clock() - self.last_used >= self.idle_seconds:
                self.unload()
                return True
            return False
        finally:
            self.lock.release()


class Gateway(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, address, coordinator):
        self.coordinator = coordinator
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    MAX_BODY = 32 * 1024 * 1024

    def log_message(self, *_):
        pass  # No URLs, headers, prompts or generated text in logs.

    def json_response(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD":
            self.wfile.write(body)

    def route(self):
        parts = urlsplit(self.path).path.strip("/").split("/")
        if len(parts) < 3:
            raise ValueError("Ruta no admitida")
        return Route(parts[0], int(parts[1])), "/" + "/".join(parts[2:])

    def read_body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            body = bytearray()
            while True:
                size = int(self.rfile.readline(128).split(b";", 1)[0], 16)
                if size < 0 or len(body) + size > self.MAX_BODY:
                    raise ValueError("Petición demasiado grande")
                if not size:
                    while self.rfile.readline(8192).strip():
                        pass
                    return bytes(body)
                chunk = self.rfile.read(size)
                if len(chunk) != size or self.rfile.read(2) != b"\r\n":
                    raise ValueError("Petición incompleta")
                body.extend(chunk)
        size = int(self.headers.get("Content-Length", "0"))
        if size < 0 or size > self.MAX_BODY:
            raise ValueError("Petición demasiado grande")
        body = self.rfile.read(size)
        if len(body) != size:
            raise ValueError("Petición incompleta")
        return body

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if urlsplit(self.path).path in ("/health", "/status"):
            return self.json_response(200, self.server.coordinator.status())
        try:
            route, path = self.route()
            if path == "/v1/models":
                return self.json_response(200, {"object": "list", "data": [{"id": route.model,
                    "object": "model", "owned_by": "strata", "context_length": route.context * 1024}]})
            if path in ("/health", "/metrics"):
                if self.server.coordinator.active == route:
                    try:
                        return self.json_response(200, query(self.server.coordinator.backend.port, path, timeout=2))
                    except (OSError, ValueError):
                        pass
                health = {"model": route.model, "max_context": route.context * 1024, "loaded": False}
                return self.json_response(200, {"engine": health, "hardware": {}, "conversation_cache": {}}
                                          if path == "/metrics" else {"status": "ok", **health})
        except ValueError:
            pass
        self.json_response(404, {"error": {"message": "Ruta no admitida"}})

    def do_POST(self):
        if self.headers.get("Origin") or self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            return self.json_response(403, {"error": {"message": "Se requiere una petición JSON local sin Origin"}})
        try:
            body = self.read_body()
            control = urlsplit(self.path).path
            coordinator = self.server.coordinator
            if control == "/control/unload":
                with coordinator.lock:
                    coordinator.unload()
                return self.json_response(200, coordinator.status())
            if control == "/control/load":
                choice = json.loads(body)
                route = Route(choice["variant"], int(choice["context"]))
                with coordinator.lease(route):
                    pass
                return self.json_response(200, coordinator.status())
            route, path = self.route()
            if path not in ("/v1/chat/completions", "/v1/responses", "/v1/messages",
                            "/v1/messages/count_tokens", "/completion"):
                return self.json_response(404, {"error": {"message": "Ruta no admitida"}})
            payload = json.loads(body)
            if not isinstance(payload, dict) or payload.get("model", route.model) != route.model:
                raise ValueError("El modelo de la petición no coincide con la ruta")
        except (ValueError, KeyError):
            return self.json_response(400, {"error": {"message": "Petición o modelo no válido"}})
        except Exception:
            return self.json_response(503, {"error": {"message": "No se pudo completar el control de Strata"}})
        sent = False
        upstream = None
        try:
            with coordinator.lease(route):
                # A queued request whose client disconnected must not start another generation.
                readable, _, _ = select.select([self.connection], [], [], 0)
                if readable and not self.connection.recv(1, socket.MSG_PEEK):
                    return
                upstream = http.client.HTTPConnection("127.0.0.1", coordinator.backend.port, timeout=600)
                try:
                    upstream.request("POST", path, body=body,
                                     headers={"Content-Type": "application/json", "Accept-Encoding": "identity"})
                    response = upstream.getresponse()
                    self.send_response(response.status)
                    self.send_header("Content-Type", response.getheader("Content-Type", "application/json"))
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    sent = True
                    while chunk := response.read1(65536):
                        self.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                finally:
                    if upstream:
                        upstream.close()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            LOG.exception("request failed variant=%s context=%s", route.variant, route.context)
            if not sent:
                self.json_response(503, {"error": {"message": "No se pudo cargar o usar el modelo local; consultar router.log",
                                                    "type": "server_error"}})
            self.close_connection = True


def query(port, path="/health", payload=None, timeout=3):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
        data=None if payload is None else json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def ensure(port=PORT):
    def healthy():
        try:
            state = query(port)
            if state.get("service") != SERVICE or state.get("version") != VERSION or state.get("idle_seconds") != IDLE_SECONDS:
                raise RuntimeError("El puerto del coordinador está ocupado por un servicio distinto o una configuración anterior")
            return True
        except OSError:
            return False
    if healthy():
        return
    root = Path(os.environ["LOCALAPPDATA"]) / "Strata/opencode-router"
    root.mkdir(parents=True, exist_ok=True)
    with (root / "startup.log").open("ab", buffering=0) as output:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--serve", "--port", str(port)],
                         stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                         creationflags=WINDOWS_HIDDEN, start_new_session=os.name != "nt")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if healthy():
            return
        time.sleep(.25)
    raise RuntimeError("No arrancó el coordinador local; consultar startup.log")


def serve(port=PORT):
    root = Path(os.environ["LOCALAPPDATA"]) / "Strata"
    state = root / "opencode-router"
    state.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(state / "router.log", maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)
    backend = StrataBackend(root / "terminal/current")
    coordinator = Coordinator(backend)
    # Bind first so competing OpenCode instances cannot each clean up the other's model.
    with Gateway(("127.0.0.1", port), coordinator) as server:
        backend.cleanup()
        LOG.info("ready pid=%s idle_seconds=%s", os.getpid(), IDLE_SECONDS)
        def reaper():
            while True:
                time.sleep(1)
                try:
                    coordinator.expire()
                except Exception:
                    LOG.exception("idle unload failed")
        threading.Thread(target=reaper, daemon=True).start()
        server.serve_forever(poll_interval=.25)


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--serve", action="store_true")
    mode.add_argument("--ensure", action="store_true")
    mode.add_argument("--client", choices=("load", "unload", "status"))
    parser.add_argument("--variant", choices=("compact", "ud-q4"), default="compact")
    parser.add_argument("--context", type=int, choices=(64, 96, 128), default=128)
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()
    if args.serve:
        serve(args.port)
        return
    ensure(args.port)
    if args.client:
        path = "/status" if args.client == "status" else "/control/" + args.client
        payload = None if args.client == "status" else {"variant": args.variant, "context": args.context}
        print(json.dumps(query(args.port, path, payload, timeout=600), ensure_ascii=False))


if __name__ == "__main__":
    main()
