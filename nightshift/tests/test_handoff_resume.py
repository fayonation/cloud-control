import json, tempfile, time
from pathlib import Path
from unittest import TestCase, mock
from contextlib import nullcontext
from nightshift import phase_runner as r

class Handoff(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'job.json'
        self.active='chat'
        self.calls=[]
        self.owner=None
        self.busy=0
        self.switch=r.Switcher(mock.Mock(render_gate=lambda _:nullcontext()))
        self.switch.managed_residency=True
        patch=mock.patch.object(r,'command',side_effect=self.command)
        patch.start()
        self.addCleanup(patch.stop)

    def command(self,app,op,*args):
        if op=='capacity':return json.dumps(dict(residents=[dict(id=self.active,state='active',health=True)] if self.active else []))
        if op=='--help':return '--idle-only'
        if op=='admission':
            if args[0]=='status':return json.dumps(dict(reachable=True,paused=bool(self.owner),reason=self.owner,active_slots=self.busy,queue=0))
            self.owner=args[2] if args[0]=='pause' else None
        if op=='stop':
            self.assertTrue(self.owner)
            self.assertIn('--idle-only',args)
            self.active=None
        if op=='start':self.active=args[0]

    def drive(self):
        def work(key):
            self.calls.append((key,self.active))
            return 'ok',False
        return r.drive(self.path,{k:(v,lambda k=k:work(k)) for k,v in [('plate','image'),('check','review'),('motion','video'),('qc','review')]},self.switch,'critic',deadline=time.time()+300)

    def test_resume(self):
        self.busy=1
        with self.assertRaises(r.Hold):self.drive()
        self.assertFalse(self.calls)
        self.busy=0
        self.switch.studio.release_idle_comfy.side_effect=[r.Hold('busy'),None,None,None]
        with self.assertRaises(r.Hold):self.drive()
        self.assertEqual(self.calls,[('plate',None)])
        self.drive()
        self.drive()
        self.assertEqual(self.calls,[('plate',None),('check','critic'),('motion',None),('qc','critic')])
        self.assertEqual(self.active,'chat')
        self.assertIsNone(self.owner)

    def test_protected(self):
        self.switch.managed_residency=False
        with self.assertRaises(r.Hold):self.drive()
        self.assertEqual(self.active,'chat')
        self.assertFalse(self.calls)
