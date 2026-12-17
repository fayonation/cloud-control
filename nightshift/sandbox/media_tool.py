"""Worker-side client for the controller media broker. No network, one socket."""

import json
import socket
import struct
import sys

SOCKET = '/media.sock'
MAX_MESSAGE = 512 * 1024


def main(argv):
    raw = argv[1] if len(argv) > 1 else sys.stdin.read()
    try:
        request = json.loads(raw)
    except ValueError:
        print(json.dumps({'ok': False, 'reason': 'invalid json'}))
        return 2
    payload = json.dumps(request).encode('utf-8')
    if len(payload) > MAX_MESSAGE:
        print(json.dumps({'ok': False, 'reason': 'request too large'}))
        return 2
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(1900)
    try:
        sock.connect(SOCKET)
        sock.sendall(struct.pack('>I', len(payload)) + payload)
        header = b''
        while len(header) < 4:
            chunk = sock.recv(4 - len(header))
            if not chunk:
                raise OSError('short read')
            header += chunk
        length, = struct.unpack('>I', header)
        if length > 4 * 1024 * 1024:
            raise OSError('reply too large')
        data = b''
        while len(data) < length:
            chunk = sock.recv(length - len(data))
            if not chunk:
                raise OSError('short read')
            data += chunk
    except OSError as error:
        print(json.dumps({'ok': False, 'reason': str(error)}))
        return 1
    finally:
        sock.close()
    sys.stdout.write(data.decode('utf-8') + '\n')
    try:
        return 0 if json.loads(data).get('ok') else 1
    except ValueError:
        return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv))
