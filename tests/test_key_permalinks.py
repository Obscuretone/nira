import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import create_app, password_hash


class KeyPermalinkTests(unittest.TestCase):
    """Issue and project links use readable keys, like Jira's /browse/KEY-123."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'nira.sqlite'
        self.app = create_app(dict(database_url=f'sqlite:///{path}', origin='http://localhost',
                                   username='owner', password_hash=password_hash('permalink-fixture'),
                                   path_prefix='/nira', secure_cookie=False))
        self.addCleanup(self.app.state.store.engine.dispose)
        self.client = TestClient(self.app, base_url='http://localhost/nira', root_path='/nira',
                                 follow_redirects=False)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def sign_in(self):
        login = self.client.post('/api/login', json={'username': 'owner', 'password': 'permalink-fixture'})
        self.assertEqual(login.status_code, 200)
        headers = {'X-CSRF-Token': login.json()['csrf']}
        project = self.client.post('/api/projects', headers=headers,
                                   json={'key': 'OLDKEY', 'name': 'Permalinks'}).json()
        issue = self.client.post('/api/projects/OLDKEY/issues', headers=headers,
                                 json={'title': 'Readable links'}).json()
        renamed = self.client.patch('/api/projects/OLDKEY', headers=headers,
                                    json={'key': 'LINKS', 'expected_version': project['version']})
        self.assertEqual(renamed.status_code, 200, renamed.text)
        return project, issue

    def assertRedirect(self, path, location):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 302, f'{path}: {response.text}')
        self.assertEqual(response.headers['location'], location)

    def test_short_jira_style_links_redirect_without_a_lookup(self):
        # Signed out: the rewrite reveals nothing, and the target starts sign-in with the readable path.
        self.assertRedirect('/browse/links-1?view=board', '/nira/browse/issue/LINKS-1?view=board')
        self.assertRedirect('/browse/links', '/nira/browse/project/LINKS')
        signed_out = self.client.get('/browse/issue/LINKS-1')
        self.assertEqual(signed_out.status_code, 401)
        self.assertIn('data-next="/nira/browse/issue/LINKS-1"', signed_out.text)
        self.assertEqual(self.client.get('/browse/login.js').status_code, 200)
        self.assertEqual(self.client.get('/browse/not-a-key!').status_code, 404)

    def test_uuid_lowercase_and_former_keys_canonicalize_to_the_current_key(self):
        project, issue = self.sign_in()
        for ref in (issue['id'], 'links-1', 'OLDKEY-1', 'oldkey-1'):
            self.assertRedirect(f'/browse/issue/{ref}?q=x', '/nira/browse/issue/LINKS-1?q=x')
        for ref in (project['id'], 'links', 'OLDKEY'):
            self.assertRedirect(f'/browse/project/{ref}', '/nira/browse/project/LINKS')
        self.assertEqual(self.client.get('/browse/issue/LINKS-1').status_code, 200)
        self.assertEqual(self.client.get('/browse/project/LINKS').status_code, 200)

    def test_api_urls_use_keys_and_unknown_keys_get_a_page(self):
        project, issue = self.sign_in()
        detail = self.client.get('/api/issues/links-1').json()
        self.assertEqual(detail['id'], issue['id'])
        self.assertEqual(detail['url'], 'http://localhost/nira/browse/issue/LINKS-1')
        self.assertEqual(detail['project_url'], 'http://localhost/nira/browse/project/LINKS')
        project_detail = self.client.get('/api/projects/oldkey').json()
        self.assertEqual(project_detail['url'], 'http://localhost/nira/browse/project/LINKS')
        self.assertEqual(project_detail['next_issue']['url'], 'http://localhost/nira/browse/issue/LINKS-1')
        self.assertEqual(self.client.get(f"/api/projects/{project['id']}").json()['key'], 'LINKS')
        missing = self.client.get('/browse/issue/LINKS-99')
        self.assertEqual(missing.status_code, 404)
        self.assertIn('text/html', missing.headers['content-type'])
        self.assertIn('Issue not found', missing.text)
        self.assertEqual(self.client.get('/api/issues/LINKS-99').headers['content-type'], 'application/json')
