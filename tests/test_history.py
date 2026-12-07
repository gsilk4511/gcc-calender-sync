import importlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from calendar_sync import core, history
from calendar_sync.providers import Event, SyncError
from test_busy import AvailabilityFake
from test_sync import appointment

class HistoryTest(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        env=patch.dict(os.environ,{'SYNC_DB':str(self.root/'db'),'SYNC_UI_MODE':'internal',
            'SYNC_UI_PASSWORD':'','SYNC_SESSION_KEY':'','SYNC_INSECURE_LOCAL_HTTP':'1',
            'SYNC_UI_ALLOWED_CIDRS':'127.0.0.1/32','SYNC_UI_ALLOWED_HOSTS':'localhost'})
        env.start();self.addCleanup(env.stop)
        self.config={n:{'kind':'google','calendar_id':f'{n}@example.com','label':n.title()} for n in ('first','second')}
        self.a,self.b=AvailabilityFake(),AvailabilityFake()
        for name,result in [('configuration',self.config),('clients',{'a':self.a,'b':self.b})]:
            p=patch.object(core,name,return_value=result);p.start();self.addCleanup(p.stop)

    def add(self,**rules):
        return core.create_pair('first','second',self.config,rules)

    def apply(self,p):
        preview=core.run(p)
        return core.run(p,apply=True,expected=preview['fingerprint'])

    def latest(self,p):
        with core.db() as c:return history.read(c,p,1)[0]

    def test_manually_applied_titles_skips_exclusions_and_named_holds(self):
        p=self.add(sync_mode='a_to_b')
        self.a.set('a-id',appointment('Visible appointment'))
        self.a.set('c-id',appointment('Held duplicate',2))
        self.b.set('already-there',{**appointment('Held duplicate',2),'location':'different'})
        self.b.set('b-id',appointment('Destination-only appointment',4))
        self.a.events['private-id']=Event('private-id',None,skip_reason='Private or restricted event')
        core.run(p)
        self.assertEqual(self.latest(p),[])
        self.apply(p)
        r=self.latest(p)[0]
        self.assertEqual((r['trigger'],r['state'],r['attempted'],r['writes'],r['held'],r['skipped']),
                         ('manual','completed',1,1,1,3))
        self.assertIn('Skipped: Private or restricted event',dict(r['reasons']))
        titles={x['title'] for x in r['entries']}
        self.assertIn('Visible appointment',titles)
        self.assertIn('Held duplicate',titles)
        self.assertIn('Destination-only appointment',titles)
        raw=json.dumps(r)
        for secret in ('private-id','b-id','a-id','Main office'):
            self.assertNotIn(secret,raw)

    def test_busy_history_does_not_reveal_original_title_or_manually_edited_copy(self):
        p=self.add(a_copy_policy='busy',title_prefix='[Team] ',title_suffix=' (copy)')
        self.a.set('a',appointment('Hidden source title'),blocks_time=True)
        self.a.set('free',appointment('Another secret',3),blocks_time=False)
        self.apply(p)
        r=self.latest(p)[0]
        self.assertEqual({e['title'] for e in r['entries']},{'[Team] Busy (copy)'})
        self.assertIn('Skipped: Free events do not create Busy-only blocks',dict(r['reasons']))
        k=next(iter(self.b.events));copy=self.b.events[k]
        self.b.set(k,{**copy.value,'title':'Confidential edited title'},copy.marker,True)
        self.apply(p)
        r=self.latest(p)[0]
        self.assertEqual({e['title'] for e in r['entries']},{'[Team] Busy (copy)'})
        self.assertEqual(r['held'],1)

    def test_partial_after_provider_timeout_and_resume(self):
        p=self.add()
        self.a.set('a',appointment('Test session'))
        self.b.fail_once=True
        with self.assertRaises(SyncError):self.apply(p)
        r=self.latest(p)[0]
        self.assertEqual((r['state'],r['attempted'],r['writes']),('partial',1,0))
        self.assertEqual(r['entries'][0]['title'],'Test session')
        self.apply(p)
        second=self.latest(p)[0]
        self.assertEqual((second['state'],second['writes'],second['applied']),('completed',0,1))

    def test_retention_interrupted_and_automatic_runs(self):
        p=self.add()
        with core.db() as c:
            for i in range(101):
                history.begin(c,p,'both',False)
            c.execute('update pairs set auto=1 where id=?',(p,))
        self.a.set('a',appointment('Automatic'))
        core.run(p,apply=True,auto=True)
        rows=self.latest(p)
        self.assertEqual((rows[0]['trigger'],rows[0]['state'],rows[1]['state']),
                         ('automatic','completed','interrupted'))
        with core.db() as c:
            self.assertEqual(c.execute('select count(*) from sync_run_history where pair_id=?',(p,)).fetchone()[0],100)

    def test_dashboard_history_respects_lan_and_escapes_titles(self):
        p=self.add();self.a.set('a',appointment('<b>Escaped</b>'))
        self.apply(p)
        import app
        w=importlib.reload(app).app.test_client()
        denied=w.get(f'/sync/pairs/{p}/history',environ_overrides={'REMOTE_ADDR':'192.168.50.9'})
        self.assertEqual(denied.status_code,403)
        home=w.get('/sync/')
        self.assertIn(b'Run history',home.data)
        view=w.get(f'/sync/pairs/{p}/history')
        self.assertEqual(view.status_code,200)
        self.assertIn(b'&lt;b&gt;Escaped&lt;/b&gt;',view.data)
        self.assertIn(b'confirmed writes',view.data)
