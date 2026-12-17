"""Narrow inference relay.

The worker has no network namespace. It reaches the host's Bifrost through a
Unix socket that this relay owns. Only two routes, two methods, one model id
and bounded payloads are forwarded; Bifrost admin/config APIs are unreachable.
All upstream credentials stay controller-side.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import socketserver
import threading
import secrets
import tempfile
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from .config import load_models, resolve_endpoint
from .paths import LabPaths

MAX_REPLY = 8 * 1024 * 1024
MAX_BODY_BYTES = 1024 * 1024
MAX_COMPLETION_TOKENS = 4096
MAX_HEADER_BYTES = 16 * 1024
REQUEST_DEADLINE_S = 180.0
MAX_CONCURRENT = 4
ALLOWED_OPTIONS = frozenset({
    'model', 'messages', 'max_tokens', 'max_completion_tokens', 'stream',
    'stream_options', 'store', 'tools', 'tool_choice',
})


class RelayError(Exception):
    """A request violates the relay contract."""


def _strict_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RelayError('duplicate json key')
        result[key] = value
    return result


def _reject_constant(value):
    raise RelayError('invalid json constant')


def validate_upstream(upstream: str) -> str:
    """Only an explicit loopback HTTP endpoint with no credentials or query."""
    parts = urlsplit(upstream)
    if (parts.scheme != 'http' or parts.hostname not in ('127.0.0.1', 'localhost', '::1')
            or parts.username or parts.password or parts.query or parts.fragment
            or not parts.port or parts.port < 1 or parts.port > 65535):
        raise RelayError('upstream must be a bare loopback http origin')
    if parts.path not in ('', '/', '/v1'):
        raise RelayError('unexpected upstream path')
    return upstream


@dataclass
class RelayRules:
    upstream: str
    allowed_models: tuple[str, ...] = ("bifrost",)
    max_body_bytes: int = MAX_BODY_BYTES
    max_completion_tokens: int = MAX_COMPLETION_TOKENS
    max_reply_bytes: int = MAX_REPLY
    deadline_s: float = REQUEST_DEADLINE_S
    max_concurrent: int = MAX_CONCURRENT
    key_path: str = ""
    key_header: str = "x-bf-vk"
    api_key: str = ""

    def __post_init__(self) -> None:
        validate_upstream(self.upstream)
        if (len(self.allowed_models) != 1 or not isinstance(self.allowed_models[0], str)
                or not self.allowed_models[0]):
            raise RelayError('exactly one approved model is required')
        if not (isinstance(self.deadline_s, (int, float)) and 0 < self.deadline_s <= 600):
            raise RelayError('invalid deadline')
        if not (type(self.max_body_bytes) is int and 0 < self.max_body_bytes <= MAX_BODY_BYTES):
            raise RelayError('invalid body bound')
        if not (type(self.max_completion_tokens) is int and 0 < self.max_completion_tokens <= MAX_COMPLETION_TOKENS):
            raise RelayError('invalid completion cap')
        if not (type(self.max_reply_bytes) is int and 0 < self.max_reply_bytes <= MAX_REPLY):
            raise RelayError('invalid reply bound')
        if not (type(self.max_concurrent) is int and 0 < self.max_concurrent <= 8):
            raise RelayError('invalid concurrency bound')

    def validate(self, method: str, path: str, body: bytes) -> dict:
        if method == 'GET' and path == '/v1/models':
            if body:
                raise RelayError('unexpected body')
            return {}
        if (method, path) != ('POST', '/v1/chat/completions'):
            raise RelayError('route denied')
        if len(body) > self.max_body_bytes:
            raise RelayError("body too large")
        if not body:
            raise RelayError('empty body')
        try:
            payload = json.loads(body.decode('utf-8'), object_pairs_hook=_strict_pairs,
                                 parse_constant=_reject_constant)
        except (ValueError, UnicodeDecodeError, RecursionError) as error:
            raise RelayError('invalid json') from error
        if not isinstance(payload, dict) or payload.get('model') not in self.allowed_models:
            raise RelayError('model denied')
        if payload.keys() - ALLOWED_OPTIONS:
            raise RelayError('unsupported option')
        caps = [payload[k] for k in ('max_tokens', 'max_completion_tokens') if k in payload]
        if (len(caps) != 1 or type(caps[0]) is not int
                or not 0 < caps[0] <= self.max_completion_tokens):
            raise RelayError('invalid token limit')
        messages = payload.get('messages')
        if (not isinstance(messages, list) or not messages or len(messages) > 512):
            raise RelayError('invalid messages')
        if 'stream' in payload and type(payload['stream']) is not bool:
            raise RelayError('invalid stream flag')
        if 'store' in payload and payload['store'] is not False:
            raise RelayError('storage denied')
        tools = payload.get('tools')
        if tools is not None:
            if not isinstance(tools, list) or len(tools) > 128:
                raise RelayError('invalid tools')
            for tool in tools:
                if (not isinstance(tool, dict) or tool.get('type') != 'function'
                        or not isinstance(tool.get('function'), dict)
                        or not isinstance(tool['function'].get('name'), str)):
                    raise RelayError('invalid tool')
        choice = payload.get('tool_choice')
        if choice is not None and not (isinstance(choice, str) and choice in ('auto', 'none', 'required') or isinstance(choice, dict)):
            raise RelayError('invalid tool choice')
        options = payload.get('stream_options')
        if options is not None:
            if (not isinstance(options, dict) or options.keys() - {'include_usage'}
                    or type(options.get('include_usage')) is not bool):
                raise RelayError('invalid stream options')
        return payload


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 30) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


class RelayHandler(socketserver.StreamRequestHandler):
    rules: RelayRules
    semaphore: threading.BoundedSemaphore

    def _readline(self) -> bytes:
        line = self.rfile.readline(MAX_HEADER_BYTES + 1)
        if not line or len(line) > MAX_HEADER_BYTES:
            raise RelayError("bad request line")
        return line

    def _remaining(self, started: float) -> float:
        remaining = self.rules.deadline_s - (time.monotonic() - started)
        if remaining <= 0:
            raise RelayError('request deadline exceeded')
        return remaining

    def handle(self) -> None:
        self.rules = self.server.rules
        started = time.monotonic()
        if not self.server.semaphore.acquire(blocking=False):
            self._respond(403, b'{"error":"denied"}')
            return
        try:
            self.request.settimeout(min(5.0, self.rules.deadline_s))
            first = self._readline()
            total = len(first)
            parts = first.decode('ascii').strip().split(' ')
            if len(parts) != 3:
                raise RelayError('malformed request line')
            method, path, version = parts
            if version != 'HTTP/1.1':
                raise RelayError('version')
            headers: dict[str, str] = {}
            while True:
                line = self._readline()
                total += len(line)
                if total > MAX_HEADER_BYTES:
                    raise RelayError('headers too large')
                if line in (b"\r\n", b"\n", b""):
                    break
                key, _, value = line.decode("latin-1").partition(":")
                key = key.strip().lower()
                if (not _ or key in headers
                        or key not in ('host', 'content-type', 'content-length',
                                       'accept-encoding', 'connection')):
                    raise RelayError('headers denied')
                headers[key] = value.strip()
            raw = headers.get('content-length', '0')
            if not raw.isascii() or not raw.isdecimal() or len(raw) > 8:
                raise RelayError('invalid length')
            if len(raw) > 1 and raw.startswith('0'):
                raise RelayError('invalid length')
            length = int(raw)
            if length > self.rules.max_body_bytes:
                raise RelayError("body too large")
            if method == 'POST' and 'content-length' not in headers:
                raise RelayError('length required')
            self.request.settimeout(self._remaining(started))
            body = self.rfile.read(length) if length else b""
            if len(body) != length:
                raise RelayError('short body')
            data = self.rules.validate(method, path, body)
            if method == 'GET':
                self._respond(200, json.dumps(
                    {'data': [{'id': m} for m in self.rules.allowed_models]}).encode())
                return
            remaining = self._remaining(started)
            status, payload = self._forward(method, path,
                                            json.dumps(data, allow_nan=False).encode(),
                                            min(remaining, self.rules.deadline_s))
            if time.monotonic() - started > self.rules.deadline_s:
                raise RelayError('request deadline exceeded')
            if status != 200 or len(payload) > self.rules.max_reply_bytes:
                raise RelayError('upstream refused')
            self._respond(status, payload)
        except (RelayError, ValueError, RecursionError, UnicodeDecodeError,
                OSError, http.client.HTTPException):
            try:
                self._respond(403, b'{"error":"denied"}')
            except OSError:
                pass
        finally:
            self.server.semaphore.release()

    def _forward(self, method: str, path: str, body: bytes, timeout: float) -> tuple[int, bytes]:
        validate_upstream(self.rules.upstream)
        parts = urlsplit(self.rules.upstream)
        base = parts.path.rstrip("/")
        if base.endswith("/v1") and path.startswith("/v1"):
            base = base[: -3]
        end = time.monotonic() + timeout
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "Accept-Encoding": "identity"}
        if self.rules.api_key:
            headers[self.rules.key_header] = self.rules.api_key
        try:
            connection.request(method, base + path, body=body, headers=headers)
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise RelayError('request deadline exceeded')
            if connection.sock is not None:
                connection.sock.settimeout(remaining)
            response = connection.getresponse()
            chunks = bytearray()
            while len(chunks) <= self.rules.max_reply_bytes:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise RelayError('request deadline exceeded')
                if connection.sock is not None:
                    connection.sock.settimeout(remaining)
                chunk = response.read(min(65536, self.rules.max_reply_bytes + 1 - len(chunks)))
                if not chunk:
                    break
                chunks.extend(chunk)
            if len(chunks) > self.rules.max_reply_bytes:
                raise RelayError('upstream response too large')
            if response.status != 200:
                return response.status, b''
            return 200, bytes(chunks)
        finally:
            connection.close()

    def _respond(self, status: int, payload: bytes) -> None:
        self.wfile.write(
            b"HTTP/1.1 " + str(status).encode() + b" Relay\r\n"
            + b"Content-Type: application/json\r\n"
            + b"Content-Length: " + str(len(payload)).encode() + b"\r\n"
            + b"Connection: close\r\n\r\n" + payload
        )


class _RelayServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False


class RelayServer:
    def __init__(self, paths: LabPaths, socket_path: str | None = None) -> None:
        self.paths = paths
        self._socket_dir = None
        if socket_path is None:
            self.paths.runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._socket_dir = tempfile.mkdtemp(prefix='relay-', dir=str(self.paths.runtime))
            os.chmod(self._socket_dir, 0o700)
            socket_path = os.path.join(self._socket_dir, 'relay.sock')
        self.socket_path = socket_path
        endpoint = resolve_endpoint(paths, "deepseek")
        try:
            validate_upstream(endpoint)
        except RelayError as error:
            raise ValueError(str(error)) from error
        models = load_models(paths)
        entry = (models.get("models") or {}).get("deepseek") or {}
        model_id = entry.get("model_id") or "bifrost"
        allowed = (model_id,)
        key_path = str(entry.get("key_path") or "")
        key_path = os.path.expanduser(key_path)
        api_key = ""
        if key_path and os.path.isfile(key_path):
            with open(key_path, encoding="utf-8") as stream:
                api_key = stream.read().strip()
        self.rules = RelayRules(upstream=endpoint, allowed_models=allowed,
                                key_path=key_path, api_key=api_key)
        self.server = _RelayServer(self.socket_path, RelayHandler, bind_and_activate=False)
        self.server.rules = self.rules
        self.server.semaphore = threading.BoundedSemaphore(self.rules.max_concurrent)
        self.thread: threading.Thread | None = None
        self.identity = None

    def start(self) -> str:
        if os.path.lexists(self.socket_path):
            raise RelayError('refusing to reuse an existing socket path')
        self.server.server_bind()
        self.identity = os.lstat(self.socket_path)
        os.chmod(self.socket_path, 0o600)
        self.server.server_activate()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self.socket_path

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        if (self.identity is not None and os.path.lexists(self.socket_path)
                and os.path.samestat(self.identity, os.lstat(self.socket_path))):
            os.unlink(self.socket_path)
        if self._socket_dir:
            try:
                os.rmdir(self._socket_dir)
            except OSError:
                pass
            self._socket_dir = None


def main(paths: LabPaths | None = None) -> int:
    server = RelayServer(paths or LabPaths())
    print(server.start())
    try:
        server.thread.join()
    except KeyboardInterrupt:
        server.stop()
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
