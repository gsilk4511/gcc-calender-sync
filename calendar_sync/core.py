"""Conservative two-way plan/apply engine with durable per-pair identity mapping."""
import fcntl
import hashlib
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime,timedelta,timezone
from pathlib import Path
from uuid import uuid4

from .providers import PROVIDERS, SyncError, require_same
from . import connections

UTC=timezone.utc
SCHEMA="""
create table if not exists pairs(
 id integer primary key, a text not null, b text not null, a_identity text not null, b_identity text not null,
 auto integer not null default 0, armed integer not null default 0, last_run text, status text, unique(a,b));
create table if not exists links(
 pair integer not null, a text not null, b text not null, a_sig text not null, b_sig text not null,
 primary key(pair,a), unique(pair,b));
create table if not exists connections(
 key text primary key, public_json text not null, sealed blob not null);
create table if not exists microsoft_accounts(
 key text primary key, public_json text not null, sealed blob not null);
create table if not exists pending(
 pair integer not null, side text not null, source text not null, marker text not null,
 primary key(pair,side,source));
"""
KEY=re.compile(r'[a-z][a-z0-9_-]{0,39}\Z')

def serialize(x):
    return json.dumps(x,sort_keys=True,separators=(',',':'),ensure_ascii=False)

def digest(x):
    return hashlib.sha256(serialize(x).encode()).hexdigest()

def identity(c):
    k=c['kind']
    if k=='outlook':
        return digest([k,c['tenant_id'].lower(),c['mailbox'].lower(),c['calendar_id']])
    if k=='google':
        if c['calendar_id'].lower()=='primary':
            raise SyncError('Use the exact Google calendar ID, not the "primary" alias.')
        return digest([k,c['calendar_id'].lower()])
    return digest([k,c['url'].rstrip('/')])

def file_configuration():
    path=os.getenv('SYNC_CALENDARS_FILE','/config/calendars.json')
    try:
        with open(path,encoding='utf8') as f:
            result=json.load(f)
        if not isinstance(result,dict):
            raise ValueError
        ids=set()
        for key,c in result.items():
            if not KEY.fullmatch(key) or not isinstance(c,dict) or c.get('kind') not in PROVIDERS:
                raise ValueError
            if any(str(field).startswith('_') for field in c):
                raise ValueError
            fp=identity(c)
            if fp in ids:
                raise SyncError('Two connection names point to the same calendar.')
            ids.add(fp)
            fields={'outlook':('tenant_id','mailbox','calendar_id','client_id','secret_env'),
                    'google':('calendar_id','client_id','secret_env','refresh_token_env'),
                    'caldav':('url','username','password_env')}[c['kind']]
            if any(not isinstance(c.get(k),str) or not c[k].strip() for k in fields):
                raise ValueError
        return result
    except FileNotFoundError:
        return {}
    except (OSError,KeyError,TypeError,ValueError):
        raise SyncError('Calendar connection file is invalid. Check the sample configuration.') from None

def configuration(c=None):
    if c is None:
        with db() as own:
            return configuration(own)
    result=file_configuration()
    footprints={identity(item) for item in result.values()}
    for row in c.execute('select key,public_json from connections order by key'):
        try:
            public=json.loads(row['public_json'])
            fp=identity(public)
        except (ValueError,KeyError,TypeError):
            raise SyncError('A saved calendar connection is invalid.') from None
        if row['key'] in result or fp in footprints:
            raise SyncError('A saved connection duplicates a connection in the mounted file. Resolve the duplicate before syncing.')
        result[row['key']]={**public,'_managed':True}
        footprints.add(fp)
    return result

def provider_for(key,public):
    if not public.get('_managed'):
        return PROVIDERS[public['kind']](public)
    with db() as c:
        row=c.execute('select * from connections where key=?',(key,)).fetchone()
    if not row:
        raise SyncError('A saved connection was removed. Refresh and try again.')
    profile=json.loads(row['public_json'])
    if profile!={k:v for k,v in public.items() if k!='_managed'}:
        raise SyncError('This connection changed. Refresh and try again.')
    if profile.get('auth')=='delegated':
        from .microsoft import DelegatedGraph
        return DelegatedGraph(profile)
    if profile['kind']=='caldav':
        connections.verify_caldav_host(profile['url'])
    secrets=connections.open_secret(db_path(),profile,row['sealed'])
    return PROVIDERS[profile['kind']]({**profile,'_credentials':secrets})

def in_pair(c,key):
    return bool(c.execute('select 1 from pairs where a=? or b=?',(key,key)).fetchone())

def has_secrets(c):
    return c.execute('select 1 from connections where length(sealed)>0 union all select 1 from microsoft_accounts limit 1').fetchone() is not None

def save_connection(kind,form,existing_key=None):
    with exclusive(),db() as c:
        configured=configuration(c)
        if existing_key is not None:
            old=c.execute('select * from connections where key=?',(existing_key,)).fetchone()
            if not old:
                raise SyncError('Only dashboard-managed connections can be edited here.')
            before=json.loads(old['public_json'])
            if before.get('auth')=='delegated':
                raise SyncError('Reconnect Microsoft through the sign-in flow to update credentials.')
            if before['kind']!=kind:
                raise SyncError('The provider cannot be changed on an existing connection.')
            key=existing_key
        else:
            key=connections.bounded(form,'key',40)
            if not connections.KEY_RE.fullmatch(key):
                raise SyncError('Use a connection key starting with a lowercase letter and containing only lowercase letters, numbers, hyphens, or underscores.')
            if key in configured:
                raise SyncError('A connection already uses that key.')
            old=None
        public=connections.public_profile(kind,form)
        signature=identity(public)
        if any(other_key!=key and signature==identity(item) for other_key,item in configured.items()):
            raise SyncError('This calendar already has a connection.')
        if old and in_pair(c,key) and identity(before)!=signature:
            raise SyncError('This connection is in a pair. Add a new connection instead of changing its calendar.')
        supplied=all(form.get(name,'').strip() for name,*_ in connections.SECRETS[kind])
        previous=connections.open_secret(db_path(),before,old['sealed']) if old and not supplied else None
        private=connections.submitted_secrets(kind,form,previous=previous)
        first=not has_secrets(c)
        token=connections.seal(db_path(),public,private,create=first)
        c.execute('insert into connections values(?,?,?) on conflict(key) do update set public_json=excluded.public_json,sealed=excluded.sealed',
                  (key,serialize(public),token))
        return key

def remove_connection(key):
    with exclusive(),db() as c:
        if in_pair(c,key):
            raise SyncError('This connection is in a pair. It cannot be removed.')
        if not c.execute('delete from connections where key=?',(key,)).rowcount:
            raise SyncError('Only dashboard-managed connections can be removed here.')

def db_path():
    return Path(os.getenv('SYNC_DB','/data/calendar-sync.sqlite3'))

@contextmanager
def db():
    path=db_path()
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    fd=os.open(path,os.O_CREAT|os.O_RDWR,0o600)
    os.close(fd)
    c=sqlite3.connect(path,timeout=10)
    c.row_factory=sqlite3.Row
    try:
        c.executescript(SCHEMA)
        with c:
            yield c
    finally:
        c.close()

@contextmanager
def exclusive():
    p=db_path(); p.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    fd=os.open(str(p)+'.lock',os.O_CREAT|os.O_RDWR,0o600)
    try:
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncError('Another sync or preview is running. Try again after it finishes.') from None
        yield
    finally:
        os.close(fd)

def create_pair(a,b,config):
    if a not in config or b not in config or a==b:
        raise SyncError('Select two different configured calendars.')
    aa,bb=identity(config[a]),identity(config[b])
    if aa==bb:
        raise SyncError('The two selections refer to the same calendar.')
    with exclusive(),db() as c:
        if c.execute('select 1 from pairs where a in (?,?) or b in (?,?) or a_identity in (?,?) or b_identity in (?,?)',
                     (a,b,a,b,aa,bb,aa,bb)).fetchone():
            raise SyncError('A calendar may belong to only one pair to prevent sync loops.')
        return c.execute('insert into pairs(a,b,a_identity,b_identity) values(?,?,?,?)',(a,b,aa,bb)).lastrowid

def get_pair(c,p):
    x=c.execute('select * from pairs where id=?',(p,)).fetchone()
    if not x:
        raise SyncError('Calendar pair not found.')
    return x

def clients(pair,config):
    a,b=pair['a'],pair['b']
    if a not in config or b not in config or identity(config[a])!=pair['a_identity'] or identity(config[b])!=pair['b_identity']:
        raise SyncError('A connection now points to a different calendar. No sync performed.')
    return {k:provider_for(name,config[name]) for k,name in (('a',a),('b',b))}

def range_now():
    now=datetime.now(UTC).replace(hour=0,minute=0,second=0,microsecond=0)
    def days(key,default,minimum,maximum):
        try: return max(minimum,min(maximum,int(os.getenv(key,default))))
        except ValueError: raise SyncError(f'{key} must be a whole number.') from None
    return now-timedelta(days=days('SYNC_PAST_DAYS','7',0,90)),now+timedelta(days=days('SYNC_FUTURE_DAYS','90',1,365)+1)

def valid(event):
    return event is not None and event.value is not None

def sig(event):
    return digest(event.value)

def coarse(event):
    return digest({**event.value,'title':event.value['title'].casefold(),'location':''})

def other(side):
    return 'b' if side=='a' else 'a'

def plan(c,p,remote,*,allow_new_links=True):
    start,end=range_now()
    snapshots={side:api.snapshot(start,end) for side,api in remote.items()}
    links=list(c.execute('select * from links where pair=? order by a',(p,)))
    pend={(i['side'],i['source']):i['marker'] for i in c.execute(
        'select * from pending where pair=?',(p,))}
    markers={side:{} for side in 'ab'}
    for side,events in snapshots.items():
        for e in events.values():
            if e.marker:
                if e.marker in markers[side]:
                    raise SyncError('A provider returned duplicate sync identifiers. No changes applied.')
                markers[side][e.marker]=e
    known={s:{item[s] for item in links} for s in 'ab'}
    recovered={'a':set(),'b':set()}
    ops=[]; held=[]

    def hold(reason,event=None):
        held.append({'reason':reason,'title':event.value['title'] if valid(event) else ''})

    for item in links:
        a,b=[snapshots[s].get(item[s]) for s in 'ab']
        if a is None and b is None:
            continue
        if not valid(a) or not valid(b):
            hold('A linked copy is outside the window, unavailable, deleted, or no longer eligible. Neither calendar was changed.',a if valid(a) else b)
            continue
        changed_a,changed_b=sig(a)!=item['a_sig'],sig(b)!=item['b_sig']
        if not changed_a and not changed_b:
            continue
        if a.value==b.value:
            ops.append(('record','a',a,b,None))
        elif changed_a and changed_b:
            hold('Both calendars changed this appointment. Edit one side to match the other, then preview again.',a)
        elif changed_a:
            ops.append(('update','a',a,b,None))
        else:
            ops.append(('update','b',b,a,None))

    for (s,key),marker in pend.items():
        dest=other(s)
        copy=markers[dest].get(marker)
        if copy:
            recovered[dest].add(copy.id)
            recovered[s].add(key)
            src=snapshots[s].get(key)
            if valid(src) and valid(copy) and src.value==copy.value and copy.id not in known[dest]:
                ops.append(('record',s,src,copy,marker))
                known[s].add(key);known[dest].add(copy.id)
            else:
                hold('A previously started copy needs review before retrying.',src)

    # Manually reviewed initial links can adopt exact, unambiguous twins without
    # rewriting either event. Unattended runs never adopt previously unrelated twins.
    if allow_new_links:
        candidates={'a':{},'b':{}}
        for side in 'ab':
            for e in snapshots[side].values():
                if valid(e):
                    candidates[side].setdefault(coarse(e),[]).append(e)
        for key, first in candidates['a'].items():
            second=candidates['b'].get(key,[])
            if len(first)!=1 or len(second)!=1:
                continue
            a,b=first[0],second[0]
            if (a.value!=b.value or a.marker or b.marker
                    or a.id in known['a'] or b.id in known['b']
                    or a.id in recovered['a'] or b.id in recovered['b']
                    or ('a',a.id) in pend or ('b',b.id) in pend):
                continue
            ops.append(('record','a',a,b,None))
            known['a'].add(a.id);known['b'].add(b.id)

    for s in 'ab':
        dest=other(s)
        lookalikes={coarse(e) for e in snapshots[dest].values() if valid(e)}
        for e in sorted(snapshots[s].values(),key=lambda x:x.id):
            if not valid(e) or e.id in known[s] or e.id in recovered[s]:
                continue
            if e.marker:
                hold('Existing bridge copy has no matching link in this database. Review manually.',e)
                continue
            if coarse(e) in lookalikes:
                hold('A similar appointment already exists on the other calendar. No duplicate created.',e)
                continue
            marker=pend.get((s,e.id))
            if marker and dest in remote and getattr(remote[dest],'ambiguous_create_hold',False):
                hold('A prior Outlook create could not be verified. Check the original calendar and logs before retrying.',e)
                continue
            ops.append(('create',s,e,None,marker))
    ops.sort(key=lambda x:(x[0],x[1],x[2].id))
    excluded=sum(not valid(e) for v in snapshots.values() for e in v.values())
    return ops,held,excluded

def fingerprint(ops):
    return digest([(kind,side,x.id,x.version,x.value,
                    y.id if y else None,y.version if y else None,y.value if y else None,marker)
                   for kind,side,x,y,marker in ops])

def summary(ops,held,excluded):
    return {'fingerprint':fingerprint(ops),'total':len(ops),'writes':sum(k in ('create','update') for k,*_ in ops),
            'entries':[{'op':k,'side':s,'title':a.value['title'],'start':a.value['start']} for k,s,a,b,m in ops[:100]],
            'held':held[:35],'held_count':len(held),'excluded':excluded}

def status(c,p,msg):
    c.execute('update pairs set last_run=?,status=? where id=?',(datetime.now(UTC).isoformat(timespec='seconds'),msg[:350],p))
    c.commit()

def save_link(c,p,s,x,y):
    a,b=(x,y) if s=='a' else (y,x)
    c.execute('insert into links values(?,?,?,?,?) on conflict(pair,a) do update set b=excluded.b,a_sig=excluded.a_sig,b_sig=excluded.b_sig',
              (p,a.id,b.id,sig(a),sig(b)))
    c.execute('delete from pending where pair=? and side=? and source=?',(p,s,x.id))
    c.commit()

def run(pair_id,*,apply=False,expected=None,auto=False):
    with exclusive(),db() as c:
        pair=get_pair(c,pair_id)
        if auto and not pair['auto']:
            return None
        try:
            remote=clients(pair,configuration())
            ops,held,excluded=plan(c,pair_id,remote,allow_new_links=not auto)
            info=summary(ops,held,excluded)
            if not apply:
                return info
            if not auto and info['fingerprint']!=expected:
                raise SyncError('The plan changed since your preview. Review a new preview before syncing.')
            if apply and info['writes']>(25 if auto else 100):
                raise SyncError('Write limit exceeded. Reduce the sync window or prepare the calendars before applying.')
            done=0
            for k,s,x,y,m in ops:
                src,dest=remote[s],remote[other(s)]
                require_same(x,src.get(x.id))
                if k=='create':
                    marker=m or uuid4().hex
                    if not m:
                        c.execute('insert into pending values(?,?,?,?)',(pair_id,s,x.id,marker))
                        c.commit() # persist before doing a network write
                    key=dest.create(x.value,marker)
                    result=dest.get(key)
                elif k=='update':
                    dest.update(y,x.value)
                    result=dest.get(y.id)
                else:
                    result=dest.get(y.id)
                    require_same(y,result)
                if not valid(result) or result.value!=x.value:
                    raise SyncError('Provider did not confirm the expected appointment after the operation. Review both calendars.')
                save_link(c,pair_id,s,x,result)
                done+=1
            if not auto:
                c.execute('update pairs set armed=1 where id=?',(pair_id,))
            status(c,pair_id,f'{done} applied; {len(held)} held for review; {excluded} excluded.')
            return {**info,'applied':done}
        except SyncError as e:
            if apply:
                status(c,pair_id,str(e))
            raise
