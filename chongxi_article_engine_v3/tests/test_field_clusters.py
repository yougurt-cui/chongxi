import tempfile
import unittest
from pathlib import Path
from field_clusters import checked_group, cluster_summary
from field_summary import summarize


class ClusterTests(unittest.TestCase):
    def test_clusters_use_unique_comment_count_and_keep_status(self):
        comments = [{'id':'1','records':[{'action':[{'name':'内驱','status':'performed'},
                                                     {'name':'体内驱虫','status':'performed'},
                                                     {'name':'内驱','status':'suggested'}]}]},
                    {'id':'2','records':[{'action':[{'name':'内驱','status':'performed'}]}]}]
        def fake(payload):
            return {'groups':[{'label':'体内驱虫','ids':[x['id'] for x in payload['items']]}]}
        with tempfile.TemporaryDirectory() as d:
            result=cluster_summary(summarize(comments,include_ids=True),fake,Path(d),batch_size=1)
        action=next(f for f in result['fields'] if f['name']=='action')
        self.assertEqual({c['status']:c['comment_count'] for c in action['clusters']},
                         {'performed':2,'suggested':1})

    def test_rejects_missing_or_duplicate_ids(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                checked_group(['一','二'],'测试',lambda p:{'groups':[{'label':'x','ids':[0,0]}]},Path(d))
            with self.assertRaises(ValueError):
                checked_group(['一','二'],'测试',lambda p:{'groups':[{'label':'x','ids':[0]}]},Path(d))


if __name__ == '__main__':
    unittest.main()
