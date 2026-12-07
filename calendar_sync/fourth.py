"""A fourth Outlook calendar sends appointments into an existing BCI group."""
from collections import defaultdict
import json

from . import core as c
from .providers import SyncError

SIDES='abcd'


def attach(pair_id,name,form):
    from . import bci_group
    with c.exclusive(),c.db() as db:
        row=c.get_pair(db,pair_id)
        cfg=c.configuration(db)
        if (row['archived'] or row['d'] or not row['bci_all_sources'] or
                not bci_group.check_layout({s:cfg.get(row[s],{}) for s in 'abc'}) or
                cfg.get(row['b'],{}).get('kind')!='outlook'):
            raise SyncError('Use an existing full BCI group with two Outlook calendars and no fourth sender.')
        if cfg.get(name,{}).get('kind')!='outlook':
            raise SyncError('Choose an Outlook connection for the fourth calendar.')
        for s in 'abc':
            if c.identity(cfg[row[s]])!=row[s+'_identity']:
                raise SyncError('A group connection changed. No changes made.')
        identity=c.identity(cfg[name])
        base={row[s+'_identity']:s for s in 'abc'}
        if identity in base:
            raise SyncError('The fourth Outlook calendar must be different.')
        retire=[]
        for other in db.execute('select * from pairs where id!=? and archived=0',(pair_id,)):
            slots={other[s+'_identity']:s for s in SIDES if other[s]}
            if identity not in slots or not (base.keys() & slots.keys()):
                continue
            if other['c'] or other['d'] or form.get('retire')!='yes':
                raise SyncError('A sync already connects this sender to a group calendar. Confirm retirement of its old two-calendar sync.')
            if db.execute('select 1 from pending where pair=?',(other['id'],)).fetchone():
                raise SyncError('The old sync has an unconfirmed copy. Resolve it before moving the calendar.')
            source_slot=slots[identity]
            dest_slot=c.other(source_slot)
            retire.append((other['id'],source_slot,dest_slot,base[other[dest_slot+'_identity']]))
        pre,suf=c.normalize_affixes(form.get('d_title_prefix',''),form.get('d_title_suffix',''))
        initial_affixes=c.origin_affixes({'d_title_prefix':pre,'d_title_suffix':suf},'d',row['origin_affixes'])
        for old,source_slot,dest_slot,side in retire:
            for link in db.execute('select * from links where pair=?',(old,)).fetchall():
                # Preserve reverse copies in the retired job so they cannot
                # be imported as fresh originals from D. Never infer ownership.
                if link['copy_side']!=dest_slot:
                    continue
                if link['busy_only']:
                    raise SyncError('The old sync contains Busy-only copies made from the fourth calendar. Keep that sync intact until its privacy rules are reviewed.')
                if db.execute(f'select 1 from bci_links where pair=? and {side}_id=?',
                              (pair_id,link[dest_slot])).fetchone():
                    raise SyncError('A prior copy is already linked to another booking in this group. No changes made.')
                copied_prefix,copied_suffix=(link['title_prefix'],link['title_suffix']) if link['decorated_side']==dest_slot else ('','')
                key=link[source_slot]
                db.execute("insert or ignore into bci_links(pair,origin,original,d_id,d_sig,title_prefix,title_suffix) values(?,'d',?,?,?,?,?)",
                           (pair_id,key,key,link[source_slot+'_sig'],copied_prefix,copied_suffix))
                l=db.execute("select * from bci_links where pair=? and origin='d' and original=?",(pair_id,key)).fetchone()
                if (l[side+'_id'] or l['d_sig']!=link[source_slot+'_sig'] or
                        (l['title_prefix'],l['title_suffix'])!=(copied_prefix,copied_suffix)):
                    raise SyncError('Prior copies disagree about their original or title labels. No changes made.')
                db.execute(f"update bci_links set {side}_id=?,{side}_sig=? where pair=? and origin='d' and original=?",
                           (link[dest_slot],link[dest_slot+'_sig'],pair_id,key))
                db.execute('delete from links where pair=? and a=? and b=?',(old,link['a'],link['b']))
            db.execute("update pairs set archived=1,auto=0,armed=0,status=? where id=?",
                       ('Retired when the fourth Outlook calendar joined a BCI group.',old))
        db.execute('update pairs set d=?,d_identity=?,d_delete=?,origin_affixes=?,auto=0,armed=0,status=? where id=?',
                   (name,identity,int(form.get('delete_all')=='yes'),initial_affixes,
                    'Fourth sender added. Preview before writing; automatic sync is paused.',pair_id))
        db.execute('delete from bci_missing_originals where pair=?',(pair_id,))


def remember_versions(db,p,family,events,*,only_new=False):
    row=db.execute('select d_versions from bci_links where pair=? and origin=? and original=?',(p,*family)).fetchone()
    known=json.loads(row['d_versions'])
    for side,event in events.items():
        if event.version and (not only_new or not known.get(side)):
            known[side]=event.version
    db.execute('update bci_links set d_versions=? where pair=? and origin=? and original=?',
               (c.serialize(known),p,*family))


def still_absent(remote,side,event_id):
    if side=='c':
        return remote[side].get(event_id) is None and remote[side].deleted(event_id)
    return (hasattr(remote[side],'mailbox_has') and remote[side].get(event_id) is None
            and not remote[side].mailbox_has(event_id))


def plan(row,remote,scans,foreign,links,pending,markers,previous,observations,now,observe_auto,hold):
    from .bci_group import Op, DELETE_CONFIRM_SECONDS, DELETE_OBSERVATION_TTL, eligible, etag
    destinations='abc'
    result=[]
    lookups=0
    existing={key:x for (side,key),x in links.items() if side=='d'}
    ids_for_event={s:{x[s+'_id'] for x in links.values() if x[s+'_id']} for s in SIDES}
    nearby={s:defaultdict(set) for s in destinations}
    stamps=set(c.source_affixes(row).values())|{
        (x['title_prefix'],x['title_suffix']) for x in existing.values()}
    for s in destinations:
        for e in scans[s].values():
            if c.valid(e):
                nearby[s][c.coarse(e)].add(e.id)
                for affix in stamps:
                    bare=c.undecorate(e.value,*affix)
                    if bare is not None:
                        nearby[s][c.coarse_value(bare)].add(e.id)
    unlinked=set()
    for event_id,e in scans['d'].items():
        if event_id in ids_for_event['d'] or event_id in foreign['d'] or not eligible(e):
            continue
        if e.marker:
            hold('An unlinked copy on the fourth calendar is not an original.',e,calendar='d')
        else:
            unlinked.add(event_id)
    for key in sorted(set(existing)|unlinked):
        family=('d',key)
        link=existing.get(key)
        if link and link['closed']:
            continue
        ids={s:link[s+'_id'] if link else key if s=='d' else None for s in SIDES}
        live={s:scans[s].get(ids[s]) for s in SIDES}
        if not any(live.values()):
            continue
        for s in SIDES:
            if ids[s] and live[s] is None:
                lookups+=1
                if lookups>150:
                    raise SyncError('Too many fourth-calendar links are outside the window. Review before retrying.')
                live[s]=remote[s].get(ids[s])
        original=live['d']
        versions=json.loads(link['d_versions']) if link else {}
        pending_family={s:pending['d',key,s] for s in destinations if ('d',key,s) in pending}
        guards=tuple((s,e) for s,e in live.items() if e is not None)
        missing=tuple((s,ids[s]) for s in SIDES if ids[s] and live[s] is None)
        affected=original or next((e for _,e in guards if c.valid(e)),None)
        if missing:
            can_delete=(observe_auto and row['d_delete'] and not pending_family and
                        not (original and original.mirror_only) and
                        all(eligible(e) and not e.mirror_only and bool(e.version) and e.version==versions.get(s)
                            and (s=='d' or bool(e.marker))
                            and (s!='c' or e.bci_kind=='appointment') and
                            c.sig(e)==link[s+'_sig'] for s,e in guards) and
                        all(still_absent(remote,s,event_id) for s,event_id in missing))
            if not can_delete:
                hold('A fourth-calendar link is missing. No linked appointment was deleted.',affected,calendar=missing[0][0])
                continue
            digest=c.digest([missing,[(s,etag(e)) for s,e in guards]])
            old=previous.get(family)
            first=old['first_seen'] if (old and old['evidence']==digest and
                       0<=now-old['first_seen']<DELETE_OBSERVATION_TTL) else now
            observations[family]=(digest,first)
            if now-first<DELETE_CONFIRM_SECONDS:
                hold('Waiting for a second check before removing all linked appointments.',affected,calendar=missing[0][0])
                continue
            for s,e in guards:  # Original is last; the source remains intact if an earlier write fails.
                result.append(Op('delete',missing[0][0],s,family,e.value,target=e,guards=guards,absences=missing))
            result.append(Op('close',missing[0][0],missing[0][0],family,{'title':'','start':''},guards=guards,absences=missing))
            continue
        if not eligible(original) or original.id in foreign['d']:
            hold('The fourth-calendar original is no longer eligible to copy.',affected,calendar='d')
            continue
        if any(not eligible(e) or e.mirror_only or (s=='c' and e.bci_kind!='appointment')
               for s,e in guards if s!='d'):
            hold('A destination is no longer an eligible standalone copy. No changes made.',original,calendar='d')
            continue
        prefix,suffix=(link['title_prefix'],link['title_suffix']) if link else c.source_affixes(row)['d']
        batch=[]
        for s in destinations:
            value=original.value if s=='c' else c.decorate(original.value,prefix,suffix)
            target=live[s]
            journal=pending_family.get(s)
            if target:
                if c.sig(target)!=link[s+'_sig']:
                    hold('A destination copy was edited. Make schedule edits on the fourth calendar.',target,calendar=s)
                    break
                if target.value!=value:
                    batch.append(Op('update','d',s,family,value,original,target,guards))
                continue
            if journal:
                found=markers[s].get(journal['marker'])
                if (not found or not eligible(found) or found.value!=value or
                        (s=='c' and found.bci_kind!='appointment') or found.id in ids_for_event[s]):
                    hold('An earlier fourth-calendar copy could not be verified. No retry performed.',original,calendar=s)
                    break
                batch.append(Op('recover','d',s,family,value,original,found,guards,marker=journal['marker']))
                continue
            if c.coarse(original) in nearby[s] or c.coarse_value(value) in nearby[s]:
                hold('A similar appointment already exists. No duplicate was created.',original,calendar=s)
                break
            batch.append(Op('create','d',s,family,value,original,guards=guards,prefix=prefix,suffix=suffix))
        else:
            if link and (c.sig(original)!=link['d_sig'] or original.version!=versions.get('d')
                         or any(not versions.get(s) for s,_ in guards)):
                batch.append(Op('baseline','d','d',family,original.value,original,guards=guards))
            result.extend(batch)
    return result
