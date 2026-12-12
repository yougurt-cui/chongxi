import unittest
from main import *
from issues import *
class Issues(unittest.TestCase):
 def setUp(self):
  self.t,self.c,_=aggregate(read(ROOT/'data/experience_search_term.json'),read(ROOT/'data/douyin_comment_typed_extraction.json'),'日常驱虫','猫');self.i=catalog(self.t,self.c,None);self.m=match(self.c[0],self.i,None,ROOT)
 def test_scope(self):
  self.assertEqual(sum(bool(scoped(self.c,self.m,i['id'])) for i in self.i),1)
 def test_candidates_preserved(self):
  self.assertEqual(set(q for i in self.i for q in i['questions']),set(q for t in self.t for q in t['source_questions']))
 def test_partial(self):
  self.assertTrue(all(q['match_type']=='partial' for m in self.m if m['match_type']=='direct' for q in m['questions']))
 def test_invalid_quote(self):
  import tempfile
  with tempfile.TemporaryDirectory() as d:
   def fake(stage,payload):return {'matches':[{'record_no':'1','issue_id':self.i[0]['id'],'match_type':'direct','quote':'不存在'}]}
   with self.assertRaises(ValueError):match(self.c[0],self.i,fake,Path(d))
 def test_overlap(self):
  stats={'s':{'groups':[{'comment_ids':['a','b']}]},'t':{'groups':[{'comment_ids':['b','c']}]}}
  topics=[{'title':'A','stat_ids':['s']},{'title':'B','stat_ids':['s']},{'title':'C','stat_ids':['t']}]
  kept,audit=dedup_topics(topics,stats);self.assertEqual(len(kept),2);self.assertEqual(audit[0]['jaccard'],1);self.assertAlmostEqual(audit[1]['jaccard'],1/3)
