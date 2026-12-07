import importlib
import json
import os
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from calendar_sync import core
from calendar_sync.providers import CalDAV, Event, Google, Graph, SyncError, normalized, safe_url

UTC=timezone.utc

def appointment(title='Office visit',shift=0):
    s=datetime(2026,12,8,14,tzinfo=UTC)+timedelta(hours=shift)
    return normalized(title,s,s+timedelta(hours=1),location='Main office')

class Fake:
    def __init__(self):
        self.events={}
        self.writes=[]
        self.fail_once=False
        self.ambiguous_create_hold=False

    def set(self,key,value,marker=''):
        old=self.events.get(key)
        self.events[key]=Event(key,value,str(int(old.version)+1 if old else 1),marker)
        return self.events[key]

    def snapshot(self,start,end):return dict(self.events)
    def get(self,key):return self.events.get(key)
    def create(self,value,marker):
        key='copy-'+marker
        self.writes.append(('create',key))
        self.set(key,value,marker)
        if self.fail_once:
            self.fail_once=False
            raise SyncError('Simulated timeout after accepting write.')
        return key
    def update(self,expected,value):
        assert self.get(expected.id)==expected
        self.writes.append(('update',expected.id))
        self.set(expected.id,value,expected.marker)

class EngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env=patch.dict(os.environ,{'SYNC_DB':self.tmp.name+'/db'})
        self.env.start();self.addCleanup(self.env.stop)
        self.a,self.b=Fake(),Fake()
        def conn(id):
            return {'kind':'google','calendar_id':id,'client_id':'abc','secret_env':'TEST_SECRET','refresh_token_env':'TEST_REFRESH'}
        self.config={'first':conn('first@example.com'),'second':conn('second@example.com'),'third':conn('third@example.com')}
        self.p=core.create_pair('first','second',self.config)
        for name,value in [('configuration',self.config),('clients',{'a':self.a,'b':self.b})]:
            p=patch.object(core,name,return_value=value);p.start();self.addCleanup(p.stop)

    def run_sync(self):
        preview=core.run(self.p)
        return core.run(self.p,apply=True,expected=preview['fingerprint'])

    def test_preview_and_copy_both_directions_then_edits_both_directions(self):
        self.a.set('A',appointment('A'))
        self.b.set('B',appointment('B',2))
        before=core.run(self.p)
        self.assertEqual(before['writes'],2)
        self.assertEqual(self.a.writes+self.b.writes,[])
        self.assertEqual(self.run_sync()['applied'],2)
        self.assertEqual(core.run(self.p)['writes'],0)
        key_a=next(k for k in self.a.events if k!='A')
        key_b=next(k for k in self.b.events if k!='B')
        self.a.set('A',appointment('A moved',3))
        self.b.set('B',appointment('B moved',4))
        self.assertEqual(self.run_sync()['applied'],2)
        self.assertEqual(self.b.events[key_b].value, self.a.events['A'].value)
        self.assertEqual(self.a.events[key_a].value, self.b.events['B'].value)
        self.assertEqual(self.run_sync()['applied'],0)

    def test_conflict_does_not_choose_winner_and_delete_does_not_propagate(self):
        self.a.set('A',appointment())
        self.run_sync()
        key=next(iter(self.b.events))
        self.a.set('A',appointment('Changed in A',3))
        self.b.set(key,appointment('Changed in B',5),self.b.events[key].marker)
        p=self.run_sync()
        self.assertEqual((p['held_count'],p['applied']),(1,0))
        del self.a.events['A']
        self.assertEqual(self.run_sync()['held_count'],1)
        self.assertIn(key,self.b.events)
        self.assertNotIn('A',self.a.events)

    def test_timeout_after_remote_insert_is_recovered_without_duplicate(self):
        self.b.fail_once=True
        self.a.set('A',appointment())
        with self.assertRaises(SyncError): self.run_sync()
        self.assertEqual(self.run_sync()['applied'],1)
        self.assertEqual(len(self.b.events),1)
        self.assertEqual(len(self.b.writes),1)
        self.assertEqual(core.run(self.p)['total'],0)

    def test_stale_preview_rejected_and_existing_twins_left_alone(self):
        self.a.set('A',appointment())
        old=core.run(self.p)
        self.a.set('A',appointment('Changed'))
        with self.assertRaisesRegex(SyncError,'changed since'):
            core.run(self.p,apply=True,expected=old['fingerprint'])
        self.b.set('Already present',{**appointment('Changed'),'location':'Different location'})
        self.assertEqual(self.run_sync()['held_count'],2)
        self.assertFalse(self.a.writes+self.b.writes)

    def test_manual_preview_can_link_exact_initial_twins_without_writes(self):
        self.a.set('A',appointment())
        self.b.set('B',appointment())
        p=self.run_sync()
        self.assertEqual((p['writes'],p['applied']),(0,1))
        self.assertFalse(self.a.writes+self.b.writes)
        self.a.set('A',appointment('Changed after linking'))
        self.assertEqual(self.run_sync()['applied'],1)
        self.assertEqual(self.b.events['B'].value,self.a.events['A'].value)

    def test_calendar_can_participate_in_two_pairs_but_route_cannot_repeat(self):
        other=core.create_pair('second','third',self.config)
        self.assertNotEqual(self.p,other)
        for a,b in (('first','second'),('second','first')):
            with self.assertRaisesRegex(SyncError,'already sync together'):
                core.create_pair(a,b,self.config)

    def test_shared_original_reaches_both_jobs_without_fanning_out_copies(self):
        other=core.create_pair('first','third',self.config,{'title_prefix':'[Other] '})
        third=Fake()
        self.a.set('native',appointment('Shared original'))
        self.b.set('localB',appointment('Only on second originally',2))
        third.set('localC',appointment('Only on third originally',4))
        self.assertEqual(self.run_sync()['writes'],2)
        # Models a provider that omitted its marker; the durable ID is enough.
        sibling_copy=next(e for e in self.a.events.values() if e.marker)
        self.a.set(sibling_copy.id,sibling_copy.value)
        with patch.object(core,'clients',return_value={'a':self.a,'b':third}):
            plan=core.run(other)
            self.assertEqual((plan['writes'],plan['held_count'],plan['excluded']),(2,0,1))
            self.assertEqual(core.run(other,apply=True,expected=plan['fingerprint'])['writes'],2)
        self.assertEqual(self.run_sync()['writes'],0)
        self.assertEqual({e.value['title'] for e in third.events.values()},{'Only on third originally','[Other] Shared original'})
        self.assertEqual({e.value['title'] for e in self.b.events.values()},{'Only on second originally','Shared original'})

    def test_pending_foreign_copy_does_not_become_an_original(self):
        other=core.create_pair('first','third',self.config)
        self.b.set('source',appointment('Pending from second'))
        self.a.fail_once=True
        with self.assertRaisesRegex(SyncError,'Simulated timeout'):
            self.run_sync()
        with patch.object(core,'clients',return_value={'a':self.a,'b':Fake()}):
            preview=core.run(other)
            self.assertEqual((preview['writes'],preview['held_count'],preview['excluded']),(0,0,1))
        self.assertEqual(self.run_sync()['writes'],0)

    def test_pair_meeting_copies_never_edit_the_outlook_original(self):
        from dataclasses import replace
        self.a.events['meeting']=replace(Event('meeting',appointment('Guest appointment'),'1'),mirror_only=True)
        self.assertEqual(self.run_sync()['writes'],1)
        event=next(iter(self.b.events.values()))
        self.a.events['meeting']=replace(self.a.events['meeting'],value=appointment('Moved meeting',1),version='2')
        self.assertEqual(self.run_sync()['writes'],1)
        self.assertEqual(self.b.events[event.id].value['title'],'Moved meeting')
        self.b.set(event.id,appointment('Changed copy',2),event.marker)
        self.assertEqual(self.run_sync()['writes'],0)
        self.assertEqual(self.a.events['meeting'].value['title'],'Moved meeting')
        self.assertFalse(self.a.writes)

    def test_unattended_runs_require_pair_to_be_enabled(self):
        self.a.set('A',appointment())
        self.assertIsNone(core.run(self.p,apply=True,auto=True))
        self.assertFalse(self.b.writes)

    def test_excluded_events_dont_copy(self):
        self.a.set('Private',None)
        result=self.run_sync()
        self.assertEqual(result['excluded'],1)
        self.assertFalse(self.b.writes)

class ProviderTests(unittest.TestCase):
    def test_graph_safety_and_all_day(self):
        g=Graph(dict(mailbox='user@example.com',calendar_id='a/b',tenant_id='tenant',client_id='abc',secret_env='FAKE'))
        r=dict(id='a',subject='Company closed',start={'dateTime':'2026-12-08T05:00:00.0000000','timeZone':'UTC'},
           end={'dateTime':'2026-12-09T05:00:00.0000000','timeZone':'UTC'},isAllDay=True,
           location={'displayName':'Office'},attendees=[],isCancelled=False,isOnlineMeeting=False,isOrganizer=True,sensitivity='normal',
           type='singleInstance',changeKey='v1')
        e=g.parse(r)
        self.assertEqual(e.value['start'],'2026-12-08')
        self.assertEqual(g.payload(e.value)['start'],{'dateTime':'2026-12-08T00:00:00','timeZone':'Eastern Standard Time'})
        for k,v in [('sensitivity','private'),('attendees',[{}]),('type','occurrence'),('isOnlineMeeting',True),('isCancelled',True)]:
            self.assertIsNone(g.parse({**r,k:v}).value)
        self.assertIn('a%2Fb',g.base)

    def test_outlook_occurrences_and_guests_are_opt_in_and_copy_only(self):
        g=Graph(dict(mailbox='user@example.com',calendar_id='id',tenant_id='t'))
        raw=dict(id='one',subject='Network review',start={'dateTime':'2026-12-08T14:00:00','timeZone':'UTC'},
                 end={'dateTime':'2026-12-08T15:00:00','timeZone':'UTC'},isAllDay=False,
                 location={'displayName':'Office'},attendees=[{'emailAddress':{'address':'guest@example.invalid'}}],
                 isCancelled=False,isOnlineMeeting=True,isOrganizer=False,sensitivity='normal',
                 responseStatus={'response':'accepted'},type='singleInstance',onlineMeeting={'joinUrl':'https://example.invalid/private-meeting'},
                 body={'content':'Private notes'},changeKey='v1')
        self.assertIsNone(g.parse(raw).value)
        g.mirror_events=True
        e=g.parse(raw)
        self.assertTrue(e.mirror_only)
        self.assertEqual(e.value['title'],'Network review')
        self.assertEqual(set(g.payload(e.value)),{'subject','location','isAllDay','start','end'})
        occurrence={**raw,'attendees':[],'isOrganizer':True,'isOnlineMeeting':False,'type':'occurrence'}
        second={**occurrence,'type':'exception','id':'two'}
        self.assertTrue(g.parse(occurrence).mirror_only)
        self.assertNotEqual(g.parse(occurrence).id,g.parse(second).id)
        for bad in (dict(type='seriesMaster'),dict(sensitivity='private'),dict(isCancelled=True),
                    dict(responseStatus={'response':'declined'})):
            self.assertIsNone(g.parse({**raw,**bad}).value)
        with patch.object(g,'get',return_value=e),patch.object(g,'api') as api:
            with self.assertRaisesRegex(SyncError,'copy-only'):
                g.update(e,{**e.value,'title':'New title'})
            with self.assertRaisesRegex(SyncError,'copy-only'):
                g.delete(e)
            api.assert_not_called()

    def test_google_uses_exclusive_all_day_end_and_ignores_meetings(self):
        g=Google({'calendar_id':'test+id@example.com'})
        r=dict(id='id',status='confirmed',summary='Closed',start={'date':'2026-12-08'},end={'date':'2026-12-09'})
        self.assertEqual(g.payload(g.parse(r).value)['end'],{'date':'2026-12-09'})
        self.assertIsNone(g.parse({**r,'hangoutLink':'https://example.com'}).value)
        self.assertIsNone(g.parse({**r,'recurringEventId':'series'}).value)
        self.assertIsNone(g.parse({**r,'visibility':'private'}).value)

    def test_caldav_calendar_data_and_private_filter(self):
        with patch.dict(os.environ,{'DAV_TEST':'dummy'}):
            dav=CalDAV({'url':'https://calendar.example.com/team/','username':'u','password_env':'DAV_TEST'})
        base='BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//TEST//EN\r\nBEGIN:VEVENT\r\nUID:a\r\nSUMMARY:Test\r\nDTSTART;VALUE=DATE:20261208\r\nDTEND;VALUE=DATE:20261209\r\n'
        for privacy,expected in [('',True),('CLASS:PRIVATE\r\n',False),('RRULE:FREQ=WEEKLY\r\n',False)]:
            blob=(base+privacy+'END:VEVENT\r\nEND:VCALENDAR\r\n').encode()
            ev,cal,item=dav.decode(dav.base+'a.ics',blob,'"123"')
            self.assertEqual(bool(ev.value),expected)
            if expected:self.assertEqual(ev.value['end'],'2026-12-09')
        for url in ('https://other.example/team/x','https://calendar.example.com/outside/x',
                    'https://calendar.example.com/team/../outside','http://calendar.example.com/team/x'):
            with self.assertRaises(SyncError):
                safe_url(url,dav.base,directory='/team/')

class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        cfg=Path(self.tmp.name)/'calendars.json'
        cfg.write_text(json.dumps({k:dict(kind='google',calendar_id=f'{k}@example.com',
            client_id='placeholder',secret_env='FAKE',refresh_token_env='FAKE') for k in ('first','second')}))
        p=patch.dict(os.environ,{'SYNC_DB':self.tmp.name+'/db','SYNC_CALENDARS_FILE':str(cfg),
            'SYNC_UI_MODE':'password','SYNC_UI_PASSWORD':'private-test-password','SYNC_SESSION_KEY':'s'*48,
            'SYNC_INSECURE_LOCAL_HTTP':'1','BRIDGE_API_KEY':'test-bridge'})
        p.start();self.addCleanup(p.stop)
        import app
        self.mod=importlib.reload(app)
        self.client=self.mod.app.test_client()
        from calendar_sync import ui
        with ui.LOCK:
            ui.JOBS.clear();ui.FAILS.clear()

    def login(self):
        self.assertEqual(self.client.get('/sync/').status_code,302)
        self.client.get('/sync/login')
        with self.client.session_transaction(path='/sync') as s: csrf=s['csrf']
        self.assertEqual(self.client.post('/sync/login',data={'password':'private-test-password','csrf':csrf}).status_code,302)
        with self.client.session_transaction(path='/sync') as s: return s['csrf']

    def test_legacy_header_not_changed_by_dashboard_login(self):
        self.login()
        self.assertEqual(self.client.get('/api/weeks').status_code,401)
        baseline={'calendar':'Syncro','weeks':[],'timezone':'America/New_York'}
        with patch.object(self.mod,'build_payload',return_value=baseline):
            r=self.client.get('/api/weeks',headers={'X-Bridge-Key':'test-bridge'})
        self.assertEqual(r.json,baseline)

    def test_existing_calendar_remains_available_for_second_sync(self):
        cfg=Path(os.environ['SYNC_CALENDARS_FILE'])
        values=json.loads(cfg.read_text())
        values['third']={**values['second'],'calendar_id':'third@example.com'}
        cfg.write_text(json.dumps(values))
        csrf=self.login()
        self.client.post('/sync/pairs',data={'a':'first','b':'second','csrf':csrf})
        self.assertIn(b'<option value="first">',self.client.get('/sync/').data)
        self.client.post('/sync/pairs',data={'a':'first','b':'third','csrf':csrf})
        with core.db() as db:
            self.assertEqual(db.execute('select count(*) from pairs').fetchone()[0],2)

    def test_outlook_meeting_copy_option_defaults_off_and_saves_from_dashboard(self):
        csrf=self.login()
        self.client.post('/sync/pairs',data={'a':'first','b':'second','csrf':csrf})
        self.assertIn(b'Copy occurrences and meetings without invitations',self.client.get('/sync/').data)
        with core.db() as db:
            self.assertEqual(core.get_pair(db,1)['outlook_mirrors'],0)
        self.client.post('/sync/pairs/1/settings',data={'csrf':csrf,'outlook_mirrors':'1'})
        with core.db() as db:
            self.assertEqual(core.get_pair(db,1)['outlook_mirrors'],1)

    def test_dashboard_full_pair_preview_and_apply_path(self):
        token=self.login()
        self.assertEqual(self.client.post('/sync/pairs',data={'a':'first','b':'second'}).status_code,400)
        self.assertEqual(self.client.post('/sync/pairs',data={'a':'first','b':'second','csrf':token}).status_code,302)
        first,second=Fake(),Fake(); first.set('A',appointment('<script>safe</script>'))
        from calendar_sync import ui
        def finish():
            until=time.monotonic()+4
            while ui.load_job(1).get('running') and time.monotonic()<until:
                time.sleep(.02)
            return ui.load_job(1)
        with patch.object(core,'clients',return_value={'a':first,'b':second}):
            self.client.post('/sync/pairs/1/preview',data={'csrf':token})
            j=finish(); self.assertFalse(j.get('error'),j)
            r=self.client.get('/sync/')
            self.assertIn(b'Apply reviewed plan',r.data)
            self.assertIn(b'&lt;script&gt;safe&lt;/script&gt;',r.data)
            self.assertEqual(r.headers['Cache-Control'],'no-store')
            self.assertFalse(second.writes)
            self.client.post('/sync/pairs/1/apply',data={'csrf':token,'plan':j['value']['fingerprint']})
            j=finish(); self.assertFalse(j.get('error'),j)
            self.assertEqual(j['value']['applied'],1)
        self.assertEqual(len(second.events),1)


class InternalWebTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg=Path(self.tmp.name)/'calendars.json'
        cfg.write_text(json.dumps({key:dict(kind='google',calendar_id=f'{key}@example.com',
            client_id='test',secret_env='FAKE',refresh_token_env='FAKE') for key in ('first','second')}))
        env=patch.dict(os.environ,{'SYNC_DB':self.tmp.name+'/db','SYNC_CALENDARS_FILE':str(cfg),
            'SYNC_UI_MODE':'internal','SYNC_UI_ALLOWED_CIDRS':'192.168.50.0/24',
            'SYNC_UI_ALLOWED_HOSTS':'calendar.lan','SYNC_UI_PASSWORD':'','SYNC_SESSION_KEY':'',
            'SYNC_INSECURE_LOCAL_HTTP':'1','BRIDGE_API_KEY':'test-bridge'})
        env.start();self.addCleanup(env.stop)
        import app
        self.mod=importlib.reload(app)
        self.client=self.mod.app.test_client()
        self.source={'REMOTE_ADDR':'192.168.50.28'}
        self.url='http://calendar.lan'

    def test_allowed_host_and_subnet_open_dashboard_without_password(self):
        r=self.client.get('/sync/',base_url=self.url,environ_overrides=self.source)
        self.assertEqual(r.status_code,200)
        self.assertIn(b'Pair two calendars',r.data)
        self.assertNotIn(b'Operator sign-in',r.data)
        self.assertEqual(self.client.get('/sync/login',base_url=self.url,environ_overrides=self.source).status_code,404)

    def test_blocks_unlisted_clients_and_hosts(self):
        r=self.client.get('/sync/',base_url=self.url,environ_overrides={'REMOTE_ADDR':'192.168.60.28'})
        self.assertEqual(r.status_code,403)
        r=self.client.get('/sync/',base_url='http://other.example.com',environ_overrides=self.source)
        self.assertEqual(r.status_code,403)

    def test_rejects_forwarded_proxy_headers(self):
        r=self.client.get('/sync/',base_url=self.url,environ_overrides=self.source,
                          headers={'X-Forwarded-For':'192.168.50.30'})
        self.assertEqual(r.status_code,403)

    def test_form_write_still_requires_csrf(self):
        self.client.get('/sync/',base_url=self.url,environ_overrides=self.source)
        fields={'a':'first','b':'second'}
        r=self.client.post('/sync/pairs',base_url=self.url,environ_overrides=self.source,data=fields)
        self.assertEqual(r.status_code,400)
        with self.client.session_transaction(base_url=self.url,path='/sync') as browser:
            fields['csrf']=browser['csrf']
        r=self.client.post('/sync/pairs',base_url=self.url,environ_overrides=self.source,data=fields)
        self.assertEqual(r.status_code,302)
        with core.db() as c:
            self.assertEqual(c.execute('select count(*) from pairs').fetchone()[0],1)

    def test_dashboard_access_does_not_replace_feed_key(self):
        self.client.get('/sync/',base_url=self.url,environ_overrides=self.source)
        r=self.client.get('/api/weeks',base_url=self.url,environ_overrides=self.source)
        self.assertEqual(r.status_code,401)
        with patch.object(self.mod,'build_payload',return_value={'weeks':[]}):
            r=self.client.get('/api/weeks',base_url=self.url,environ_overrides=self.source,
                              headers={'X-Bridge-Key':'test-bridge'})
        self.assertEqual(r.json,{'weeks':[]})

    def test_an_open_internet_range_fails_closed(self):
        with patch.dict(os.environ,{'SYNC_UI_ALLOWED_CIDRS':'0.0.0.0/0'}):
            bad=importlib.reload(self.mod).app
            self.assertNotIn('calendar_sync',bad.blueprints)
            self.assertEqual(bad.test_client().get('/sync/',base_url=self.url,
                environ_overrides=self.source).status_code,401)

if __name__=='__main__':
    unittest.main()
