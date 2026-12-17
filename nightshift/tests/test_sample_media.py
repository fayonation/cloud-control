import base64
import hashlib
import io
import os
import subprocess
import unittest

from PIL import Image

from verification.trusted.sample_media import _options, sample


class SampleMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fd = os.memfd_create('sampler-test')
        cls.addClassCleanup(os.close, fd)
        cls.path = f'/proc/{os.getpid()}/fd/{fd}'
        subprocess.run(['/usr/bin/ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                        'color=red:s=320x120:r=24,drawbox=x=160:y=0:w=160:h=120:c=blue:t=fill',
                        '-frames:v', '49', '-c:v', 'ffv1', '-f', 'matroska', '-'],
                       stdout=fd, check=True)

    def decode(self, sheet):
        data = base64.b64decode(sheet['jpeg'], validate=True)
        self.assertEqual(hashlib.sha256(data).hexdigest(), sheet['sample_sha256'])
        return Image.open(io.BytesIO(data))

    def test_groups_and_crops(self):
        opts = _options(['7', '--rois', '[[0,0,0.5,1],[0.5,0,0.5,1]]'])
        result = sample(self.path, 48, 24, *opts)
        self.assertIn(7, result['indices'])
        self.decode(result)
        self.assertEqual(len(result['groups']), 4)
        for i, group in enumerate(result['groups']):
            self.assertEqual(group['indices'], list(range(i*12, i*12+12)))
            self.assertEqual(self.decode(group).size, (1408, 1116))
        self.assertEqual([c['roi'] for c in result['crops']], opts[1])
        for crop, channel in zip(result['crops'], (0, 2)):
            self.assertEqual(crop['indices'], [0, 24, 47])
            image = self.decode(crop)
            for x in (256, 768, 1280):
                self.assertGreater(image.getpixel((x, 256))[channel], 230)

    def test_boundaries(self):
        for frames, lengths in ((1, []), (13, [12, 1]), (49, [])):
            result = sample(self.path, frames, 24, *_options([]))
            self.assertEqual([len(g['indices']) for g in result['groups']], lengths)
            self.assertEqual(result['crops'], [])

    def test_bad_rois_before_decode(self):
        for bad in (None, {}, [[0, 0, 1, 1]]*4, [[0, 0, 1]], [[False, 0, 1, 1]],
                    [[0, 0, 0, 1]], [[0, .6, 1, .5]], [[0, 0, float('nan'), 1]]):
            with self.assertRaises(ValueError):
                sample('missing', 12, 24, rois=bad)
        with self.assertRaises(ValueError):
            _options(['--rois', '[]', '1'])

    def test_long_video_cut_coverage(self):
        data=sample(self.path,49,24,[6,24])
        self.assertEqual(data['groups'][0]['indices'],[5,6,7,23,24,25])
        self.assertEqual(data['checkpoints'][1]['local_delta'],0)
