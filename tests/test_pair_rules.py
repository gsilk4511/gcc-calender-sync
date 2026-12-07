import importlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from calendar_sync import core
from calendar_sync.providers import SyncError
from test_sync import Fake, appointment

class RulesTest(unittest.TestCase):
    def setUp(self):
        self.t=tempfile.TemporaryDirectory();self.addCleanup(self.t.cleanup)
        self.root=Path(self.t.name)
        env=patch.dict(os.environ,{'SYNC_DB':str(self.root/'state.db')})
        env.start();self.addCleanup(env.stop)
        self.a,self.b=Fake(),Fake()
        self.config={n:{'kind':'google','calendar_id':f'{n}@example.com'} for n in ('first','second')}
        for name,result in [('configuration',self.config),('clients',{'a':self.a,'b':self.b})]:
            p=patch.object(core,name,return_value=result);p.start();self.addCleanup(p.stop)

    def pair(self,mode='both',pre='',post=''):
        self.id=core.create_pair('first','second',self.config,{'sync_mode':mode,'title_prefix':pre,'title_suffix':post})

    def sync(self):
        preview=core.run(self.id)
        return core.run(self.id,apply=True,expected=preview['fingerprint'])

    def test_each_origin_uses_its_own_labels_and_blank_overrides_legacy(self):
        self.pair(pre='[Legacy] ')
        self.assertTrue(core.configure_pair(self.id,{'a_title_prefix':'[Office] ','a_title_suffix':' (O)',
                                                    'b_title_prefix':'','b_title_suffix':' (Home)'}))
        self.a.set('one',appointment('Staff meeting'))
        self.b.set('two',appointment('Personal time',3))
        self.assertEqual(self.sync()['applied'],2)
        copied=next(e for e in self.b.events.values() if e.marker)
        self.assertEqual(copied.value['title'],'[Office] Staff meeting (O)')
        self.assertIn('Personal time (Home)',{e.value['title'] for e in self.a.events.values()})
        core.configure_pair(self.id,{'a_title_prefix':'[Changed] '})
        self.b.set(copied.id,appointment('[Office] Revised (O)',1),copied.marker)
        self.assertEqual(self.sync()['applied'],1)
        self.assertEqual(self.a.events['one'].value['title'],'Revised')
        self.assertEqual(core.run(self.id)['writes'],0)

    def test_forward_only_and_prefix_suffix(self):
        self.pair('a_to_b','[Work] ',' (copy)')
        self.a.set('a1',appointment('Meeting'))
        self.b.set('b1',appointment('Personal appointment',3))
        plan=core.run(self.id)
        self.assertEqual([x['title'] for x in plan['entries']],['[Work] Meeting (copy)'])
        self.assertEqual(self.sync()['applied'],1)
        self.assertFalse(self.a.writes)
        copy=next(k for k in self.b.events if k!='b1')
        self.a.set('a1',appointment('New time',1))
        self.assertEqual(self.sync()['applied'],1)
        self.assertEqual(self.b.events[copy].value['title'],'[Work] New time (copy)')
        self.b.set(copy,appointment('[Work] Edited there (copy)',2),self.b.events[copy].marker)
        info=self.sync()
        self.assertEqual((info['held_count'],info['applied']),(1,0))
        self.assertEqual(self.a.events['a1'].value['title'],'New time')
        self.a.set('a1',appointment('Simultaneous',4))
        self.assertEqual(self.sync()['held_count'],1)
        self.assertEqual(self.b.events[copy].value['title'],'[Work] Edited there (copy)')

    def test_reverse_only_copies_second_to_first(self):
        self.pair('b_to_a','',' (Syncro)')
        self.a.set('a1',appointment('Not shared'))
        self.b.set('b1',appointment('Backwards',2))
        self.assertEqual(self.sync()['applied'],1)
        copy=next(k for k in self.a.events if k!='a1')
        self.assertEqual(self.a.events[copy].value['title'],'Backwards (Syncro)')
        self.b.set('b1',appointment('New title',4))
        self.assertEqual(self.sync()['applied'],1)
        self.assertEqual(self.a.events[copy].value['title'],'New title (Syncro)')
        self.assertEqual(self.b.writes,[])

    def test_two_way_strips_stamp_before_syncing_back(self):
        self.pair('both','[GCC] ',' | copy')
        self.a.set('source',appointment('Staff meeting'))
        self.assertEqual(self.sync()['applied'],1)
        dst=next(iter(self.b.events))
        self.b.set(dst,appointment('[GCC] Team check | copy',2),self.b.events[dst].marker)
        self.assertEqual(self.sync()['applied'],1)
        self.assertEqual(self.a.events['source'].value['title'],'Team check')
        self.assertEqual(core.run(self.id)['writes'],0)
        self.b.set(dst,appointment('Deleted decoration',3),self.b.events[dst].marker)
        self.assertEqual(self.sync()['held_count'],1)
        self.assertEqual(self.a.events['source'].value['title'],'Team check')

    def test_rules_pause_auto_invalidate_preview_and_keep_old_decoration(self):
        self.pair('both','[Old] ')
        self.a.set('a1',appointment('Client call'))
        self.sync()
        with core.db() as db:
            db.execute('update pairs set auto=1 where id=?',(self.id,))
        self.a.set('a2',appointment('Other appointment',3))
        old_preview=core.run(self.id)['fingerprint']
        core.configure_pair(self.id,{'sync_mode':'a_to_b','title_prefix':'[New] '})
        with core.db() as db:
            row=core.get_pair(db,self.id)
            self.assertEqual((row['auto'],row['armed']),(0,0))
        with self.assertRaisesRegex(SyncError,'changed since'):
            core.run(self.id,apply=True,expected=old_preview)
        self.a.set('a1',appointment('Revised call',1))
        self.assertEqual(self.sync()['applied'],2)
        self.assertEqual({e.value['title'] for e in self.b.events.values()},
                         {'[Old] Revised call','[New] Other appointment'})

    def test_pending_copy_recovers_original_stamp_after_settings_change(self):
        self.pair('both','[Initial] ')
        self.a.set('a1',appointment('Retry test'))
        self.b.fail_once=True
        with self.assertRaises(SyncError):
            self.sync()
        core.configure_pair(self.id,{'sync_mode':'b_to_a','title_prefix':'[Changed] '})
        self.assertEqual(self.sync()['applied'],1)
        self.assertEqual(len(self.b.writes),1)
        self.assertEqual(next(iter(self.b.events.values())).value['title'],'[Initial] Retry test')
        self.assertEqual(core.run(self.id)['writes'],0)

    def test_exact_twins_link_without_renaming_and_decorated_lookalike_held(self):
        self.pair('both','[Work] ')
        self.a.set('a1',appointment('Existing'))
        self.b.set('b1',appointment('Existing'))
        self.a.set('a2',appointment('Likely duplicate',3))
        self.b.set('b2',appointment('[Work] Likely duplicate',3))
        self.assertEqual(self.sync()['applied'],1)
        self.assertEqual(self.a.writes+self.b.writes,[])

    def test_old_database_migrates_in_place_without_remapping(self):
        with sqlite3.connect(core.db_path()) as db:
            db.executescript(core.SCHEMA)
            db.execute('insert into pairs(id,a,b,a_identity,b_identity,auto,armed) values(1,?,?,?,?,0,0)',
                       ('first','second',core.identity(self.config['first']),core.identity(self.config['second'])))
            value=core.digest(appointment())
            db.execute('insert into links values(1,?,?,?,?)',('a','b',value,value))
        self.id=1
        self.a.set('a',appointment());self.b.set('b',appointment())
        self.assertEqual(self.sync()['writes'],0)
        with core.db() as db:
            self.assertEqual(core.pair_rules(core.get_pair(db,1)),('both','','','details','details'))
            self.assertEqual(db.execute('select decorated_side from links').fetchone()[0],'')
        self.b.set('b',appointment('Changed after upgrade',3))
        self.assertEqual(self.sync()['applied'],1)
        self.assertEqual(self.a.events['a'].value['title'],'Changed after upgrade')

class WriteLimitsTest(unittest.TestCase):
    def test_limits_default_to_larger_bounded_batches(self):
        with patch.dict(os.environ,{},clear=True):
            self.assertEqual(core.write_limit(),200)
            self.assertEqual(core.write_limit(auto=True),200)
            write=core.Operation('create','a',None,None,None,{})
            core.require_write_limit([write]*200,True)
            core.require_write_limit([write]*200,False)
            with self.assertRaisesRegex(SyncError,'201 planned, 200 allowed'):
                core.require_write_limit([write]*201,True)
            with self.assertRaisesRegex(SyncError,'201 planned, 200 allowed'):
                core.require_write_limit([write]*201,False)
        for key,auto,value in [('SYNC_MANUAL_WRITE_LIMIT',False,'501'),
                              ('SYNC_AUTO_WRITE_LIMIT',True,'201'),
                              ('SYNC_AUTO_WRITE_LIMIT',True,'not-a-number')]:
            with patch.dict(os.environ,{key:value}):
                with self.assertRaisesRegex(SyncError,key):
                    core.write_limit(auto)

    def test_automatic_deletion_cap_and_visible_write_priority(self):
        record=core.Operation('record','a',None,None,None,{})
        remove=record._replace(kind='delete')
        write=record._replace(kind='create')
        with patch.dict(os.environ,{'SYNC_AUTO_WRITE_LIMIT':'100','SYNC_MANUAL_WRITE_LIMIT':'250'}):
            with self.assertRaisesRegex(SyncError,'deletion limit'):
                core.require_write_limit([remove]*26,True)
            core.require_write_limit([remove]*26,False)
            self.assertEqual(core.visible_operations([record]*120+[write]*2,3),[write,write,record])

class RulesUITest(unittest.TestCase):
    def test_new_pair_and_existing_settings_from_web_ui(self):
        with tempfile.TemporaryDirectory() as t,patch.dict(os.environ,{'SYNC_DB':t+'/state.db',
            'SYNC_CALENDARS_FILE':t+'/calendars.json','SYNC_UI_MODE':'internal',
            'SYNC_UI_PASSWORD':'','SYNC_SESSION_KEY':'','SYNC_INSECURE_LOCAL_HTTP':'1',
            'SYNC_UI_ALLOWED_HOSTS':'localhost','SYNC_UI_ALLOWED_CIDRS':'127.0.0.1/32'}):
            Path(t,'calendars.json').write_text(json.dumps({n:{'kind':'google','calendar_id':f'{n}@example.com',
                'client_id':'synthetic','secret_env':'FAKE','refresh_token_env':'FAKE'} for n in ('first','second')}))
            import app
            web=importlib.reload(app).app.test_client()
            html=web.get('/sync/').data
            self.assertIn(b'Title prefix',html);self.assertIn(b'Title suffix',html)
            with web.session_transaction(path='/sync') as session:csrf=session['csrf']
            self.assertEqual(web.post('/sync/pairs',data={'csrf':csrf,'a':'first','b':'second','sync_mode':'a_to_b',
                         'title_prefix':'[Web] ','title_suffix':' (copied)'}).status_code,302)
            self.assertIn(b'[Web] Event title (copied)',web.get('/sync/').data)
            self.assertEqual(web.post('/sync/pairs/1/settings',data={'csrf':csrf,'sync_mode':'b_to_a',
                         'title_prefix':'','title_suffix':'-new'}).status_code,302)
            with core.db() as db:
                self.assertEqual(core.pair_rules(core.get_pair(db,1)),('b_to_a','','-new','details','details'))
            html=web.get('/sync/').data
            self.assertIn(b'Titles copied from first',html)
            self.assertIn(b'name="b_title_suffix"',html)
            self.assertEqual(web.post('/sync/pairs/1/settings',data={'csrf':csrf,'sync_mode':'both',
                         'a_title_prefix':'[First] ','a_title_suffix':'','b_title_prefix':'',
                         'b_title_suffix':' (Second)'}).status_code,302)
            html=web.get('/sync/').data
            self.assertIn(b'[First] Event title',html)
            self.assertIn(b'Event title (Second)',html)
            with core.db() as db:
                saved=core.source_affixes(core.get_pair(db,1))
                self.assertEqual((saved['a'],saved['b']),(('[First] ',''),('',' (Second)')))
