"""Optional manager-side integrity check against an explicitly supplied deck copy."""
import hashlib
import json
import os
from pathlib import Path
import unittest


@unittest.skipUnless(os.environ.get('NIGHT_REEL_FIXTURE'), 'supply a disposable deck copy')
class DeckTest(unittest.TestCase):
    def test_all_prompts(self):
        root = Path(os.environ['NIGHT_REEL_FIXTURE'])
        handoff = (root/'GIVE-TO-AGENT.md').read_text()
        cards = json.loads((root/'queue.json').read_text())
        self.assertEqual([c['id'] for c in cards],[f'{i:02}' for i in range(1,25)])
        records = (root/'cards.txt').read_text().splitlines()
        self.assertEqual(len(records),24)
        rejects=set()
        for card,record in zip(cards,records):
            path=root/'prompts'/(card['id']+'.md')
            self.assertEqual(card['card'],str(path.relative_to(root)))
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),card['sha256'])
            brief=path.read_text().strip()
            self.assertIn(brief,handoff)
            self.assertTrue(record.startswith(card['id']+'|'+card['title']+'|'))
            for field in ('Art direction','Action and sound','Independent review','Inspect','Reject if'):
                self.assertIn('**'+field+':**',brief)
            rejects.add(brief.split('**Reject if:**')[1].splitlines()[0])
            if card['id']=='01':
                self.assertIn('Single attempt only',brief)
                self.assertIn('896×1568',brief)
            else:
                self.assertIn('**Targeted repair:**',brief)
        self.assertEqual(len(rejects),24)
