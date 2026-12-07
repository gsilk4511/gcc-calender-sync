"""Dispatch ↔ BCI with a third calendar that receives Busy copies only."""
from collections import Counter, defaultdict
from dataclasses import dataclass
import re
from time import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from . import core as c, history
from .providers import SyncError, dt, require_same

SCHEMA = """
create table if not exists bci_links(
 pair integer not null, origin text not null, original text not null,
 a_id text, b_id text, c_id text,
 a_sig text not null default '', b_sig text not null default '', c_sig text not null default '',
 a_time text not null default '', c_time text not null default '',
 crew_sig text not null default '', title_prefix text not null default '', title_suffix text not null default '',
 closed integer not null default 0,
 primary key(pair,origin,original), unique(pair,a_id), unique(pair,b_id), unique(pair,c_id));
create table if not exists bci_pending(
 pair integer not null, origin text not null, original text not null, dest text not null,
 marker text not null, intent text not null,
 primary key(pair,origin,original,dest), unique(pair,marker));
create table if not exists bci_missing_originals(
 pair integer not null, origin text not null, original text not null,
 evidence text not null, first_seen real not null,
 primary key(pair,origin,original));
"""
MODE = 'BCI Ops ↔ Outlook dispatch, plus Busy-only visibility'
ZONE = ZoneInfo('America/New_York')
SIDES = 'abc'
DELETE_CONFIRM_SECONDS = 60
DELETE_OBSERVATION_TTL = 86400
JOB_NUMBER = re.compile(r'^\d{2}-\d{3,}\s*(?::|·)\s*(?=\S)')


def validate(rule, form, *, existing=0):
    if rule[0] != 'both' or rule[3:] != ('details','details') or form.get('c_copy_policy','details') != 'details':
        raise SyncError('Use two-way sync and Title and location for BCI groups. The separate three-source switch controls the second calendar.')
    setting=form.get('bci_all_sources',str(existing))
    if setting not in ('0','1'):
        raise SyncError('Choose how the second calendar participates.')
    return int(setting)


def check_layout(items):
    kinds=[items.get(s,{}).get('kind') for s in SIDES]
    return kinds[0]=='outlook' and kinds[1] in ('outlook','google','caldav') and kinds[2]=='bci'


def eligible(e):
    if not c.valid(e) or e.value['all_day']:
        return False
    start,end=(dt(e.value[k]).astimezone(ZONE) for k in ('start','end'))
    return start.date()==end.date() and not (start.second or end.second or start.microsecond or end.microsecond)


def without_job_number(value):
    return {**value,'title':JOB_NUMBER.sub('',value['title'],count=1)}

def clock_values(v):
    return {k:v[k] for k in ('start','end','all_day')}


def action_key(key):
    return c.digest(['bci-dispatch',key])


def etag(event):
    if not event:
        return None
    return [event.id,event.value,event.version,event.marker,event.blocks_time,event.crew,event.bci_kind,event.workorder,event.mirror_only]


@dataclass(frozen=True)
class Op:
    kind: str
    side: str
    dest_side: str
    family: tuple
    payload: dict
    source: object = None
    target: object = None
    guards: tuple = ()
    marker: str = ''
    order_id: str = ''
    names: tuple | None = None
    reviewed_absence: str = ''
    prefix: str = ''
    suffix: str = ''
    busy_only: bool = False
    absences: tuple = ()

    def signature(self):
        return (self.kind,self.side,self.dest_side,self.family,self.payload,etag(self.source),etag(self.target),
                [(s,etag(e)) for s,e in self.guards],self.marker,self.order_id,self.names,self.reviewed_absence,
                self.prefix,self.suffix,self.busy_only,self.absences)


def calendar_day(e):
    return dt(e.value['start']).astimezone(ZONE).date()


def comparable_titles(e,affixes):
    value=e.value
    if e.bci_kind=='visit':
        value=without_job_number(value)
    titles=[value['title']]
    for pre,suf in affixes:
        plain=c.undecorate(value,pre,suf)
        if plain:
            titles.append(plain['title'])
    return {t for name in titles if (t:=' '.join(name.split()).casefold()) and t!='busy'}


def title_day_index(events,affixes):
    index=defaultdict(set)
    for e in events:
        if c.valid(e):
            for t in comparable_titles(e,affixes):
                index[calendar_day(e),t].add(e.id)
    return index


def similar_day(e,index,affixes,except_ids=()):
    return any(index.get((calendar_day(e),t),set()).difference(except_ids)
               for t in comparable_titles(e,affixes))


def adoption_candidates(row,scans,links,pending,unmatched):
    if not row['bci_all_sources']:
        return {}
    affixes=c.source_affixes(row)
    guesses=set(affixes.values())|{(r['title_prefix'],r['title_suffix']) for r in links.values()}
    indices={s:title_day_index(scans[s].values(),guesses) for s in SIDES}
    marker_count=Counter(e.marker for events in scans.values() for e in events.values() if e.marker)
    pending_markers={r['marker'] for r in pending.values()}
    pre,suf=affixes['b']
    result={}
    for side,e in unmatched:
        if (side!='b' or not eligible(e) or not e.marker or marker_count[e.marker]!=1
                or e.marker in pending_markers or ('b',e.id) in links
                or any(r['origin']=='b' and r['original']==e.id for r in pending.values())
                or any(r['b_id']==e.id for r in links.values())
                or not comparable_titles(e,guesses)
                or any(similar_day(e,indices[s],guesses,(e.id,) if s=='b' else ()) for s in SIDES)):
            continue
        key=c.digest(['use-original',row['id'],*[row[s+'_identity'] for s in SIDES],etag(e),pre,suf])
        result[key]=e
    return result


def adopt_originals(db,row,remote,keys):
    keys=tuple(keys)
    if not 1<=len(keys)<=35 or len(set(keys))!=len(keys):
        raise SyncError('Choose one or more distinct appointments from a fresh preview.')
    p=row['id']
    start,end=c.range_now()
    scans={s:remote[s].snapshot(start,end) for s in SIDES}
    links={(e['origin'],e['original']):e for e in db.execute('select * from bci_links where pair=?',(p,))}
    pending={(r['origin'],r['original'],r['dest']):r for r in db.execute('select * from bci_pending where pair=?',(p,))}
    _,_,unmatched=relink_candidates(row,scans,links,pending,c.foreign_copy_ids(db,row,scans))
    allowed=adoption_candidates(row,scans,links,pending,unmatched)
    if any(key not in allowed for key in keys):
        raise SyncError('An original changed or a similar appointment was found. Review a fresh preview.')
    originals=[allowed[key] for key in keys]
    for e in originals:
        current=remote['b'].get(e.id)
        require_same(e,current)
        if e.marker!=current.marker:
            raise SyncError('An appointment marker changed since the scan. Run Preview again.')
    pre,suf=c.source_affixes(row)['b']
    run_id=history.begin(db,p,'bci',False)
    ops=[Op('record','b','b',('b',e.id),e.value,e,e) for e in originals]
    history.planned(db,run_id,ops,[],Counter(),Counter(),[])
    try:
        db.executemany('insert into bci_links(pair,origin,original,b_id,b_sig,b_time,b_detailed,title_prefix,title_suffix) '
                       "values(?,'b',?,?,?,?,1,?,?)",
                       [(p,e.id,e.id,c.sig(e),c.digest(clock_values(e.value)),pre,suf) for e in originals])
        db.execute('update pairs set auto=0,armed=0,status=? where id=?',
                   ('Originals recorded. No calendars changed. Preview to review proposed copies.',p))
        db.execute('update sync_run_history set applied=? where id=?',(len(originals),run_id))
        history.finish(db,run_id)
    except Exception as error:
        db.rollback()
        history.finish(db,run_id,error)
        raise
    return len(originals)


def relink_candidates(row,scans,links,pending,foreign):
    # Only offer eligible, unmarked originals not reserved by pending writes.
    full=bool(row['bci_all_sources'])
    sides=SIDES if full else 'ac'
    affixes=c.source_affixes(row)
    known={s:{r[s+'_id'] for r in links.values() if r[s+'_id']} for s in sides}
    awaiting={(r['dest'],r['marker']) for r in pending.values()}
    awaiting_families={(r['origin'],r['original']) for r in pending.values()}
    marked_counts=Counter((s,e.marker) for s in sides for e in scans[s].values() if e.marker)

    def day(e):
        return dt(e.value['start']).astimezone(ZONE).date()

    def title(value):
        return ' '.join(value['title'].split()).casefold()

    originals=defaultdict(list)
    for side in sides:
        for e in scans[side].values():
            link=links.get((side,e.id))
            reviewed_original=(side=='b' and link and not link['closed'] and link['b_id']==e.id)
            if (not eligible(e) or e.mirror_only or e.id in foreign[side] or (e.marker and not reviewed_original)
                    or (side,e.id) in awaiting_families):
                continue
            if e.id in known[side] and (not link or link['closed'] or link[side+'_id']!=e.id):
                continue
            originals[day(e)].append((side,e,link))

    exact,manual=[],[]
    copies=[]
    for dest in sides:
        for copy in scans[dest].values():
            if (not eligible(copy) or not copy.marker or copy.id in known[dest] or copy.id in foreign[dest] or
                    (dest,copy.marker) in awaiting or marked_counts[dest,copy.marker]!=1):
                continue
            copies.append((dest,copy))
            matches,possible=[],[]
            for side,original,link in originals.get(day(copy),()):
                if dest==side or link and link[dest+'_id']:
                    continue
                versions=[original.value]
                if side=='c' and original.bci_kind=='visit':
                    versions.append(without_job_number(original.value))
                label=(link['title_prefix'],link['title_suffix']) if link else affixes[side]
                allowed=[label] if link or dest=='c' else list(dict.fromkeys((label,('',''))))
                for stamp in allowed:
                    forms=[v if dest=='c' else c.decorate(v,*stamp) for v in versions]
                    if copy.value in forms:
                        matches.append((side,original,stamp))
                        break
                    # Show changed time/location/formatting for a human to compare.
                    # Keep generic Busy placeholders and work-order copies on the
                    # BCI side out of fuzzy matching.
                    if (title(copy.value) not in ('','busy') and title(original.value) not in ('','busy')
                            and not (dest=='c' and copy.bci_kind=='visit')
                            and (dest=='c' or c.undecorate(copy.value,*stamp) is not None)
                            and any(title(v)==title(copy.value) for v in forms)):
                        possible.append((side,original,stamp))
                        break
            selection=matches if len(matches)==1 and not possible else matches+possible
            if len(selection)>8:
                continue
            out=exact if len(matches)==1 and not possible else manual
            for side,original,stamp in selection:
                key=c.digest([row['id'],row['bci_all_sources'],side,dest,etag(original),etag(copy),stamp])
                out.append((key,side,dest,original,copy,stamp))
    # Competing marked copies for the same original/destination stay held.
    claims=defaultdict(set)
    for _,side,dest,original,copy,_ in exact+manual:
        claims[side,original.id,dest].add(copy.id)
    def unclaimed(r):
        return len(claims[r[1],r[3].id,r[2]])==1
    exact,manual=([r for r in group if unclaimed(r)] for group in (exact,manual))
    offered={(r[2],r[4].id) for r in exact+manual}
    unmatched=[(dest,copy) for dest,copy in copies if (dest,copy.id) not in offered]
    return exact,manual,unmatched


def relink(db,row,remote,key):
    p=row['id']
    start,end=c.range_now()
    scans={s:remote[s].snapshot(start,end) for s in SIDES}
    links={(e['origin'],e['original']):e for e in db.execute('select * from bci_links where pair=?',(p,))}
    pending={(r['origin'],r['original'],r['dest']):r for r in db.execute('select * from bci_pending where pair=?',(p,))}
    exact,manual,_=relink_candidates(row,scans,links,pending,c.foreign_copy_ids(db,row,scans))
    candidate=next((r for r in exact+manual if r[0]==key),None)
    if not candidate:
        raise SyncError('That match is no longer unique or current. Review a fresh preview.')
    _,origin,dest,source,copy,(pre,suf)=candidate
    require_same(source,remote[origin].get(source.id))
    require_same(copy,remote[dest].get(copy.id))
    run_id=history.begin(db,p,'bci',False)
    op=Op('record',origin,dest,(origin,source.id),copy.value,source,copy)
    history.planned(db,run_id,[op],[],Counter(),Counter(),[])
    try:
        if (origin,source.id) not in links:
            db.execute(f'insert into bci_links(pair,origin,original,{origin}_id,{origin}_sig,{origin}_time,'
                       'title_prefix,title_suffix) values(?,?,?,?,?,?,?,?)',
                       (p,origin,source.id,source.id,c.sig(source),c.digest(clock_values(source.value)),pre,suf))
        db.execute(f'update bci_links set {dest}_id=?,{dest}_sig=?,{dest}_time=? where pair=? and origin=? and original=?',
                   (copy.id,c.sig(copy),c.digest(clock_values(copy.value)),p,origin,source.id))
        if dest=='b':
            db.execute('update bci_links set b_detailed=1 where pair=? and origin=? and original=?',
                       (p,origin,source.id))
        db.execute('update pairs set auto=0,armed=0,status=? where id=?',
                   ('Existing events linked. No calendars changed. Run a fresh preview.',p))
        history.applied(db,run_id,False)
        history.finish(db,run_id)
    except Exception as error:
        db.rollback()
        history.finish(db,run_id,error)
        raise


def plan(db,row,remote,*,choices=None,delete_review=(),show_relinks=False,observe_auto=False):
    p=row['id']
    choices=choices or {}
    delete_review=set(delete_review)
    full=bool(row['bci_all_sources'])
    sources=SIDES if full else 'ac'
    start,end=c.range_now()
    active=SIDES+('d' if row['d'] else '')
    if row['d'] and 'd' not in remote:
        raise SyncError('The fourth Outlook calendar is not connected.')
    scans={s:remote[s].snapshot(start,end) for s in active}
    dbrows={(x['origin'],x['original']):x for x in db.execute('select * from bci_links where pair=?',(p,))}
    pending={(r['origin'],r['original'],r['dest']):r for r in db.execute('select * from bci_pending where pair=?',(p,))}
    observations={}
    previous={}
    now=time()
    if observe_auto and (row['bci_outlook_deletes'] or row['d_delete']):
        previous={(r['origin'],r['original']):r for r in
                  db.execute('select * from bci_missing_originals where pair=?',(p,))}
    foreign=c.foreign_copy_ids(db,row,scans)
    recognized={s:{x[s+'_id'] for x in dbrows.values() if x[s+'_id']}|foreign[s] for s in SIDES}
    markers={s:{} for s in SIDES}
    awaiting={(r['dest'],r['marker']) for r in pending.values()}
    for s in SIDES:
        events=scans[s]
        by_marker=defaultdict(list)
        for e in events.values():
            if e.marker and e.id not in foreign[s]:
                by_marker[e.marker].append(e)
        for marker, marked in by_marker.items():
            # Outlook can return a series' marker on multiple occurrences.
            # Ignore only excluded recurring events unrelated to our links
            # or to a pending write; never guess at an eligible copy.
            if (s,marker) not in awaiting and all(
                    e.value is None and e.skip_reason=='Recurring event' and e.id not in recognized[s]
                    for e in marked):
                continue
            if len(marked)>1:
                raise SyncError('Duplicate sync markers found. No changes made.')
            markers[s][marker]=marked[0]
    for k,r in pending.items():
        e=markers[k[2]].get(r['marker'])
        if e:
            recognized[k[2]].add(e.id)
    options,reviewables,held,ops=[],[],[],[]
    exclusions=Counter(e.skip_reason or 'Unsupported or non-BCI booking type' for s in sources for e in scans[s].values()
                       if not eligible(e) and e.id not in foreign[s])
    exclusions.update('Copy managed by another sync' for s in sources for e in scans[s].values() if e.id in foreign[s])
    skipped=Counter()
    approved={o['id']:o['title'] for o in remote['c'].workorders() if o.get('scheduledCrew')}
    similar={s:defaultdict(set) for s in SIDES}
    for s in SIDES:
        for e in scans[s].values():
            if c.valid(e):
                similar[s][c.coarse(e)].add(e.id)

    def hold(reason,e=None,calendar=None):
        # No crew names, work order identifiers or private event bodies in history.
        title=e.value['title'] if c.valid(e) else ''
        held.append({'reason':reason,'title':title,'history_title':title,'calendar':calendar})

    def make(kind,source,dest,family,payload,src=None,target=None,**extra):
        return Op(kind,source,dest,family,payload,src,target,**extra)

    candidates={k:v for k,v in dbrows.items() if k[0] in SIDES}
    for s in sources:
        for e in scans[s].values():
            if not eligible(e) or e.id in recognized[s]:
                continue
            if e.marker:
                hold('A previously copied appointment has no matching link.',e,calendar=s)
            else:
                candidates[s,e.id]=None

    affixes=c.source_affixes(row)
    guesses=set(affixes.values())|{(r['title_prefix'],r['title_suffix']) for r in dbrows.values()}
    adopted_indices={}
    lookups=0
    for family,stored in sorted(candidates.items()):
        origin,key=family
        if (stored and stored['closed']) or (origin=='b' and not full):
            continue
        pre,suf=(stored['title_prefix'],stored['title_suffix']) if stored else affixes[origin]
        ids={s:(stored[s+'_id'] if stored else key if s==origin else None) for s in SIDES}
        live={s:scans[s].get(ids[s]) for s in SIDES}
        if stored and all(e is None for e in live.values()):
            continue
        # Calendar views are bounded. Look up existing links before assuming missing;
        # stop safely if this would require unbounded provider work.
        if stored:
            for s in SIDES:
                if ids[s] and live[s] is None:
                    lookups+=1
                    if lookups>150:
                        raise SyncError('Too many linked events are missing from the date range. No changes made.')
                    live[s]=remote[s].get(ids[s])

        stale=False
        busy_blocked=False
        recovered={}
        for s in SIDES:
            j=pending.get((*family,s))
            if not j:
                continue
            copy=markers[s].get(j['marker'])
            if copy and not ids[s] and c.valid(copy):
                recovered[s]=(copy,j)
            elif ids[s] or (copy and not c.valid(copy)):
                hold('An interrupted copy needs manual verification before retrying.',live.get(origin))
                if s=='b' and not full:
                    busy_blocked=True
                    continue
                stale=True
                break
            elif getattr(remote[s],'ambiguous_create_hold',False):
                hold('An earlier Outlook create did not return a confirmed result. Check the calendar before retrying.',live.get(origin))
                if s=='b' and not full:
                    busy_blocked=True
                    continue
                stale=True
                break
        if stale:
            continue
        a,b,bc=(live[s] for s in SIDES)
        mirror=bool(live[origin] and live[origin].mirror_only)
        if any(e and e.mirror_only for s,e in live.items() if s!=origin):
            hold('A linked destination is now a meeting or recurring event. No changes made.',live[origin])
            continue
        guards=tuple((s,e) for s,e in live.items() if c.valid(e))
        if stored and ((ids['a'] and a is None) or (ids['c'] and bc is None)
                       or (origin=='b' and ids['b'] and b is None)):
            if mirror:
                hold('A copy of this meeting is missing. The original was not changed.',live[origin])
                continue
            c_gone=bool(ids['c'] and bc is None and remote['c'].deleted(ids['c']))
            # Outlook 404 alone can mean more than deletion. Require a second
            # lookup, verified calendar access, and a person's explicit selection.
            a_absent=bool(ids['a'] and a is None and not remote['a'].mailbox_has(ids['a']))
            b_absent=bool(origin=='b' and ids['b'] and b is None and hasattr(remote['b'],'mailbox_has')
                          and not remote['b'].mailbox_has(ids['b']))
            missing_external='b' if b_absent else 'a' if a_absent else ''
            review_key=action_key(family)
            if missing_external and not c_gone and eligible(bc):
                reviewables.append({'key':review_key,'title':bc.value['title'],'side':missing_external})
            automatic_delete=False
            if (observe_auto and row['bci_outlook_deletes'] and missing_external==origin
                    and not c_gone and eligible(bc) and bc.bci_kind=='appointment'
                    and not any((*family,s) in pending for s in SIDES)
                    and all(not ids[s] or (eligible(live[s]) and bool(live[s].marker)
                            and bool(live[s].version) and c.sig(live[s])==stored[s+'_sig'])
                            for s in SIDES if s!=origin)):
                # A calendar-view miss is not deletion. The calendar lookup
                # and mailbox-wide lookup both missed the original. Require a
                # later independent scan with the same remaining copies.
                evidence=c.digest([ids[origin],*[etag(live[s]) for s in SIDES if s!=origin]])
                old=previous.get(family)
                first=old['first_seen'] if (old and old['evidence']==evidence
                                           and 0<=now-old['first_seen']<DELETE_OBSERVATION_TTL) else now
                observations[family]=(evidence,first)
                automatic_delete=now-first>=DELETE_CONFIRM_SECONDS
                if not automatic_delete:
                    hold('Original missing. Waiting for a second automatic check before deleting copies.',bc,calendar=origin)
                    continue
            if not c_gone and not automatic_delete and not (missing_external and review_key in delete_review):
                hold('A linked appointment was not found. No deletion was inferred.',bc or a,calendar=missing_external or None)
                continue
            vanished='c' if c_gone else missing_external
            cleanup=[]
            rejected=False
            for side,target in live.items():
                if side==vanished or not ids[side] or target is None:
                    continue
                if not c.valid(target) or c.sig(target)!=stored[side+'_sig']:
                    hold('The remaining copy changed. Review the conflict before deleting anything.',target)
                    rejected=True
                    break
                cleanup.append(make('delete',vanished,side,family,target.value,None,target,guards=guards,
                                    reviewed_absence=ids[vanished]))
            if not rejected:
                # Remove the scheduled visit before the outward Busy copy, only
                # after the source deletion/approval is validated again on apply.
                ops.extend(sorted(cleanup,key=lambda op:op.dest_side=='b'))
                ops.append(make('close',vanished,vanished,family,{'title':'','start':''},
                                guards=guards,reviewed_absence=ids[vanished]))
            continue
        if (ids['a'] and not eligible(a)) or (ids['c'] and not eligible(bc)):
            hold('A linked booking is no longer eligible for BCI sync.',bc or a)
            continue
        if not eligible(live[origin]):
            continue
        def detail(value,dest):
            if dest=='c':
                return value
            if bc and bc.bci_kind=='visit':
                value=without_job_number(value)
            return value if dest==origin else c.decorate(value,pre,suf)

        def names_for(dest):
            return bc.crew if (bc and bc.bci_kind=='visit' and dest in 'ab'
                               and hasattr(remote[dest],'create_dispatch')) else None

        if not stored:
            source=live[origin]
            destinations=[s for s in SIDES if s!=origin] if full else ['c' if origin=='a' else 'a']
            if any(c.coarse(source) in similar[d] or c.coarse_value(detail(source.value,d)) in similar[d]
                   for d in destinations):
                hold('A similar booking already exists. No duplicate was created.',source)
                continue
        selected=''
        if bc is None and origin in 'ab' and not mirror:
            selection_key=action_key(family)
            selected=choices.get(selection_key,'')
            if selected and selected not in approved:
                raise SyncError('The selected work order is no longer available or has no assigned crew.')
            options.append({'key':selection_key,'title':live[origin].value['title'],'selected':selected})
        if not a or not bc:
            source=live[origin]
            dest='c' if not bc else 'a'
            desired=bc.value if bc and dest=='a' and not mirror else source.value
            rendering=detail(desired,dest)
            journal=pending.get((*family,dest))
            if dest not in recovered and stored and origin=='b' and source.marker:
                if dest not in adopted_indices:
                    adopted_indices[dest]=title_day_index(scans[dest].values(),guesses)
                if similar_day(source,adopted_indices[dest],guesses):
                    hold('A possible copy of an approved original exists. Review it before copying.',source)
                    continue
            if dest not in recovered and c.coarse_value(rendering) in similar[dest]:
                hold('A similar booking already exists. No duplicate was created.',source)
                continue
            intent=c.digest([rendering,selected])
            if journal and journal['intent']!=intent:
                hold('An unconfirmed write no longer matches this plan. No retry performed.',source)
                continue
            if dest in recovered:
                found,j=recovered[dest]
                verified=(clock_values(found.value)==clock_values(rendering) and found.workorder==selected
                          if selected else found.value==rendering)
                if not verified:
                    hold('An unconfirmed copy could not be verified. No overwrite performed.',source)
                    continue
                ops.append(make('recover',origin,dest,family,found.value,source,found,
                                guards=guards,marker=j['marker'],prefix=pre,suffix=suf))
            else:
                ops.append(make('create',origin,dest,family,rendering,source,guards=guards,
                                marker=journal['marker'] if journal else '',order_id=selected,prefix=pre,suffix=suf,
                                names=names_for(dest)))
            # Wait for the BCI/dispatch link before projecting a Busy block.
            continue

        # Work-order metadata stays authoritative in BCI. Detailed external
        # calendars can propose a new time, but not change the work order.
        b_was_detail=bool(stored['b_detailed']) or origin=='b'
        b_participates=full and b_was_detail and b is not None
        if b_participates and not eligible(b):
            hold('A linked booking is no longer eligible for BCI sync.',bc)
            continue
        external=('a','b') if b_participates else ('a',)
        raw={'c':bc.value}
        for side in external:
            raw[side]=live[side].value if side==origin else c.undecorate(live[side].value,pre,suf)
            if raw[side] is None:
                hold('Restore the title prefix and suffix on the copied event before syncing it back.',live[side])
                break
        if any(raw.get(side) is None for side in external):
            continue
        is_visit=bc.bci_kind=='visit'
        if mirror and any(s!=origin and e and c.sig(e)!=stored[s+'_sig'] for s,e in live.items()):
            hold('Original meetings and recurring events are copy-only. Edited copies do not sync back.',live[origin])
            continue
        edited={}
        changed=False
        for side,value in raw.items():
            differs=c.sig(live[side])!=stored[side+'_sig']
            changed=changed or differs
            comparable=clock_values(value) if is_visit else value
            has_edit=(c.digest(comparable)!=stored[side+'_time'] if is_visit else differs)
            if has_edit:
                edited[side]=comparable
        if len({c.digest(value) for value in edited.values()})>1:
            hold('More than one calendar changed this booking. Resolve the conflict before syncing.',bc)
            continue
        edit=next(iter(edited.values()),None)
        chosen=live[origin].value if mirror else ({**bc.value,**edit} if is_visit else edit) if edit else bc.value
        next_a=detail(chosen,'a')
        b_to_busy=not full
        next_b=c.busy_value(chosen,pre,suf) if b_to_busy else detail(chosen,'b')
        crew=names_for('a')
        b_crew=names_for('b') if not b_to_busy else None
        crew_change=crew is not None and c.digest(crew)!=stored['crew_sig']
        b_crew_change=b_crew is not None and c.digest(b_crew)!=stored['b_crew_sig']
        todo=[]
        if bc.value!=chosen:
            side=origin if mirror else next((s for s in external if s in edited),'a')
            todo.append(make('update',side,'c',family,chosen,live[side],bc,guards=guards))
        if a.value!=next_a or crew_change:
            todo.append(make('update','c','a',family,next_a,bc,a,guards=guards,names=crew))
        if busy_blocked:
            pass
        elif b:
            if not c.valid(b) or (not b_participates and c.sig(b)!=stored['b_sig']) or (
                    not b_was_detail and b.blocks_time is not True):
                hold('The second calendar copy was independently changed. Review it before syncing.',bc)
            elif b.value!=next_b or b_was_detail==b_to_busy or b_crew_change:
                # Clear the generated crew line if a detailed copy becomes Busy.
                crew_arg=() if b_to_busy and stored['b_crew_sig'] else b_crew
                todo.append(make('update','c','b',family,next_b,bc,b,guards=guards,busy_only=b_to_busy,names=crew_arg))
        elif ids['b']:
            hold('The second calendar copy is missing. No other calendar was deleted.',bc)
        else:
            j=pending.get((*family,'b'))
            intent=c.digest([next_b,''])
            if j and j['intent']!=intent:
                hold('An unconfirmed second-calendar write needs review before retrying.',bc)
            elif 'b' in recovered:
                copy,j=recovered['b']
                if copy.value==next_b and (not b_to_busy or copy.blocks_time is True):
                    todo.append(make('recover','c','b',family,next_b,bc,copy,
                                     guards=guards,marker=j['marker'],busy_only=b_to_busy))
                else:
                    hold('An unconfirmed second-calendar copy needs review.',bc)
            elif c.coarse_value(next_b) in similar['b'] or (full and c.coarse_value(chosen) in similar['b']):
                hold('A matching event is already on the second calendar.',bc)
            else:
                todo.append(make('create','c','b',family,next_b,bc,guards=guards,
                                 marker=j['marker'] if j else '',busy_only=b_to_busy,names=b_crew))
        if changed:
            todo.append(make('baseline','c','c',family,chosen,bc,guards=guards))
        ops.extend(todo)
    if row['d']:
        from . import fourth
        exclusions.update(e.skip_reason or 'Unsupported or non-BCI booking type'
                          for e in scans['d'].values() if not eligible(e) and e.id not in foreign['d'])
        exclusions.update('Copy managed by another sync' for e in scans['d'].values() if e.id in foreign['d'])
        ops.extend(fourth.plan(row,remote,scans,foreign,dbrows,pending,markers,previous,
                               observations,now,observe_auto,hold))
    # Avoid cross-family duplicate writes on an identical target/time.
    projected=defaultdict(set)
    for op in ops:
        if op.kind=='create':
            projected[op.dest_side,c.coarse_value(op.payload)].add(op.family)
    conflicts={f for subset in projected.values() if len(subset)>1 for f in subset}
    if conflicts:
        hold('More than one booking would create the same destination copy. Those copies were held.')
        ops=[op for op in ops if op.family not in conflicts]
    repairs,manual_repairs,unmatched_repairs,adoptions=[],[],[],[]
    if show_relinks:
        exact,manual,unmatched=relink_candidates(row,scans,dbrows,pending,foreign)
        def review_row(key,origin,dest,source,copy,_):
            return dict(key=key,origin=origin,dest=dest,title=source.value['title'],
                        copy_title=copy.value['title'],start=source.value['start'],
                        end=source.value['end'],location=source.value['location'],
                        copy_start=copy.value['start'],copy_end=copy.value['end'],
                        copy_location=copy.value['location'])
        repairs=[review_row(*r) for r in exact[:35]]
        manual_groups=defaultdict(list)
        for r in manual:
            manual_groups[r[2],r[4].id].append(review_row(*r))
        manual_repairs=list(manual_groups.values())[:35]
        if hasattr(remote['b'],'mailbox_has'):
            adopters=adoption_candidates(row,scans,dbrows,pending,unmatched)
            adoptions=[dict(key=key,title=e.value['title'],start=e.value['start'],end=e.value['end'])
                       for key,e in list(adopters.items())[:35]]
            offered={e.id for e in list(adopters.values())[:35]}
            unmatched=[(s,e) for s,e in unmatched if s!='b' or e.id not in offered]
        unmatched_repairs=[dict(dest=s,title=e.value['title'],start=e.value['start']) for s,e in unmatched[:35]]
    return ops,held,exclusions,skipped,options,reviewables,approved,repairs,manual_repairs,unmatched_repairs,adoptions,observations


def run(db,row,remote,*,apply,expected,auto,choices=None,delete_review=()):
    if auto and (choices or delete_review):
        raise SyncError('Individual approvals require a manual sync.')
    p=row['id']
    run_id=history.begin(db,p,'bci',auto) if apply else None
    try:
        ops,held,exclusions,skipped,options,reviewables,approved,repairs,manual_repairs,unmatched_repairs,adoptions,observations=plan(db,row,remote,choices=choices,
                            delete_review=delete_review,show_relinks=not apply and not auto,observe_auto=apply and auto)
        limit=c.write_limit()
        info={
            'fingerprint':c.digest([list(c.pair_rules(row)),row['origin_affixes'],row['bci_all_sources'],row['bci_outlook_deletes'],row['outlook_mirrors'],row['d_identity'],row['d_delete'],row['a_identity'],row['b_identity'],row['c_identity'],
                choices or {},sorted(delete_review),[op.signature() for op in ops]]),
            'total':len(ops),'writes':sum(op.kind in c.WRITE_KINDS for op in ops),
            'write_limit':limit,'preview_count':sum(o.kind not in ('baseline','close') for o in ops),
            'held_count':len(held),'excluded':sum(exclusions.values()),
            'held':[{k:v for k,v in h.items() if k!='history_title'} for h in held[:35]],
            'entries':[{'op':op.kind,'side':op.side,'dest_side':op.dest_side,
                        'title':op.payload['title'],'start':op.payload['start']} for op in c.visible_operations(ops,limit)],
            'bci_choices':options[:100],'bci_delete_reviews':reviewables[:100],'bci_orders':approved,
            'bci_approved_deletes':sorted(delete_review),'bci_relinks':repairs,
            'bci_manual_relinks':manual_repairs,'bci_unmatched_relinks':unmatched_repairs,
            'bci_adoptions':adoptions,
        }
        if not apply:
            return info
        history.planned(db,run_id,ops,held,exclusions,skipped,[])
        if not auto and info['fingerprint']!=expected:
            raise SyncError('The plan changed since your preview. Review a new preview before syncing.')
        c.require_write_limit(ops,auto)
        if auto:
            db.execute('delete from bci_missing_originals where pair=?',(p,))
            db.executemany('insert into bci_missing_originals values(?,?,?,?,?)',
                           [(p,*family,*evidence) for family,evidence in observations.items()])
            db.commit()
        changes={}
        done=0
        for op in ops:
            # Refetch all linked versions before each write. Use only results already
            # confirmed by this run if a sibling operation updated the same family.
            for s,e in op.guards:
                key=(s,e.id)
                if key in changes and changes[key] is None:
                    if remote[s].get(e.id) is not None:
                        raise SyncError('A calendar event returned after deletion. Preview again.')
                else:
                    require_same(changes.get(key,e),remote[s].get(e.id))
            if op.absences:
                from .fourth import still_absent
                if not all(still_absent(remote,s,event_id) for s,event_id in op.absences):
                    raise SyncError('A fourth-calendar deletion could no longer be confirmed. No further changes made.')
            if op.reviewed_absence:
                confirmed=(remote['c'].deleted(op.reviewed_absence) if op.side=='c'
                           else remote[op.side].get(op.reviewed_absence) is None and not remote[op.side].mailbox_has(op.reviewed_absence))
                if not confirmed:
                    raise SyncError('The original deletion could no longer be confirmed. Preview again.')
            dest=remote[op.dest_side]
            if op.kind in ('create','recover'):
                origin,key=op.family
                existing=db.execute('select * from bci_links where pair=? and origin=? and original=?',(p,*op.family)).fetchone()
                if not existing:
                    db.execute(f'insert into bci_links(pair,origin,original,{origin}_id,{origin}_sig,{origin}_time,title_prefix,title_suffix) '
                               'values(?,?,?,?,?,?,?,?)',(p,*op.family,key,c.sig(op.source),
                               c.digest(clock_values(op.source.value)),op.prefix,op.suffix))
                if op.kind=='create':
                    marker=op.marker or uuid4().hex
                    if not op.marker:
                        db.execute('insert into bci_pending values(?,?,?,?,?,?)',(p,*op.family,op.dest_side,marker,
                                   c.digest([op.payload,op.order_id])))
                    db.commit()
                    history.attempted(db,run_id)
                    if op.dest_side=='c':
                        result=dest.create(op.payload,marker,order_id=op.order_id)
                    elif op.names is not None and not op.busy_only:
                        result=dest.get(dest.create_dispatch(op.payload,marker,op.names))
                    else:
                        result=dest.get(dest.create(op.payload,marker,busy_only=op.busy_only))
                else:
                    result=dest.get(op.target.id)
                    require_same(op.target,result)
                verified=c.valid(result) and (result.value==op.payload if not op.order_id else
                         result.workorder==op.order_id and clock_values(result.value)==clock_values(op.payload))
                if not verified or (op.busy_only and result.blocks_time is not True):
                    raise SyncError('The destination did not confirm the expected appointment.')
                db.execute(f'update bci_links set {op.dest_side}_id=?,{op.dest_side}_sig=? '
                           'where pair=? and origin=? and original=?',(result.id,c.sig(result),p,*op.family))
                if op.dest_side=='b':
                    db.execute('update bci_links set b_detailed=? where pair=? and origin=? and original=?',
                               (int(not op.busy_only),p,*op.family))
                if op.dest_side in SIDES:
                    db.execute(f'update bci_links set {op.dest_side}_time=? where pair=? and origin=? and original=?',
                               (c.digest(clock_values(result.value)),p,*op.family))
                if op.kind=='create' and op.names is not None and not op.busy_only:
                    crew_field='crew_sig' if op.dest_side=='a' else 'b_crew_sig'
                    db.execute(f'update bci_links set {crew_field}=? where pair=? and origin=? and original=?',
                               (c.digest(op.names),p,*op.family))
                db.execute('delete from bci_pending where pair=? and origin=? and original=? and dest=?',(p,*op.family,op.dest_side))
                if origin=='d':
                    from .fourth import remember_versions
                    remember_versions(db,p,op.family,{'d':op.source},only_new=True)
                    remember_versions(db,p,op.family,{op.dest_side:result})
                changes[op.dest_side,result.id]=result
            elif op.kind=='update':
                target=changes.get((op.dest_side,op.target.id),op.target)
                history.attempted(db,run_id)
                if op.dest_side=='a':
                    dest.update_dispatch(target,op.payload,op.names)
                elif op.dest_side=='b':
                    if op.names is not None:
                        dest.update_dispatch(target,op.payload,op.names,busy_only=op.busy_only)
                    else:
                        dest.update(target,op.payload,busy_only=op.busy_only)
                else:
                    dest.update(target,op.payload)
                result=dest.get(target.id)
                if not c.valid(result) or result.value!=op.payload or (op.busy_only and result.blocks_time is not True):
                    raise SyncError('The destination did not confirm the expected appointment.')
                db.execute(f'update bci_links set {op.dest_side}_sig=? where pair=? and origin=? and original=?',
                           (c.sig(result),p,*op.family))
                if op.dest_side=='b':
                    db.execute('update bci_links set b_detailed=? where pair=? and origin=? and original=?',
                               (int(not op.busy_only),p,*op.family))
                if op.dest_side in SIDES:
                    db.execute(f'update bci_links set {op.dest_side}_time=? where pair=? and origin=? and original=?',
                               (c.digest(clock_values(result.value)),p,*op.family))
                if op.dest_side in 'ab' and op.names is not None:
                    crew_field='crew_sig' if op.dest_side=='a' else 'b_crew_sig'
                    db.execute(f'update bci_links set {crew_field}=? where pair=? and origin=? and original=?',
                               ('' if op.busy_only else c.digest(op.names),p,*op.family))
                if op.family[0]=='d':
                    from .fourth import remember_versions
                    remember_versions(db,p,op.family,{op.dest_side:result})
                changes[op.dest_side,result.id]=result
            elif op.kind=='delete':
                history.attempted(db,run_id)
                if not dest.delete(op.target):
                    raise SyncError('The destination did not confirm the deletion.')
                changes[op.dest_side,op.target.id]=None
            elif op.kind=='close':
                db.execute('update bci_links set closed=1 where pair=? and origin=? and original=?',(p,*op.family))
                db.execute('delete from bci_pending where pair=? and origin=? and original=?',(p,*op.family))
                db.execute('delete from bci_missing_originals where pair=? and origin=? and original=?',(p,*op.family))
            elif op.kind=='baseline':
                fresh={s:changes.get((s,e.id),e) for s,e in op.guards}
                if op.family[0]=='d':
                    from .fourth import remember_versions
                    remember_versions(db,p,op.family,fresh,only_new=True)
                    remember_versions(db,p,op.family,{'d':fresh['d']})
                    db.execute('update bci_links set d_sig=?,d_time=? where pair=? and origin=? and original=?',
                               (c.sig(fresh['d']),c.digest(clock_values(fresh['d'].value)),p,*op.family))
                    db.commit()
                    history.applied(db,run_id,False)
                    done+=1
                    continue
                db.execute('update bci_links set a_sig=?,c_sig=?,a_time=?,c_time=? where pair=? and origin=? and original=?',
                           (c.sig(fresh['a']),c.sig(fresh['c']),c.digest(clock_values(fresh['a'].value)),
                            c.digest(clock_values(fresh['c'].value)),p,*op.family))
                if row['bci_all_sources'] and 'b' in fresh:
                    detail_flag=db.execute('select b_detailed from bci_links where pair=? and origin=? and original=?',
                                           (p,*op.family)).fetchone()[0]
                    if detail_flag or op.family[0]=='b':
                        db.execute('update bci_links set b_sig=?,b_time=? where pair=? and origin=? and original=?',
                                   (c.sig(fresh['b']),c.digest(clock_values(fresh['b'].value)),p,*op.family))
            db.commit()
            history.applied(db,run_id,op.kind in ('create','update','delete'))
            done+=1
        if not auto:
            db.execute('update pairs set armed=1 where id=?',(p,))
        c.status(db,p,f'{done} applied; {len(held)} held for review; {sum(exclusions.values())} excluded.')
        history.finish(db,run_id)
        return {**info,'applied':done}
    except Exception as error:
        if run_id is not None:
            c.status(db,p,history.failure(error))
            history.finish(db,run_id,error)
        raise
