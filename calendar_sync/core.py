"""Conservative two-way plan/apply engine with durable per-pair identity mapping."""
import fcntl
import hashlib
import json
import os
import re
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import datetime,timedelta,timezone
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4

from .providers import PROVIDERS, SyncError, require_same
from . import connections, history
from .bci import BCI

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

MODES={'both':'Two-way: first ↔ second','a_to_b':'One-way: first → second','b_to_a':'One-way: second → first'}
COPY_MODES={'details':'Title and location','busy':'Busy-only'}
RULE_COLUMNS={
    'pairs':{'sync_mode':"text not null default 'both'",'title_prefix':"text not null default ''",'title_suffix':"text not null default ''",
             'a_copy_policy':"text not null default 'details'",'b_copy_policy':"text not null default 'details'",
             'c':"text not null default ''",'c_identity':"text not null default ''",
             'c_copy_policy':"text not null default 'details'",
             'origin_affixes':"text not null default '{}'",
             'bci_all_sources':"integer not null default 0",
             'bci_outlook_deletes':"integer not null default 0",
             'outlook_mirrors':"integer not null default 0",
             'd':"text not null default ''",'d_identity':"text not null default ''",
             'd_delete':"integer not null default 0",'archived':"integer not null default 0"},
    'bci_links':{'b_time':"text not null default ''",
                 'b_detailed':"integer not null default 0",
                 'b_crew_sig':"text not null default ''",
                 'd_id':"text",'d_sig':"text not null default ''",'d_time':"text not null default ''",
                 'd_versions':"text not null default '{}'"},
    'links':{'decorated_side':"text not null default ''",'title_prefix':"text not null default ''",'title_suffix':"text not null default ''",
             'copy_side':"text not null default ''",'busy_only':'integer not null default 0'},
    'pending':{'title_prefix':"text not null default ''",'title_suffix':"text not null default ''",'busy_only':'integer not null default 0'},
}

def migrate_rules(c):
    def existing(t):
        return {x['name'] for x in c.execute(f'pragma table_info({t})')}
    if not any(set(fields)-existing(t) for t,fields in RULE_COLUMNS.items()):
        return
    c.execute('begin immediate')
    with c:
        for t,fields in RULE_COLUMNS.items():
            present=existing(t)
            for name,definition in fields.items():
                if name not in present:
                    c.execute(f'alter table {t} add column {name} {definition}')

def rules_from_form(form):
    mode=form.get('sync_mode','both')
    if mode not in MODES:
        raise SyncError('Choose a sync direction.')
    p,s=normalize_affixes(*(form.get(k,'') for k in ('title_prefix','title_suffix')))
    privacy=tuple(form.get(k,'details') for k in ('a_copy_policy','b_copy_policy'))
    if any(x not in COPY_MODES for x in privacy):
        raise SyncError('Choose how much information to copy in each direction.')
    return (mode,p,s,*privacy)

def normalize_affixes(pre, suffix):
    if any(len(x)>60 or connections.CONTROL.search(x) for x in (pre,suffix)):
        raise SyncError('Each title prefix or suffix must be at most 60 characters, without line breaks.')
    return (pre.lstrip() if pre.strip() else '',suffix.rstrip() if suffix.strip() else '')

def origin_affixes(form, sides, previous='{}'):
    overrides=json.loads(previous)
    for side in sides:
        fields=(side+'_title_prefix',side+'_title_suffix')
        if any(field in form for field in fields):
            overrides[side]=normalize_affixes(*(form.get(field,'') for field in fields))
    return serialize(overrides)

def source_affixes(row):
    fallback=(row['title_prefix'],row['title_suffix'])
    overrides=json.loads(row['origin_affixes'])
    return {side:tuple(overrides.get(side,fallback)) for side in 'abcd'}

def pair_rules(pair):
    return (pair['sync_mode'],pair['title_prefix'],pair['title_suffix'],pair['a_copy_policy'],pair['b_copy_policy'])

def outlook_mirror_setting(form,existing=0):
    value=form.get('outlook_mirrors',str(existing))
    if value not in ('0','1'):
        raise SyncError('Choose whether to copy Outlook meetings and recurring events.')
    return int(value)


def configure_pair(p,form):
    rule=rules_from_form(form)
    with exclusive(),db() as c:
        row=get_pair(c,p)
        if row['archived']:
            raise SyncError('This sync was retired when its calendar joined a group.')
        affixes=origin_affixes(form,'abcd' if row['d'] else 'abc' if row['c'] else 'ab',row['origin_affixes'])
        # The new form edits sources individually. Preserve the old fallback
        # for a third calendar added later, and for older clients.
        if (any(side+'_title_prefix' in form or side+'_title_suffix' in form for side in 'abc')
                or ('bci_all_sources' in form and 'title_prefix' not in form and 'title_suffix' not in form)):
            rule=(rule[0],row['title_prefix'],row['title_suffix'],*rule[3:])
        if row['c']:
            from . import groups
            return groups.configure(c,row,rule,form,affixes)
        mirrors=outlook_mirror_setting(form,row['outlook_mirrors'])
        if pair_rules(row)==rule and affixes==row['origin_affixes'] and mirrors==row['outlook_mirrors']:
            return False
        c.execute("update pairs set sync_mode=?,title_prefix=?,title_suffix=?,a_copy_policy=?,b_copy_policy=?,origin_affixes=?,outlook_mirrors=?,auto=0,armed=0,status=? where id=?",
                  (*rule,affixes,mirrors,'Rules changed. Automatic sync is paused; run a fresh preview.',p))
        return True


def serialize(x):
    return json.dumps(x,sort_keys=True,separators=(',',':'),ensure_ascii=False)

def digest(x):
    return hashlib.sha256(serialize(x).encode()).hexdigest()

def identity(c):
    k=c['kind']
    if k=='bci':
        return digest([k,c['origin'],c['calendar_id']])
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
            if not KEY.fullmatch(key) or not isinstance(c,dict) or c.get('kind') not in (*PROVIDERS,'bci'):
                raise ValueError
            if any(str(field).startswith('_') for field in c):
                raise ValueError
            fp=identity(c)
            if fp in ids:
                raise SyncError('Two connection names point to the same calendar.')
            ids.add(fp)
            fields={'outlook':('tenant_id','mailbox','calendar_id','client_id','secret_env'),
                    'google':('calendar_id','client_id','secret_env','refresh_token_env'),
                    'caldav':('url','username','password_env'),'bci':('origin','calendar_id','secret_env')}[c['kind']]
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
        return (BCI if public['kind']=='bci' else PROVIDERS[public['kind']])(public)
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
    return (BCI if profile['kind']=='bci' else PROVIDERS[profile['kind']])({**profile,'_credentials':secrets})

def in_pair(c,key):
    return bool(c.execute('select 1 from pairs where a=? or b=? or c=? or d=?',(key,key,key,key)).fetchone())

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
        from . import groups, bci_group
        c.executescript(SCHEMA+history.SCHEMA+groups.SCHEMA+bci_group.SCHEMA)
        migrate_rules(c)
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

def assert_distinct_routes(db, ids, *, excluding=None):
    """Allow a common calendar, not two jobs syncing the same endpoints."""
    for row in db.execute('select * from pairs'):
        if row['id']==excluding or row['archived']:
            continue
        members={row[s+'_identity'] for s in 'abcd' if row[s]}
        if len(members.intersection(ids))>1:
            raise SyncError('Two of these calendars already sync together. Reuse one calendar with a different destination.')


def foreign_copy_ids(db,row,snapshots):
    """Known copies from sibling jobs are never originals in this job."""
    by_identity={row[s+'_identity']:s for s in snapshots}
    seen={s:set() for s in snapshots}
    marks={s:set() for s in snapshots}
    if not by_identity:
        return seen
    identities=tuple(by_identity)
    placeholders=','.join('?' for _ in identities)
    terms=' or '.join(f'{s}_identity in ({placeholders})' for s in 'abcd')
    for job in db.execute(f'select * from pairs where id!=? and ({terms})',
                          (row['id'],*(identities*4))).fetchall():
        for slot in 'abcd':
            if not job[slot] or job[slot+'_identity'] not in by_identity:
                continue
            side=by_identity[job[slot+'_identity']]
            p=job['id']
            if slot in 'ab':
                for link in db.execute('select * from links where pair=?',(p,)):
                    owner=link['copy_side'] or link['decorated_side']
                    if not owner or owner==slot:
                        seen[side].add(link[slot])
                marks[side].update(r['marker'] for r in db.execute(
                    'select marker from pending where pair=? and side=?',(p,other(slot))))
            seen[side].update(r['event_id'] for r in db.execute(
                'select event_id from group_members where pair=? and side=? and origin_side!=side '
                'union select event_id from group_parked where pair=? and side=?',(p,slot,p,slot)))
            marks[side].update(r['marker'] for r in db.execute(
                'select marker from group_pending where pair=? and side=? '
                'union select marker from bci_pending where pair=? and dest=?',(p,slot,p,slot)))
            seen[side].update(r[0] for r in db.execute(
                f'select {slot}_id from bci_links where pair=? and origin!=? and {slot}_id is not null',(p,slot)))
    for s,events in snapshots.items():
        seen[s].update(e.id for e in events.values() if e.marker and e.marker in marks[s])
    return seen


def create_pair(a,b,config,form=None,*,third=''):
    form=form or {}
    rule=rules_from_form(form)
    names=[a,b]+([third] if third else [])
    if len(set(names))!=len(names) or any(n not in config for n in names):
        raise SyncError('Select different configured calendars for each slot.')
    kinds=[config[n]['kind'] for n in names]
    full=0
    if 'bci' in kinds:
        if len(kinds)!=3 or kinds[0]!='outlook' or kinds[2]!='bci' or kinds[1]=='bci':
            raise SyncError('For BCI Ops, choose Outlook dispatch first, visibility calendar second, and BCI Ops third.')
        from . import bci_group
        full=bci_group.validate(rule,form)
    ids=[identity(config[n]) for n in names]
    if len(set(ids))!=len(ids):
        raise SyncError('Selections refer to the same calendar.')
    from . import groups
    policy=groups.validate_rules(rule,form) if third else 'details'
    with exclusive(),db() as c:
        assert_distinct_routes(c,ids)
        return c.execute('insert into pairs(a,b,a_identity,b_identity,sync_mode,title_prefix,title_suffix,a_copy_policy,b_copy_policy,c,c_identity,c_copy_policy,origin_affixes,bci_all_sources,outlook_mirrors) '
                         'values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(a,b,*ids[:2],*rule,third,ids[2] if third else '',policy,
                           origin_affixes(form,'abc' if third else 'ab'),full,outlook_mirror_setting(form))).lastrowid

def get_pair(c,p):
    x=c.execute('select * from pairs where id=?',(p,)).fetchone()
    if not x:
        raise SyncError('Calendar pair not found.')
    return x

def clients(pair,config):
    members={s:pair[s] for s in 'abcd' if pair[s]}
    if any(n not in config or identity(config[n])!=pair[s+'_identity'] for s,n in members.items()):
        raise SyncError('A connection now points to a different calendar. No sync performed.')
    remote={s:provider_for(n,config[n]) for s,n in members.items()}
    for s,n in members.items():
        if config[n]['kind']=='outlook':
            remote[s].mirror_events=bool(pair['outlook_mirrors'])
    if pair['bci_all_sources'] and 'c' in remote and config[pair['c']]['kind']=='bci':
        remote['c'].enable_expanded_scope()
    return remote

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

def coarse_value(value):
    return digest({**value,'title':value['title'].casefold(),'location':''})

def coarse(event):
    return coarse_value(event.value)

def other(side):
    return 'b' if side=='a' else 'a'

def decorate(value,pre,post):
    return {**value,'title':(pre+value['title']+post).strip()}

def busy_value(value,pre,post):
    return decorate({**value,'title':'Busy','location':''},pre,post)

def undecorate(value,pre,post):
    title=value['title']
    if not pre and not post:
        return value
    if title==(pre+post).strip():
        return {**value,'title':''}
    if not title.startswith(pre) or not title.endswith(post) or len(title)<len(pre)+len(post):
        return None
    stripped=title[len(pre):len(title)-len(post) if post else len(title)].strip()
    return {**value,'title':stripped}

class Operation(NamedTuple):
    kind: str
    side: str
    source: object
    target: object
    marker: str | None
    payload: dict
    stamp: tuple = ('','','')  # decorated side, initial prefix, initial suffix
    copy_side: str = ''       # proven bridge-created destination
    busy_only: bool = False

def plan(c,p,remote,*,allow_new_links=True):
    row=get_pair(c,p)
    direction,_,_,privacy_a,privacy_b=pair_rules(row)
    affixes=source_affixes(row)
    enabled={'a','b'} if direction=='both' else {'a'} if direction=='a_to_b' else {'b'}
    busy_sources={k for k,v in zip('ab',(privacy_a,privacy_b)) if v=='busy'}&enabled
    start,end=range_now()
    snapshots={side:api.snapshot(start,end) for side,api in remote.items()}
    foreign=foreign_copy_ids(c,row,snapshots)
    links=list(c.execute('select * from links where pair=? order by a',(p,)))
    pend={(i['side'],i['source']):i for i in c.execute('select * from pending where pair=?',(p,))}
    markers={side:{} for side in 'ab'}
    for side,events in snapshots.items():
        for e in events.values():
            if e.marker and e.id not in foreign[side]:
                if e.marker in markers[side]:
                    raise SyncError('A provider returned duplicate sync identifiers. No changes applied.')
                markers[side][e.marker]=e
    known={s:{item[s] for item in links}|foreign[s] for s in 'ab'}
    recovered={'a':set(),'b':set()}
    ops=[]; held=[]; skipped=Counter(); skipped_examples=[]
    exclusions=Counter(e.skip_reason or 'Unsupported event or missing information'
                       for s,events in snapshots.items() for e in events.values() if not valid(e) and e.id not in foreign[s])
    exclusions.update('Copy managed by another sync' for s,events in snapshots.items()
                      for e in events.values() if e.id in foreign[s])

    def history_title(event,mask=False,origin=None):
        stamps={affixes[key] for key in (busy_sources or enabled)}
        safe_stamp=affixes[origin] if origin else next(iter(stamps)) if len(stamps)==1 else ('','')
        if not valid(event):
            return ''
        if mask or busy_sources:
            return busy_value(event.value,*safe_stamp)['title']
        return event.value['title']

    def hold(reason,event=None,mask=False,origin=None):
        held.append({'reason':reason,'title':event.value['title'] if valid(event) else '',
                     'history_title':history_title(event,mask,origin)})

    def skip(reason,event,mask=False,origin=None):
        skipped[reason]+=1
        if len(skipped_examples)<35:
            skipped_examples.append((reason,history_title(event,mask,origin)))

    for item in links:
        a,b=[snapshots[s].get(item[s]) for s in 'ab']
        if a is None and b is None:
            continue
        if not valid(a) or not valid(b):
            hold('A linked copy is outside the window, unavailable, deleted, or no longer eligible. Neither calendar was changed.',a if valid(a) else b,mask=bool(item['busy_only']))
            continue
        changed={s:sig(e)!=item[s+'_sig'] for s,e in (('a',a),('b',b))}
        changed_a,changed_b=changed['a'],changed['b']
        stamp=(item['decorated_side'],item['title_prefix'],item['title_suffix'])
        marked=[s for s,e in (('a',a),('b',b)) if e.marker]
        copy_side=item['copy_side'] or stamp[0] or (marked[0] if len(marked)==1 else '')
        mirrors=[s for s,e in (('a',a),('b',b)) if e.mirror_only]
        if mirrors and (len(mirrors)!=1 or copy_side!=other(mirrors[0]) or changed[copy_side]):
            hold('Original meetings and recurring events are copy-only. Edited copies do not sync back.',a)
            continue
        busy_link=bool(item['busy_only'])
        # A private placeholder is always derived from its original, never a source.
        if busy_link or (copy_side and other(copy_side) in busy_sources):
            if not copy_side:
                hold('The Busy-only copy could not be identified. No calendar was changed.',a,mask=True)
                continue
            origin=other(copy_side)
            src,copy=(a,b) if origin=='a' else (b,a)
            if origin not in enabled:
                if changed_a or changed_b:
                    hold('This Busy-only placeholder cannot send edits back to the original.',copy,mask=True)
                continue
            if src.blocks_time is False:
                hold('The source is marked Free. Its existing copy was not changed or removed.',src,mask=True,origin=origin)
                continue
            pp,ss=stamp[1:] if busy_link else affixes[origin]
            desired=busy_value(src.value,pp,ss)
            next_stamp=(copy_side if pp or ss else '',pp,ss)
            if copy.value==desired and copy.blocks_time is True:
                if changed_a or changed_b or not busy_link:
                    ops.append(Operation('record',origin,src,copy,None,copy.value,next_stamp,copy_side,True))
            elif changed[copy_side] or (busy_link and copy.blocks_time is not True):
                hold('The destination was edited. Restore the expected Busy-only copy before syncing again.',copy,mask=True,origin=origin)
            elif changed[origin] or not busy_link:
                ops.append(Operation('update' if busy_link else 'mask',origin,src,copy,None,desired,next_stamp,copy_side,True))
            continue
        # Older manually linked appointments have no reliable original/copy side;
        # do not overwrite either side or continue disclosing details under a new privacy rule.
        if busy_sources and not copy_side:
            hold('This rule would mask an appointment that could be an original. No calendar was changed.',a)
            continue
        if not changed_a and not changed_b:
            continue
        va=undecorate(a.value,*stamp[1:]) if stamp[0]=='a' else a.value
        vb=undecorate(b.value,*stamp[1:]) if stamp[0]=='b' else b.value
        if va is None or vb is None:
            hold('The text added to the copied title was removed. Restore it before syncing edits to this event.',a if va is None else b)
        elif va==vb:
            ops.append(Operation('record','a',a,b,None,b.value,stamp,copy_side))
        elif changed_a and changed_b:
            hold('Both calendars changed this appointment. Edit one side to match the other, then preview again.',a)
        else:
            src,dest,v,side=(a,b,va,'a') if changed_a else (b,a,vb,'b')
            if side not in enabled:
                hold('The destination copy was edited. One-way sync will not send that edit back.',src)
                continue
            if side==copy_side and side in busy_sources:
                hold('The Busy-only direction does not send edits from a copy into its original.',src)
                continue
            payload=decorate(v,*stamp[1:]) if stamp[0]==other(side) else v
            ops.append(Operation('update',side,src,dest,None,payload,stamp,copy_side))

    for (s,key),journal in pend.items():
        dest=other(s)
        marker=journal['marker']
        oldpre,oldpost=journal['title_prefix'],journal['title_suffix']
        oldbusy=bool(journal['busy_only'])
        copy=markers[dest].get(marker)
        if copy:
            recovered[dest].add(copy.id)
            recovered[s].add(key)
            src=snapshots[s].get(key)
            if (valid(src) and valid(copy) and (busy_value if oldbusy else decorate)(src.value,oldpre,oldpost)==copy.value
                    and (not oldbusy or copy.blocks_time is True) and copy.id not in known[dest] and key not in known[s]):
                ops.append(Operation('record',s,src,copy,marker,copy.value,(dest if oldpre or oldpost else '',oldpre,oldpost),dest,oldbusy))
                known[s].add(key);known[dest].add(copy.id)
            else:
                hold('A previously started copy needs review before retrying.',src,mask=oldbusy)

    # Exact, unambiguous matches may be linked during a manual run. Linking
    # never renames an existing event or adds a decoration.
    if allow_new_links and not busy_sources:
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
            if (a.value!=b.value or a.marker or b.marker or a.mirror_only or b.mirror_only
                    or a.id in known['a'] or b.id in known['b']
                    or a.id in recovered['a'] or b.id in recovered['b']
                    or ('a',a.id) in pend or ('b',b.id) in pend):
                continue
            ops.append(Operation('record','a',a,b,None,b.value))
            known['a'].add(a.id);known['b'].add(b.id)

    for side in sorted(set('ab')-enabled):
        for e in snapshots[side].values():
            if valid(e) and e.id not in known[side] and e.id not in recovered[side] and not e.marker:
                skip('Sync direction does not include this calendar as a source',e)

    for side in sorted(enabled):
        dest=other(side)
        lookalikes={coarse(e) for e in snapshots[dest].values() if valid(e)}
        reverse_busy={coarse_value(busy_value(e.value,*affixes[dest])) for e in snapshots[dest].values()
                      if valid(e) and e.blocks_time is not False} if dest in busy_sources else set()
        for e in sorted(snapshots[side].values(),key=lambda x:x.id):
            if not valid(e) or e.id in known[side] or e.id in recovered[side]:
                continue
            if e.marker:
                hold('Existing bridge copy has no matching link in this database. Review manually.',e)
                continue
            j=pend.get((side,e.id))
            busy=bool(j['busy_only']) if j else side in busy_sources
            if j and not busy and side in busy_sources:
                hold('A previous detailed copy was not confirmed. Review it before retrying under Busy-only.',e,mask=True,origin=side)
                continue
            if busy and e.blocks_time is False:
                skip('Free events do not create Busy-only blocks',e,mask=True,origin=side)
                continue
            pp,ss=(j['title_prefix'],j['title_suffix']) if j else affixes[side]
            target=(busy_value if busy else decorate)(e.value,pp,ss)
            stripped=(undecorate(e.value,*stamp) for stamp in {affixes[dest],(pp,ss)})
            if (coarse(e) in lookalikes or coarse(e) in reverse_busy or coarse_value(target) in lookalikes
                    or any(bare is not None and coarse_value(bare) in lookalikes for bare in stripped)):
                hold('A similar appointment already exists on the other calendar. No duplicate created.',e)
                continue
            marker=j['marker'] if j else None
            if marker and getattr(remote[dest],'ambiguous_create_hold',False):
                hold('A prior Outlook create could not be verified. Check the original calendar and logs before retrying.',e)
                continue
            ops.append(Operation('create',side,e,None,marker,target,(dest if pp or ss else '',pp,ss),dest,busy))
    ops.sort(key=lambda x:(x.kind,x.side,x.source.id))
    return ops,held,exclusions,skipped,skipped_examples

def fingerprint(ops,rules):
    return digest([rules,[(op.kind,op.side,op.source.id,op.source.version,op.source.value,
                          op.target.id if op.target else None,op.target.version if op.target else None,
                          op.target.value if op.target else None,op.marker,op.payload,op.stamp,op.copy_side,op.busy_only,
                          op.source.blocks_time,op.target.blocks_time if op.target else None,
                          op.source.mirror_only,op.target.mirror_only if op.target else None) for op in ops]])

WRITE_KINDS=frozenset(('create','update','mask','delete'))

def write_limit(auto=False):
    key,default,ceiling=('SYNC_AUTO_WRITE_LIMIT',200,200) if auto else ('SYNC_MANUAL_WRITE_LIMIT',200,500)
    try:
        limit=int(os.getenv(key,str(default)))
    except ValueError:
        limit=0
    if not 1<=limit<=ceiling:
        raise SyncError(f'{key} must be a whole number from 1 to {ceiling}.')
    return limit

def require_write_limit(ops,auto):
    count=sum(op.kind in WRITE_KINDS for op in ops)
    limit=write_limit(auto)
    if count>limit:
        mode='Automatic' if auto else 'Manual'
        raise SyncError(f'{mode} write limit exceeded: {count} planned, {limit} allowed. Shorten the sync window and preview again.')
    if auto and sum(op.kind=='delete' for op in ops)>25:
        raise SyncError('Automatic deletion limit exceeded: more than 25 deletes. Review a manual preview instead.')

def visible_operations(ops,limit):
    # Put all calendar writes ahead of bookkeeping so a permitted batch never
    # exceeds the number of calendar writes that can be seen before apply.
    visible=[o for o in ops if o.kind in WRITE_KINDS][:limit]
    visible.extend(o for o in ops if o.kind in ('record','recover'))
    return visible[:limit]

def summary(ops,held,excluded,rules):
    limit=write_limit()
    visible=visible_operations(ops,limit)
    return {'fingerprint':fingerprint(ops,rules),'total':len(ops),'writes':sum(r.kind in WRITE_KINDS for r in ops),
            'write_limit':limit, 'preview_count':len(ops),
            'entries':[{'op':r.kind,'side':r.side,'title':r.payload['title'],'start':r.payload['start']} for r in visible],
            'held':[{k:v for k,v in x.items() if k!='history_title'} for x in held[:35]],
            'held_count':len(held),'excluded':excluded}

def status(c,p,msg):
    c.execute('update pairs set last_run=?,status=? where id=?',(datetime.now(UTC).isoformat(timespec='seconds'),msg[:350],p))
    c.commit()

def save_link(c,p,s,x,y,stamp,copy_side,busy_only):
    a,b=(x,y) if s=='a' else (y,x)
    c.execute('insert into links(pair,a,b,a_sig,b_sig,decorated_side,title_prefix,title_suffix,copy_side,busy_only) values(?,?,?,?,?,?,?,?,?,?) '
              'on conflict(pair,a) do update set b=excluded.b,a_sig=excluded.a_sig,b_sig=excluded.b_sig,'
              'decorated_side=excluded.decorated_side,title_prefix=excluded.title_prefix,title_suffix=excluded.title_suffix,copy_side=excluded.copy_side,busy_only=excluded.busy_only',
              (p,a.id,b.id,sig(a),sig(b),*stamp,copy_side,int(busy_only)))
    c.execute('delete from pending where pair=? and side=? and source=?',(p,s,x.id))
    c.commit()

def relink_bci_pair(pair_id,key):
    from . import bci_group
    with exclusive(),db() as c:
        row=get_pair(c,pair_id)
        config=configuration()
        if not row['c'] or config.get(row['c'],{}).get('kind')!='bci':
            raise SyncError('Held appointment links are reviewed only in a BCI calendar group.')
        if not bci_group.check_layout({s:config.get(row[s],{}) for s in 'abc'}):
            raise SyncError('The BCI calendar group no longer has its required connections.')
        bci_group.relink(c,row,clients(row,config),key)


def adopt_bci_originals(pair_id,keys):
    from . import bci_group
    with exclusive(),db() as c:
        row=get_pair(c,pair_id)
        config=configuration()
        if (not row['bci_all_sources'] or config.get(row['b'],{}).get('kind')!='outlook'
                or not bci_group.check_layout({s:config.get(row[s],{}) for s in 'abc'})):
            raise SyncError('This review requires a three-source BCI group with an Outlook second calendar.')
        return bci_group.adopt_originals(c,row,clients(row,config),keys)


def run(pair_id,*,apply=False,expected=None,auto=False,bci_choices=None,bci_deletes=()):
    with exclusive(),db() as c:
        pair=get_pair(c,pair_id)
        if pair['archived']:
            if auto:
                return None
            raise SyncError('This sync was retired when its calendar joined a group.')
        if auto and not pair['auto']:
            return None
        if pair['c']:
            config=configuration()
            if config.get(pair['c'],{}).get('kind')=='bci':
                from . import bci_group
                if not bci_group.check_layout({s:config.get(pair[s],{}) for s in 'abc' if pair[s] in config}):
                    raise SyncError('The BCI calendar group no longer has its required dispatch and visibility calendars.')
                return bci_group.run(c,pair,clients(pair,config),apply=apply,expected=expected,auto=auto,
                                     choices=bci_choices,delete_review=bci_deletes)
            from . import groups
            return groups.run(c,pair,apply=apply,expected=expected,auto=auto)
        run_id=history.begin(c,pair_id,pair['sync_mode'],auto) if apply else None
        try:
            remote=clients(pair,configuration())
            ops,held,exclusions,skipped,skipped_examples=plan(c,pair_id,remote,allow_new_links=not auto)
            excluded=sum(exclusions.values())
            info=summary(ops,held,excluded,(*pair_rules(pair),pair['origin_affixes'],pair['outlook_mirrors']))
            if not apply:
                return info
            history.planned(c,run_id,ops,held,exclusions,skipped,skipped_examples)
            if not auto and info['fingerprint']!=expected:
                raise SyncError('The plan changed since your preview. Review a new preview before syncing.')
            require_write_limit(ops,auto)
            done=0
            for k,s,x,y,m,payload,stamp,copy_side,busy_only in ops:
                src,dest=remote[s],remote[other(s)]
                require_same(x,src.get(x.id))
                if k=='create':
                    marker=m or uuid4().hex
                    if not m:
                        c.execute('insert into pending(pair,side,source,marker,title_prefix,title_suffix,busy_only) values(?,?,?,?,?,?,?)',
                                  (pair_id,s,x.id,marker,*stamp[1:],int(busy_only)))
                        c.commit() # persist before doing a network write
                    history.attempted(c,run_id)
                    key=dest.create(payload,marker,busy_only=busy_only) if busy_only else dest.create(payload,marker)
                    result=dest.get(key)
                elif k in ('update','mask'):
                    history.attempted(c,run_id)
                    if busy_only:
                        dest.update(y,payload,busy_only=True)
                    else:
                        dest.update(y,payload)
                    result=dest.get(y.id)
                else:
                    result=dest.get(y.id)
                    require_same(y,result)
                if not valid(result) or result.value!=payload or (busy_only and (result if copy_side!=s else x).blocks_time is not True):
                    raise SyncError('Provider did not confirm the expected appointment after the operation. Review both calendars.')
                save_link(c,pair_id,s,x,result,stamp,copy_side,busy_only)
                history.applied(c,run_id,k!='record')
                done+=1
            if not auto:
                c.execute('update pairs set armed=1 where id=?',(pair_id,))
            status(c,pair_id,f'{done} applied; {len(held)} held for review; {excluded+sum(skipped.values())} skipped.')
            history.finish(c,run_id)
            return {**info,'applied':done}
        except Exception as e:
            if run_id is not None:
                status(c,pair_id,history.failure(e))
                history.finish(c,run_id,e)
            raise
