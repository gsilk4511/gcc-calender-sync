"""Dispatch ↔ BCI with a third calendar that receives Busy copies only."""
from collections import Counter, defaultdict
from dataclasses import dataclass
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
"""
MODE = 'BCI Ops ↔ Outlook dispatch, plus Busy-only visibility'
ZONE = ZoneInfo('America/New_York')
SIDES = 'abc'


def validate(rule, form):
    if rule[0] != 'both' or rule[3:] != ('details','details') or form.get('c_copy_policy','details') != 'details':
        raise SyncError('BCI groups require two-way detailed sync for dispatch. The second calendar always receives Busy-only copies.')


def check_layout(items):
    kinds=[items.get(s,{}).get('kind') for s in SIDES]
    return kinds[0]=='outlook' and kinds[1] in ('outlook','google','caldav') and kinds[2]=='bci'


def eligible(e):
    if not c.valid(e) or e.value['all_day']:
        return False
    start,end=(dt(e.value[k]).astimezone(ZONE) for k in ('start','end'))
    return start.date()==end.date() and not (start.second or end.second or start.microsecond or end.microsecond)


def clock_values(v):
    return {k:v[k] for k in ('start','end','all_day')}


def action_key(key):
    return c.digest(['bci-dispatch',key])


def etag(event):
    if not event:
        return None
    return [event.id,event.value,event.version,event.marker,event.blocks_time,event.crew,event.bci_kind,event.workorder]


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

    def signature(self):
        return (self.kind,self.side,self.dest_side,self.family,self.payload,etag(self.source),etag(self.target),
                [(s,etag(e)) for s,e in self.guards],self.marker,self.order_id,self.names,self.reviewed_absence,
                self.prefix,self.suffix)


def plan(db,row,remote,*,choices=None,delete_review=()):
    p=row['id']
    choices=choices or {}
    delete_review=set(delete_review)
    start,end=c.range_now()
    scans={s:remote[s].snapshot(start,end) for s in SIDES}
    dbrows={(x['origin'],x['original']):x for x in db.execute('select * from bci_links where pair=?',(p,))}
    pending={(r['origin'],r['original'],r['dest']):r for r in db.execute('select * from bci_pending where pair=?',(p,))}
    recognized={s:{x[s+'_id'] for x in dbrows.values() if x[s+'_id']} for s in SIDES}
    markers={s:{} for s in SIDES}
    awaiting={(r['dest'],r['marker']) for r in pending.values()}
    for s,events in scans.items():
        by_marker=defaultdict(list)
        for e in events.values():
            if e.marker:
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
    exclusions=Counter(e.skip_reason or 'Unsupported or non-BCI booking type' for s in 'ac' for e in scans[s].values()
                       if not eligible(e))
    skipped=Counter()
    approved={o['id']:o['title'] for o in remote['c'].workorders() if o.get('scheduledCrew')}
    similar={s:defaultdict(set) for s in SIDES}
    for s,events in scans.items():
        for e in events.values():
            if c.valid(e):
                similar[s][c.coarse(e)].add(e.id)

    def hold(reason,e=None):
        # No crew names, work order identifiers or private event bodies in history.
        title=e.value['title'] if c.valid(e) else ''
        held.append({'reason':reason,'title':title,'history_title':title})

    def make(kind,source,dest,family,payload,src=None,target=None,**extra):
        return Op(kind,source,dest,family,payload,src,target,**extra)

    candidates={**dbrows}
    for s in 'ac':
        for e in scans[s].values():
            if not eligible(e) or e.id in recognized[s]:
                continue
            if e.marker:
                hold('A previously copied appointment has no matching link.',e)
            else:
                candidates[s,e.id]=None

    affixes=c.source_affixes(row)
    lookups=0
    for family,stored in sorted(candidates.items()):
        origin,key=family
        if stored and stored['closed']:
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
                if s=='b':
                    busy_blocked=True
                    continue
                stale=True
                break
            elif getattr(remote[s],'ambiguous_create_hold',False):
                hold('An earlier Outlook create did not return a confirmed result. Check the calendar before retrying.',live.get(origin))
                if s=='b':
                    busy_blocked=True
                    continue
                stale=True
                break
        if stale:
            continue
        a,b,bc=(live[s] for s in SIDES)
        guards=tuple((s,e) for s,e in live.items() if c.valid(e))
        if stored and ((ids['a'] and a is None) or (ids['c'] and bc is None)):
            c_gone=bool(ids['c'] and bc is None and remote['c'].deleted(ids['c']))
            # Outlook 404 alone can mean more than deletion. Require a second
            # lookup, verified calendar access, and a person's explicit selection.
            a_absent=bool(ids['a'] and a is None and not remote['a'].mailbox_has(ids['a']))
            review_key=action_key(family)
            if a_absent and not c_gone and eligible(bc):
                reviewables.append({'key':review_key,'title':bc.value['title']})
            if not c_gone and not (a_absent and review_key in delete_review):
                hold('A linked appointment was not found. No deletion was inferred.',bc or a)
                continue
            vanished='c' if c_gone else 'a'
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
        if origin=='a' and not eligible(a) or origin=='c' and not eligible(bc):
            continue
        if not stored:
            source=live[origin]
            dest='c' if origin=='a' else 'a'
            decorated=c.coarse_value(c.decorate(source.value,pre,suf)) if origin=='c' else c.coarse(source)
            if c.coarse(source) in similar[dest] or decorated in similar[dest]:
                hold('A similar booking already exists. No duplicate was created.',source)
                continue
        selected=''
        if bc is None and a:
            selection_key=action_key(family)
            selected=choices.get(selection_key,'')
            if selected and selected not in approved:
                raise SyncError('The selected work order is no longer available or has no assigned crew.')
            options.append({'key':selection_key,'title':a.value['title'],'selected':selected})
        if not stored or not a or not bc:
            source=live[origin]
            desired=source.value
            dest='c' if origin=='a' else 'a'
            rendering=desired if dest=='c' else c.decorate(desired,pre,suf)
            journal=pending.get((*family,dest))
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
                                marker=journal['marker'] if journal else '',order_id=selected,prefix=pre,suffix=suf))
            # Wait for the BCI/dispatch link before projecting a Busy block.
            continue

        # BCI work-order title and place are derived from its work order; Outlook
        # may change the scheduled time but not the underlying project data.
        av=c.undecorate(a.value,pre,suf) if origin=='c' else a.value
        cv=bc.value
        if av is None:
            hold('Restore the BCI title prefix and suffix before sending an Outlook edit back.',a)
            continue
        a_any,c_any=(c.sig(a)!=stored['a_sig'],c.sig(bc)!=stored['c_sig'])
        is_visit=bc.bci_kind=='visit'
        avd,cvd=(clock_values(av),clock_values(cv)) if is_visit else (av,cv)
        a_changed,c_changed=((c.digest(avd)!=stored['a_time'],c.digest(cvd)!=stored['c_time'])
                             if is_visit else (a_any,c_any))
        if a_changed and c_changed and avd!=cvd:
            # BCI visit metadata can change independently of the actual booking.
            hold('Both BCI and Outlook changed this booking. Resolve the conflict before syncing.',bc)
            continue
        chosen=({**cv,**avd} if is_visit else av) if a_changed and not c_changed else cv
        next_a=c.decorate(chosen,pre,suf) if origin=='c' else chosen
        next_b=c.busy_value(chosen,pre,suf)
        crew=bc.crew if is_visit else None
        crew_change=crew is not None and c.digest(crew)!=stored['crew_sig']
        todo=[]
        if cv!=chosen:
            todo.append(make('update','a','c',family,chosen,a,bc,guards=guards))
        if a.value!=next_a or crew_change:
            todo.append(make('update','c','a',family,next_a,bc,a,guards=guards,names=crew))
        if busy_blocked:
            pass
        elif b:
            if not c.valid(b) or c.sig(b)!=stored['b_sig'] or b.blocks_time is not True:
                hold('The visibility copy was independently changed. Restore it to resume Busy-only updates.',bc)
            elif b.value!=next_b:
                todo.append(make('update','c','b',family,next_b,bc,b,guards=guards))
        elif ids['b']:
            hold('The Busy-only copy is missing. No other calendar was deleted.',bc)
        else:
            j=pending.get((*family,'b'))
            intent=c.digest([next_b,''])
            if j and j['intent']!=intent:
                hold('An unconfirmed Busy-only write needs review before retrying.',bc)
            elif 'b' in recovered:
                copy,j=recovered['b']
                if copy.value==next_b and copy.blocks_time is True:
                    todo.append(make('recover','c','b',family,next_b,bc,copy,guards=guards,marker=j['marker']))
                else:
                    hold('An unconfirmed Busy-only copy needs review.',bc)
            elif c.coarse_value(next_b) in similar['b']:
                hold('A matching Busy block is already on the visibility calendar.',bc)
            else:
                todo.append(make('create','c','b',family,next_b,bc,guards=guards,marker=j['marker'] if j else ''))
        if a_any or c_any:
            todo.append(make('baseline','c','c',family,chosen,bc,guards=guards))
        ops.extend(todo)
    # Avoid cross-family duplicate writes on an identical target/time.
    projected=defaultdict(set)
    for op in ops:
        if op.kind=='create':
            projected[op.dest_side,c.coarse_value(op.payload)].add(op.family)
    conflicts={f for subset in projected.values() if len(subset)>1 for f in subset}
    if conflicts:
        hold('More than one booking would create the same destination copy. Those copies were held.')
        ops=[op for op in ops if op.family not in conflicts]
    return ops,held,exclusions,skipped,options,reviewables,approved


def run(db,row,remote,*,apply,expected,auto,choices=None,delete_review=()):
    if auto and (choices or delete_review):
        raise SyncError('Individual approvals require a manual sync.')
    p=row['id']
    run_id=history.begin(db,p,'bci',auto) if apply else None
    try:
        ops,held,exclusions,skipped,options,reviewables,approved=plan(db,row,remote,choices=choices,
                                                                  delete_review=delete_review)
        info={
            'fingerprint':c.digest([list(c.pair_rules(row)),row['origin_affixes'],row['a_identity'],row['b_identity'],row['c_identity'],
                choices or {},sorted(delete_review),[op.signature() for op in ops]]),
            'total':len(ops),'writes':sum(op.kind in ('create','update','delete') for op in ops),
            'held_count':len(held),'excluded':sum(exclusions.values()),
            'held':[{k:v for k,v in h.items() if k!='history_title'} for h in held[:35]],
            'entries':[{'op':op.kind,'side':op.side,'dest_side':op.dest_side,
                        'title':op.payload['title'],'start':op.payload['start']} for op in ops[:100]
                        if op.kind not in ('baseline','close')],
            'bci_choices':options[:100],'bci_delete_reviews':reviewables[:100],'bci_orders':approved,
            'bci_approved_deletes':sorted(delete_review),
        }
        if not apply:
            return info
        history.planned(db,run_id,ops,held,exclusions,skipped,[])
        if not auto and info['fingerprint']!=expected:
            raise SyncError('The plan changed since your preview. Review a new preview before syncing.')
        if info['writes']>(25 if auto else 100):
            raise SyncError('Write limit exceeded. Shorten the sync window.')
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
            if op.reviewed_absence:
                confirmed=(remote['c'].deleted(op.reviewed_absence) if op.side=='c'
                           else remote['a'].get(op.reviewed_absence) is None and not remote['a'].mailbox_has(op.reviewed_absence))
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
                    else:
                        key=dest.create(op.payload,marker,busy_only=True) if op.dest_side=='b' else dest.create(op.payload,marker)
                        result=dest.get(key)
                else:
                    result=dest.get(op.target.id)
                    require_same(op.target,result)
                verified=c.valid(result) and (result.value==op.payload if not op.order_id else
                         result.workorder==op.order_id and clock_values(result.value)==clock_values(op.payload))
                if not verified or (op.dest_side=='b' and result.blocks_time is not True):
                    raise SyncError('The destination did not confirm the expected appointment.')
                db.execute(f'update bci_links set {op.dest_side}_id=?,{op.dest_side}_sig=? '
                           'where pair=? and origin=? and original=?',(result.id,c.sig(result),p,*op.family))
                if op.dest_side in 'ac':
                    db.execute(f'update bci_links set {op.dest_side}_time=? where pair=? and origin=? and original=?',
                               (c.digest(clock_values(result.value)),p,*op.family))
                db.execute('delete from bci_pending where pair=? and origin=? and original=? and dest=?',(p,*op.family,op.dest_side))
                changes[op.dest_side,result.id]=result
            elif op.kind=='update':
                target=changes.get((op.dest_side,op.target.id),op.target)
                history.attempted(db,run_id)
                if op.dest_side=='a':
                    dest.update_dispatch(target,op.payload,op.names)
                elif op.dest_side=='b':
                    dest.update(target,op.payload,busy_only=True)
                else:
                    dest.update(target,op.payload)
                result=dest.get(target.id)
                if not c.valid(result) or result.value!=op.payload or (op.dest_side=='b' and result.blocks_time is not True):
                    raise SyncError('The destination did not confirm the expected appointment.')
                db.execute(f'update bci_links set {op.dest_side}_sig=? where pair=? and origin=? and original=?',
                           (c.sig(result),p,*op.family))
                if op.dest_side in 'ac':
                    db.execute(f'update bci_links set {op.dest_side}_time=? where pair=? and origin=? and original=?',
                               (c.digest(clock_values(result.value)),p,*op.family))
                if op.dest_side=='a' and op.names is not None:
                    db.execute('update bci_links set crew_sig=? where pair=? and origin=? and original=?',
                               (c.digest(op.names),p,*op.family))
                changes[op.dest_side,result.id]=result
            elif op.kind=='delete':
                history.attempted(db,run_id)
                if not dest.delete(op.target):
                    raise SyncError('The destination did not confirm the deletion.')
                changes[op.dest_side,op.target.id]=None
            elif op.kind=='close':
                db.execute('update bci_links set closed=1 where pair=? and origin=? and original=?',(p,*op.family))
                db.execute('delete from bci_pending where pair=? and origin=? and original=?',(p,*op.family))
            elif op.kind=='baseline':
                fresh={s:changes.get((s,e.id),e) for s,e in op.guards}
                db.execute('update bci_links set a_sig=?,c_sig=?,a_time=?,c_time=? where pair=? and origin=? and original=?',
                           (c.sig(fresh['a']),c.sig(fresh['c']),c.digest(clock_values(fresh['a'].value)),
                            c.digest(clock_values(fresh['c'].value)),p,*op.family))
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
