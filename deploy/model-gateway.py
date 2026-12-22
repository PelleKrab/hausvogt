#!/usr/bin/env python3
"""Time-limited gateway that lets tests running as dev chat with the installed model.

Ollama's own API can also delete, create, copy, and pull models, which would let anything
running as dev tamper with the model Hausvogt uses. This gateway forwards only chat requests
to the allowed model, pins the context size and keep-alive so tests cannot unload or reload
it, and logs no prompt content. Embedding requests reach only allowed embedding models, on the
CPU, so they cannot push the chat model off the GPU. It runs only while the owner switches it on.
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

UPSTREAM = "http://127.0.0.1:11434"
LISTEN = ("127.0.0.1", 11435)
MODELS = frozenset(os.environ.get("GATEWAY_MODELS", "gemma4:26b").split(","))
NUM_CTX = int(os.environ.get("GATEWAY_NUM_CTX", "16384"))
# Embedding models are the allowed models named like nomic-embed-text.
EMBED_MODELS = frozenset(model for model in MODELS if "embed" in model.partition(":")[0])
ALLOWED_CHAT_OPTIONS = frozenset({
    "temperature",
    "top_p",
    "top_k",
    "min_p",
    "seed",
    "num_predict",
    "stop",
    "repeat_penalty",
})
MAX_BODY = 4 * 1024 * 1024
_opener = build_opener(ProxyHandler({}))


class Handler(BaseHTTPRequestHandler):
    server_version = "hausvogt-model-gateway"

    def _reply(self, status: int, data: bytes):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _deny(self, status: int, reason: str):
        self._reply(status, json.dumps({"error": reason}).encode())

    def _forward(self, method: str, path: str, body: bytes | None = None):
        request = Request(UPSTREAM + path, data=body, method=method, headers={"Content-Type": "application/json"})
        try:
            with _opener.open(request, timeout=900) as response:
                status, data = response.status, response.read()
        except HTTPError as exc:
            status, data = exc.code, exc.read()
        except OSError:
            status, data = 502, b'{"error":"model unavailable"}'
        self._reply(status, data)

    def do_GET(self):
        if self.path in ("/api/tags", "/api/version"):
            self._forward("GET", self.path)
        else:
            self._deny(403, "only /api/chat, /api/embed, /api/tags and /api/version are available")

    def do_POST(self):
        if self.path not in ("/api/chat", "/api/embed"):
            self._deny(403, "only /api/chat, /api/embed, /api/tags and /api/version are available")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if not 0 < length <= MAX_BODY:
            self._deny(413, "body missing or too large")
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            self._deny(400, "invalid JSON")
            return
        if not isinstance(payload, dict) or payload.get("model") not in MODELS:
            self._deny(403, f"model must be one of {sorted(MODELS)}")
            return
        if self.path == "/api/embed":
            if payload["model"] not in EMBED_MODELS:
                self._deny(403, f"embedding model must be one of {sorted(EMBED_MODELS)}")
                return
            embed = {"model": payload["model"], "input": payload.get("input"), "options": {"num_gpu": 0}}
            self._forward("POST", "/api/embed", json.dumps(embed).encode())
            return
        raw_options = payload.get("options") if isinstance(payload.get("options"), dict) else {}
        options = {key: value for key, value in raw_options.items() if key in ALLOWED_CHAT_OPTIONS}
        # Keep the shared model loaded with Hausvogt's settings.
        payload.update(keep_alive=-1, stream=False, options={**options, "num_ctx": NUM_CTX})
        self._forward("POST", "/api/chat", json.dumps(payload).encode())

    def do_PUT(self):
        self._deny(405, "not allowed")

    do_DELETE = do_PATCH = do_HEAD = do_PUT

    def log_message(self, format, *args):
        # Paths and status only; never request bodies.
        print(f"{self.command} {self.path.split('?')[0][:40]} {args[1] if len(args) > 1 else ''}", flush=True)


if __name__ == "__main__":
    server = ThreadingHTTPServer(LISTEN, Handler)
    server.daemon_threads = True
    print(f"Model gateway on {LISTEN[0]}:{LISTEN[1]} for {', '.join(sorted(MODELS))}", flush=True)
    server.serve_forever()
