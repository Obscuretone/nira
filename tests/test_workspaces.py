import re
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from backend.app import create_app, digest, password_hash
from backend.store import DomainError, Issue, Project, Release, Store, Token


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'nira.sqlite'
        self.config = dict(database_url=f'sqlite:///{path}', origin='http://localhost',
                           username='owner', password_hash=password_hash('workspace-fixture'),
                           path_prefix='', secure_cookie=False)

    def test_record_summaries_return_only_requested_ids_and_fields(self):
        app = create_app(self.config)
        store = app.state.store
        self.addCleanup(store.engine.dispose)
        raw_token = 'summary-read-fixture'
        with store.tx() as database:
            database.add(Token(name='Summary', digest=digest(raw_token), scope='read'))
        visible = store.create_project({'key': 'HOME', 'name': 'Household', 'description': 'Internal project notes'})
        hidden = store.create_project({'key': 'LAB', 'name': 'Lab'})
        epic = store.create_issue('HOME', {'title': 'Restore archive', 'description': 'Internal notes', 'type': 'epic'})
        store.create_issue('LAB', {'title': 'Separate work'})
        headers = {'Authorization': f'Bearer {raw_token}'}
        with TestClient(app, base_url='http://localhost') as client:
            self.assertEqual(client.get('/api/record-summaries', params={'project': visible['id']}).status_code, 401)
            response = client.get('/api/record-summaries', params=[
                ('project', visible['id']), ('project', str(uuid4())), ('issue', epic['id']), ('issue', hidden['id']),
            ], headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {
                'projects': [{'id': visible['id'], 'key': 'HOME', 'title': 'Household', 'type': 'project'}],
                'issues': [{'id': epic['id'], 'key': 'HOME-1', 'title': 'Restore archive', 'type': 'epic'}],
            })
            self.assertEqual(client.get('/api/record-summaries', params={'project': 'HOME'}, headers=headers).status_code, 422)
            excessive = [('project', visible['id'])] * 101
            self.assertEqual(client.get('/api/record-summaries', params=excessive, headers=headers).status_code, 400)

    def test_upgrade_groups_legacy_projects_and_preserves_explicit_moves(self):
        store = Store(self.config['database_url'])
        self.addCleanup(store.engine.dispose)
        Project.__table__.create(store.engine)
        Release.__table__.create(store.engine)
        Issue.__table__.create(store.engine)
        with store.tx() as database:
            personal = Project(key='HOME', name='Household')
            plugin = Project(key='FIELD', name='Field Scope', category='Plugin business')
            database.add_all([personal, plugin])
            database.flush()
            issue = Issue(project_id=plugin.id, number=1, title='Agency pilot')
            database.add(issue)
            database.flush()
            issue_id = issue.id

        store.initialize()
        self.assertEqual([p['key'] for p in store.list_projects('personal')], ['HOME'])
        self.assertEqual([p['key'] for p in store.list_projects('plugin-company')], ['FIELD'])
        self.assertEqual(store.list_issues(workspace='personal')['total'], 0)
        self.assertEqual(store.list_issues(workspace='plugin-company')['items'][0]['id'], issue_id)
        project = store.get_project('FIELD')
        store.update_project('FIELD', {'workspace_key': 'personal'}, project['version'])
        store.initialize()
        self.assertEqual(store.get_issue('FIELD-1')['workspace_key'], 'personal')
        self.assertEqual(store.get_issue('FIELD-1')['id'], issue_id)
        self.assertEqual(store.list_projects('plugin-company'), [])

        reloaded = store.get_project('FIELD')
        renamed = store.update_project('FIELD', {'key': 'FIELDNEXT'}, reloaded['version'])
        self.assertEqual(renamed['id'], reloaded['id'])
        store.initialize()
        self.assertEqual(store.get_issue('FIELD-1')['key'], 'FIELDNEXT-1')

    def test_project_key_rename_preserves_identity_and_addresses(self):
        app = create_app(self.config)
        store = app.state.store
        self.addCleanup(store.engine.dispose)
        raw_token = 'project-key-read-fixture'
        with store.tx() as database:
            database.add(Token(name='Read only', digest=digest(raw_token), scope='read'))
        project = store.create_project({'key': 'PAYMENTS', 'name': 'Crypto checkout'})
        other = store.create_project({'key': 'COMMERCE', 'name': 'Rare Prose commerce'})
        parent = store.create_issue('PAYMENTS', {'title': 'Checkout'})
        child = store.create_issue('PAYMENTS', {'title': 'Reconcile', 'parent_id': parent['id']})
        external = store.create_issue('COMMERCE', {'title': 'Card payments'})
        store.add_comment('PAYMENTS-2', 'Synthetic history')
        store.link_issues('PAYMENTS-2', external['key'])
        before = store.get_issue(child['id'])

        with TestClient(app, base_url='http://localhost') as client:
            path = '/api/projects/PAYMENTS'
            request = {'key': 'cryptopay', 'expected_version': project['version']}
            read_headers = {'Authorization': f'Bearer {raw_token}'}
            self.assertEqual(client.patch(path, headers=read_headers, json=request).status_code, 403)
            login = client.post('/api/login', json={'username': 'owner', 'password': 'workspace-fixture'})
            headers = {'X-CSRF-Token': login.json()['csrf']}
            for key, status in (('not-valid', 400), ('COMMERCE', 409)):
                response = client.patch(path, headers=headers, json={**request, 'key': key})
                self.assertEqual(response.status_code, status)
            response = client.patch(path, headers=headers, json=request)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['id'], project['id'])
            self.assertEqual(client.patch(path, headers=headers, json=request).status_code, 409)
            for key in ('PAYMENTS', 'CRYPTOPAY', project['id']):
                opened = client.get(f'/api/projects/{key}').json()
                self.assertEqual((opened['id'], opened['key']), (project['id'], 'CRYPTOPAY'))
            for key in ('PAYMENTS-2', 'CRYPTOPAY-2', child['id']):
                opened = client.get(f'/api/issues/{key}').json()
                self.assertEqual((opened['id'], opened['key']), (child['id'], 'CRYPTOPAY-2'))
                self.assertEqual(client.get(f'/browse/issue/{key}').status_code, 200)

        after = store.get_issue(child['id'])
        self.assertEqual(after['comments'], before['comments'])
        self.assertEqual(after['activity'], before['activity'])
        self.assertEqual(after['links'], before['links'])
        self.assertEqual(after['parent_id'], parent['id'])
        self.assertEqual(store.get_issue('PAYMENTS-1')['subtasks'][0]['key'], 'CRYPTOPAY-2')
        self.assertEqual(store.list_issues(q='PAYMENTS-2')['items'][0]['id'], child['id'])
        self.assertEqual(store.list_issues(exact_key='PAYMENTS-2')['items'][0]['id'], child['id'])
        self.assertEqual(store.list_issues(project='PAYMENTS')['total'], 2)
        with self.assertRaises(DomainError) as conflict:
            store.create_project({'key': 'PAYMENTS', 'name': 'Ambiguous project'})
        self.assertEqual(conflict.exception.status, 409)
        with self.assertRaises(DomainError) as conflict:
            store.update_project(other['id'], {'key': 'PAYMENTS'}, other['version'])
        self.assertEqual(conflict.exception.status, 409)
        renamed = store.get_project(project['id'])
        store.update_project(project['id'], {'key': 'PAYMENTS'}, renamed['version'])
        self.assertEqual(store.get_issue('CRYPTOPAY-2')['key'], 'PAYMENTS-2')

    def test_direct_issue_uses_workspace_shell_after_sign_in(self):
        self.config['path_prefix'] = '/nira'
        app = create_app(self.config)
        store = app.state.store
        self.addCleanup(store.engine.dispose)
        raw_token = 'workspace-read-fixture'
        with store.tx() as database:
            database.add(Token(name='Preview', digest=digest(raw_token), scope='read'))

        with TestClient(app, base_url='http://localhost/nira', root_path='/nira') as client:
            path = '/browse/issue/FIELD-1'
            signed_out = client.get(path)
            self.assertEqual(signed_out.status_code, 401)
            self.assertIn('data-next="/nira/browse/issue/FIELD-1"', signed_out.text)
            token_headers = {'Authorization': f'Bearer {raw_token}'}
            self.assertEqual(client.post('/api/workspaces', headers=token_headers,
                                         json={'name': 'Agency'}).status_code, 403)

            login = client.post('/api/login', json={'username': 'owner', 'password': 'workspace-fixture'})
            self.assertEqual(login.status_code, 200)
            headers = {'X-CSRF-Token': login.json()['csrf']}
            self.assertEqual(client.post('/api/workspaces', json={'name': 'Agency'}).status_code, 403)
            workspace = client.post('/api/workspaces', headers=headers, json={'name': 'Agency'}).json()
            project = client.post('/api/projects', headers=headers, json={
                'key': 'FIELD', 'name': 'Field Scope', 'workspace_key': workspace['key'],
            }).json()
            issue = client.post('/api/projects/FIELD/issues', headers=headers,
                                json={'title': 'Agency pilot'}).json()
            direct = client.get(path)
            self.assertEqual(direct.status_code, 200)
            script = re.search(r'<script\b[^>]*\bsrc="/nira(/assets/[^"?\s]+\.js(?:\?[^"\s]*)?)"',
                               direct.text)
            self.assertIsNotNone(script, 'The workspace must load a script under the configured prefix')
            self.assertIn('content="/nira" name="nira-base"', direct.text)
            self.assertIn("script-src 'self'", direct.headers['content-security-policy'])
            bundle = client.get(script.group(1))
            self.assertEqual(bundle.status_code, 200)
            self.assertIn('javascript', bundle.headers['content-type'])
            self.assertEqual(client.get('/api/issues/FIELD-1').json()['workspace_key'], 'agency')
            self.assertEqual(client.get(f'/browse/issue/{issue["id"]}').status_code, 200)
            self.assertEqual(client.get('/browse/issue/FIELD-999').status_code, 404)
            self.assertIn('Agency pilot', client.get(path, headers=token_headers).text)
            moved = client.patch('/api/projects/FIELD', headers=headers, json={
                'workspace_key': 'personal', 'expected_version': project['version'],
            })
            self.assertEqual(moved.status_code, 200)
            self.assertEqual(client.get('/api/issues/FIELD-1').json()['id'], issue['id'])
