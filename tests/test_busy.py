import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from calendar_sync import core
from calendar_sync.providers import Event, Graph, Google, SyncError
from test_sync import Fake, appointment

class AvailabilityFake(Fake):
    def set(self,key,value,marker='',blocks_time=None):
        last=self.events.get(key)
        self.events[key]=Event(key,value,str(int(last.version)+1 if last else 1),marker,blocks_time)
        return self.events[key]
    def create(self,value,marker,*,busy_only=False):
        key='copy-'+marker
        self.writes.append(('create',key))
        self.set(key,value,marker,True if busy_only else None)
        if self.fail_once:
            self.fail_once=False
            raise SyncError('Simulated response lost after write.')
        return key
    def update(self,expected,value,*,busy_only=False):
        assert self.get(expected.id)==expected
        self.writes.append(('update',expected.id))
        self.set(expected.id,value,expected.marker,True if busy_only else expected.blocks_time)

class BusyTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        p=patch.dict(os.environ,{'SYNC_DB':str(Path(tmp.name)/'state.db')});p.start();self.addCleanup(p.stop)
        self.a,self.b=AvailabilityFake(),AvailabilityFake()
        self.config={n:{'kind':'google','calendar_id':f'{n}@example.com'} for n in ('first','second')}
        for name,result in [('configuration',self.config),('clients',{'a':self.a,'b':self.b})]:
            x=patch.object(core,name,return_value=result);x.start();self.addCleanup(x.stop)

    def pair(self,first='busy',second='details'):
        self.id=core.create_pair('first','second',self.config,self.rule(first,second))

    def rule(self,first='busy',second='details'):
        return {'title_prefix':'[Work] ','title_suffix':' (Syncro)',
                'a_copy_policy':first,'b_copy_policy':second,'sync_mode':'both'}

    def sync(self):
        p=core.run(self.id)
        return core.run(self.id,apply=True,expected=p['fingerprint'])

    def test_busy_only_keeps_labels_and_blocks_time_without_details(self):
        self.pair()
        original={**appointment('Sensitive subject'),'location':'Private location'}
        self.a.set('original',original,blocks_time=True)
        self.a.set('free',appointment('Available',2),blocks_time=False)
        self.b.set('staff',appointment('Staff meeting',3),blocks_time=True)
        plan=core.run(self.id)
        self.assertEqual({x['title'] for x in plan['entries']},
                         {'[Work] Busy (Syncro)','[Work] Staff meeting (Syncro)'})
        self.assertEqual(self.sync()['applied'],2)
        busy=next(v for k,v in self.b.events.items() if k!='staff')
        self.assertEqual(busy.value,{**original,'title':'[Work] Busy (Syncro)','location':''})
        self.assertTrue(busy.blocks_time)
        self.assertEqual(self.a.events['original'].value,original)
        self.assertEqual(core.run(self.id)['writes'],0)

    def test_destination_edits_never_flow_back_and_title_changes_stay_private(self):
        self.pair()
        self.a.set('original',appointment('First secret'),blocks_time=True)
        self.sync()
        k=next(iter(self.b.events));prev=self.b.events[k]
        self.a.set('original',appointment('Changed secret'),blocks_time=True)
        info=self.sync()
        self.assertEqual(info['writes'],0)
        self.assertEqual(self.b.events[k].value,prev.value)
        self.a.set('original',appointment('Moved secret',3),blocks_time=True)
        self.assertEqual(self.sync()['writes'],1)
        prev=self.b.events[k]
        self.b.set(k,{**prev.value,'title':'Edited destination'},prev.marker,True)
        self.assertEqual(self.sync()['held_count'],1)
        self.assertEqual(self.a.events['original'].value['title'],'Moved secret')

    def test_can_mask_unchanged_known_copy_but_not_original_or_unknown_pair(self):
        self.pair(first='details')
        self.a.set('original',appointment('Sensitive subject'),blocks_time=True)
        self.a.set('already-a',appointment('Existing direct event',3))
        self.b.set('already-b',appointment('Existing direct event',3))
        self.sync()
        core.configure_pair(self.id,self.rule())
        plan=core.run(self.id)
        self.assertEqual([x['op'] for x in plan['entries']],['mask'])
        self.assertEqual(plan['held_count'],1)
        self.sync()
        copy=next(v for k,v in self.b.events.items() if k!='already-b')
        self.assertEqual(copy.value['title'],'[Work] Busy (Syncro)')
        self.assertTrue(copy.blocks_time)
        self.assertEqual(self.a.events['original'].value['title'],'Sensitive subject')
        self.assertEqual(self.b.events['already-b'].value['title'],'Existing direct event')
        core.configure_pair(self.id,self.rule(first='details'))
        self.a.set('original',appointment('Still private',1),blocks_time=True)
        self.sync()
        copy=next(v for k,v in self.b.events.items() if k!='already-b')
        self.assertEqual(copy.value['title'],'[Work] Busy (Syncro)')

    def test_recover_busy_copy_and_no_back_propagation(self):
        self.pair()
        self.a.set('original',appointment('Sensitive'),blocks_time=True)
        self.b.fail_once=True
        with self.assertRaises(SyncError): self.sync()
        self.assertEqual(self.sync()['applied'],1)
        self.assertEqual(len(self.b.writes),1)
        self.assertEqual(next(iter(self.b.events.values())).value['title'],'[Work] Busy (Syncro)')
        self.assertEqual(self.a.events['original'].value['title'],'Sensitive')

    def test_busy_both_directions_creates_independent_copies(self):
        self.pair(second='busy')
        self.a.set('a1',appointment('Secret 1'),blocks_time=True)
        self.b.set('b1',appointment('Secret 2',3),blocks_time=True)
        self.assertEqual(self.sync()['applied'],2)
        self.assertEqual(self.a.events['a1'].value['title'],'Secret 1')
        self.assertEqual(self.b.events['b1'].value['title'],'Secret 2')
        self.assertEqual(core.run(self.id)['writes'],0)

    def test_adapters_explicitly_mark_even_all_day_placeholders_busy(self):
        from types import SimpleNamespace
        from calendar_sync.providers import CalDAV
        value={'title':'[Work] Busy (Syncro)','start':'2026-12-08','end':'2026-12-09','all_day':True,'location':''}
        graph=Graph(dict(mailbox='owner@example.com',calendar_id='calendar',tenant_id='tenant',client_id='client',secret_env='FAKE'))
        google=Google({'calendar_id':'owner@example.com'})
        marker='f'*32
        with patch.object(graph,'api',return_value=SimpleNamespace(json=lambda:{'id':'new'})) as write:
            self.assertEqual(graph.create(value,marker,busy_only=True),'new')
            payload=write.call_args.kwargs['json']
            self.assertEqual(payload['showAs'],'busy')
            self.assertEqual(payload['location']['displayName'],'')
            self.assertNotIn('body',payload)
        with patch.object(google,'api',return_value=SimpleNamespace(status_code=201)) as write:
            google.create(value,marker,busy_only=True)
            payload=write.call_args.kwargs['json']
            self.assertEqual(payload['transparency'],'opaque')
            self.assertEqual(payload['summary'],'[Work] Busy (Syncro)')
            self.assertNotIn('description',payload)
        with patch.dict(os.environ,{'FAKE':'fake-test-only'}):
            caldav=CalDAV({'url':'https://calendar.example.com/cal/','username':'u','password_env':'FAKE'})
        with patch.object(caldav,'call',return_value=SimpleNamespace(status_code=201)) as write:
            caldav.create(value,marker,busy_only=True)
            self.assertIn(b'TRANSP:OPAQUE',write.call_args.kwargs['data'])
            self.assertIn(b'SUMMARY:[Work] Busy (Syncro)',write.call_args.kwargs['data'])
