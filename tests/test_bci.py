import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from calendar_sync import core, bci_group, ui
from calendar_sync.bci import BCI
from calendar_sync.providers import Event, SyncError, merged_crew_body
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

    def update_dispatch(self,expected,value,names):
        if names is not None:
            self.bodies[expected.id]=merged_crew_body(self.bodies.get(expected.id,{}),names)
        self.update(expected,value)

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

    def test_crew_body_preserves_other_content_and_escapes_markup(self):
        test=merged_crew_body({'contentType':'html','content':'<html><body>Notes</body></html>'},['A <B>'])
        self.assertIn('Crew: A &lt;B&gt;',test['content'])
        next_=merged_crew_body(test,['C'])
        self.assertIn('<html><body>Notes',next_['content'])
        self.assertEqual(next_['content'].count('[BCI Crew]'),1)
        self.assertRaises(SyncError,merged_crew_body,{'content':'[BCI Crew] broken'},['C'])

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
