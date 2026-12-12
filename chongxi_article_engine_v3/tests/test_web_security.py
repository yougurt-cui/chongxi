import importlib
import os
import unittest
from unittest.mock import patch


class WebSecurityTests(unittest.TestCase):
    def test_workbench_session_required(self):
        with patch.dict(os.environ, {'ARTICLE_REQUIRE_LOGIN': '1', 'CHONGXI_SESSION_SECRET': 'test-secret'}):
            import web_app
            module=importlib.reload(web_app)
            client=module.app.test_client()
            self.assertEqual(client.get('/').status_code,302)
            self.assertEqual(client.post('/api/jobs',json={}).status_code,401)
            with client.session_transaction() as session:
                session['workbench_user']={'role':'member'}
            self.assertEqual(client.get('/').status_code,200)
            with client.session_transaction() as session:
                session['workbench_user']={'role':'brand_growth'}
            self.assertEqual(client.get('/api/active').status_code,401)


if __name__ == '__main__':
    unittest.main()
