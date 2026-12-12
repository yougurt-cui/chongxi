import unittest
from field_summary import summarize
from main import aggregate


class FieldSummaryTests(unittest.TestCase):
    def test_field_counts_deduplicate_comment_and_keep_status(self):
        comments = [{'id': '1', 'records': [
            {'action': [{'name': '驱虫', 'status': 'performed', 'quote': '已驱虫'},
                        {'name': '驱虫', 'status': 'performed', 'quote': '已驱虫'}]},
            {'action': [{'name': '驱虫', 'status': 'suggested'}]}]},
            {'id': '2', 'records': [{'action': [{'name': '驱虫', 'status': 'performed'}]}]}]
        field = next(x for x in summarize(comments)['fields'] if x['name'] == 'action')
        self.assertEqual(field['comment_count'], 2)
        self.assertEqual({x['status']: x['comment_count'] for x in field['values']},
                         {'performed': 2, 'suggested': 1})

    def test_latest_run_keeps_all_events_without_mixing_old_run(self):
        terms = [{'search_term': '驱虫', 'health_topic': '驱虫', 'category': '猫'}]
        rows = [{'search_keyword': '驱虫', 'comment_external_id': '1', 'record_no': n,
                 'run_id': run, 'created_at': stamp}
                for n, run, stamp in [(1, 'old', '2020'), (2, 'old', '2020'),
                                      (1, 'new', '2021'), (3, 'new', '2021')]]
        _, comments, _ = aggregate(terms, rows, '驱虫', '猫')
        self.assertEqual({x['record_no'] for x in comments[0]['records']}, {1, 3})


if __name__ == '__main__':
    unittest.main()
