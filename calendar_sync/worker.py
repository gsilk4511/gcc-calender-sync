"""Optional separate polling process; does not change the legacy feed."""
import logging
import os
import time

from . import core
from .providers import SyncError

LOG=logging.getLogger('calendar-sync-worker')

def main():
    logging.basicConfig(level=os.getenv('LOG_LEVEL','INFO'))
    interval=max(60,int(os.getenv('SYNC_INTERVAL_SECONDS','300')))
    while True:
        with core.db() as c:
            active=[r['id'] for r in c.execute('select id from pairs where auto=1')]
        for p in active:
            try:
                result=core.run(p,apply=True,auto=True)
                if result:
                    LOG.info('Pair %d: %d applied, %d held.',p,result['applied'],result['held_count'])
            except SyncError as e:
                LOG.warning('Pair %d: %s',p,e)
            except Exception as e:
                LOG.error('Pair %d: unexpected error (%s).',p,type(e).__name__)
        time.sleep(interval)

if __name__=='__main__':
    main()
