import json
from pathlib import Path
import unittest
from unittest import mock
from nightshift import quality as q
from nightshift.media import ArtifactLedger, approve_output, MediaError
from nightshift.paths import sha256_file
from nightshift.sandbox import Backend, Sandbox
from nightshift.supervisor import Supervisor
from nightshift.state import Task, TaskState
import test_supervisor as fixtures


def task(card='10'):
    return Task('N'+card, 'Show a precise contact then release, take-01', acceptance=(
        '/usr/bin/python3 -IB /trusted/media_check.py video /output/cards/'+card+'/take-01/clip.mp4 --fps 24',))


def answer(major=False):
    review = dict(decision='candidate', opening='Doors are opening',action='A scarf crosses the threshold',
        ending='The wheel comes back',craft='Warm layered surfaces',continuity='The wheel stays red',
        comparison='The wheel returns on time',defects=[])
    if major:
        review['defects'].append(dict(frame=36,where='door edge',severity='major',problem='wheel clips door',change='redraw contact poses'))
    return dict(model=q.critic.RESIDENT,request_id='fixture',text=json.dumps(review))


class ReviewTest(unittest.TestCase):
    setUp = fixtures.SupervisorTest.setUp
    tearDown = fixtures.SupervisorTest.tearDown

    def prepare(self):
        self.state.save([task()])
        root = self.paths.root/'outputs'
        output = mock.patch('nightshift.media.output_root',return_value=root)
        output.start()
        self.addCleanup(output.stop)
        self.ledger = ArtifactLedger(approve_output(self.paths,'r1',str(root/'r1'),['publish']))
        trusted = self.paths.verification/'trusted'
        trusted.mkdir(parents=True)
        (trusted/'sample_media.py').touch()
        self.adapter = fixtures.FakeAdapter()
        self.verifier = fixtures.FakeVerifier()
        self.verifier._mounts = lambda: []
        self.sup = Supervisor(self.paths,self.spec,self.config,self.adapter,self.verifier)
        self.backend = Backend('fake','true',verified=True)

    def publish(self,take,blob,correction=''):
        rel='cards/10/'+take+'/clip.mp4'
        p=self.ledger.dir/rel
        p.parent.mkdir(parents=True)
        p.write_bytes(blob)
        self.ledger.update('10',take,status='verified',kind='video',path=rel,sha256=sha256_file(p),
                           media=dict(frames=48,fps='24/1'),meta=dict(correction=correction))
        return sha256_file(p)

    def test_bad_calibration_stops_before_generation(self):
        self.prepare()
        with mock.patch.object(Sandbox,'verify',return_value=self.backend), mock.patch.object(q,'ask',return_value={'text':'guess'}):
            self.assertEqual(self.sup.run().status,'blocked')
        self.assertFalse(self.adapter.calls)

    def test_review_and_revision(self):
        self.prepare()
        def execute(sandbox,backend,t,workspace,timeout):
            take=q.target(t)[3]
            self.adapter.calls.append(take)
            self.digest=self.publish(take,take.encode(),'Rebuild the wheel contact using articulated poses')
            return mock.Mock(returncode=0)
        self.adapter.execute=execute
        self.worker.side_effect=lambda *a,**kw: mock.Mock(returncode=0,stdout=json.dumps(dict(
            groups=[dict(indices=list(range(i,i+12)),jpeg='fixture',sample_sha256=str(i)) for i in range(0,48,12)],indices=[0,36,47],peak_delta=5,sample_sha256=self.digest,jpeg='fixture')))
        responses=iter([answer(True),answer()])
        def respond(paths,alias,model,images,prompt,*args):
            if 'Fact-check' in prompt:
                return dict(text=json.dumps(dict(status='confirmed',evidence='Wheel visibly intersects door')),request_id='confirm')
            self.assertNotIn('wheel clips door',prompt)
            if 'film editor' in prompt:
                return next(responses)
            frame=json.loads(prompt.split('Frame indices: ')[1].split('. Brief')[0])[0]
            return dict(text=json.dumps(dict(decision='candidate',frame=frame,observation='Door meets scarf at sill',change='')),request_id='x')
        with (mock.patch.object(Sandbox,'verify',return_value=self.backend),
              mock.patch.object(q,'calibrate',return_value=q.critic.RESIDENT),
              mock.patch.object(q.critic,'ready',side_effect=[ValueError('wait'),None,None]),
              mock.patch.object(q.critic,'request',side_effect=respond),
              mock.patch.object(q.critic,'blind',side_effect=lambda call,a,b,brief:dict(retained=b['sha256'],winner=b['sha256'],improved=True))):
            self.assertEqual(self.sup.run().status,'blocked')
            self.assertFalse(self.adapter.calls)
            result=self.sup.run(resume=True)
        self.assertEqual(self.adapter.calls,['take-01','take-02'])
        self.assertEqual(result.status,'partial')
        t=TaskState(self.paths,'r1').load()[0]
        self.assertEqual((t.status,t.attempts,t.alternatives),('passed',2,1))
        self.assertIn('wheel clips door',t.title)
        rows=self.ledger._load()['entries']['10']
        self.assertEqual(q.disposition(rows['take-01']),'rejected')
        self.assertEqual(q.disposition(rows['take-02']),'candidate: playback pending')
        self.assertEqual(rows['take-02']['screen']['parent_sha256'],rows['take-01']['sha256'])
        with self.assertRaises(MediaError):
            self.ledger.update('10','take-01',status='verified')
        def record(stage,result,digest=self.digest):
            return q.record_review(self.paths,'r1','10','take-02',digest,stage,result,'review fixture')
        with self.assertRaises(ValueError): record('owner','accepted')
        with self.assertRaises(ValueError): record('playback','passed','wrong')
        self.assertEqual(record('playback','passed'),'candidate: owner pending')
        self.assertEqual(record('owner','accepted'),'accepted')
        self.assertEqual(record('owner','rejected'),'rejected')
        with self.assertRaises(ValueError): record('owner','accepted')
        self.assertIn('Visual: rejected',(self.ledger.dir/'START-HERE.html').read_text())

    def test_no_pass_on_empty_feedback(self):
        with self.assertRaises(ValueError): q.verdict('{"decision":"candidate"}')
        self.assertEqual(q.disposition({'status':'verified','sha256':'file'}),'unscreened')

    def test_collisions_and_restart(self):
        self.prepare()
        self.publish('take-01',b'preserved')
        with mock.patch.object(Sandbox,'verify',return_value=self.backend), mock.patch.object(q,'calibrate',return_value=q.critic.RESIDENT):
            self.assertEqual(self.sup.run(resume=True).status,'blocked')
        self.assertFalse(self.adapter.calls)

    def test_duplicate_and_frozen_are_not_candidates(self):
        import time
        self.prepare()
        self.publish('take-01',b'first')
        self.worker.return_value=mock.Mock(returncode=0,stdout=json.dumps(dict(peak_delta=0,sample_sha256='same',jpeg='fixture')))
        with mock.patch.object(q.critic,'request') as reviewer:
            d,r=q.screen(self.sup,self.backend,self.paths.run_workspace('r1'),task(),'local',time.time()+300)
            self.assertEqual(d,'reject')
            self.assertIn('Frozen',r)
            self.publish('take-02',b'new-container','Change the pose and hold duration')
            d,r=q.screen(self.sup,self.backend,self.paths.run_workspace('r1'),q.revision(task(),'take-01',r),'local',time.time()+300)
            self.assertEqual(d,'reject')
            self.assertIn('Repeated',r)
            reviewer.assert_not_called()

    def test_inspection_frames(self):
        self.assertEqual(q.checkpoints('**Inspect:** f0, f6/12/18, 1.5/1.9s',24),[0,6,12,18,36,46])

    def test_invented_frame_cannot_steer_revision(self):
        with self.assertRaisesRegex(ValueError,'unseen frame'):
            q.verdict(answer(True)['text'], [0,5,11])
