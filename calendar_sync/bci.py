"""BCI private calendar service. The network destination is administrator-pinned."""
import os
import re
from urllib.parse import urlsplit

from .providers import Event, HTTP, SyncError, credential, dt, iso, normalized, part, require_same

IDENTITY = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,119}\Z')
SECRET = re.compile(r'[A-Za-z0-9_-]{32,160}\Z')


def approved_origin():
    value = os.getenv('SYNC_BCI_ORIGIN', '').rstrip('/')
    try:
        u = urlsplit(value)
        if (u.scheme not in ('http', 'https') or not u.hostname or u.username or u.password
                or u.path or u.query or u.fragment or not u.port
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}',u.hostname)
                or (u.scheme == 'http' and os.getenv('SYNC_BCI_PRIVATE_HTTP') != '1')):
            raise ValueError
        return value
    except ValueError:
        raise SyncError('Set SYNC_BCI_ORIGIN to the approved private host and port. Private Docker HTTP requires explicit opt-in.') from None


class BCI(HTTP):
    def __init__(self, config):
        super().__init__('BCI Ops')
        self.session.trust_env = False
        self.identity = config.get('calendar_id', '')
        if not IDENTITY.fullmatch(self.identity):
            raise SyncError('Enter the BCI Ops calendar connection ID.')
        origin = approved_origin()
        if config.get('origin') != origin:
            raise SyncError('The BCI connection no longer points to the approved private origin.')
        self.base = origin + '/api/calendar-sync/v1'
        token = credential(config,'token','secret_env')
        if not SECRET.fullmatch(token):
            raise SyncError('Enter a valid BCI calendar service token.')
        self.headers = {'Authorization':'Bearer '+token,'X-BCI-Calendar-ID':self.identity,'Accept':'application/json'}

    def api(self, method, path, *, accepted=(200,), **kwargs):
        return self.request(method,self.base+path,accepted=accepted,headers=self.headers,**kwargs)

    def check(self):
        if self.json(self.api('GET','/status')) != {'id':self.identity,'version':1}:
            raise SyncError('BCI Ops did not confirm the expected calendar API.')

    def enable_expanded_scope(self):
        # This header is sent only by explicitly enabled three-source groups.
        # An older BCI service must not quietly preview against a partial scope.
        self.headers['X-BCI-Calendar-Scope']='all'
        status=self.json(self.api('GET','/status'))
        if status.get('id')!=self.identity or status.get('version')!=1 or status.get('scope') not in ('all','allowlist'):
            raise SyncError('Three-source sync needs BCI Ops 0.10.42 or later for automatic booking discovery.')

    def parse(self, row):
        try:
            v = row['value']
            value = normalized(v['title'],dt(v['start']),dt(v['end']),location=v['location'])
            if not value or v.get('all_day') or row['kind'] not in ('visit','appointment'):
                raise ValueError
            return Event(row['id'],value,row['version'],row.get('marker',''),True,
                         crew=tuple(str(name) for name in row['crew']),bci_kind=row['kind'],workorder=row.get('orderId',''))
        except (AttributeError,KeyError,TypeError,ValueError):
            raise SyncError('BCI Ops returned an invalid calendar event.') from None

    def snapshot(self, start, end):
        rows = self.json(self.api('GET','/events',params={'start':iso(start),'end':iso(end)}))['events']
        return {row['id']:self.parse(row) for row in rows}

    def get(self, key):
        r = self.api('GET','/events/'+part(key),accepted=(200,404,410))
        return self.parse(self.json(r)) if r.status_code == 200 else None

    def deleted(self, key):
        r = self.api('GET','/events/'+part(key),accepted=(200,404,410))
        return r.status_code == 410 and self.json(r).get('deleted') is True

    def workorders(self):
        return self.json(self.api('GET','/workorders'))['workorders']

    def create(self, value, marker, *, order_id=None):
        data = {'value':value,'marker':marker}
        if order_id:
            data['orderId'] = order_id
        return self.parse(self.json(self.api('POST','/events',accepted=(201,),json=data)))

    def update(self, expected, value):
        current = self.get(expected.id)
        require_same(expected,current)
        return self.parse(self.json(self.api('PATCH','/events/'+part(expected.id),
            json={'value':value,'version':current.version})))

    def delete(self, expected):
        current = self.get(expected.id)
        require_same(expected,current)
        return self.json(self.api('DELETE','/events/'+part(expected.id),
            json={'version':current.version})).get('deleted') is True
