import unittest
from unittest.mock import patch

from server_data import load_server_data, read_server


class ServerDataTests(unittest.TestCase):
    def test_loads_matching_keywords_and_decodes_json(self):
        terms = [{'search_term': '猫 驱虫', 'health_topic': '日常驱虫',
                  'category': '猫', 'source_questions': '["问题"]'},
                 {'search_term': '狗', 'health_topic': '其他', 'category': '狗'}]
        comments = [{'search_keyword': '猫驱虫', 'action': '[{"name":"驱虫"}]'}]
        with patch('server_data.read_server', side_effect=[terms, comments]) as read:
            loaded_terms, loaded_comments = load_server_data('日常驱虫', '猫')
        self.assertEqual(read.call_args_list[1].args[2], {'猫驱虫'})
        self.assertEqual(loaded_terms[0]['source_questions'], ['问题'])
        self.assertEqual(loaded_comments[0]['action'][0]['name'], '驱虫')

    def test_ssh_failure_is_not_reported_as_empty_data(self):
        class Failed:
            returncode = 1
            stderr = 'connection failed'
        with patch('server_data.subprocess.run', return_value=Failed()):
            with self.assertRaisesRegex(RuntimeError, 'connection failed'):
                read_server('chongxi', 'terms')


if __name__ == '__main__':
    unittest.main()
