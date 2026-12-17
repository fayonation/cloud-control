from unittest import TestCase, mock
from tempfile import TemporaryDirectory
from pathlib import Path
from test_review_gates import task
from nightshift import quality as q

class Gates(TestCase):
    def test_dependency(self):
        a,b=task(),task('11')
        b.review={'after':[a.id]}
        with TemporaryDirectory() as tmp, mock.patch.object(q,'ArtifactLedger') as ctor:
            ledger=ctor.return_value
            ledger.dir=Path(tmp)
            rel=q.target(a)[1]
            path=ledger.dir/rel
            path.parent.mkdir(parents=True)
            path.write_bytes(b'preview')
            digest=q.sha256_file(path)
            screen=dict(artifact_sha256=digest,decision='reject',reason='cropped at 4s and 8.5s')
            row=dict(path=rel,kind='video',status='verified',sha256=digest,screen=screen)
            ledger._load.return_value={'entries':{'10':{'take-01':row}}}
            for status in ('blocked','passed'):
                a.status=status
                with self.assertRaises(ValueError):q.stage_inputs(b,[a],{})
            screen['decision']='candidate'
            self.assertEqual(q.stage_inputs(b,[a],{})[0]['sha256'],digest)
            path.write_bytes(b'changed')
            with self.assertRaises(ValueError):q.stage_inputs(b,[a],{})

    def test_diagnostic(self):
        note=q.worker_failure(task(),mock.Mock(returncode=1,stderr='token=secret missing clip'))
        self.assertIn('exit 1',note)
        self.assertIn('missing clip',note)
        self.assertNotIn('secret',note)

    def test_version_chain_and_unrelated_work(self):
        a,b,c,d=(task(str(n)) for n in (10,11,12,13))
        b.review={'after':[a.id]}; c.review={'after':[b.id]}
        with TemporaryDirectory() as tmp, mock.patch.object(q,'ArtifactLedger') as ctor:
            ledger=ctor.return_value; ledger.dir=Path(tmp)
            entries={}
            for t in (a,b,c,d):
                rel=q.target(t)[1]; path=ledger.dir/rel
                path.parent.mkdir(parents=True); path.write_bytes(t.id.encode())
                entries.setdefault(q.target(t)[2],{})[q.target(t)[3]]=dict(
                    path=rel,kind='video',status='verified',sha256=q.sha256_file(path),
                    screen=dict(artifact_sha256=q.sha256_file(path),decision='candidate'))
            ledger._load.return_value={'entries':entries}
            for t in (a,b,c,d): t.status='passed'
            ai=[{'stage':'N10','path':'/output/'+q.target(a)[1],'sha256':q.sha256_file(ledger.dir/q.target(a)[1])}]
            bi=[{'stage':'N11','path':'/output/'+q.target(b)[1],'sha256':q.sha256_file(ledger.dir/q.target(b)[1])}]
            self.assertEqual(q.stage_inputs(b,[a,b,c,d],{}),ai)
            entries['11']['take-01']['screen']['inputs']=[]  # unversioned legacy stage
            with self.assertRaises(ValueError): q.stage_inputs(c,[a,b,c,d],{})
            entries['11']['take-01']['screen']['inputs']=ai
            self.assertEqual(q.stage_inputs(c,[a,b,c,d],{}),[bi[0]])
            self.assertEqual(q.stage_inputs(d,[a,b,c,d],{}),[])
            # A regenerated/changed predecessor invalidates B and C, not unrelated D.
            (ledger.dir/q.target(a)[1]).write_bytes(b'changed')
            with self.assertRaises(ValueError): q.stage_inputs(b,[a,b,c,d],{})
            with self.assertRaises(ValueError): q.stage_inputs(c,[a,b,c,d],{})
            self.assertEqual(q.stage_inputs(d,[a,b,c,d],{}),[])
            # A cycle cannot unlock a stage.
            a.review={'after':[c.id]}
            with self.assertRaises(ValueError): q.stage_inputs(c,[a,b,c,d],{})
