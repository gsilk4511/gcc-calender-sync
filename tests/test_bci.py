import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from calendar_sync import core, bci_group, ui
from calendar_sync.bci import BCI
from calendar_sync.providers import Event, Graph, SyncError, merged_crew_body
from test_busy import AvailabilityFake
import test_sync
from test_sync import appointment


class Dispatch(AvailabilityFake):
    def __init__(self):
        super().__init__()
        self.bodies={}
        self.elsewhere=set()

    def mailbox_has(self,id):
        return id in self.events or id in self.elsewhere

    def create_dispatch(self,value,marker,names):
        key=self.create(value,marker)
        self.bodies[key]=merged_crew_body({},names)
        return key

    def update_dispatch(self,expected,value,names,*,busy_only=False):
        if names is not None:
            self.bodies[expected.id]=merged_crew_body(self.bodies.get(expected.id,{}),names,remove=busy_only)
        self.update(expected,value,busy_only=busy_only)

    def delete(self,expected):
        assert self.get(expected.id)==expected
        self.writes.append(('delete',expected.id))
        del self.events[expected.id]
        return True


class BCIStub:
    def __init__(self):
        self.events={}
        self.removed=set()
        self.created=0
        self.fail_update=False

    def seed(self,id,value,kind='visit',crew=('Sample Technician',),order='job1',marker=''):
        version=str(int(self.events[id].version)+1) if id in self.events else '1'
        self.events[id]=Event(id,value,version,marker,True,crew=crew,bci_kind=kind,workorder=order)
        return self.events[id]

    def workorders(self):
        return [{'id':'job1','title':'Work order 1','scheduledCrew':1}]

    def snapshot(self,start,end):
        return dict(self.events)

    def get(self,id):
        return self.events.get(id)

    def deleted(self,id):
        return id in self.removed

    def create(self,value,marker,*,order_id=None):
        self.created+=1
        return self.seed('bci-'+marker,{**value,'title':'Work order 1'} if order_id else value,
                         kind='visit' if order_id else 'appointment',
                         crew=('Sample Technician',) if order_id else (),order=order_id or '',marker=marker)

    def update(self,expected,value):
        assert self.get(expected.id)==expected
        if self.fail_update:
            raise SyncError('Crew conflict')
        return self.seed(expected.id,value,expected.bci_kind,expected.crew,expected.workorder,expected.marker)

    def delete(self,expected):
        assert self.get(expected.id)==expected
        self.removed.add(expected.id)
        del self.events[expected.id]
        return True


class Busy(Dispatch):
    pass


class TestBCI(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env=patch.dict(os.environ,{'SYNC_DB':str(Path(tmp.name)/'db')})
        env.start()
        self.addCleanup(env.stop)
        self.dispatch,self.busy,self.bci=Dispatch(),Busy(),BCIStub()
        self.remote={'a':self.dispatch,'b':self.busy,'c':self.bci}
        self.config={'first':{'kind':'outlook','tenant_id':'tenant','mailbox':'person@example.invalid','calendar_id':'dispatch'},
                     'second':{'kind':'google','calendar_id':'availability@example.invalid'},
                     'third':{'kind':'bci','origin':'http://bci-calendar:3110','calendar_id':'pilot'}}
        for name,value in [('configuration',self.config),('clients',self.remote)]:
            p=patch.object(core,name,return_value=value)
            p.start()
            self.addCleanup(p.stop)
        self.p=core.create_pair('first','second',self.config,{'title_prefix':'[BCI] '},third='third')

    def sync(self,**kwargs):
        preview=core.run(self.p,**kwargs)
        return core.run(self.p,apply=True,expected=preview['fingerprint'],**kwargs)

    def seed_recurring_duplicates(self, calendar, marker):
        for i in range(2):
            key=f'recurrence-{i}'
            calendar.events[key]=Event(key,None,'1',marker,skip_reason='Recurring event')

    def test_ignores_unlinked_recurring_markers_in_dispatch_and_visibility(self):
        self.seed_recurring_duplicates(self.dispatch,'legacy-series')
        self.seed_recurring_duplicates(self.busy,'other-series')
        self.dispatch.set('new',appointment('One-off appointment'))
        preview=core.run(self.p)
        self.assertEqual(preview['writes'],1)
        self.assertEqual(preview['excluded'],2)
        self.assertEqual(self.sync()['applied'],1)
        self.assertEqual(self.bci.created,1)
        self.assertIsNone(self.dispatch.events['recurrence-0'].value)
        self.assertIsNone(self.busy.events['recurrence-1'].value)

    def test_duplicate_marker_with_one_off_still_blocks(self):
        self.seed_recurring_duplicates(self.dispatch,'shared')
        self.dispatch.set('eligible',appointment('One-off appointment'),marker='shared')
        with self.assertRaisesRegex(SyncError,'Duplicate sync markers'):
            core.run(self.p)
        self.assertEqual(self.bci.created,0)

    def test_recurring_duplicates_still_block_when_linked_or_pending(self):
        self.seed_recurring_duplicates(self.dispatch,'tracked')
        with core.db() as db:
            db.execute("insert into bci_links(pair,origin,original,a_id) values(?, 'c', 'visit', 'recurrence-0')",
                       (self.p,))
        with self.assertRaisesRegex(SyncError,'Duplicate sync markers'):
            core.run(self.p)
        with core.db() as db:
            db.execute('delete from bci_links where pair=?',(self.p,))
            db.execute("insert into bci_pending values(?, 'c', 'visit', 'a', 'tracked', 'intent')",(self.p,))
        with self.assertRaisesRegex(SyncError,'Duplicate sync markers'):
            core.run(self.p)
        self.assertEqual(self.bci.created,0)

    def test_reviewed_preview_displays_and_applies_more_than_one_hundred_writes(self):
        for i in range(120):
            self.bci.seed(f'visit-{i}',appointment(f'Booking {i}'))
        with patch.dict(os.environ,{'SYNC_MANUAL_WRITE_LIMIT':'250','SYNC_AUTO_WRITE_LIMIT':'50'}):
            preview=core.run(self.p)
            self.assertEqual(len(preview['entries']),120)
            self.assertEqual(preview['write_limit'],250)
            self.assertEqual(len(self.dispatch.events),0)
            with core.db() as db:
                db.execute('update pairs set auto=1 where id=?',(self.p,))
            with self.assertRaisesRegex(SyncError,'120 planned, 50 allowed'):
                core.run(self.p,apply=True,auto=True)
            self.assertEqual(len(self.dispatch.events),0)
            result=core.run(self.p,apply=True,expected=preview['fingerprint'])
            self.assertEqual(result['applied'],120)
            self.assertEqual(len(self.dispatch.events),120)

    def test_manual_limit_rejects_before_any_writes(self):
        for i in range(3):
            self.bci.seed(f'visit-{i}',appointment(f'Booking {i}'))
        with patch.dict(os.environ,{'SYNC_MANUAL_WRITE_LIMIT':'2'}):
            preview=core.run(self.p)
            self.assertEqual((preview['writes'],len(preview['entries'])),(3,2))
            with self.assertRaisesRegex(SyncError,'3 planned, 2 allowed'):
                core.run(self.p,apply=True,expected=preview['fingerprint'])
        self.assertFalse(self.dispatch.writes)

    def test_full_mode_uses_all_three_originals_without_echoing_copies(self):
        core.configure_pair(self.p,{'bci_all_sources':'1','a_title_prefix':'[A] ','b_title_prefix':'[B] ',
                                    'c_title_prefix':'[C] '})
        self.dispatch.set('outlook',appointment('Dispatch original'),blocks_time=True)
        self.busy.set('syncro',appointment('Syncro original',3),blocks_time=True)
        self.bci.seed('native',appointment('BCI original',6))
        for _ in range(3):
            self.sync()
        titles=lambda x:{e.value['title'] for e in x.events.values()}
        self.assertEqual(titles(self.dispatch),{'Dispatch original','[B] Syncro original','[C] BCI original'})
        self.assertEqual(titles(self.busy),{'Syncro original','[A] Dispatch original','[C] BCI original'})
        self.assertEqual(titles(self.bci),{'Dispatch original','Syncro original','BCI original'})
        self.assertEqual(core.run(self.p)['writes'],0)
        self.busy.set('syncro',appointment('Updated in Syncro',4),blocks_time=True)
        self.sync()
        self.assertIn('[B] Updated in Syncro',titles(self.dispatch))
        self.assertIn('Updated in Syncro',titles(self.bci))
        self.assertEqual(core.run(self.p)['writes'],0)

    def test_existing_busy_copy_promotes_only_after_review_and_keeps_event_id(self):
        self.bci.seed('native',appointment('BCI original'))
        self.sync(); self.sync()
        copy_id=next(iter(self.busy.events))
        self.assertEqual(self.busy.get(copy_id).value['title'],'[BCI] Busy')
        core.configure_pair(self.p,{'bci_all_sources':'1'})
        preview=core.run(self.p)
        self.assertEqual(preview['writes'],1)
        self.assertEqual(self.busy.get(copy_id).value['title'],'[BCI] Busy')
        self.sync()
        self.assertEqual(self.busy.get(copy_id).value['title'],'[BCI] BCI original')
        self.assertEqual(len(self.busy.events),1)
        core.configure_pair(self.p,{'bci_all_sources':'0'})
        self.sync()
        self.assertEqual(self.busy.get(copy_id).value['title'],'[BCI] Busy')

    def test_full_mode_holds_conflicting_external_edits(self):
        core.configure_pair(self.p,{'bci_all_sources':'1'})
        self.bci.seed('native',appointment('Native'))
        self.sync(); self.sync()
        left=next(iter(self.dispatch.events.values()))
        right=next(iter(self.busy.events.values()))
        self.dispatch.set(left.id,appointment('[BCI] Native',3),left.marker)
        self.busy.set(right.id,appointment('[BCI] Native',5),right.marker)
        preview=core.run(self.p)
        self.assertEqual(preview['writes'],0)
        self.assertEqual(preview['held_count'],1)
        self.assertEqual(self.bci.events['native'].value['start'],appointment('Native')['start'])

    def test_full_mode_never_propagates_an_unreviewed_syncro_deletion(self):
        core.configure_pair(self.p,{'bci_all_sources':'1'})
        self.busy.set('original',appointment('Syncro appointment'))
        self.sync(); self.sync()
        del self.busy.events['original']
        preview=core.run(self.p)
        self.assertEqual(preview['writes'],0)
        self.assertEqual(len(preview['bci_delete_reviews']),1)
        self.assertEqual(preview['bci_delete_reviews'][0]['side'],'b')
        self.assertEqual(len(self.bci.events),1)
        selected=preview['bci_delete_reviews'][0]['key']
        self.assertEqual(self.sync(bci_deletes=(selected,))['writes'],2)
        self.assertEqual(len(self.bci.events),0)
        self.assertEqual(len(self.dispatch.events),0)

    def ready_for_auto_outlook_deletion(self, origin='b'):
        core.configure_pair(self.p,{'bci_all_sources':'1','bci_outlook_deletes':'1'})
        source=self.remote[origin]
        original=appointment('Standalone original')
        source.set('original',original)
        self.sync(); self.sync()
        with core.db() as db:
            db.execute('update pairs set auto=1 where id=?',(self.p,))
        return source,original

    def automatic_at(self,stamp):
        with patch.object(bci_group,'time',return_value=stamp):
            return core.run(self.p,auto=True,apply=True)

    def test_opted_in_outlook_source_deletion_is_automatic_after_two_checks(self):
        source,_=self.ready_for_auto_outlook_deletion()
        del source.events['original']
        first=self.automatic_at(1000)
        self.assertEqual(first['writes'],0)
        self.assertTrue(any('second automatic check' in h['reason'] for h in first['held']))
        self.assertEqual(self.automatic_at(1020)['writes'],0)
        self.assertEqual(self.automatic_at(1300)['writes'],2)
        self.assertFalse(self.dispatch.events or self.bci.events)
        self.assertEqual(self.automatic_at(1600)['writes'],0)
        with core.db() as db:
            self.assertIsNone(db.execute('select 1 from bci_missing_originals').fetchone())

    def test_mailbox_move_resets_automatic_confirmation(self):
        source,_=self.ready_for_auto_outlook_deletion()
        del source.events['original']
        self.assertEqual(self.automatic_at(1000)['writes'],0)
        source.elsewhere.add('original')
        self.assertEqual(self.automatic_at(1300)['writes'],0)
        source.elsewhere.clear()
        self.assertEqual(self.automatic_at(1600)['writes'],0)
        self.assertEqual(self.automatic_at(1900)['writes'],2)

    def test_changed_copy_is_not_deleted_even_after_two_checks(self):
        source,_=self.ready_for_auto_outlook_deletion()
        del source.events['original']
        self.automatic_at(1000)
        copy=next(iter(self.dispatch.events.values()))
        self.dispatch.set(copy.id,{**copy.value,'location':'Different location'},marker=copy.marker)
        self.assertEqual(self.automatic_at(1300)['writes'],0)
        self.assertEqual(self.automatic_at(1600)['writes'],0)
        self.assertTrue(self.dispatch.events and self.bci.events)

    def test_deleting_outlook_copy_never_deletes_its_origins_automatically(self):
        source,_=self.ready_for_auto_outlook_deletion()
        del self.dispatch.events[next(iter(self.dispatch.events))]
        self.assertEqual(self.automatic_at(1000)['writes'],0)
        self.assertEqual(self.automatic_at(1300)['writes'],0)
        self.assertIn('original',source.events)
        self.assertTrue(self.bci.events)

    def test_one_pass_outlook_original_deletion_requires_confirmation_for_work_order_visit(self):
        core.configure_pair(self.p,{'bci_all_sources':'1','bci_outlook_deletes':'1'})
        self.dispatch.set('original',appointment('Work visit'))
        p=core.run(self.p)
        key=p['bci_choices'][0]['key']
        self.sync(bci_choices={key:'job1'}); self.sync()
        with core.db() as db:
            db.execute('update pairs set auto=1 where id=?',(self.p,))
        del self.dispatch.events['original']
        self.assertEqual(self.automatic_at(1000)['writes'],0)
        self.assertEqual(self.automatic_at(1300)['writes'],0)
        self.assertTrue(self.bci.events)
        self.assertEqual(len(core.run(self.p)['bci_delete_reviews']),1)

    def test_work_order_copy_strips_job_number_and_includes_crew_on_create(self):
        core.configure_pair(self.p,{'bci_all_sources':'1'})
        self.bci.seed('visit',appointment('26-273 : PARKING : WO5'),crew=('Alex Example','Terry Example'))
        self.sync()
        a=next(iter(self.dispatch.events.values()))
        self.assertEqual(a.value['title'],'[BCI] PARKING : WO5')
        self.assertIn('Crew: Alex Example, Terry Example',self.dispatch.bodies[a.id]['content'])
        self.sync()
        b=next(iter(self.busy.events.values()))
        self.assertEqual(b.value['title'],'[BCI] PARKING : WO5')
        self.assertIn('Crew: Alex Example, Terry Example',self.busy.bodies[b.id]['content'])
        self.assertEqual(self.bci.events['visit'].value['title'],'26-273 : PARKING : WO5')
        self.busy.bodies[b.id]['content']='Keep my notes.\n'+self.busy.bodies[b.id]['content']
        self.bci.seed('visit',appointment('26-273 : PARKING : WO5'),crew=('New Crew',))
        self.sync()
        self.assertIn('Crew: New Crew',self.dispatch.bodies[a.id]['content'])
        self.assertIn('Crew: New Crew',self.busy.bodies[b.id]['content'])
        self.assertIn('Keep my notes.',self.busy.bodies[b.id]['content'])
        core.configure_pair(self.p,{'bci_all_sources':'0'})
        self.sync()
        self.assertEqual(self.busy.get(b.id).value['title'],'[BCI] Busy')
        self.assertNotIn('New Crew',self.busy.bodies[b.id]['content'])
        self.assertIn('Keep my notes.',self.busy.bodies[b.id]['content'])

    def test_standalone_title_with_number_is_not_stripped(self):
        self.bci.seed('appointment',appointment('26-273 : Reference'),kind='appointment',crew=(),order='')
        self.sync()
        a=next(iter(self.dispatch.events.values()))
        self.assertEqual(a.value['title'],'[BCI] 26-273 : Reference')
        self.assertNotIn(a.id,self.dispatch.bodies)

    def test_relink_held_copy_requires_unique_match_and_does_not_write_calendar(self):
        core.configure_pair(self.p,{'bci_all_sources':'1'})
        self.bci.seed('native',appointment('26-273 : PARKING : WO5'))
        self.dispatch.set('orphan',appointment('[BCI] 26-273 : PARKING : WO5'),marker='old-copy')
        preview=core.run(self.p)
        self.assertEqual(len(preview['bci_relinks']),1)
        item=preview['bci_relinks'][0]
        self.assertEqual((item['origin'],item['dest']),('c','a'))
        self.dispatch.set('orphan',appointment('[BCI] Changed'),marker='old-copy')
        with self.assertRaisesRegex(SyncError,'no longer unique or current'):
            core.relink_bci_pair(self.p,item['key'])
        self.dispatch.set('orphan',appointment('[BCI] 26-273 : PARKING : WO5'),marker='old-copy')
        item=core.run(self.p)['bci_relinks'][0]
        core.relink_bci_pair(self.p,item['key'])
        self.assertFalse(self.dispatch.writes)
        self.assertFalse(self.busy.writes)
        self.assertEqual(self.bci.created,0)
        with core.db() as db:
            link=db.execute("select * from bci_links where pair=?",(self.p,)).fetchone()
            self.assertEqual((link['origin'],link['a_id'],link['c_id']),('c','orphan','native'))
            self.assertEqual((core.get_pair(db,self.p)['auto'],core.get_pair(db,self.p)['armed']),(0,0))
        self.sync()
        self.assertEqual(self.dispatch.events['orphan'].value['title'],'[BCI] PARKING : WO5')
        self.assertEqual(len(self.dispatch.events),1)

    def test_relink_never_offers_ambiguous_private_or_pending_copies(self):
        core.configure_pair(self.p,{'bci_all_sources':'1'})
        self.bci.seed('native',appointment('Same name'))
        self.busy.set('also_original',appointment('Same name'))
        self.dispatch.set('orphan',appointment('[BCI] Same name'),marker='old')
        # Same clean title and affix on either plausible original.
        self.assertEqual(core.run(self.p)['bci_relinks'],[])
        del self.busy.events['also_original']
        self.dispatch.events['orphan']=Event('orphan',None,'1','old',skip_reason='Private or restricted event')
        self.assertEqual(core.run(self.p)['bci_relinks'],[])
        self.dispatch.set('orphan',appointment('[BCI] Same name'),marker='old')
        with core.db() as db:
            db.execute("insert into bci_pending values(?, 'c', 'native', 'a', 'old', 'intent')",(self.p,))
        self.assertEqual(core.run(self.p)['bci_relinks'],[])

    def test_manual_relink_previews_changed_time_and_location_without_writes(self):
        core.configure_pair(self.p,{'bci_all_sources':'1'})
        self.bci.seed('native',appointment('26-273 : Parking : WO5'))
        self.dispatch.set('orphan',{**appointment('[BCI] Parking : WO5',1),'location':'Yard'},marker='old')
        preview=core.run(self.p)
        self.assertFalse(preview['bci_relinks'])
        option,=preview['bci_manual_relinks'][0]
        self.assertEqual((option['origin'],option['dest']),('c','a'))
        self.assertNotEqual(option['start'],option['copy_start'])
        self.assertEqual((option['location'],option['copy_location']),('Main office','Yard'))
        self.dispatch.set('orphan',appointment('[BCI] Parking : WO5',2),marker='old')
        with self.assertRaisesRegex(SyncError,'no longer unique or current'):
            core.relink_bci_pair(self.p,option['key'])
        option=core.run(self.p)['bci_manual_relinks'][0][0]
        core.relink_bci_pair(self.p,option['key'])
        self.assertFalse(self.dispatch.writes)
        self.assertFalse(self.busy.writes)
        self.assertEqual(self.bci.created,0)
        after=core.run(self.p)
        self.assertFalse(after['bci_manual_relinks'])
        self.assertFalse(any(e['op']=='create' and e['dest_side']=='a' for e in after['entries']))

    def test_manual_relink_offers_explicit_choices_but_not_competing_copies(self):
        core.configure_pair(self.p,{'bci_all_sources':'1'})
        self.bci.seed('native',appointment('Parking'))
        self.bci.seed('second',appointment('Parking',1))
        self.dispatch.set('orphan',appointment('[BCI] Parking',2),marker='old')
        choices,=core.run(self.p)['bci_manual_relinks']
        self.assertEqual(len(choices),2)
        self.dispatch.set('other_copy',appointment('[BCI] Parking',3),marker='different-old-copy')
        preview=core.run(self.p)
        self.assertFalse(preview['bci_manual_relinks'])
        self.assertEqual(len(preview['bci_unmatched_relinks']),2)

    def enable_outlook_second(self):
        self.config['second']={'kind':'outlook','tenant_id':'tenant','mailbox':'person@example.invalid',
                               'calendar_id':'syncro'}
        with core.db() as db:
            db.execute('update pairs set b_identity=? where id=?',(core.identity(self.config['second']),self.p))
        core.configure_pair(self.p,{'bci_all_sources':'1','b_title_prefix':'[GCC] '})

    def test_meeting_mirror_on_syncro_creates_only_standalone_appointments(self):
        from dataclasses import replace
        self.enable_outlook_second()
        self.busy.events['recurrence']=Event('recurrence',appointment('Guest meeting'),'1',mirror_only=True)
        preview=core.run(self.p)
        self.assertFalse(preview['bci_choices'])
        self.sync(); self.sync()
        bci=next(iter(self.bci.events.values()))
        self.assertEqual(bci.bci_kind,'appointment')
        outlook=next(iter(self.dispatch.events.values()))
        self.assertEqual(outlook.value['title'],'[GCC] Guest meeting')
        self.busy.events['recurrence']=replace(self.busy.events['recurrence'],
            value=appointment('Guest meeting',2),version='2')
        self.assertEqual(self.sync()['writes'],2)
        self.assertEqual(self.bci.events[bci.id].value['start'],appointment(shift=2)['start'])
        self.assertEqual(self.dispatch.events[outlook.id].value['start'],appointment(shift=2)['start'])
        self.bci.update(self.bci.events[bci.id],appointment('Local edit',3))
        self.assertEqual(self.sync()['writes'],0)
        self.bci.delete(self.bci.events[bci.id])
        self.assertEqual(self.sync()['writes'],0)
        self.assertIn('recurrence',self.busy.events)
        self.assertFalse(self.busy.writes)

    def test_bci_group_and_outlook_pair_share_syncro_without_fanning_out_copies(self):
        self.enable_outlook_second()
        self.config['other']={**self.config['second'],'calendar_id':'other'}
        sibling=core.create_pair('second','other',self.config)
        from test_sync import Fake
        other=Fake()
        other.set('original',appointment('Only in sibling',3))
        with patch.object(core,'clients',return_value={'a':self.busy,'b':other}):
            plan=core.run(sibling)
            core.run(sibling,apply=True,expected=plan['fingerprint'])
        self.bci.seed('native',appointment('Only in BCI'))
        self.busy.set('local',appointment('Created on Syncro',5))
        plan=core.run(self.p)
        self.assertFalse(plan['bci_adoptions'])
        self.assertEqual((plan['held_count'],plan['excluded']),(0,1))
        self.sync(); self.sync(); self.sync()
        self.assertEqual({e.value['title'] for e in self.bci.events.values()},{'Only in BCI','Created on Syncro'})
        with patch.object(core,'clients',return_value={'a':self.busy,'b':other}):
            plan=core.run(sibling)
            self.assertEqual((plan['writes'],plan['held_count'],plan['excluded']),(1,0,1))
            core.run(sibling,apply=True,expected=plan['fingerprint'])
        self.assertEqual({e.value['title'] for e in other.events.values()},{'Only in sibling','Created on Syncro'})

    def test_marked_syncro_source_requires_selection_and_two_reviewed_syncs(self):
        self.enable_outlook_second()
        self.busy.set('source',appointment('Service visit'),marker='old-copy')
        self.busy.set('not-approved',appointment('Unselected visit',3),marker='another-copy')
        p=core.run(self.p)
        self.assertEqual(p['writes'],0)
        action=next(e['key'] for e in p['bci_adoptions'] if e['title']=='Service visit')
        self.assertEqual(core.adopt_bci_originals(self.p,[action]),1)
        self.assertFalse(self.busy.writes)
        self.assertFalse(self.dispatch.writes)
        self.assertEqual(self.bci.created,0)
        with core.db() as db:
            row=core.get_pair(db,self.p)
            self.assertEqual((row['auto'],row['armed']),(0,0))
        self.assertEqual(self.sync()['applied'],1)
        self.assertEqual(self.sync()['applied'],1)
        self.assertEqual(self.sync()['writes'],0)
        self.assertEqual({e.value['title'] for e in self.dispatch.events.values()},{'[GCC] Service visit'})
        self.assertEqual({e.value['title'] for e in self.bci.events.values()},{'Service visit'})
        self.assertEqual(self.busy.events['source'].marker,'old-copy')
        self.assertEqual(len(self.busy.events),2)

    def enable_fourth(self,retire=False,delete=True):
        from calendar_sync import fourth
        self.enable_outlook_second()
        self.config['fourth']={**self.config['first'],'calendar_id':'fourth'}
        self.remote['d']=Dispatch()
        fourth.attach(self.p,'fourth',{'d_title_prefix':'[Fourth] ','retire':'yes' if retire else '',
                                       'delete_all':'yes' if delete else ''})
        return self.remote['d']

    def test_fourth_outlook_sends_to_all_three_and_never_receives(self):
        extra=self.enable_fourth()
        extra.set('sender-native',appointment('Fourth original'))
        self.bci.seed('bci-native',appointment('BCI original',2))
        preview=core.run(self.p)
        copies=[e for e in preview['entries'] if e['side']=='d']
        self.assertEqual({e['dest_side'] for e in copies},{'a','b','c'})
        self.sync();self.sync()
        self.assertEqual(set(extra.events),{'sender-native'})
        self.assertFalse(extra.writes)
        self.assertEqual({e.value['title'] for e in self.bci.events.values()},{'Fourth original','BCI original'})
        self.assertIn('[Fourth] Fourth original',{e.value['title'] for e in self.dispatch.events.values()})
        self.assertIn('[Fourth] Fourth original',{e.value['title'] for e in self.busy.events.values()})
        extra.set('sender-native',appointment('Fourth rescheduled',4))
        self.assertEqual(self.sync()['writes'],3)
        self.assertEqual(self.sync()['writes'],0)
        self.assertIn('Fourth rescheduled',{e.value['title'] for e in self.bci.events.values()})
        copy=next(e for e in self.dispatch.events.values() if e.value['title']=='[Fourth] Fourth rescheduled')
        self.dispatch.set(copy.id,appointment('Edited destination',4),marker=copy.marker)
        self.assertEqual(self.sync()['writes'],0)
        self.assertEqual(extra.get('sender-native').value['title'],'Fourth rescheduled')

    def test_fourth_deletion_on_any_calendar_removes_linked_copies_after_two_checks(self):
        extra=self.enable_fourth()
        for i,side in enumerate('abcd'):
            extra.set('original-'+side,appointment('Delete from '+side,i))
        self.sync()
        for side in 'abcd':
            api=self.remote[side]
            e=next(e for e in api.events.values() if e.value['title'].endswith('Delete from '+side))
            api.delete(e)
        with core.db() as db:
            db.execute('update pairs set auto=1 where id=?',(self.p,))
        self.assertEqual(self.automatic_at(1000)['writes'],0)
        self.assertEqual(self.automatic_at(1300)['writes'],12)
        self.assertTrue(all(not api.events for api in self.remote.values()))

    def test_fourth_move_or_protected_meeting_does_not_delete_the_original(self):
        extra=self.enable_fourth()
        extra.events['meeting']=Event('meeting',appointment('Fourth guest meeting'),'1',mirror_only=True)
        extra.set('plain',appointment('Fourth original',2))
        self.sync()
        for e in list(self.dispatch.events.values()):
            del self.dispatch.events[e.id]
            if 'guest' not in e.value['title']:
                self.dispatch.elsewhere.add(e.id)
        with core.db() as db:
            db.execute('update pairs set auto=1 where id=?',(self.p,))
        self.assertEqual(self.automatic_at(1000)['writes'],0)
        self.assertEqual(self.automatic_at(1300)['writes'],0)
        self.assertEqual(set(extra.events),{'meeting','plain'})
        self.assertEqual(len(self.bci.events),2)

    def test_fourth_migrates_confirmed_old_pair_copy_without_duplicate(self):
        from calendar_sync import fourth
        self.enable_outlook_second()
        self.config['fourth']={**self.config['first'],'calendar_id':'fourth'}
        extra=self.remote['d']=Dispatch()
        old=core.create_pair('fourth','first',self.config,{'a_title_prefix':'[Old] '})
        extra.set('local-to-fourth',appointment('Owned by fourth'))
        self.dispatch.set('local-to-first',appointment('Owned by first',2))
        with patch.object(core,'clients',return_value={'a':extra,'b':self.dispatch}):
            preview=core.run(old)
            core.run(old,apply=True,expected=preview['fingerprint'])
        self.assertEqual(len(self.dispatch.events),2)
        with self.assertRaisesRegex(SyncError,'Confirm retirement'):
            fourth.attach(self.p,'fourth',{})
        fourth.attach(self.p,'fourth',{'retire':'yes','delete_all':'yes'})
        with self.assertRaisesRegex(SyncError,'retired'):
            core.run(old)
        preview=core.run(self.p)
        self.assertEqual({e['dest_side'] for e in preview['entries'] if e['side']=='d'},{'b','c'})
        self.sync(); self.sync()
        self.assertEqual(sum('Owned by fourth' in e.value['title'] for e in self.dispatch.events.values()),1)
        self.assertEqual(set(e.value['title'] for e in self.bci.events.values()),{'Owned by fourth','Owned by first'})
        self.assertEqual(len(extra.events),2)

    def test_fourth_automatic_cleanup_preserves_version_edited_copy(self):
        extra=self.enable_fourth()
        extra.set('local',appointment('Versioned original'))
        self.sync()
        a=next(iter(self.dispatch.events.values()))
        self.dispatch.set(a.id,a.value,marker=a.marker)  # Simulates an edit outside the synced fields.
        del extra.events['local']
        with core.db() as db:
            db.execute('update pairs set auto=1 where id=?',(self.p,))
        self.assertEqual(self.automatic_at(1000)['writes'],0)
        self.assertEqual(self.automatic_at(1300)['writes'],0)
        self.assertTrue(self.dispatch.events and self.bci.events)

    def test_native_syncro_appointment_with_foreign_outlook_token_syncs(self):
        self.enable_outlook_second()
        graph=Graph(self.config['second'])
        raw=dict(id='original',subject='New Syncro appointment',
                 start={'dateTime':'2026-12-08T14:00:00.0000000','timeZone':'UTC'},
                 end={'dateTime':'2026-12-08T15:00:00.0000000','timeZone':'UTC'},
                 isAllDay=False,location={'displayName':'Office'},attendees=[],isCancelled=False,
                 isOnlineMeeting=False,isOrganizer=True,sensitivity='normal',
                 type='singleInstance',changeKey='v1',showAs='busy')
        self.busy.events['original']=graph.parse({**raw,'transactionId':'7E163156-7762-4BEB-A1C6-729EA81755A7'})
        local='7e16315677624beba1c6729ea81755a7'
        self.busy.events['old-copy']=graph.parse({**raw,'id':'old-copy','subject':'Earlier copy',
                                                'transactionId':local})
        private=graph.parse({**raw,'id':'private','sensitivity':'private','transactionId':'foreign-id'})
        self.busy.events['private']=private
        self.assertIsNone(private.value)
        self.assertEqual(self.busy.events['old-copy'].marker,local)
        preview=core.run(self.p)
        self.assertEqual(preview['writes'],1)
        self.assertEqual([(h['title'],h['calendar']) for h in preview['held']],[('Earlier copy','b')])
        self.sync()
        self.sync()
        self.assertEqual({e.value['title'] for e in self.bci.events.values()},{'New Syncro appointment'})
        self.assertEqual({e.value['title'] for e in self.dispatch.events.values()},{'[GCC] New Syncro appointment'})

    def test_adoption_cannot_approve_private_pending_or_similar_target(self):
        self.enable_outlook_second()
        self.busy.events['private']=Event('private',None,'1','private-mark',skip_reason='Private or restricted event')
        self.busy.set('pending',appointment('Pending'),marker='pending-mark')
        with core.db() as db:
            db.execute("insert into bci_pending values(?, 'c', 'origin', 'b', 'pending-mark', 'intent')",(self.p,))
        self.busy.set('duplicate',appointment('Service visit'),marker='first-copy')
        self.dispatch.set('different-time',appointment('[GCC] Service visit',2),marker='other-marker')
        self.assertFalse(core.run(self.p)['bci_adoptions'])

    def test_adoption_batch_revalidates_and_stops_on_late_duplicate(self):
        self.enable_outlook_second()
        self.busy.set('one',appointment('First visit'),marker='first-copy')
        self.busy.set('two',appointment('Second visit'),marker='second-copy')
        offered={e['title']:e['key'] for e in core.run(self.p)['bci_adoptions']}
        self.busy.set('two',appointment('Second visit',1),marker='second-copy')
        with self.assertRaisesRegex(SyncError,'original changed'):
            core.adopt_bci_originals(self.p,list(offered.values()))
        with core.db() as db:
            self.assertEqual(db.execute('select count(*) from bci_links').fetchone()[0],0)
        core.adopt_bci_originals(self.p,[offered['First visit']])
        self.bci.seed('counterpart',appointment('First visit',2),kind='appointment',marker='late-copy')
        p=core.run(self.p)
        self.assertEqual(p['writes'],0)
        self.assertTrue(any('possible copy' in h['reason'] for h in p['held']))

    def test_dispatch_and_bci_origins_get_different_labels_without_busy_leaks(self):
        core.configure_pair(self.p,{'a_title_prefix':'[Outlook] ','a_title_suffix':' (O)',
                                    'c_title_prefix':'[BCI] ','c_title_suffix':' (C)'})
        self.dispatch.set('outlook',appointment('Sensitive appointment'),blocks_time=True)
        self.bci.seed('visit',appointment('Separate work order',3))
        self.sync()
        self.sync()
        self.assertEqual({e.value['title'] for e in self.busy.events.values()},
                         {'[Outlook] Busy (O)','[BCI] Busy (C)'})
        self.assertEqual(self.dispatch.events['outlook'].value['title'],'Sensitive appointment')
        self.assertIn('[BCI] Separate work order (C)',{e.value['title'] for e in self.dispatch.events.values()})
        self.assertIn('Sensitive appointment',{e.value['title'] for e in self.bci.events.values()})
        self.assertEqual(self.sync()['total'],0)

    def test_creating_in_dispatch_imports_one_appointment_and_projects_only_busy(self):
        self.dispatch.set('origin',appointment('Team planning'))
        self.busy.set('unrelated',appointment('Private visibility note',3))
        self.assertEqual(self.sync()['writes'],1)
        self.assertEqual(self.sync()['writes'],1)
        self.assertEqual(self.sync()['writes'],0)
        self.assertEqual(self.bci.created,1)
        self.assertEqual(next(iter(self.bci.events.values())).value['title'],'Team planning')
        self.assertEqual({e.value['title'] for e in self.busy.events.values()},{'Private visibility note','[BCI] Busy'})

    def test_workorder_manual_mapping_then_move_both_directions_and_refresh_crew(self):
        self.dispatch.set('origin',appointment('Dispatcher draft'))
        plan=core.run(self.p)
        selection=plan['bci_choices'][0]['key']
        self.assertEqual(self.sync(bci_choices={selection:'job1'})['writes'],1)
        self.dispatch.bodies['origin']={'contentType':'html','content':'<body><p>Keep these dispatch notes.</p></body>'}
        self.assertEqual(self.sync()['writes'],2)
        self.assertIn('Keep these dispatch notes.',self.dispatch.bodies['origin']['content'])
        self.assertIn('Crew: Sample Technician',self.dispatch.bodies['origin']['content'])
        busy_id=next(iter(self.busy.events))
        self.assertNotIn(busy_id,self.busy.bodies)
        visit=next(iter(self.bci.events.values()))
        self.dispatch.set('origin',appointment('Work order 1',3))
        self.assertEqual(self.sync()['writes'],2)
        self.assertEqual(self.bci.get(visit.id).value['start'],appointment(shift=3)['start'])
        self.bci.seed(visit.id,appointment('Work order 1',6),crew=('Second Tech',),marker=visit.marker)
        self.assertEqual(self.sync()['writes'],2)
        self.assertEqual(self.dispatch.get('origin').value['start'],appointment(shift=6)['start'])
        self.assertIn('Crew: Second Tech',self.dispatch.bodies['origin']['content'])
        self.assertEqual(self.dispatch.bodies['origin']['content'].count('[BCI Crew]'),1)
        self.assertEqual(self.sync()['writes'],0)

    def test_missing_outlook_requires_manual_review_and_mailbox_move_is_not_deletion(self):
        self.bci.seed('visit:xyz',appointment('Service'))
        self.sync();self.sync()
        dispatch_id=next(iter(self.dispatch.events))
        del self.dispatch.events[dispatch_id]
        self.dispatch.elsewhere.add(dispatch_id)
        plan=core.run(self.p)
        self.assertFalse(plan['bci_delete_reviews'])
        self.dispatch.elsewhere.clear()
        plan=core.run(self.p)
        self.assertEqual(plan['writes'],0)
        self.assertEqual(len(plan['bci_delete_reviews']),1)
        selection=plan['bci_delete_reviews'][0]['key']
        self.assertEqual(self.sync(bci_deletes=(selection,))['writes'],2)
        self.assertTrue(self.bci.deleted('visit:xyz'))
        self.assertFalse(self.busy.events)
        self.assertEqual(self.sync()['writes'],0)

    def test_bci_confirmed_removal_propagates_but_disappearance_does_not(self):
        self.bci.seed('visit:xyz',appointment('Service'))
        self.sync();self.sync()
        del self.bci.events['visit:xyz']
        self.assertEqual(self.sync()['writes'],0)
        self.bci.removed.add('visit:xyz')
        self.assertEqual(self.sync()['writes'],2)
        self.assertFalse(self.dispatch.events or self.busy.events)

    def test_conflict_preserves_both_appointments_and_failed_bci_move_preserves_busy(self):
        self.bci.seed('visit:xyz',appointment('Service'))
        self.sync();self.sync()
        aid=next(iter(self.dispatch.events))
        before=self.dispatch.get(aid)
        self.dispatch.set(aid,{**appointment('Service',3),'title':before.value['title']},before.marker)
        before_b=next(iter(self.busy.events.values()))
        self.bci.fail_update=True
        with self.assertRaisesRegex(SyncError,'Crew conflict'):
            self.sync()
        self.assertEqual(self.busy.get(before_b.id),before_b)
        self.bci.seed('visit:xyz',appointment('Service',4))
        plan=core.run(self.p)
        self.assertEqual(plan['writes'],0)
        self.assertEqual(plan['held_count'],1)

    def test_outlook_post_sets_generated_body_and_does_not_add_attendees(self):
        api=Graph.__new__(Graph)
        api.pref={}
        api.base='https://graph.microsoft.com/v1.0/me/calendars/id'
        with patch.object(api,'api',return_value=object()) as call, patch.object(api,'json',return_value={'id':'new'}):
            self.assertEqual(api.create_dispatch(appointment('Work visit'),'test-key',('Assigned Tech',)),'new')
        data=call.call_args.kwargs['json']
        self.assertIn('[BCI Crew] Crew: Assigned Tech [/BCI Crew]',data['body']['content'])
        self.assertNotIn('attendees',data)
        self.assertEqual(data['transactionId'],'test-key')

    def test_crew_body_preserves_other_content_and_escapes_markup(self):
        test=merged_crew_body({'contentType':'html','content':'<html><body>Notes</body></html>'},['A <B>'])
        self.assertIn('Crew: A &lt;B&gt;',test['content'])
        next_=merged_crew_body(test,['C'])
        self.assertIn('<html><body>Notes',next_['content'])
        self.assertEqual(next_['content'].count('[BCI Crew]'),1)
        self.assertRaises(SyncError,merged_crew_body,{'content':'[BCI Crew] broken'},['C'])

    def test_expanded_scope_is_requested_explicitly_and_old_bci_cannot_silently_fall_back(self):
        env={'SYNC_BCI_ORIGIN':'http://bci-calendar:3110','SYNC_BCI_PRIVATE_HTTP':'1','BCI_TEST_TOKEN':'A'*64}
        with patch.dict(os.environ,env):
            remote=BCI({'origin':env['SYNC_BCI_ORIGIN'],'calendar_id':'pilot','secret_env':'BCI_TEST_TOKEN'})
            self.assertNotIn('X-BCI-Calendar-Scope',remote.headers)
            with patch.object(remote,'api',return_value=object()), patch.object(remote,'json',return_value={'id':'pilot','version':1}):
                with self.assertRaisesRegex(SyncError,'0.10.42'):
                    remote.enable_expanded_scope()
            with patch.object(remote,'api',return_value=object()), patch.object(remote,'json',return_value={'id':'pilot','version':1,'scope':'all'}):
                remote.enable_expanded_scope()
                self.assertEqual(remote.headers['X-BCI-Calendar-Scope'],'all')

    def test_bci_network_endpoint_is_pinned_and_proxies_disabled(self):
        config={'kind':'bci','origin':'http://bci-calendar:3110','calendar_id':'pilot','_credentials':{'token':'x'*43}}
        with patch.dict(os.environ,{'SYNC_BCI_ORIGIN':'http://bci-calendar:3110','SYNC_BCI_PRIVATE_HTTP':'1'}):
            api=BCI(config)
            self.assertFalse(api.session.trust_env)
            self.assertRaises(SyncError,BCI,{**config,'origin':'http://other-container:3110'})


class BCIWebTest(test_sync.WebTest):
    def setUp(self):
        super().setUp()
        import json
        path=Path(os.environ['SYNC_CALENDARS_FILE'])
        config=core.file_configuration()
        config['first']={'kind':'outlook','tenant_id':'pilot','mailbox':'dispatch@example.invalid',
                         'calendar_id':'outlook','client_id':'test','secret_env':'PLACEHOLDER'}
        config['third']={'kind':'bci','origin':'http://bci-calendar:3110','calendar_id':'pilot','secret_env':'PLACEHOLDER'}
        path.write_text(json.dumps(config))

    def test_group_form_enables_three_sources_without_recreating_links(self):
        csrf=self.login()
        self.client.post('/sync/pairs',data={'a':'first','b':'second','c':'third','csrf':csrf})
        before=self.client.get('/sync/').data
        self.assertIn(b'How the second calendar participates',before)
        self.assertIn(b'All three calendars send and receive titles and locations',before)
        with core.db() as db:
            db.execute('update pairs set auto=1,armed=1 where id=1')
        result=self.client.post('/sync/pairs/1/settings',data={'csrf':csrf,'bci_all_sources':'1',
            'a_title_prefix':'[A] ','b_title_prefix':'[B] ','c_title_prefix':'[C] '},follow_redirects=True)
        self.assertIn(b'Three source calendars',result.data)
        with core.db() as db:
            row=core.get_pair(db,1)
            self.assertEqual((row['bci_all_sources'],row['auto'],row['armed']),(1,0,0))
            self.assertEqual(core.source_affixes(row)['b'],('[B] ',''))

    def test_dashboard_saves_outlook_deletion_policy_and_requires_rearming_once(self):
        csrf=self.login()
        self.client.post('/sync/pairs',data={'a':'first','b':'second','c':'third','csrf':csrf})
        self.assertIn(b'When an original Outlook appointment is deleted',self.client.get('/sync/').data)
        with core.db() as db:
            self.assertFalse(core.get_pair(db,1)['bci_outlook_deletes'])
            db.execute('update pairs set auto=1,armed=1 where id=1')
        result=self.client.post('/sync/pairs/1/settings',data={'csrf':csrf,
            'bci_all_sources':'1','bci_outlook_deletes':'1'},follow_redirects=True)
        self.assertIn(b'Automatically remove unchanged copies',result.data)
        with core.db() as db:
            row=core.get_pair(db,1)
            self.assertEqual((row['bci_outlook_deletes'],row['auto'],row['armed']),(1,0,0))

    def test_dashboard_adds_fourth_outlook_without_remote_writes(self):
        import json
        path=Path(os.environ['SYNC_CALENDARS_FILE'])
        cfg=core.file_configuration()
        cfg['second']={**cfg['first'],'calendar_id':'syncro'}
        cfg['fourth']={**cfg['first'],'calendar_id':'new-source'}
        path.write_text(json.dumps(cfg))
        csrf=self.login()
        self.client.post('/sync/pairs',data={'a':'first','b':'second','c':'third','csrf':csrf,
                                            'bci_all_sources':'1'})
        self.assertIn(b'Add a fourth Outlook calendar (send-only)',self.client.get('/sync/').data)
        result=self.client.post('/sync/pairs/1/add-fourth',data={'d':'fourth','delete_all':'yes','csrf':csrf},
                                follow_redirects=True)
        self.assertIn(b'Fourth Outlook sender added. No calendars changed.',result.data)
        self.assertEqual(self.client.get('/sync/pairs/1/history').status_code,200)
        with core.db() as db:
            row=core.get_pair(db,1)
            self.assertEqual((row['d'],row['d_delete'],row['auto']),('fourth',1,0))
        result=self.client.post('/sync/pairs/1/settings',data={'csrf':csrf,'bci_all_sources':'1','d_delete':'0'},
                                follow_redirects=True)
        self.assertIn(b'Sync settings saved.',result.data)
        with core.db() as db:
            self.assertEqual(core.get_pair(db,1)['d_delete'],0)

    def test_dashboard_relink_uses_fresh_review_and_confirmation(self):
        csrf=self.login()
        self.client.post('/sync/pairs',data={'a':'first','b':'second','c':'third','csrf':csrf,
                                            'c_title_prefix':'[BCI] '})
        a,b,bc=Dispatch(),Busy(),BCIStub()
        bc.seed('native',appointment('Native'))
        a.set('orphan',appointment('[BCI] Native'),marker='old')
        with patch.object(core,'clients',return_value={'a':a,'b':b,'c':bc}):
            self.client.post('/sync/pairs/1/preview',data={'csrf':csrf})
            end=time.monotonic()+4
            while ui.load_job(1).get('running') and time.monotonic()<end:
                time.sleep(.01)
            value=ui.load_job(1)['value']
            self.assertIn(b'Review and link existing copies',self.client.get('/sync/').data)
            fields={'csrf':csrf,'relink':value['bci_relinks'][0]['key'],'review':value['fingerprint']}
            rejected=self.client.post('/sync/pairs/1/relink',data=fields,follow_redirects=True)
            self.assertIn(b'confirm the individual appointment match',rejected.data)
            accepted=self.client.post('/sync/pairs/1/relink',data={**fields,'confirm':'yes'},follow_redirects=True)
            self.assertIn(b'Existing events linked without changing either calendar',accepted.data)
            self.assertFalse(a.writes)

    def test_dashboard_accepts_a_manually_selected_original(self):
        csrf=self.login()
        self.client.post('/sync/pairs',data={'a':'first','b':'second','c':'third','csrf':csrf,
                                            'c_title_prefix':'[BCI] '})
        a,b,bc=Dispatch(),Busy(),BCIStub()
        bc.seed('native',appointment('Native'))
        a.set('orphan',appointment('[BCI] Native',1),marker='old')
        with patch.object(core,'clients',return_value={'a':a,'b':b,'c':bc}):
            self.client.post('/sync/pairs/1/preview',data={'csrf':csrf})
            end=time.monotonic()+4
            while ui.load_job(1).get('running') and time.monotonic()<end:
                time.sleep(.01)
            value=ui.load_job(1)['value']
            self.assertIn(b'Choose the original appointment',self.client.get('/sync/').data)
            fields={'csrf':csrf,'relink':value['bci_manual_relinks'][0][0]['key'],
                    'review':value['fingerprint'],'confirm':'yes'}
            result=self.client.post('/sync/pairs/1/relink',data=fields,follow_redirects=True)
            self.assertIn(b'Existing events linked without changing either calendar',result.data)
            self.assertFalse(a.writes)

    def test_dashboard_approves_selected_originals_without_calendar_writes(self):
        import json
        path=Path(os.environ['SYNC_CALENDARS_FILE'])
        config=core.file_configuration()
        config['second']={**config['first'],'calendar_id':'syncro'}
        path.write_text(json.dumps(config))
        csrf=self.login()
        self.client.post('/sync/pairs',data={'a':'first','b':'second','c':'third','csrf':csrf,
                                            'bci_all_sources':'1'})
        a,b,bc=Dispatch(),Busy(),BCIStub()
        b.set('source',appointment('Original'),marker='old-copy')
        with patch.object(core,'clients',return_value={'a':a,'b':b,'c':bc}):
            self.client.post('/sync/pairs/1/preview',data={'csrf':csrf})
            end=time.monotonic()+4
            while ui.load_job(1).get('running') and time.monotonic()<end:
                time.sleep(.01)
            value=ui.load_job(1)['value']
            self.assertIn(b'Approve selected originals',self.client.get('/sync/').data)
            fields={'csrf':csrf,'original':value['bci_adoptions'][0]['key'],'review':value['fingerprint']}
            denied=self.client.post('/sync/pairs/1/adopt-originals',data=fields,follow_redirects=True)
            self.assertIn(b'confirm the selected originals',denied.data)
            ok=self.client.post('/sync/pairs/1/adopt-originals',data={**fields,'confirm':'yes'},follow_redirects=True)
            self.assertIn(b'Recorded 1 as original appointments',ok.data)
            self.assertFalse(b.writes)
            self.assertEqual(bc.created,0)

    def test_form_preview_rebuilds_plan_for_explicit_work_order_selection(self):
        csrf=self.login()
        form={'a':'first','b':'second','c':'third','csrf':csrf}
        self.client.post('/sync/pairs',data=form)
        a,b,bc=Dispatch(),Busy(),BCIStub()
        a.set('input',appointment('Ticket visit'))
        def get_result():
            end=time.monotonic()+4
            while ui.load_job(1).get('running') and time.monotonic()<end:
                time.sleep(.01)
            job=ui.load_job(1)
            self.assertFalse(job.get('error'),job)
            return job['value']
        with patch.object(core,'clients',return_value={'a':a,'b':b,'c':bc}):
            self.client.post('/sync/pairs/1/preview',data={'csrf':csrf})
            initial=get_result()
            view=self.client.get('/sync/')
            self.assertIn(b'Visit on Work order 1',view.data)
            choice='order_'+initial['bci_choices'][0]['key']
            self.client.post('/sync/pairs/1/preview',data={'csrf':csrf,choice:'job1','review':initial['fingerprint']})
            approved=get_result()
            self.assertNotEqual(approved['fingerprint'],initial['fingerprint'])
            self.client.post('/sync/pairs/1/apply',data={'csrf':csrf,'plan':approved['fingerprint']})
            self.assertEqual(get_result()['writes'],1)
            self.assertEqual(next(iter(bc.events.values())).workorder,'job1')
