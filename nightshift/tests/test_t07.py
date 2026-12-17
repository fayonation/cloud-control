import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from nightshift.gallery import build_gallery
from nightshift.media import (ArtifactLedger, MediaBroker, MediaError, approve_output,
                              load_approval, reference_mounts, verify_media)
from nightshift.paths import LabPaths, sha256_file

ROOT = Path(__file__).parents[1]


def socket_call(path, request):
    payload = json.dumps(request).encode()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(120)
    sock.connect(path)
    sock.sendall(struct.pack('>I', len(payload)) + payload)
    header = sock.recv(4)
    length, = struct.unpack('>I', header)
    data = b''
    while len(data) < length:
        data += sock.recv(length - len(data))
    sock.close()
    return json.loads(data)


class T07Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root = base / 'outroot'
        self.root.mkdir()
        self.paths = LabPaths(base / 'lab')
        for name in ('config', 'policy'):
            shutil.copytree(ROOT / name, self.paths.root / name)
        cfg = self.paths.config / 'lab.toml'
        cfg.write_text(cfg.read_text().replace(
            '"~/Desktop/Visual AI Outputs/NightShift"', json.dumps(str(self.root))))
        self.paths.runs.mkdir(parents=True)
        self.run_id = 'r07'
        self.ws = self.paths.run_workspace(self.run_id)
        self.ws.mkdir(parents=True)
        self.ref = base / 'pack.bin'
        self.ref.write_bytes(b'reference-photo-bytes')
        self.ref_hash = sha256_file(self.ref)

    def approve(self, services=('synthetic', 'publish'), refs=None):
        return approve_output(self.paths, self.run_id, str(self.root / self.run_id),
                              list(services), refs if refs is not None else [
                                  {'name': 'pack.png', 'path': str(self.ref), 'sha256': self.ref_hash}])

    def test_approval_is_fresh_hashed_and_scoped(self):
        for bad_dir in (str(self.root / 'other'), str(self.root.parent / 'r07'),
                        str(self.root / 'r07' / 'sub')):
            with self.assertRaises(MediaError):
                approve_output(self.paths, self.run_id, bad_dir, ['synthetic'], [])
        (self.root / self.run_id).mkdir()
        with self.assertRaises(MediaError):
            approve_output(self.paths, self.run_id, str(self.root / self.run_id), ['synthetic'], [])
        (self.root / self.run_id).rmdir()
        with self.assertRaises(MediaError):
            approve_output(self.paths, self.run_id, str(self.root / self.run_id), ['synthetic'],
                           [{'name': 'pack.png', 'path': str(self.ref), 'sha256': '0' * 64}])
        record = self.approve()
        mounts = reference_mounts(record)
        self.assertIn('/references/pack.png', mounts)
        self.ref.write_bytes(b'tampered')
        with self.assertRaises(MediaError):
            load_approval(self.paths, self.run_id)

    def test_unapproved_operation_and_missing_approval_refuse(self):
        with self.assertRaises(MediaError):
            load_approval(self.paths, self.run_id)
        self.approve(services=['publish'])
        broker = MediaBroker(self.paths, self.run_id, self.ws)
        sock = broker.start()
        try:
            reply = socket_call(sock, {'op': 'image', 'dest_rel': 'x.png', 'prompt': 'x'})
            self.assertFalse(reply['ok'])
            self.assertIn('not approved', reply['reason'])
            reply = socket_call(sock, {'op': 'synthetic', 'kind': 'still', 'dest_rel': '../escape.png'})
            self.assertFalse(reply['ok'])
        finally:
            broker.stop()

    def test_full_artifact_path_synthetic_publish_gallery_and_export(self):
        self.approve()
        out = self.root / self.run_id
        broker = MediaBroker(self.paths, self.run_id, self.ws)
        sock = broker.start()
        try:
            still = socket_call(sock, {'op': 'synthetic', 'kind': 'still',
                                       'dest_rel': 'cards/01/take-01/frame.png', 'width': 270,
                                       'height': 480, 'id': '01', 'take': 'take-01',
                                       'title': 'Still card', 'question': 'Is the label readable?',
                                       'meta': {'model': 'synthetic-fixture', 'seed': 42}})
            self.assertTrue(still['ok'], still)
            self.assertEqual(still['media']['width'], 270)
            self.assertEqual(still['status'], 'verified')
            # A real encoded clip generated in the workspace and published binary-safely.
            ws_clip = self.ws / 'clip.mp4'
            subprocess.run(['/usr/bin/ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                            'testsrc2=size=320x180:rate=24:duration=2', '-f', 'lavfi', '-i',
                            'sine=frequency=440:sample_rate=48000:duration=2', '-c:v', 'libx264',
                            '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-ar', '48000', '-shortest',
                            str(ws_clip)], check=True)
            local_hash = sha256_file(ws_clip)
            prompt = self.ws / 'prompt.txt'
            prompt.write_text('prompt text')
            socket_call(sock, {'op': 'publish', 'source_rel': 'prompt.txt',
                               'dest_rel': 'cards/07/take-01/prompt.txt', 'kind': 'source',
                               'id': '07', 'take': 'take-01', 'prompt_source': 'cards/07/take-01/prompt.txt',
                               'title': 'Prompt source', 'question': 'q'})
            audio = socket_call(sock, {'op': 'synthetic', 'kind': 'audio',
                                       'dest_rel': 'cards/07/take-01/stem.wav', 'seconds': 1,
                                       'id': '07', 'take': 'take-01', 'title': 'Audio stem',
                                       'question': 'q'})
            self.assertTrue(audio['ok'], audio)
            published = socket_call(sock, {'op': 'publish', 'source_rel': 'clip.mp4',
                                           'dest_rel': 'cards/07/take-01/clip.mp4', 'kind': 'video',
                                           'id': '07', 'take': 'take-01', 'title': 'Clip',
                                           'question': 'Does it play?', 'prompt_source': 'cards/07/take-01/prompt.txt',
                                           'meta': {'model': 'synthetic-fixture', 'seed': 42}})
            self.assertTrue(published['ok'], published)
            self.assertEqual(published['sha256'], local_hash)
            self.assertEqual(published['media']['codec'], 'h264')
            self.assertEqual(published['media']['pix_fmt'], 'yuv420p')
            self.assertEqual(published['media']['audio_codec'], 'aac')
            self.assertEqual(published['media']['sample_rate'], '48000')
            # Binary-safe: published bytes are identical, not text-mangled.
            self.assertEqual((out / 'cards/07/take-01/clip.mp4').read_bytes(), ws_clip.read_bytes())
            # Failed take remains visible as a gap in ledger.
            bad = socket_call(sock, {'op': 'publish', 'source_rel': 'prompt.txt',
                                     'dest_rel': 'cards/09/take-01/bad.mp4', 'kind': 'video',
                                     'id': '09', 'take': 'take-01', 'title': 'Bad clip',
                                     'question': 'q'})
            self.assertFalse(bad['ok'])
            self.assertEqual(bad['status'], 'partial')
        finally:
            broker.stop()
        gallery = build_gallery(self.paths, self.run_id)
        self.assertTrue(gallery.is_file())
        self.assertIn('Keep', gallery.read_text())
        self.assertNotRegex(gallery.read_text(), r'<(video|audio)[^>]*\sautoplay')
        picks = Path(self.tmp.name) / 'picks.json'
        env = dict(os.environ)
        done = subprocess.run(['/usr/bin/node', str(ROOT / 'verification/trusted/gallery_check.cjs'),
                               str(gallery), str(picks)], capture_output=True, text=True,
                              timeout=120, env=env)
        if done.returncode != 0:
            self.fail(done.stdout[-1000:] + done.stderr[-1000:])
        result = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['video_played'])
        self.assertEqual(len(result['picks']), 2)
        picks_json = json.loads(picks.read_text())
        self.assertEqual(len(picks_json), 2)
        # Manifest has durable unique rows and hashes; gaps remain recorded.
        manifest = json.loads((out / 'manifest.json').read_text())
        self.assertIn('09', manifest['entries'])
        self.assertEqual(manifest['entries']['09']['take-01']['status'], 'partial')
        self.assertIn('07', manifest['entries'])
        self.assertEqual(manifest['entries']['07']['take-01']['sha256'], local_hash)
        index = (out / 'INDEX.md').read_text()
        self.assertIn('09/take-01', index)
        self.assertIn('Gaps', index)

    def test_apply_media_rewrites_hand_off_write_to_worker_only_via_broker(self):
        # A symlink in the workspace may not be published.
        self.approve()
        os.symlink(self.ref, self.ws / 'escape.bin')
        broker = MediaBroker(self.paths, self.run_id, self.ws)
        sock = broker.start()
        try:
            reply = socket_call(sock, {'op': 'publish', 'source_rel': 'escape.bin',
                                       'dest_rel': 'cards/02/take-01/x.bin', 'kind': 'still',
                                       'id': '02', 'take': 'take-01'})
            self.assertFalse(reply['ok'])
            self.assertIn('regular file', reply['reason'])
        finally:
            broker.stop()


if __name__ == '__main__':
    unittest.main()
