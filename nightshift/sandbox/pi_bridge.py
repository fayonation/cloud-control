"""Worker-side loopback bridge from Pi's HTTP provider to the run relay socket.

Runs only inside the isolated worker. It cannot reach any host service except
the single read-only Unix socket mounted at /relay.sock.
"""

from __future__ import annotations

import http.client
import http.server
import json
import os
import socket
import subprocess
import sys
import threading

SOCKET = '/relay.sock'
NODE = '/usr/bin/node'
PI_CLI = '/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js'
ALLOWED = ('model', 'messages', 'max_tokens', 'max_completion_tokens', 'stream',
           'stream_options', 'store', 'tools', 'tool_choice', 'temperature', 'top_p')


class Bridge(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _relay(self, method, path, body):
        conn = http.client.HTTPConnection('localhost', timeout=240)
        conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.sock.settimeout(240)
        conn.sock.connect(SOCKET)
        headers = {'Content-Type': 'application/json', 'Content-Length': str(len(body))}
        conn.request(method, path, body=body or None, headers=headers)
        response = conn.getresponse()
        payload = response.read()
        status = response.status
        conn.close()
        return status, payload

    def do_GET(self):
        if self.path != '/v1/models':
            self.send_error(403)
            return
        status, payload = self._relay('GET', self.path, b'')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        if self.path != '/v1/chat/completions':
            self.send_error(403)
            return
        length = int(self.headers.get('content-length', '0'))
        if not 0 < length <= 256 * 1024:
            self.send_error(403)
            return
        try:
            data = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            self.send_error(403)
            return
        if not isinstance(data, dict):
            self.send_error(403)
            return
        clean = {k: data[k] for k in ALLOWED if k in data}
        body = json.dumps(clean, allow_nan=False).encode()
        status, payload = self._relay('POST', self.path, body)
        stream = bool(clean.get('stream'))
        self.send_response(status)
        self.send_header('Content-Type', 'text/event-stream' if stream else 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def main(argv):
    if len(argv) != 4:
        return 64
    prompt, model_id, max_tokens = argv[1], argv[2], int(argv[3])
    agent = '/tmp/home/agent'
    os.makedirs(agent, exist_ok=True)
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Bridge)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    provider = {
        'baseUrl': f'http://127.0.0.1:{server.server_port}/v1',
        'api': 'openai-completions',
        'apiKey': 'dummy',
        'models': [{'id': model_id, 'name': 'relay', 'maxTokens': max_tokens}],
    }
    with open(os.path.join(agent, 'models.json'), 'w', encoding='utf-8') as handle:
        json.dump({'providers': {'fixture': provider}}, handle)
    env = {'PATH': '/usr/bin:/bin', 'HOME': '/tmp/home', 'TMPDIR': '/tmp',
           'LANG': 'C.UTF-8', 'TERM': 'dumb', 'PI_CODING_AGENT_DIR': agent,
           'PI_OFFLINE': '1', 'NO_COLOR': '1'}
    cmd = [NODE, PI_CLI, '--offline', '--no-approve', '--no-session',
           '--no-extensions', '--no-context-files', '--no-themes', '--no-skills',
           '--no-prompt-templates', '--provider', 'fixture', '--model', model_id,
           '-p', '--tools', 'read,write,edit,bash', '--', prompt]
    try:
        return subprocess.call(cmd, cwd='/workspace', env=env)
    finally:
        server.shutdown()
        server.server_close()


if __name__ == '__main__':
    sys.exit(main(sys.argv))
