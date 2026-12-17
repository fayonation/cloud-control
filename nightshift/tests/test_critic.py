import json
from unittest import TestCase,mock
from dataclasses import replace
from nightshift import critic,quality,cli
from test_review_gates import task


class CriticTests(TestCase):
    def test_blind_order_bias(self):
        def vote(images,question):
            self.assertNotIn('take-01',question)
            return dict(request_id='r',text=json.dumps(dict(pick='A',reason='contacts are convincing')))
        with mock.patch.object(critic,'paired',return_value='jpeg'):
            pair=critic.blind(vote,{'sha256':'a'},{'sha256':'b'},'Product action')
        self.assertEqual(pair['votes'][0]['order'],pair['votes'][1]['order'][::-1])
        self.assertIsNone(pair['winner'])
        self.assertEqual(pair['retained'],'a')

    def test_all_limits(self):
        for mode,limit in critic.CAPS.items():
            t=replace(task(),review={'mode':mode})
            for i in range(limit):
                change=quality.outcome(t,'reject','new technique',3,True)
                if i+1==limit:
                    self.assertEqual(change['status'],'blocked')
                else:
                    self.assertEqual(change['status'],'pending')
                    t=replace(t,attempts=i+1,**change)
            self.assertEqual(quality.outcome(replace(task('01'),review=t.review),'reject','bad',3)['status'],'blocked')
        with self.assertRaises(ValueError): critic.policy({'mode':'unlimited'})
        with self.assertRaises(ValueError): critic.policy({'rois':[[.5,.5,.75,.75]]})

    def test_stagnation(self):
        t=replace(task(),review={'mode':'overnight'},attempts=3,stalled_reviews=2)
        self.assertEqual(quality.outcome(t,'reject','same',3)['status'],'blocked')
        self.assertEqual(quality.outcome(t,'reject','different',3,True)['stalled_reviews'],0)

    def test_missing_gpu_and_wrong_resident(self):
        t=replace(task(),review={'gpu_mib':15000})
        with (mock.patch('nightshift.admission.capacity',return_value={'effective_free_mib':200}),
              mock.patch('nightshift.admission.current_resident',side_effect=[{'id':critic.RESIDENT},{'id':'another'}])):
            with self.assertRaisesRegex(ValueError,'GPU'):critic.ready(t)
            with self.assertRaisesRegex(ValueError,'owner'):critic.ready(t)

    def test_spec_roundtrip(self):
        review={'mode':'research','lesson_key':'animation','references':['product.png'],'rois':[[.2,.3,.2,.4]]}
        parsed=cli.parse_tasks([dict(id='N1',title='Frame',acceptance=list(task().acceptance),review=review)])
        self.assertEqual(parsed[0].to_dict()['review'],review)

    def test_refuted_claim(self):
        def review(images,question):
            return dict(text=json.dumps(dict(status='refuted',evidence='Jar still present on the right')),request_id='x')
        proof=critic.confirm(review,dict(jpeg='test',indices=[4,5,6],sample_sha256='fixture'),'jar gone')
        self.assertEqual(proof['status'],'refuted')

    def test_history_scope(self):
        from tempfile import TemporaryDirectory
        from nightshift.paths import LabPaths
        with TemporaryDirectory() as root:
            paths=LabPaths(root)
            run=paths.run('fixture')
            run.mkdir(parents=True)
            (run/'submission.json').write_text(json.dumps({'source':'fixture'}))
            (run/'report.json').write_text('{}')
            screen=dict(lesson_key='clay',artifact_sha256='digest',history=[dict(stage='owner',note='needs volume',result='rejected')])
            row=dict(sha256='digest',screen=screen)
            with mock.patch('nightshift.media.load_approval',return_value={'output_dir':root,'run_id':'fixture'}), mock.patch('nightshift.media.ArtifactLedger._load',return_value={'entries':{'18':{'take-01':row}}}):
                self.assertEqual(critic.history(paths,'fixture','clay')[0]['note'],'needs volume')
                self.assertFalse(critic.history(paths,'other','clay'))
                self.assertFalse(critic.history(paths,'fixture',''))
                self.assertFalse(critic.history(paths,'fixture','pack'))
                screen['history'][0]['stage']='playback'
                self.assertFalse(critic.history(paths,'fixture','clay'))
