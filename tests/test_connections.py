import importlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from calendar_sync import connections, core
from calendar_sync.providers import Google, SyncError

def google(key='team',calendar='team@example.com'):
    return {'key':key,'label':'Team calendar','client_id':'synthetic-client-id','calendar_id':calendar,
            'client_secret':'test-only-secret-value','refresh_token':'test-only-refresh-value'}

class ConnectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)
        env=patch.dict(os.environ,{'SYNC_DB':str(self.path/'sync.db'),
              'SYNC_CALENDARS_FILE':str(self.path/'file-calendars.json'),
              'SYNC_UI_MODE':'internal','SYNC_UI_ALLOWED_CIDRS':'127.0.0.1/32',
              'SYNC_UI_ALLOWED_HOSTS':'localhost','SYNC_UI_PASSWORD':'','SYNC_SESSION_KEY':'',
              'SYNC_INSECURE_LOCAL_HTTP':'0','SYNC_ALLOW_INSECURE_CONNECTION_SETUP':'0'})
        env.start();self.addCleanup(env.stop)
        os.environ.pop('SYNC_CONNECTION_KEY',None)
        import app
        self.app=importlib.reload(app).app
        self.client=self.app.test_client()

    def form_token(self,url='https://localhost'):
        self.client.get('/sync/connections',base_url=url)
        with self.client.session_transaction(base_url=url,path='/sync') as s:return s['csrf']

    def post(self,path,fields,url='https://localhost'):
        return self.client.post(path,base_url=url,data={**fields,'csrf':self.form_token(url)})

    def test_ui_save_write_only_storage_test_and_pair_list(self):
        values=google()
        self.assertEqual(self.post('/sync/connections/new/google',values).status_code,302)
        rows=core.configuration()
        self.assertTrue(rows['team']['_managed'])
        self.assertNotIn('client_secret',rows['team'])
        self.assertNotIn('refresh_token',rows['team'])
        raw=(self.path/'sync.db').read_bytes()
        self.assertNotIn(values['client_secret'].encode(),raw)
        self.assertNotIn(values['refresh_token'].encode(),raw)
        key=self.path/'calendar-connections.key'
        self.assertEqual(stat.S_IMODE(key.stat().st_mode),0o600)
        core.save_connection('google',google('second','second@example.com'))
        for endpoint in ('/sync/','/sync/connections','/sync/connections/team/edit'):
            reply=self.client.get(endpoint,base_url='https://localhost')
            self.assertEqual(reply.status_code,200)
            self.assertIn(b'Team calendar',reply.data)
            self.assertNotIn(values['client_secret'].encode(),reply.data)
            self.assertNotIn(values['refresh_token'].encode(),reply.data)
        with patch.object(Google,'check',autospec=True) as check:
            self.assertEqual(self.post('/sync/connections/team/test',{}).status_code,302)
            called=check.call_args.args[0]
            self.assertEqual(called.c['_credentials']['client_secret'],values['client_secret'])
        self.assertIn(b'Read access confirmed',self.client.get('/sync/connections',base_url='https://localhost').data)

    def test_plain_http_requires_separate_opt_in(self):
        with patch.dict(os.environ,{'SYNC_INSECURE_LOCAL_HTTP':'1'}):
            import app
            self.client=importlib.reload(app).app.test_client()
            page=self.client.get('/sync/connections/new/google',base_url='http://localhost')
            self.assertNotIn(b'type="password"',page.data)
            denied=self.post('/sync/connections/new/google',google(),url='http://localhost')
            self.assertEqual(denied.status_code,403)
            self.assertEqual(core.configuration(),{})
            with patch.dict(os.environ,{'SYNC_ALLOW_INSECURE_CONNECTION_SETUP':'1'}):
                self.assertEqual(self.post('/sync/connections/new/google',google(),url='http://localhost').status_code,302)

    def test_edits_keep_blank_credentials_and_protect_paired_calendar(self):
        core.save_connection('google',google())
        core.save_connection('google',google('other','other@example.com'))
        core.create_pair('team','other',core.configuration())
        edited={**google(),'label':'Updated label','client_secret':'','refresh_token':''}
        self.assertEqual(self.post('/sync/connections/team/edit',edited).status_code,302)
        self.assertEqual(core.provider_for('team',core.configuration()['team']).c['_credentials']['refresh_token'],
                         google()['refresh_token'])
        denied=self.post('/sync/connections/team/edit',{**edited,'calendar_id':'changed@example.com'})
        self.assertEqual(denied.status_code,400)
        self.assertIn(b'in a pair',denied.data)
        self.post('/sync/connections/team/remove',{'confirm':'yes'})
        self.assertIn('team',core.configuration())

    def test_missing_key_does_not_regenerate_over_saved_credentials(self):
        core.save_connection('google',google())
        key=self.path/'calendar-connections.key'
        key.unlink()
        with self.assertRaisesRegex(SyncError,'encryption key'):
            core.save_connection('google',google('other','other@example.com'))
        self.assertFalse(key.exists())

    def test_existing_file_connections_still_available_and_can_pair_with_ui(self):
        (self.path/'file-calendars.json').write_text(json.dumps({'existing':{
            'kind':'google','calendar_id':'existing@example.com','client_id':'old-client',
            'secret_env':'EXISTING_SECRET','refresh_token_env':'EXISTING_REFRESH'}}))
        core.save_connection('google',google())
        c=core.configuration()
        self.assertEqual(set(c),{'existing','team'})
        self.assertEqual(c['existing']['secret_env'],'EXISTING_SECRET')
        self.assertIsNotNone(core.create_pair('existing','team',c))
        with self.assertRaisesRegex(SyncError,'already has a connection'):
            core.save_connection('google',google('duplicate','existing@example.com'))

    def test_removed_unpaired_connection_is_gone_but_requires_confirmation(self):
        core.save_connection('google',google())
        self.post('/sync/connections/team/remove',{})
        self.assertIn('team',core.configuration())
        self.post('/sync/connections/team/remove',{'confirm':'yes'})
        self.assertNotIn('team',core.configuration())

    def test_caldav_only_approved_https_collection(self):
        with patch.dict(os.environ,{'SYNC_CALDAV_ALLOWED_HOSTS':'dav.example.com'}):
            self.assertEqual(connections.verify_caldav_host('https://dav.example.com/collection/'),'dav.example.com')
            for value in ('https://other.example.com/collection/','http://dav.example.com/collection/',
                          'https://dav.example.com:5443/collection/','https://dav.example.com/','https://127.0.0.1/m/'):
                with self.subTest(value=value), self.assertRaises(SyncError):
                    connections.verify_caldav_host(value)
