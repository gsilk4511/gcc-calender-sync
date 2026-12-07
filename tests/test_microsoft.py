import importlib
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from calendar_sync import core, microsoft
from calendar_sync.providers import HTTP, SyncError

TENANT='11111111-1111-1111-1111-111111111111'
CLIENT='22222222-2222-2222-2222-222222222222'
ACCOUNT={'kind':'microsoft-account','tenant_id':TENANT,'client_id':CLIENT,'user_id':'person-id',
         'mailbox':'operator@example.com','label':'Operator'}
ROSTER=[
 {'id':'shared+syncro','name':'Syncro','owner':{'address':'owner@example.com'},'canEdit':True},
 {'id':'shared+other','name':'Owner’s calendar','owner':{'address':'owner@example.com'},'canEdit':True},
 {'id':'birthdays','name':'Birthdays','owner':{'address':'operator@example.com'},'canEdit':False},
]
class Response:
    def __init__(self,body,code=200):self.body=body;self.status_code=code
    def json(self):return self.body

class MicrosoftTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir=Path(self.tmp.name);self.requests=[]
        settings={'SYNC_DB':str(self.dir/'db'),'SYNC_CALENDARS_FILE':str(self.dir/'missing.json'),
                  'SYNC_UI_MODE':'internal','SYNC_UI_ALLOWED_CIDRS':'127.0.0.1/32','SYNC_UI_ALLOWED_HOSTS':'localhost',
                  'SYNC_UI_PASSWORD':'','SYNC_SESSION_KEY':'','SYNC_INSECURE_LOCAL_HTTP':'1',
                  'SYNC_ALLOW_INSECURE_CONNECTION_SETUP':'0','SYNC_MICROSOFT_CLIENT_ID':'','SYNC_MICROSOFT_TENANT_ID':''}
        env=patch.dict(os.environ,settings);env.start();self.addCleanup(env.stop)
        os.environ.pop('SYNC_CONNECTION_KEY',None)
        with microsoft.LOCK:microsoft.PENDING.clear()
        import app
        self.app=importlib.reload(app).app
        self.web=self.app.test_client()
        mock=patch.object(HTTP,'request',autospec=True,side_effect=self.response)
        self.mock=mock.start();self.addCleanup(mock.stop)

    def response(self,obj,method,url,**kw):
        self.requests.append((method,url,kw))
        if url.endswith('/devicecode'):
            return Response({'device_code':'opaque-test-device-code','user_code':'DEMO-CODE','expires_in':900,'interval':5})
        if url.endswith('/token'):
            return Response({'access_token':'test-access-token',
                             'refresh_token':'rotated-refresh-token' if kw['data']['grant_type']=='refresh_token' else 'signed-in-refresh-token'})
        if url.endswith('/v1.0/me'):
            return Response({'id':'person-id','userPrincipalName':'operator@example.com','displayName':'Operator'})
        if url.endswith('/v1.0/organization'):
            return Response({'value':[{'id':TENANT}]})
        if url.endswith('/v1.0/me/calendars'):
            return Response({'value':ROSTER})
        if '/v1.0/me/calendars/' in url:
            return Response({'id':'shared+syncro','name':'Syncro'})
        raise AssertionError((method,url))

    def allow_poll(self,nonce):
        with microsoft.LOCK:microsoft.PENDING[nonce]['next']=time.monotonic()-1

    def csrf(self):
        self.web.get('/sync/microsoft')
        with self.web.session_transaction(path='/sync') as s:return s['csrf']

    def post(self,path,data=None):
        return self.web.post(path,data={**(data or {}),'csrf':self.csrf()})

    def test_full_sign_in_and_select_two_calendars_without_client_secret(self):
        form=self.web.get('/sync/microsoft')
        self.assertIn(b'Sign in with Microsoft',form.data)
        r=self.post('/sync/microsoft/begin',{'tenant_id':TENANT,'client_id':CLIENT})
        self.assertEqual(r.status_code,302)
        page=self.web.get('/sync/microsoft')
        self.assertIn(b'DEMO-CODE',page.data);self.assertIn(b'https://microsoft.com/devicelogin',page.data)
        self.assertNotIn(b'opaque-test-device-code',page.data)
        with self.web.session_transaction(path='/sync') as session:
            nonce=session['microsoft_pending']
        self.allow_poll(nonce)
        r=self.post('/sync/microsoft/finish')
        self.assertEqual(r.status_code,302)
        picker=self.web.get(r.headers['Location'])
        self.assertIn(b'Syncro',picker.data);self.assertIn(b'owner@example.com',picker.data)
        self.assertIn(b'Read-only',picker.data)
        self.assertNotIn(b'<option value="birthdays">',picker.data)
        for cal in ('shared+syncro','shared+other'):
            self.assertEqual(self.post(r.headers['Location'],{'calendar_id':cal}).status_code,302)
        configured=core.configuration()
        self.assertEqual({x['calendar_id'] for x in configured.values()},{'shared+syncro','shared+other'})
        keys=list(configured)
        self.assertEqual(len({c['account_key'] for c in configured.values()}),1)
        self.assertIsNotNone(core.create_pair(*keys,configured))
        selected=next(k for k,c in configured.items() if c['calendar_id']=='shared+syncro')
        provider=core.provider_for(selected,configured[selected]);provider.check()
        self.assertTrue(self.requests[-1][1].endswith('/v1.0/me/calendars/shared%2Bsyncro'))
        self.assertNotIn(b'signed-in-refresh-token',(self.dir/'db').read_bytes())
        self.assertNotIn(b'rotated-refresh-token',(self.dir/'db').read_bytes())
        self.assertTrue(all('client_secret' not in args.get('data',{}) for _,_,args in self.requests))

    def test_readonly_or_unknown_calendar_cannot_be_added(self):
        k=microsoft.persist_account(ACCOUNT,'initial-refresh')
        for name in ('birthdays','not-returned-by-graph'):
            with self.subTest(calendar=name),self.assertRaisesRegex(SyncError,'edit access'):
                microsoft.add_calendar(k,name,'','America/New_York','Eastern Standard Time')
        self.assertEqual(core.configuration(),{})

    def test_nonce_is_browser_bound_and_poll_rate_limited(self):
        key=microsoft.begin('original',TENANT,CLIENT)
        self.assertIsNone(microsoft.current(key,'other'))
        with self.assertRaises(SyncError):microsoft.exchange(key,'other')
        self.assertIsNone(microsoft.exchange(key,'original'))
        self.assertEqual(len(self.requests),1)
        microsoft.cancel(key,'original')
        self.assertIsNone(microsoft.current(key,'original'))

    def test_preset_multitenant_app_resolves_verified_tenant(self):
        with patch.dict(os.environ,{'SYNC_MICROSOFT_CLIENT_ID':CLIENT}):
            key=microsoft.begin('browser','','')
            self.assertIn('/organizations/',self.requests[0][1])
            self.allow_poll(key)
            account=microsoft.exchange(key,'browser')
        self.assertEqual(microsoft.public_accounts()[account]['tenant_id'],TENANT)
        self.assertTrue(any(u.endswith('/organization') for _,u,_ in self.requests))

    def test_reauth_keeps_account_identity_and_existing_calendar(self):
        first=microsoft.persist_account(ACCOUNT,'original-token')
        name=microsoft.add_calendar(first,'shared+syncro','','America/New_York','Eastern Standard Time')
        self.assertEqual(microsoft.persist_account({**ACCOUNT,'label':'New label'},'replacement-token'),first)
        self.assertEqual(core.configuration()[name]['account_key'],first)
        self.assertEqual(microsoft.load_account(first)[1],'replacement-token')
        with self.assertRaisesRegex(SyncError,'before disconnecting'):microsoft.disconnect(first)
