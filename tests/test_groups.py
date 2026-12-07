import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from calendar_sync import core, groups, history, ui
from calendar_sync.providers import SyncError
from test_busy import AvailabilityFake
import test_sync
from test_sync import appointment


class GroupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {'SYNC_DB':str(Path(temp.name)/'db')})
        env.start()
        self.addCleanup(env.stop)
        self.config = {k:dict(kind='google',calendar_id=k+'@example.com') for k in ('a','b','c','d')}
        self.remote = {s:AvailabilityFake() for s in 'abc'}
        for name, result in [('configuration', self.config), ('clients', self.remote)]:
            obj = patch.object(core, name, return_value=result)
            obj.start()
            self.addCleanup(obj.stop)

    def make(self, **rules):
        self.p = core.create_pair('a','b',self.config,rules,third='c')

    def sync(self):
        plan = core.run(self.p)
        return core.run(self.p,apply=True,expected=plan['fingerprint'])

    def copies(self, source):
        return {s:next(e for e in api.events.values() if e.marker and source in e.value['title'])
                for s,api in self.remote.items() if any(e.marker and source in e.value['title'] for e in api.events.values())}

    def test_any_calendar_can_originate_and_detailed_copy_edits_reach_other_two(self):
        self.make(title_prefix='[Work] ',title_suffix=' (Syncro)')
        for n,(s,api) in enumerate(self.remote.items()):
            api.set('original',appointment('Source '+s,n*2))
        preview = core.run(self.p)
        self.assertEqual(preview['writes'],6)
        self.assertEqual(sum(len(api.writes) for api in self.remote.values()),0)
        self.assertEqual(self.sync()['applied'],6)
        self.assertEqual([len(api.events) for api in self.remote.values()],[3,3,3])
        self.assertEqual(self.sync()['total'],0)
        b = self.copies('Source a')['b']
        self.remote['b'].set(b.id,appointment('[Work] Edited in B (Syncro)',8),b.marker)
        self.assertEqual(self.sync()['writes'],2)
        self.assertEqual(self.remote['a'].get('original').value['title'],'Edited in B')
        self.assertEqual(self.copies('Edited in B')['c'].value['title'],'[Work] Edited in B (Syncro)')
        self.assertEqual(self.sync()['total'],0)

    def test_per_origin_labels_follow_copies_including_busy_and_third_calendar(self):
        self.make(a_title_prefix='[A] ',b_title_suffix=' (B)',c_title_prefix='[C] ',c_title_suffix=' (Third)',
                  c_copy_policy='busy')
        for n,(side,api) in enumerate(self.remote.items()):
            api.set('original',appointment('Origin '+side,n*2),blocks_time=True)
        self.assertEqual(self.sync()['applied'],6)
        for side,api in self.remote.items():
            self.assertEqual(api.events['original'].value['title'],'Origin '+side)
            titles={e.value['title'] for e in api.events.values() if e.marker}
            self.assertEqual(titles,{'a':{'Origin b (B)','[C] Busy (Third)'},
                                     'b':{'[A] Origin a','[C] Busy (Third)'},
                                     'c':{'[A] Origin a','Origin b (B)'}}[side])
        self.assertEqual(self.sync()['total'],0)

    def test_busy_only_outbound_with_affixes_no_backflow_and_safe_history(self):
        self.make(c_copy_policy='busy',title_prefix='[Work] ',title_suffix=' (Syncro)')
        self.remote['c'].set('secret',appointment('Internal subject'),blocks_time=True)
        self.remote['c'].set('free',appointment('Free',3),blocks_time=False)
        self.assertEqual(self.sync()['writes'],2)
        for name,e in self.copies('Busy').items():
            self.assertEqual(e.value['title'],'[Work] Busy (Syncro)')
            self.assertEqual(e.value['location'],'')
            self.assertTrue(e.blocks_time)
        self.assertEqual(len(self.copies('Busy')),2)
        b=self.copies('Busy')['b']
        self.remote['b'].set(b.id,appointment('Changed placeholder',4),b.marker,True)
        self.remote['c'].set('secret',appointment('New sensitive subject',5),blocks_time=True)
        self.assertEqual(self.sync()['held_count'],1)
        self.assertEqual(self.remote['c'].get('secret').value['title'],'New sensitive subject')
        with core.db() as db:
            rows,_=history.read(db,self.p,1)
        self.assertNotIn('sensitive subject',str(rows))
        self.assertNotIn('Internal subject',str(rows))
        self.assertTrue(any(item.get('dest_side')=='a' for item in rows[-1]['entries']))

    def test_conflicts_and_missing_appointments_are_held_no_deletions(self):
        self.make()
        self.remote['a'].set('original',appointment())
        self.sync()
        b=self.copies('Office visit')['b']
        self.remote['b'].set(b.id,appointment('B edit',2),b.marker)
        self.remote['a'].set('original',appointment('A edit',4))
        result=self.sync()
        self.assertEqual((result['writes'],result['held_count']),(0,1))
        del self.remote['a'].events['original']
        result=self.sync()
        self.assertEqual((result['writes'],result['held_count']),(0,1))
        self.assertEqual(len(self.remote['c'].events),1)

    def test_partial_create_recovery_does_not_duplicate_or_fan_out_copy(self):
        self.make()
        self.remote['a'].set('original',appointment())
        self.remote['b'].fail_once=True
        with self.assertRaises(SyncError):
            self.sync()
        self.assertEqual(self.sync()['writes'],1)
        self.assertEqual([len(api.events) for api in self.remote.values()],[1,1,1])
        self.assertEqual([len(api.writes) for api in self.remote.values()],[0,1,1])
        self.assertEqual(self.sync()['total'],0)

    def test_uncertain_graph_result_is_held_instead_of_retried(self):
        self.make()
        self.remote['a'].set('original',appointment())
        b=self.remote['b']
        b.ambiguous_create_hold=True
        with patch.object(b,'create',side_effect=SyncError('timeout')):
            with self.assertRaises(SyncError):
                self.sync()
        mode=self.sync()
        self.assertEqual((mode['writes'],mode['held_count']),(0,1))
        self.assertFalse(self.remote['c'].events)

    def test_initial_twins_never_generate_third_duplicate(self):
        self.make()
        self.remote['a'].set('a1',appointment())
        self.remote['b'].set('b1',appointment())
        self.assertEqual(self.sync()['writes'],0)
        self.assertFalse(self.remote['c'].events)

    def test_group_copies_meetings_but_does_not_send_copy_edits_back(self):
        from dataclasses import replace
        self.make()
        a,b,c=self.remote.values()
        original=a.set('meeting',appointment('Meeting'))
        a.events[original.id]=replace(original,mirror_only=True)
        self.assertEqual(self.sync()['writes'],2)
        bc=next(iter(b.events.values()))
        b.set(bc.id,appointment('Edited copy'),bc.marker)
        self.assertEqual(self.sync()['writes'],0)
        self.assertFalse(a.writes)
        self.assertEqual(next(iter(c.events.values())).value['title'],'Meeting')

    def test_stale_preview_and_membership(self):
        self.make()
        self.remote['b'].set('original',appointment())
        old=core.run(self.p)
        self.remote['c'].set('c1',appointment('New in C',4))
        with self.assertRaisesRegex(SyncError,'plan changed'):
            core.run(self.p,apply=True,expected=old['fingerprint'])
        core.create_pair('c','d',self.config)
        with self.assertRaisesRegex(SyncError,'already sync together'):
            core.create_pair('a','c',self.config)
        with core.db() as db:
            self.assertTrue(core.in_pair(db,'c'))
        self.assertEqual(self.sync()['writes'],4)

    def test_expansion_can_use_a_shared_calendar_but_not_repeat_a_route(self):
        pair=core.create_pair('a','b',self.config)
        core.create_pair('c','d',self.config)
        groups.expand(pair,'c',{})
        with self.assertRaisesRegex(SyncError,'already sync together'):
            core.create_pair('a','c',self.config)

    def test_group_skips_copy_created_by_sibling_pair(self):
        self.make()
        sibling=core.create_pair('a','d',self.config)
        with core.db() as db:
            db.execute("insert into links(pair,a,b,a_sig,b_sig,copy_side) values(?,'copied','from-d','','','a')",(sibling,))
        self.remote['a'].set('copied',appointment('Foreign copy without marker'))
        self.remote['a'].set('local',appointment('Local appointment',2))
        plan=core.run(self.p)
        self.assertEqual((plan['writes'],plan['held_count'],plan['excluded']),(2,0,1))
        self.sync()
        self.assertEqual({e.value['title'] for e in self.remote['b'].events.values()},{'Local appointment'})
        self.assertEqual({e.value['title'] for e in self.remote['c'].events.values()},{'Local appointment'})

    def test_expanding_pair_keeps_known_copy_and_does_not_export_ambiguous_links(self):
        self.p=core.create_pair('a','b',self.config)
        self.remote['a'].set('a1',appointment('Only in A'))
        for side in 'ab':
            self.remote[side].set('twin',appointment('Pre-existing exact match',3))
        third=self.remote.pop('c')
        self.assertEqual(self.sync()['applied'],2)
        self.remote['c']=third
        with core.db() as db:
            db.execute('update pairs set auto=1 where id=?',(self.p,))
        groups.expand(self.p,'c',{})
        self.assertIsNone(core.run(self.p,apply=True,auto=True))
        self.assertEqual(self.sync()['writes'],1)
        self.assertEqual(len(self.remote['b'].writes),1)
        self.assertEqual([e.value['title'] for e in third.events.values()],['Only in A'])
        with core.db() as db:
            runs,_=history.read(db,self.p,1)
        self.assertEqual([r['direction'] for r in runs],['group','both'])

    def test_existing_sqlite_pair_migrates_without_resetting_rules_or_history(self):
        import sqlite3
        with sqlite3.connect(core.db_path()) as db:
            db.executescript(core.SCHEMA+history.SCHEMA)
            db.execute("insert into pairs(a,b,a_identity,b_identity,auto,armed) values('a','b',?,?,1,1)",
                       (core.identity(self.config['a']),core.identity(self.config['b'])))
        with core.db() as db:
            row=core.get_pair(db,1)
            self.assertEqual((row['auto'],row['armed'],row['c'],row['c_copy_policy']),(1,1,'','details'))
        groups.expand(1,'c',{})
        with core.db() as db:
            row=core.get_pair(db,1)
            self.assertEqual((row['auto'],row['armed'],row['c']),(0,0,'c'))

    def test_worker_applies_a_group_after_manual_enabling(self):
        self.make()
        self.sync()
        with core.db() as db:
            db.execute('update pairs set auto=1 where id=?',(self.p,))
        self.remote['c'].set('new',appointment())
        self.assertEqual(core.run(self.p,apply=True,auto=True)['applied'],2)
        self.assertEqual(core.run(self.p,apply=True,auto=True)['applied'],0)

    def test_partial_replica_edit_recovers_without_losing_original(self):
        self.make()
        self.remote['a'].set('original',appointment('Before'))
        self.sync()
        b=self.copies('Before')['b']
        self.remote['b'].set(b.id,appointment('After',2),b.marker)
        with patch.object(self.remote['c'],'update',side_effect=SyncError('Timed out')):
            with self.assertRaises(SyncError):
                self.sync()
        self.assertEqual(self.remote['a'].get('original').value['title'],'After')
        self.assertEqual(self.sync()['writes'],1)
        self.assertIn('c',self.copies('After'))
        self.assertEqual(self.sync()['total'],0)

    def test_three_way_privacy_change_masks_existing_without_revealing_busy_blocks(self):
        self.make()
        original=self.remote['a']
        original.set('a1',appointment('Restricted'),blocks_time=True)
        self.sync()
        core.configure_pair(self.p,{'a_copy_policy':'busy','title_prefix':'[A] '})
        self.assertEqual(self.sync()['writes'],2)
        self.assertEqual(original.get('a1').value['title'],'Restricted')
        self.assertEqual(len(self.copies('[A] Busy')),2)
        core.configure_pair(self.p,{})
        original.set('a1',appointment('Moved and still restricted',2),blocks_time=True)
        self.assertEqual(self.sync()['writes'],2)
        self.assertEqual(len(self.copies('[A] Busy')),2)


class GroupWebTest(test_sync.WebTest):
    def setUp(self):
        super().setUp()
        path=Path(os.environ['SYNC_CALENDARS_FILE'])
        cfg=core.file_configuration()
        cfg['third']={**cfg['first'],'calendar_id':'third@example.com','label':'Third calendar name'}
        path.write_text(core.serialize(cfg))

    def test_create_preview_apply_history_in_web_dashboard(self):
        csrf=self.login()
        self.assertIn(b'Create three-calendar group',self.client.get('/sync/').data)
        self.client.post('/sync/pairs',data={'a':'first','b':'second','c':'third','csrf':csrf})
        a,b,c=(AvailabilityFake() for _ in range(3))
        c.set('new',appointment('Third calendar appointment'))
        def finish():
            deadline=time.monotonic()+3
            while ui.load_job(1).get('running') and time.monotonic()<deadline:
                time.sleep(.01)
            job=ui.load_job(1)
            self.assertFalse(job.get('error'),job)
            return job['value']
        with patch.object(core,'clients',return_value={'a':a,'b':b,'c':c}):
            self.client.post('/sync/pairs/1/preview',data={'csrf':csrf})
            plan=finish()
            self.assertEqual(plan['writes'],2)
            page=self.client.get('/sync/')
            self.assertIn(b'Third calendar name',page.data)
            self.assertIn(b'Apply reviewed plan',page.data)
            self.assertFalse(a.writes or b.writes)
            self.client.post('/sync/pairs/1/apply',data={'csrf':csrf,'plan':plan['fingerprint']})
            self.assertEqual(finish()['applied'],2)
        page=self.client.get('/sync/pairs/1/history')
        self.assertIn(b'Third calendar appointment',page.data)
        self.assertIn('Third → first'.encode(),page.data)
        self.assertIn('Third → second'.encode(),page.data)
