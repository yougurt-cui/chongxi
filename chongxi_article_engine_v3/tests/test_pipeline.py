import unittest
from main import *
class Pipeline(unittest.TestCase):
 def test_join(self):
  t=read(ROOT/'data/experience_search_term.json');r=read(ROOT/'data/douyin_comment_typed_extraction.json');self.assertEqual(len(aggregate(t[:1],r,'日常驱虫')[1]),0);self.assertEqual(len(aggregate(t,r+r,'日常驱虫')[1]),1)
 def test_unknown(self):
  t=read(ROOT/'data/experience_search_term.json');r=read(ROOT/'data/douyin_comment_typed_extraction.json');_,b,_=aggregate(t,r,'日常驱虫');x=validate(demo_normalize(b),b,['频率','生活环境','驱虫类型']);self.assertIsNone(x[0]['dimensions']['驱虫类型']);s=statistics(x,[{'id':'S','name':'类型','dimensions':['驱虫类型'],'intents':['用户经验']}]);self.assertEqual(s[0]['known_count'],0);self.assertEqual(s[0]['missing_count'],1)
 def test_dedup(self):
  x={'comment_id':'c','evidence_type':'用户经验','dimensions':{'频率':'每3个月一次'}};s=statistics([x,x],[{'id':'S','name':'频率','dimensions':['频率'],'intents':['用户经验']}]);self.assertEqual(s[0]['groups'][0]['count'],1)
