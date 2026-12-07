"""Three-calendar reconciliation using one event family, never a triangle of pairs."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from uuid import uuid4

from . import core as c, history
from .providers import SyncError, require_same

SIDES = 'abc'
MODE_LABEL = 'Three-way: all three calendars'
SCHEMA = """
create table if not exists group_members(
 pair integer not null, origin_side text not null, origin_id text not null,
 side text not null, event_id text not null, sig text not null,
 prefix text not null, suffix text not null, busy integer not null,
 primary key(pair,origin_side,origin_id,side), unique(pair,side,event_id));
create table if not exists group_pending(
 pair integer not null, origin_side text not null, origin_id text not null,
 side text not null, marker text not null, payload_sig text not null,
 prefix text not null, suffix text not null, busy integer not null,
 primary key(pair,origin_side,origin_id,side), unique(pair,marker));
create table if not exists group_parked(
 pair integer not null, side text not null, event_id text not null,
 primary key(pair,side,event_id));
"""


def validate_rules(rule, form):
    if rule[0] != 'both':
        raise SyncError('A three-calendar group must use two-way sync. Choose Two-way to continue.')
    policy = form.get('c_copy_policy', 'details')
    if policy not in c.COPY_MODES:
        raise SyncError('Choose how much information to copy from the third calendar.')
    return policy


def configure(db, row, rule, form, affixes):
    from . import bci_group
    full=outlook_deletes=0
    if c.configuration(db).get(row['c'],{}).get('kind')=='bci':
        full=bci_group.validate(rule,form,existing=row['bci_all_sources'])
        setting=form.get('bci_outlook_deletes',str(row['bci_outlook_deletes']))
        if setting not in ('0','1'):
            raise SyncError('Choose how to handle deletion of Outlook originals.')
        outlook_deletes=int(setting)
    d_delete=row['d_delete']
    if row['d']:
        if not full:
            raise SyncError('Keep all three calendars active while the fourth sender is attached.')
        d_value=form.get('d_delete',str(d_delete))
        if d_value not in ('0','1'):
            raise SyncError('Choose whether to remove linked fourth-calendar appointments.')
        d_delete=int(d_value)
    policy = validate_rules(rule, form)
    mirrors=c.outlook_mirror_setting(form,row['outlook_mirrors'])
    if (*c.pair_rules(row), row['c_copy_policy'], row['origin_affixes'], row['bci_all_sources'], row['bci_outlook_deletes'], row['outlook_mirrors'], row['d_delete']) == (*rule, policy, affixes, full, outlook_deletes, mirrors, d_delete):
        return False
    db.execute('update pairs set sync_mode=?,title_prefix=?,title_suffix=?,a_copy_policy=?,b_copy_policy=?,'
               'c_copy_policy=?,origin_affixes=?,bci_all_sources=?,bci_outlook_deletes=?,outlook_mirrors=?,d_delete=?,auto=0,armed=0,status=? where id=?',
               (*rule, policy, affixes,full,outlook_deletes,mirrors,d_delete, 'Rules changed. Automatic sync is paused; run a fresh preview.', row['id']))
    db.execute('delete from bci_missing_originals where pair=?',(row['id'],))
    return True


def expand(pair_id, third, form):
    with c.exclusive(), c.db() as db:
        row = c.get_pair(db, pair_id)
        if row['c'] or row['archived'] or row['sync_mode'] != 'both':
            raise SyncError('Only an existing two-way pair can be expanded to three calendars.')
        cfg = c.configuration(db)
        if third not in cfg:
            raise SyncError('Select a configured third calendar.')
        if cfg[third]['kind']=='bci':
            raise SyncError('Start a dedicated Outlook dispatch group for BCI Ops. Existing pair links cannot be reused.')
        if any(row[s] not in cfg or c.identity(cfg[row[s]]) != row[s+'_identity'] for s in 'ab'):
            raise SyncError('A connection now points to a different calendar. No changes made.')
        identity = c.identity(cfg[third])
        c.assert_distinct_routes(db,[row['a_identity'],row['b_identity'],identity],excluding=pair_id)
        policy = validate_rules(c.pair_rules(row), form)
        if db.execute('select 1 from pending where pair=? limit 1', (pair_id,)).fetchone():
            raise SyncError('This pair has unconfirmed copies. Reconcile them in the pair before expanding.')
        for link in db.execute('select * from links where pair=?', (pair_id,)):
            side = link['copy_side'] or link['decorated_side']
            if side not in ('a', 'b'):
                db.executemany('insert into group_parked values(?,?,?)',
                               [(pair_id, k, link[k]) for k in 'ab'])
                continue
            origin = c.other(side)
            pre, post = (link['title_prefix'], link['title_suffix']) if link['decorated_side'] == side else ('', '')
            for k in 'ab':
                # Original pair signatures are value-only; group busy members separately
                # validate availability before accepting any future changes.
                put(db, pair_id, (origin, link[origin]), k, link[k], link[k+'_sig'],
                    pre if k == side else '', post if k == side else '', bool(link['busy_only'] and k == side))
        db.execute('update pairs set c=?,c_identity=?,c_copy_policy=?,origin_affixes=?,auto=0,armed=0,status=? where id=?',
                   (third, identity, policy, c.origin_affixes(form,'c',row['origin_affixes']), 'Third calendar added. Automatic sync is paused; run a fresh preview.', pair_id))


def put(db, p, family, side, event_id, signature, prefix='', suffix='', busy=False):
    stored = db.execute('insert into group_members values(?,?,?,?,?,?,?,?,?) '
               'on conflict(pair,origin_side,origin_id,side) do update set '
               'sig=excluded.sig,prefix=excluded.prefix,suffix=excluded.suffix,busy=excluded.busy '
               'where group_members.event_id=excluded.event_id',
               (p, *family, side, event_id, signature, prefix, suffix, int(busy)))
    if stored.rowcount != 1:
        raise SyncError('A linked appointment changed identity. Review the calendars before retrying.')


@dataclass(frozen=True)
class Op:
    kind: str
    side: str
    dest_side: str
    family: tuple
    source: object
    target: object
    payload: dict
    prefix: str = ''
    suffix: str = ''
    busy: bool = False
    marker: str = ''
    guards: tuple = field(default_factory=tuple)

    def fingerprint(self):
        def state(event):
            return [event.id, event.version, event.value, event.blocks_time, event.marker, event.mirror_only] if event else None
        return [self.kind, self.side, self.dest_side, self.family, state(self.source), state(self.target),
                self.payload, self.prefix, self.suffix, self.busy, self.marker,
                [[s, state(e)] for s, e in self.guards]]


def plan(db, row, remote):
    p = row['id']
    affixes = c.source_affixes(row)
    policies = {s: row[s+'_copy_policy'] == 'busy' for s in SIDES}
    start, end = c.range_now()
    snapshots = {s: remote[s].snapshot(start, end) for s in SIDES}
    foreign = c.foreign_copy_ids(db,row,snapshots)
    markers = {s: {} for s in SIDES}
    nearby = {s: defaultdict(set) for s in SIDES}
    exclusions = Counter()
    for s, events in snapshots.items():
        for e in events.values():
            if e.marker and e.id not in foreign[s]:
                if e.marker in markers[s]:
                    raise SyncError('A provider returned duplicate sync identifiers. No changes applied.')
                markers[s][e.marker] = e
            if c.valid(e):
                nearby[s][c.coarse(e)].add(e.id)
                for stamp in set(affixes.values()):
                    bare = c.undecorate(e.value, *stamp)
                    if bare is not None:
                        nearby[s][c.coarse_value(bare)].add(e.id)
            if e.id in foreign[s]:
                exclusions['Copy managed by another sync'] += 1
            elif not c.valid(e):
                exclusions[e.skip_reason or 'Unsupported event or missing information'] += 1
    members, pending = defaultdict(dict), defaultdict(dict)
    parked = {(r['side'], r['event_id']) for r in db.execute('select * from group_parked where pair=?', (p,))}
    known = set(parked)|{(s,k) for s,keys in foreign.items() for k in keys}
    for m in db.execute('select * from group_members where pair=?', (p,)):
        members[m['origin_side'], m['origin_id']][m['side']] = m
        known.add((m['side'], m['event_id']))
    claimed = set(known)
    for journal in db.execute('select * from group_pending where pair=?', (p,)):
        family = (journal['origin_side'], journal['origin_id'])
        pending[family][journal['side']] = journal
        copy = markers[journal['side']].get(journal['marker'])
        if copy:
            known.add((journal['side'], copy.id))
    held, skipped, examples = [], Counter(), []

    def title(e, mask=False):
        return ('Busy' if mask or any(policies.values())
                else e.value['title']) if c.valid(e) else ''

    def hold(reason, e=None, mask=False):
        t = title(e, mask)
        held.append(dict(reason=reason, title=t, history_title=t))

    def skip(reason, e, mask=False):
        skipped[reason] += 1
        if len(examples) < 35:
            examples.append((reason, title(e, mask)))

    for s, key in sorted(parked):
        e = snapshots[s].get(key)
        if c.valid(e):
            hold('An old pair link has no confirmed original. It was kept unchanged.', e)

    # Unlinked, lookalike originals are ambiguous, not automatically merged.
    for s in SIDES:
        for key, e in snapshots[s].items():
            if (s, key) in known or not c.valid(e):
                continue
            if e.marker:
                hold('A bridge copy has no matching link. It will not be copied again.', e)
                continue
            if any(c.coarse(e) in nearby[d] for d in SIDES if d != s):
                hold('A similar appointment already exists on another calendar. No duplicate created.', e)
                continue
            members[s, key] = {}

    batches = {}
    for family, linked in sorted(members.items()):
        origin, key = family
        original = snapshots[origin].get(key)
        live = {s: snapshots[s].get(m['event_id']) for s, m in linked.items()}
        live[origin] = original
        if all(e is None for e in live.values()):
            continue
        if not all(c.valid(e) for e in live.values()):
            hold('A linked appointment is missing, outside the window, or no longer eligible. No changes made.',
                 next((e for e in live.values() if c.valid(e)), None), mask=any(m['busy'] for m in linked.values()))
            continue
        guards = tuple(sorted(live.items()))
        edits = {}
        failed = False
        for s, e in live.items():
            m = linked.get(s)
            if not m:
                continue
            if s!=origin and (e.mirror_only or (original.mirror_only and c.sig(e)!=m['sig'])):
                hold('Original meetings and recurring events are copy-only. Edited copies do not sync back.',e)
                failed=True
                break
            if m['busy']:
                if c.sig(e) != m['sig'] or e.blocks_time is not True:
                    hold('A Busy-only copy was edited. Restore it before syncing this appointment.', e, mask=True)
                    failed = True
                    break
            elif c.sig(e) != m['sig']:
                bare = c.undecorate(e.value, m['prefix'], m['suffix'])
                if bare is None or (s != origin and policies[origin]):
                    hold('A copied title was edited while its decoration or privacy rule needs review.', e)
                    failed = True
                    break
                edits[s] = bare
        if failed:
            continue
        if len({c.digest(v) for v in edits.values()}) > 1:
            hold('More than one calendar made conflicting edits. Make the edits match before syncing.', original)
            continue
        source = origin if not edits or origin in edits else next(iter(edits))
        value = edits[source] if edits else original.value
        batch = []
        blocked = False
        for dest in SIDES:
            m = linked.get(dest)
            if dest == origin and not edits:
                continue
            if dest == origin and not m:
                continue
            target = live.get(dest)
            journal = pending.get(family, {}).get(dest)
            old_busy = bool(m['busy'] if m else journal['busy'] if journal else False)
            busy = dest != origin and (old_busy or policies[origin])
            masking = busy and not old_busy and m is not None
            if busy and original.blocks_time is False:
                if target or journal:
                    hold('The original is Free. Its Busy-only copy was not changed or removed.', original, mask=True)
                else:
                    skip('Free events do not create Busy-only blocks', original, mask=True)
                continue
            pp, ss = (('', '') if dest == origin else affixes[origin] if masking else
                      (m['prefix'], m['suffix']) if m else affixes[origin])
            if journal:
                pp, ss = journal['prefix'], journal['suffix']
            payload = (c.busy_value if busy else c.decorate)(value, pp, ss)
            if journal:
                recovered = markers[dest].get(journal['marker'])
                if (journal['payload_sig'] != c.digest(payload) or busy != old_busy
                    or (recovered and (not c.valid(recovered) or (dest, recovered.id) in claimed
                        or recovered.value != payload or (busy and recovered.blocks_time is not True)))):
                    hold('An unconfirmed copy no longer matches the plan. Review it before retrying.', original, mask=busy)
                    blocked = True
                    break
                if recovered:
                    target = recovered
                elif getattr(remote[dest], 'ambiguous_create_hold', False):
                    hold('A prior Outlook create could not be verified. Check the calendar before retrying.', original, mask=busy)
                    blocked = True
                    break
            if target is not None:
                if target.value != payload or (busy and target.blocks_time is not True):
                    kind = 'mask' if masking else 'update'
                elif m is None or c.sig(target) != m['sig'] or masking:
                    kind = 'record'
                else:
                    continue
            else:
                if any(k in nearby[dest] for k in (c.coarse_value(value), c.coarse_value(payload))):
                    hold('A similar appointment already exists at the destination. No duplicate created.', original, mask=busy)
                    blocked = True
                    break
                kind = 'create'
            batch.append(Op(kind, source, dest, family, live[source], target, payload, pp, ss,
                            busy, journal['marker'] if journal else '', guards))
        if not blocked and batch:
            # Save the changed source baseline last. If a run is interrupted after one
            # write, the remaining calendars can still reconcile from the same edit.
            batches[family] = sorted(batch, key=lambda op: op.kind == 'record')

    projected = defaultdict(set)
    for family, batch in batches.items():
        for op in batch:
            if op.kind == 'create':
                projected[op.dest_side, c.coarse_value(op.payload)].add(family)
    conflicts = {f for families in projected.values() if len(families) > 1 for f in families}
    for family in sorted(conflicts):
        hold('Two originals would create matching copies on a calendar. No duplicate created.',
             snapshots[family[0]].get(family[1]))
    return [op for f, batch in batches.items() if f not in conflicts for op in batch], held, exclusions, skipped, examples


def run(db, row, *, apply, expected, auto):
    p = row['id']
    run_id = history.begin(db, p, 'group', auto) if apply else None
    try:
        remote = c.clients(row, c.configuration())
        ops, held, exclusions, skipped, examples = plan(db, row, remote)
        limit=c.write_limit()
        info = dict(
            fingerprint=c.digest([[row[k] for k in ('a_identity','b_identity','c_identity','title_prefix',
                                                      'title_suffix','origin_affixes','a_copy_policy','b_copy_policy','c_copy_policy','outlook_mirrors')],
                                  [op.fingerprint() for op in ops]]),
            total=len(ops), writes=sum(op.kind in c.WRITE_KINDS for op in ops),
            write_limit=limit, preview_count=len(ops),
            entries=[dict(op=o.kind, side=o.side, dest_side=o.dest_side, title=o.payload['title'],
                          start=o.payload['start']) for o in c.visible_operations(ops,limit)],
            held=[{k:v for k,v in h.items() if k!='history_title'} for h in held[:35]],
            held_count=len(held), excluded=sum(exclusions.values()))
        if not apply:
            return info
        history.planned(db, run_id, ops, held, exclusions, skipped, examples)
        if not auto and info['fingerprint'] != expected:
            raise SyncError('The plan changed since your preview. Review a new preview before syncing.')
        c.require_write_limit(ops,auto)
        confirmed = {}
        for op in ops:
            for side, guard in op.guards:
                require_same(confirmed.get((side, guard.id), guard), remote[side].get(guard.id))
            target, dest = op.target, remote[op.dest_side]
            if target and not any(s == op.dest_side for s, _ in op.guards):
                require_same(target, dest.get(target.id))
            if op.kind == 'create':
                marker = op.marker or uuid4().hex
                if not op.marker:
                    origin, key = op.family
                    if not db.execute('select 1 from group_members where pair=? and side=? and event_id=?',
                                      (p, origin, key)).fetchone():
                        original = dict(op.guards)[origin]
                        put(db, p, op.family, origin, key, c.sig(original))
                    db.execute('insert into group_pending values(?,?,?,?,?,?,?,?,?)',
                               (p, *op.family, op.dest_side, marker, c.digest(op.payload), op.prefix, op.suffix, int(op.busy)))
                    db.commit()
                history.attempted(db, run_id)
                result = dest.get(dest.create(op.payload, marker, busy_only=True) if op.busy
                                  else dest.create(op.payload, marker))
            elif op.kind in ('update','mask'):
                history.attempted(db, run_id)
                if op.busy:
                    dest.update(target, op.payload, busy_only=True)
                else:
                    dest.update(target, op.payload)
                result = dest.get(target.id)
            else:
                result = dest.get(target.id)
                require_same(target, result)
            if not c.valid(result) or result.value != op.payload or (op.busy and result.blocks_time is not True):
                raise SyncError('Provider did not confirm the expected appointment after the operation. Review the calendars.')
            put(db, p, op.family, op.dest_side, result.id, c.sig(result), op.prefix, op.suffix, op.busy)
            db.execute('delete from group_pending where pair=? and origin_side=? and origin_id=? and side=?',
                       (p, *op.family, op.dest_side))
            db.commit()
            confirmed[op.dest_side, result.id] = result
            history.applied(db, run_id, op.kind != 'record')
        if not auto:
            db.execute('update pairs set armed=1 where id=?', (p,))
        c.status(db, p, f'{len(ops)} applied; {len(held)} held for review; {sum(exclusions.values())+sum(skipped.values())} skipped.')
        history.finish(db, run_id)
        return {**info, 'applied':len(ops)}
    except Exception as e:
        if run_id is not None:
            c.status(db, p, history.failure(e))
            history.finish(db, run_id, e)
        raise
