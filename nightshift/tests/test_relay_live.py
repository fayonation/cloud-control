import json
import socket
import tempfile
import threading
import time
from unittest.mock import patch
import unittest

from nightshift.paths import LabPaths
from nightshift.relay import (RelayError, RelayServer, RelayHandler,
                              _UnixHTTPConnection, validate_upstream)


class RelayLiveTest(unittest.TestCase):
    @patch('nightshift.relay.load_models', return_value={})
    @patch('nightshift.relay.resolve_endpoint', return_value='http://127.0.0.1:9/v1')
    @patch.object(RelayHandler, '_forward', return_value=(200, b'{"data":[{"id":"bifrost"}]}'))
    def test_models_and_denied_admin(self, forward, *_):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = RelayServer(LabPaths(tmp.name))
        path = server.start()
        try:
            conn = _UnixHTTPConnection(path, timeout=30)
            conn.request("GET", "/v1/models")
            response = conn.getresponse()
            payload = json.loads(response.read())
            conn.close()
            self.assertEqual(response.status, 200)
            self.assertEqual(payload["data"][0]["id"], "bifrost")

            conn = _UnixHTTPConnection(path, timeout=30)
            conn.request("GET", "/v1/admin/config")
            response = conn.getresponse()
            conn.close()
            self.assertEqual(response.status, 403)
            for headers in ({'Authorization':'fake'}, {'Content-Length':'-1'}, {'Transfer-Encoding':'chunked'}):
                conn = _UnixHTTPConnection(path, timeout=3)
                conn.request('POST','/v1/chat/completions',headers=headers)
                self.assertEqual(conn.getresponse().status,403)
                conn.close()
            forward.assert_not_called()
        finally:
            server.stop()

    @patch('nightshift.relay.load_models', return_value={})
    @patch('nightshift.relay.resolve_endpoint', return_value='http://127.0.0.1:9/v1')
    @patch.object(RelayHandler, '_forward', return_value=(200, b'{"ok":true}'))
    def test_forged_credentials_and_duplicate_length(self, forward, *_):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = RelayServer(LabPaths(tmp.name))
        path = server.start()
        try:
            # Forged host credentials never reach the upstream and are denied.
            conn = _UnixHTTPConnection(path, timeout=5)
            conn.request('POST', '/v1/chat/completions',
                         body='{"model":"bifrost","max_tokens":8}',
                         headers={'Content-Type': 'application/json', 'x-bf-vk': 'forged'})
            self.assertEqual(conn.getresponse().status, 403)
            conn.close()
            # Raw duplicate Content-Length is rejected before forwarding.
            raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            raw.settimeout(5)
            raw.connect(path)
            body = b'{"model":"bifrost","max_tokens":8}'
            raw.sendall(b'POST /v1/chat/completions HTTP/1.1\r\nHost: localhost\r\n'
                        b'Content-Type: application/json\r\nContent-Length: ' + str(len(body)).encode() + b'\r\n'
                        b'Content-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body)
            reply = raw.recv(4096)
            raw.close()
            self.assertIn(b' 403 ', reply.split(b'\r\n', 1)[0])
            # Oversized Content-Length is rejected before reading the body.
            raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            raw.settimeout(5)
            raw.connect(path)
            raw.sendall(b'POST /v1/chat/completions HTTP/1.1\r\nHost: localhost\r\n'
                        b'Content-Type: application/json\r\nContent-Length: 1048577\r\n\r\n')
            reply = raw.recv(4096)
            raw.close()
            self.assertIn(b' 403 ', reply.split(b'\r\n', 1)[0])
            # Malformed and duplicate-key bodies are rejected.
            for body in (b'{"model":"bifrost","max_tokens":8,}',
                         b'{"model":"bifrost","max_tokens":8,"model":"bifrost"}'):
                conn = _UnixHTTPConnection(path, timeout=5)
                conn.request('POST', '/v1/chat/completions', body=body,
                             headers={'Content-Type': 'application/json'})
                self.assertEqual(conn.getresponse().status, 403)
                conn.close()
            forward.assert_not_called()
        finally:
            server.stop()

    @patch('nightshift.relay.load_models', return_value={})
    @patch('nightshift.relay.resolve_endpoint', return_value='http://127.0.0.1:9/v1')
    @patch.object(RelayHandler, '_forward', return_value=(200, b'x' * (8 * 1024 * 1024 + 1)))
    def test_oversized_response_denied(self, *_):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = RelayServer(LabPaths(tmp.name))
        path = server.start()
        try:
            conn = _UnixHTTPConnection(path, timeout=5)
            conn.request('POST', '/v1/chat/completions',
                         body='{"model":"bifrost","max_tokens":8}',
                         headers={'Content-Type': 'application/json'})
            self.assertEqual(conn.getresponse().status, 403)
            conn.close()
        finally:
            server.stop()

    @patch('nightshift.relay.load_models', return_value={})
    @patch('nightshift.relay.resolve_endpoint', return_value='http://127.0.0.1:9/v1')
    def test_absolute_deadline_denies_slow_upstream(self, *_):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = RelayServer(LabPaths(tmp.name))
        server.server.rules.deadline_s = 0.4
        path = server.start()
        def slow(self, method, path_, body, timeout):
            time.sleep(2)
            return 200, b'{"ok":true}'
        try:
            with patch.object(RelayHandler, '_forward', slow):
                started = time.monotonic()
                conn = _UnixHTTPConnection(path, timeout=10)
                conn.request('POST', '/v1/chat/completions',
                             body='{"model":"bifrost","max_tokens":8}',
                             headers={'Content-Type': 'application/json'})
                response = conn.getresponse()
                elapsed = time.monotonic() - started
                response.read()
                conn.close()
            self.assertEqual(response.status, 403)
            self.assertLess(elapsed, 1.5)
        finally:
            server.stop()

    def test_upstream_must_be_loopback_and_unique_socket_not_unlinked(self):
        for bad in ('http://example.com:80/v1', 'http://user:pw@127.0.0.1:18078/v1',
                    'http://127.0.0.1:18078/v1?x=1', 'https://127.0.0.1:18078/v1',
                    'http://127.0.0.1:18078/admin', 'http://10.0.0.1:18078/v1'):
            with self.assertRaises(RelayError):
                validate_upstream(bad)
        validate_upstream('http://127.0.0.1:18078/v1')
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        paths = LabPaths(tmp.name)
        paths.runtime.mkdir(parents=True)
        sentinel = paths.runtime / 'keep.sock'
        sentinel.write_text('owned by someone else')
        with patch('nightshift.relay.load_models', return_value={}), \
                patch('nightshift.relay.resolve_endpoint', return_value='http://127.0.0.1:9/v1'):
            server = RelayServer(paths, socket_path=str(sentinel))
            # An explicit occupied path must fail closed without unlinking it.
            with self.assertRaises(RelayError):
                server.start()
        self.assertEqual(sentinel.read_text(), 'owned by someone else')


if __name__ == "__main__":
    unittest.main()
