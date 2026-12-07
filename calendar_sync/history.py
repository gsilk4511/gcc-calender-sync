"""Bounded, local calendar run log. Never stores tokens or provider event IDs."""
from collections import Counter
from datetime import datetime, timezone
import json
import re

from .providers import RemoteError, SyncError

SCHEMA="""
create table if not exists sync_run_history(
 id integer primary key, pair_id integer not null, trigger text not null, direction text not null,
 started_at text not null, finished_at text, state text not null, result text not null default '',
 planned integer, attempted integer not null default 0, writes integer not null default 0,
 applied integer not null default 0, held integer, skipped integer,
 entries_json text not null default '[]', reasons_json text not null default '{}');
create index if not exists sync_run_history_pair on sync_run_history(pair_id,id desc);
"""
LIMIT=100
MAX_DETAILS=170

def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')

def begin(c,p,mode,auto):
    when=now()
    c.execute("update sync_run_history set state='interrupted',finished_at=?,result=? "
              "where pair_id=? and state='running'",(when,'Run did not reach completion. Preview before retrying.',p))
    run=c.execute("insert into sync_run_history(pair_id,trigger,direction,started_at,state) values(?,?,?,?,'running')",
                  (p,'automatic' if auto else 'manual',mode,when)).lastrowid
    c.execute('delete from sync_run_history where pair_id=? and id not in '
              '(select id from sync_run_history where pair_id=? order by id desc limit ?)',(p,p,LIMIT))
    c.commit()
    return run

def clean_title(title):
    return re.sub(r'[\x00-\x1f\x7f]',' ',str(title or '')).strip()[:200]

def planned(c,id,ops,held,exclusions,skipped,skipped_examples):
    reasons=Counter('Held: '+x['reason'] for x in held)
    reasons.update({'Skipped: '+k:v for k,v in (exclusions+skipped).items()})
    items=[{'kind':o.kind,'side':o.side,'dest_side':getattr(o,'dest_side',None),'title':clean_title(o.payload['title'])} for o in ops[:100]]
    items.extend({'kind':'held','title':clean_title(x['history_title']),'reason':x['reason'],
                  'calendar':x.get('calendar')} for x in held[:35])
    items.extend({'kind':'skipped','title':clean_title(title),'reason':reason}
                 for reason,title in skipped_examples[:35])
    c.execute('update sync_run_history set planned=?,held=?,skipped=?,entries_json=?,reasons_json=? where id=?',
              (len(ops),len(held),sum(exclusions.values())+sum(skipped.values()),
               json.dumps(items[:MAX_DETAILS],ensure_ascii=False),json.dumps(dict(reasons),ensure_ascii=False),id))
    c.commit()

def attempted(c,id):
    c.execute('update sync_run_history set attempted=attempted+1 where id=?',(id,))
    c.commit()

def applied(c,id,write):
    c.execute('update sync_run_history set applied=applied+1,writes=writes+? where id=?',(int(write),id))
    c.commit()

def failure(e):
    # Only predetermined text is stored. Raw provider responses and exception text stay out of history.
    if isinstance(e,RemoteError):
        return f'A calendar provider returned HTTP {int(e.status)}. Check its access or availability.'
    if isinstance(e,SyncError):
        message=str(e).lower()
        choices=[
            ('plan changed','The preview became stale. Review a fresh preview.'),
            ('write limit','The write limit was reached. Review the preview, shorten the sync window, or adjust the applicable write limit.'),
            ('deletion limit','The automatic deletion limit was reached. Review a manual preview instead.'),
            ('did not confirm','The destination did not confirm the expected write. Review the calendars.'),
            ('changed since','An appointment changed during the run. Review it and preview again.'),
            ('expired or was revoked','A provider sign-in expired or was revoked. Reconnect the account.'),
            ('timed out','A provider timed out or could not be reached. Preview before retrying.'),
            ('did not provide','The provider did not supply the version required to update safely.'),
            ('encryption key','The connection credentials could not be unlocked. Check the stored encryption key.'),
            ('different calendar','A connection now points to a different calendar. No further changes were made.'),
            ('pagination limit','The provider listing exceeded the safe pagination limit.'),
        ]
        for substring,public in choices:
            if substring in message:return public
    return 'Sync could not continue. Check connection access and preview before retrying.'

def finish(c,id,error=None):
    attempted_count=c.execute('select attempted from sync_run_history where id=?',(id,)).fetchone()[0]
    state=('partial' if attempted_count else 'failed') if error else 'completed'
    result=failure(error) if error else ''
    c.execute('update sync_run_history set finished_at=?,state=?,result=? where id=?',(now(),state,result,id))
    c.commit()

def read(c,p,page,size=25):
    rows=c.execute('select * from sync_run_history where pair_id=? order by id desc limit ? offset ?',
                   (p,size+1,(page-1)*size)).fetchall()
    result=[]
    for item in rows[:size]:
        row=dict(item)
        row['entries']=json.loads(row.pop('entries_json'))
        row['reasons']=sorted(json.loads(row.pop('reasons_json')).items(),key=lambda i:(-i[1],i[0]))
        row['applied_show']=min(row['applied'],100)
        result.append(row)
    return result,len(rows)>size
