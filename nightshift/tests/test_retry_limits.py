from dataclasses import replace
import unittest
from test_review_gates import task
from nightshift import quality as q


class RetryTest(unittest.TestCase):
    def test_limits(self):
        self.assertEqual(q.outcome(task('01'),'reject','smear',3)['status'],'blocked')
        self.assertEqual(q.outcome(task(),'uncertain','unreadable',3)['status'],'blocked')
        t=task()
        for i in [1,2]:
            update=q.outcome(t,'reject','bad contact',5)
            t=replace(t,attempts=i,**update)
            self.assertEqual(q.target(t)[3],f'take-0{i+1}')
        self.assertEqual(q.outcome(t,'reject','poor lighting',5)['status'],'blocked')
        self.assertEqual(q.outcome(task(),'reject','bad contact',1)['status'],'blocked')
