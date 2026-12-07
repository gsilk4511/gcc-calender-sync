"""Provider adapters. All mutations target explicit operator-configured calendars."""
import os
import html
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote, urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests

UTC = timezone.utc

class SyncError(Exception):
    """An actionable message that contains no credentials or calendar data."""

class RemoteError(SyncError):
    def __init__(self, service, status):
        self.status = status
        super().__init__(f'{service} returned HTTP {status}.')

def iso(value):
    return value.astimezone(UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')

def dt(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))

def string(value):
    return str(value or '').strip()

def required(key):
    value = os.getenv(key, '') if isinstance(key, str) else ''
    if not value:
        raise SyncError('A provider credential environment variable is missing.')
    return value

def credential(c,name,env_key):
    value=c.get('_credentials',{}).get(name)
    return value if value else required(c.get(env_key))

def part(value):
    return quote(str(value), safe='')

def safe_url(url, origin, *, directory=None):
    dest, base = urlsplit(url), urlsplit(origin)
    if (dest.scheme != 'https' or dest.netloc.lower() != base.netloc.lower()
            or dest.username or dest.password or dest.fragment):
        raise SyncError('Provider returned an unexpected URL.')
    if directory and (not dest.path.startswith(directory) or dest.path == directory
                      or re.search(r'\.\.|%2e|%2f|%5c|\\\\', dest.path, re.IGNORECASE)):
        raise SyncError('Provider returned a URL outside the calendar collection.')
    return url

@dataclass(frozen=True)
class Event:
    id: str
    value: dict | None
    version: str = ''
    marker: str = ''
    blocks_time: bool | None = None
    skip_reason: str = ''
    crew: tuple = ()
    bci_kind: str = ''
    workorder: str = ''
    mirror_only: bool = False

def normalized(title, start, end, *, all_day=False, location=''):
    if all_day:
        if type(start) is not date or type(end) is not date or end <= start:
            return None
        start, end = start.isoformat(), end.isoformat()
    else:
        if (not isinstance(start, datetime) or not isinstance(end, datetime)
                or not start.tzinfo or not end.tzinfo or end <= start or iso(end) <= iso(start)):
            return None
        start, end = iso(start), iso(end)
    return dict(title=string(title), start=start, end=end, all_day=bool(all_day), location=string(location))

def informative(data):
    return all(k in data for k in ('start','end'))

def resource_version(raw):
    return raw.get('@odata.etag') or raw.get('etag') or raw.get('changeKey') or ''

class HTTP:
    def __init__(self, name):
        self.name = name
        self.session = requests.Session()
        self.token = None

    def request(self, method, url, *, accepted=(200,), **kw):
        try:
            resp = self.session.request(method, url, allow_redirects=False, timeout=(6, 20), **kw)
        except requests.RequestException:
            raise SyncError(f'{self.name} request failed or timed out. Check connectivity; run Preview again.') from None
        if resp.status_code not in accepted:
            raise RemoteError(self.name, resp.status_code)
        return resp

    def json(self, response):
        try:
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError
            return data
        except ValueError:
            raise SyncError(f'{self.name} returned an unexpected response.') from None

class OAuth(HTTP):
    def api(self, method, url, *, accepted=(200,), headers=None, **kw):
        if not self.token:
            self.token = self.fetch_token()
        for attempt in range(2):
            try:
                return self.request(method, safe_url(url, self.origin), accepted=accepted, headers={
                    'Authorization': 'Bearer ' + self.token,
                    'Accept': 'application/json', **(headers or {})
                }, **kw)
            except RemoteError as e:
                if e.status != 401 or attempt:
                    raise
                self.token = self.fetch_token()

CREW_START,CREW_END='[BCI Crew]','[/BCI Crew]'
CREW_BLOCK=re.compile(r'\[BCI Crew\][^<>]*\[/BCI Crew\]',re.I)

def merged_crew_body(body,names,*,remove=False):
    mode=str(body.get('contentType','text')).lower()
    existing=str(body.get('content',''))
    names=[re.sub(r'[\x00-\x1f\x7f]',' ',str(n)).strip().replace('[','(').replace(']',')')[:120]
           for n in names][:30]
    label='Crew: '+(', '.join(filter(None,names)) or 'Unassigned')
    block=f'{CREW_START} {html.escape(label) if mode=="html" else label} {CREW_END}'
    found=list(CREW_BLOCK.finditer(existing))
    if len(found)>1 or not found and (CREW_START.lower() in existing.lower() or CREW_END.lower() in existing.lower()):
        raise SyncError('The generated crew line was reformatted. Restore or remove that line before updating crew.')
    if found:
        updated=existing[:found[0].start()]+('' if remove else block)+existing[found[0].end():]
    elif remove:
        updated=existing
    elif mode=='html':
        close=re.search(r'</body\s*>',existing,re.I)
        at=close.start() if close else len(existing)
        updated=existing[:at]+'<p>'+block+'</p>'+existing[at:]
    else:
        updated=existing+('\n\n' if existing else '')+block
    if len(updated)>60000:
        raise SyncError('The Outlook event body is too long to add the crew line safely.')
    return {'contentType':'HTML' if mode=='html' else 'Text','content':updated}


# Every bridge writer allocates its Outlook transaction IDs with uuid4().hex.
# Graph also returns transaction IDs supplied by *other* clients. Their mere
# presence is not evidence that an event is a copy managed by this bridge.
OUTLOOK_COPY_TOKEN = re.compile(r'[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}')


class Graph(OAuth):
    ambiguous_create_hold = True
    mirror_events = False
    origin = 'https://graph.microsoft.com'
    fields = ('id,subject,start,end,isAllDay,location,attendees,isCancelled,sensitivity,'
              'type,recurrence,isOnlineMeeting,isOrganizer,changeKey,transactionId,showAs,responseStatus')
    pref = {'Prefer': 'outlook.timezone="UTC", IdType="ImmutableId"'}

    def __init__(self, c):
        super().__init__('Microsoft Graph')
        self.c = c
        self.zone = ZoneInfo(c.get('timezone', 'America/New_York'))
        self.windows_zone = c.get('windows_timezone', 'Eastern Standard Time')
        self.base = f"{self.origin}/v1.0/users/{part(c['mailbox'])}/calendars/{part(c['calendar_id'])}"

    def fetch_token(self):
        tenant = self.c['tenant_id']
        if not re.fullmatch(r'[a-zA-Z0-9.-]+', tenant):
            raise SyncError('Invalid Microsoft tenant identifier.')
        resp = self.request('POST', f'https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token',
            data={'client_id': self.c['client_id'], 'client_secret': credential(self.c,'client_secret','secret_env'),
                  'scope': 'https://graph.microsoft.com/.default', 'grant_type': 'client_credentials'})
        return self.json(resp)['access_token']

    def check(self):
        self.api('GET',self.base,params={'$select':'id,name'},headers=self.pref)

    def parse(self, x):
        value = None
        transaction=x.get('transactionId')
        marker=transaction if isinstance(transaction,str) and OUTLOOK_COPY_TOKEN.fullmatch(transaction) else ''
        kind=x.get('type')
        guests=x.get('attendees')
        recurring=kind in ('occurrence','exception')
        meeting=bool(guests) or x.get('isOnlineMeeting') is True or x.get('isOrganizer') is False
        ordinary=(kind=='singleInstance' and not guests and not x.get('recurrence')
                  and x.get('isOnlineMeeting') is False and x.get('isOrganizer') is True)
        mirror=(self.mirror_events and not marker and (recurring or kind=='singleInstance' and meeting)
                and (x.get('responseStatus') or {}).get('response')!='declined')
        if ((ordinary or mirror) and isinstance(guests,list) and x.get('isCancelled') is False
                and x.get('sensitivity')=='normal' and informative(x)):
            start, end = (dt(x[k]['dateTime']) for k in ('start','end'))
            for entry in (x['start'], x['end']):
                if entry.get('timeZone', '').lower() not in ('utc', 'etc/utc'):
                    raise SyncError('Microsoft Graph did not honor the requested UTC response time zone.')
            start = start.replace(tzinfo=UTC) if not start.tzinfo else start
            end = end.replace(tzinfo=UTC) if not end.tzinfo else end
            if x.get('isAllDay'):
                local_s, local_e = start.astimezone(self.zone), end.astimezone(self.zone)
                # Graph sometimes exposes already-normalized midnight dates. Do not guess
                # when UTC and the configured calendar timezone do not explain the slot.
                if local_s.time() == local_e.time() == datetime.min.time():
                    start, end = local_s.date(), local_e.date()
                elif start.time() == end.time() == datetime.min.time():
                    start, end = start.date(), end.date()
                else:
                    return Event(x['id'], None, resource_version(x), marker, skip_reason='Unsupported event times')
            value = normalized(x.get('subject'), start, end, all_day=x.get('isAllDay', False),
                               location=(x.get('location') or {}).get('displayName'))
        availability=x.get('showAs')
        reason=('Private or restricted event' if x.get('sensitivity') in ('private','personal','confidential') else
                'Cancelled event' if x.get('isCancelled') else
                'Recurring event' if x.get('recurrence') or x.get('type') in ('seriesMaster','occurrence','exception') else
                'Meeting or guest event' if x.get('attendees') or x.get('isOnlineMeeting') or x.get('isOrganizer') is False else
                'Unsupported event or missing information')
        return Event(x['id'], value, resource_version(x), marker,
                     False if availability=='free' else True if availability in ('busy','oof','tentative','workingElsewhere') else None,
                     reason if value is None else '',mirror_only=bool(mirror and value))

    def snapshot(self, start, end):
        url = self.base + '/calendarView'
        params = {'startDateTime':iso(start),'endDateTime':iso(end),'$top':100,'$select':self.fields}
        out = {}
        for _ in range(30):
            data = self.json(self.api('GET', url, headers=self.pref, params=params))
            for x in data['value']:
                out[x['id']] = self.parse(x)
            url, params = data.get('@odata.nextLink'), None
            if not url:
                return out
        raise SyncError('Microsoft calendar pagination limit reached; no changes applied.')

    def get(self, key):
        r = self.api('GET', self.base+'/events/'+part(key), accepted=(200,404,410),
                     params={'$select':self.fields}, headers=self.pref)
        return self.parse(self.json(r)) if r.status_code == 200 else None

    def payload(self, v):
        allday = v['all_day']
        return {'subject':v['title'], 'location':{'displayName':v['location']}, 'isAllDay':allday,
            **{k:{'dateTime':v[k]+'T00:00:00' if allday else v[k][:-1],
                  'timeZone':self.windows_zone if allday else 'UTC'} for k in ('start','end')}}

    def create(self, value, marker, *, busy_only=False):
        return self._create(value,marker,busy_only=busy_only)

    def create_dispatch(self,value,marker,names):
        return self._create(value,marker,names=names)

    def _create(self,value,marker,*,busy_only=False,names=None):
        data=self.payload(value)
        if busy_only:
            data['showAs']='busy'
        elif names is not None:
            data['body']=merged_crew_body({},names)
        data['transactionId']=marker
        r = self.api('POST',self.base+'/events',accepted=(201,),json=data,headers=self.pref)
        return self.json(r)['id']

    def update(self, expected, value, *, busy_only=False):
        current = self.get(expected.id)
        require_same(expected, current)
        if current.mirror_only:
            raise SyncError('Original meetings and recurring events are copy-only. No Outlook changes made.')
        if not current.version:
            raise SyncError('Microsoft Graph did not provide an event version. No overwrite performed.')
        headers = dict(self.pref)
        if current.version.startswith(('W/"','"')):
            headers['If-Match'] = current.version
        payload=self.payload(value)
        if busy_only:
            payload['showAs']='busy'
        self.api('PATCH',self.base+'/events/'+part(expected.id),json=payload,headers=headers)

    def mailbox_has(self,key):
        self.check()
        mailbox=self.base.rsplit('/calendars/',1)[0]
        response=self.api('GET',mailbox+'/events/'+part(key),accepted=(200,404,410),
                          params={'$select':'id'},headers=self.pref)
        return response.status_code==200

    def update_dispatch(self,expected,value,names,*,busy_only=False):
        fields=self.fields+',body'
        path=self.base+'/events/'+part(expected.id)
        raw=self.json(self.api('GET',path,params={'$select':fields},headers=self.pref))
        current=self.parse(raw)
        require_same(expected,current)
        if current.mirror_only:
            raise SyncError('Original meetings and recurring events are copy-only. No Outlook changes made.')
        version=current.version
        if not version.startswith(('W/"','"')):
            raise SyncError('Outlook did not provide a version tag. No event body was overwritten.')
        data=self.payload(value)
        if busy_only:
            data['showAs']='busy'
            data['body']=merged_crew_body(raw.get('body') or {},(),remove=True)
        elif names is not None:
            data['body']=merged_crew_body(raw.get('body') or {},names)
        self.api('PATCH',path,json=data,headers={**self.pref,'If-Match':version})

    def delete(self,expected):
        current=self.get(expected.id)
        require_same(expected,current)
        if current.mirror_only:
            raise SyncError('Original meetings and recurring events are copy-only. No Outlook changes made.')
        if not current.version.startswith(('W/"','"')):
            raise SyncError('Outlook did not provide a version tag. No deletion performed.')
        self.api('DELETE',self.base+'/events/'+part(expected.id),accepted=(204,),headers={**self.pref,'If-Match':current.version})
        return self.get(expected.id) is None


class Google(OAuth):
    origin = 'https://www.googleapis.com'

    def __init__(self, c):
        super().__init__('Google Calendar')
        self.c = c
        self.base = self.origin+'/calendar/v3/calendars/'+part(c['calendar_id'])+'/events'

    def fetch_token(self):
        response = self.request('POST','https://oauth2.googleapis.com/token',
            data={'client_id':self.c['client_id'],'client_secret':credential(self.c,'client_secret','secret_env'),
                  'refresh_token':credential(self.c,'refresh_token','refresh_token_env'),'grant_type':'refresh_token'})
        return self.json(response)['access_token']

    def check(self):
        self.api('GET',self.base,params={'maxResults':1})

    def parse(self, x):
        value = None
        if (x.get('status') in ('confirmed','tentative') and x.get('eventType','default') == 'default'
            and not any(x.get(k) for k in ('attendees','attendeesOmitted','recurrence','recurringEventId',
                                          'conferenceData','hangoutLink','locked','privateCopy'))
            and (not x.get('organizer') or x['organizer'].get('self') is True)
            and x.get('visibility') not in ('private','confidential') and informative(x)):
            ss, ee = x['start'], x['end']
            if 'date' in ss and 'date' in ee:
                value = normalized(x.get('summary'),date.fromisoformat(ss['date']),date.fromisoformat(ee['date']),
                                   all_day=True,location=x.get('location'))
            elif 'dateTime' in ss and 'dateTime' in ee:
                value = normalized(x.get('summary'),dt(ss['dateTime']),dt(ee['dateTime']),location=x.get('location'))
        marker = x['id'][3:] if re.fullmatch(r'gcc[0-9a-f]{32}',x['id']) else ''
        reason=('Private or restricted event' if x.get('visibility') in ('private','confidential') or x.get('privateCopy') else
                'Cancelled event' if x.get('status')=='cancelled' else
                'Recurring event' if x.get('recurrence') or x.get('recurringEventId') else
                'Meeting or guest event' if any(x.get(k) for k in ('attendees','attendeesOmitted','conferenceData','hangoutLink'))
                                          or (x.get('organizer') and x['organizer'].get('self') is False) else
                'Unsupported event or missing information')
        return Event(x['id'],value,resource_version(x),marker,x.get('transparency','opaque')!='transparent',
                     reason if value is None else '')

    def snapshot(self, start, end):
        params={'timeMin':iso(start),'timeMax':iso(end),'singleEvents':'true','showDeleted':'false','maxResults':250}
        out={}
        for _ in range(30):
            data=self.json(self.api('GET',self.base,params=params))
            for x in data.get('items',[]):
                out[x['id']]=self.parse(x)
            if not data.get('nextPageToken'):
                return out
            params['pageToken']=data['nextPageToken']
        raise SyncError('Google calendar pagination limit reached; no changes applied.')

    def get(self, key):
        r=self.api('GET',self.base+'/'+part(key),accepted=(200,404,410))
        return self.parse(self.json(r)) if r.status_code==200 else None

    def payload(self, value):
        field='date' if value['all_day'] else 'dateTime'
        return {'summary':value['title'],'location':value['location'],
                **{k:{field:value[k]} for k in ('start','end')}}

    def create(self, value, marker, *, busy_only=False):
        key='gcc'+marker
        payload=self.payload(value)
        if busy_only:
            payload['transparency']='opaque'
        r=self.api('POST',self.base,accepted=(200,201,409),params={'sendUpdates':'none'},
                   json={**payload,'id':key})
        if r.status_code==409:
            old=self.get(key)
            if not old or old.value!=value or (busy_only and old.blocks_time is not True):
                raise SyncError('Google copy already exists but differs. No overwrite performed.')
        return key

    def update(self, expected, value, *, busy_only=False):
        current=self.get(expected.id)
        require_same(expected,current)
        if not current.version:
            raise SyncError('Google did not provide an event version. No overwrite performed.')
        payload=self.payload(value)
        if busy_only:
            payload['transparency']='opaque'
        self.api('PATCH',self.base+'/'+part(expected.id),headers={'If-Match':current.version},
                 params={'sendUpdates':'none'},json=payload)

    def delete(self,expected):
        current=self.get(expected.id)
        require_same(expected,current)
        if not current.version:
            raise SyncError('Google did not provide an event version. No deletion performed.')
        self.api('DELETE',self.base+'/'+part(expected.id),accepted=(204,),params={'sendUpdates':'none'},
                 headers={'If-Match':current.version})
        return self.get(expected.id) is None


def require_same(expected,current):
    if not current or current.value is None or current.value!=expected.value or current.version!=expected.version or current.blocks_time!=expected.blocks_time or current.mirror_only!=expected.mirror_only:
        raise SyncError('An appointment changed since the scan. Run Preview again.')

class CalDAV(HTTP):
    def __init__(self,c):
        super().__init__('CalDAV')
        self.c=c
        self.base=c['url'].rstrip('/')+'/'
        u=urlsplit(self.base)
        if not u.netloc or not u.path.strip('/') or u.query:
            raise SyncError('CalDAV requires the HTTPS URL of one calendar collection.')
        safe_url(self.base,self.base)
        self.directory=u.path
        self.zone=ZoneInfo(c.get('timezone','America/New_York'))
        self.auth=(c['username'],credential(c,'password','password_env'))

    def call(self,method,url,**kw):
        if url!=self.base:
            safe_url(url,self.base,directory=self.directory)
        return self.request(method,url,auth=self.auth,**kw)

    def check(self):
        from defusedxml.ElementTree import fromstring
        r=self.call('PROPFIND',self.base,accepted=(207,),headers={'Depth':'0','Content-Type':'application/xml'},
            data='<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/></d:prop></d:propfind>')
        result=fromstring(r.content)
        if result.find('.//{urn:ietf:params:xml:ns:caldav}calendar') is None:
            raise SyncError('CalDAV responded, but this URL is not a calendar collection.')

    def decode(self, href, blob, etag):
        from icalendar import Calendar
        try:
            cal=Calendar.from_ical(blob)
            events=cal.walk('VEVENT')
            if not events:
                raise ValueError
            event=events[0]
            uid=string(event.get('UID'))
            m=re.fullmatch(r'gcc-([0-9a-f]{32})@calendar-bridge',uid)
            value=None
            if (len(events)==1 and not any(k in event for k in ('ATTENDEE','ORGANIZER','RRULE','RDATE','EXDATE',
                                                                'RECURRENCE-ID','CONFERENCE'))
                and string(event.get('CLASS','PUBLIC')).upper()=='PUBLIC'
                and string(event.get('STATUS')).upper()!='CANCELLED'
                and 'DTSTART' in event and 'DTEND' in event):
                s,e=(event.decoded(k) for k in ('DTSTART','DTEND'))
                allday=type(s) is date and type(e) is date
                if not allday and isinstance(s,datetime) and isinstance(e,datetime):
                    s=s if s.tzinfo else s.replace(tzinfo=self.zone)
                    e=e if e.tzinfo else e.replace(tzinfo=self.zone)
                value=normalized(event.get('SUMMARY'),s,e,all_day=allday,location=event.get('LOCATION'))
            reason=('Private or restricted event' if string(event.get('CLASS','PUBLIC')).upper()!='PUBLIC' else
                    'Cancelled event' if string(event.get('STATUS')).upper()=='CANCELLED' else
                    'Recurring event' if len(events)>1 or any(k in event for k in ('RRULE','RDATE','EXDATE','RECURRENCE-ID')) else
                    'Meeting or guest event' if any(k in event for k in ('ATTENDEE','ORGANIZER','CONFERENCE')) else
                    'Unsupported event or missing information')
            return Event(href,value,etag,m.group(1) if m else '',
                         string(event.get('TRANSP','OPAQUE')).upper()!='TRANSPARENT',
                         reason if value is None else ''),cal,event
        except (ValueError,TypeError,KeyError):
            raise SyncError('CalDAV returned an unsupported calendar object. No changes applied to that object.') from None

    def snapshot(self,start,end):
        from defusedxml.ElementTree import fromstring
        query=('<?xml version="1.0" encoding="utf-8"?>'
               '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
               '<d:prop><d:getetag/><c:calendar-data/></d:prop><c:filter>'
               '<c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
               f'<c:time-range start="{start.strftime("%Y%m%dT%H%M%SZ")}" '
               f'end="{end.strftime("%Y%m%dT%H%M%SZ")}"/>'
               '</c:comp-filter></c:comp-filter></c:filter></c:calendar-query>')
        response=self.call('REPORT',self.base,accepted=(207,),data=query,
                           headers={'Depth':'1','Content-Type':'application/xml; charset=utf-8'})
        root=fromstring(response.content)
        if root.tag!='{DAV:}multistatus':
            raise SyncError('CalDAV returned an incomplete calendar listing.')
        out={}
        for result in root.findall('{DAV:}response'):
            prop=next((entry.find('{DAV:}prop') for entry in result.findall('{DAV:}propstat')
                      if ' 200 ' in (entry.findtext('{DAV:}status') or '')),None)
            href=result.findtext('{DAV:}href')
            if not href or prop is None:
                raise SyncError('CalDAV returned an incomplete calendar listing.')
            full=safe_url(urljoin(self.base,href),self.base,directory=self.directory)
            blob=prop.findtext('{urn:ietf:params:xml:ns:caldav}calendar-data')
            if not blob:
                raise SyncError('CalDAV did not return event data.')
            out[full]=self.decode(full,blob,prop.findtext('{DAV:}getetag') or '')[0]
        return out

    def load(self,key):
        r=self.call('GET',key,accepted=(200,404,410))
        return self.decode(key,r.content,r.headers.get('ETag','')) if r.status_code==200 else (None,None,None)

    def get(self,key):
        return self.load(key)[0]

    @staticmethod
    def fill(event,value,*,busy_only=False):
        for k in ('SUMMARY','LOCATION','DTSTART','DTEND','DURATION','DTSTAMP'):
            event.pop(k,None)
        event.add('summary',value['title']); event.add('location',value['location'])
        parse=date.fromisoformat if value['all_day'] else dt
        event.add('dtstart',parse(value['start'])); event.add('dtend',parse(value['end']))
        event.add('dtstamp',datetime.now(UTC))
        if busy_only:
            event.pop('TRANSP',None); event.add('transp','OPAQUE')

    def create(self,value,marker,*,busy_only=False):
        from icalendar import Calendar, Event as Component
        key=self.base+'gcc-'+marker+'.ics'
        cal=Calendar(); cal.add('prodid','-//GCC//Calendar Sync//EN'); cal.add('version','2.0')
        event=Component(); event.add('uid','gcc-'+marker+'@calendar-bridge')
        self.fill(event,value,busy_only=busy_only); cal.add_component(event)
        response=self.call('PUT',key,accepted=(200,201,204,412),data=cal.to_ical(),
                           headers={'If-None-Match':'*','Content-Type':'text/calendar; charset=utf-8'})
        if response.status_code==412:
            current=self.get(key)
            if not current or current.marker!=marker or current.value!=value or (busy_only and current.blocks_time is not True):
                raise SyncError('CalDAV copy already exists but differs. No overwrite performed.')
        return key

    def update(self,expected,value,*,busy_only=False):
        current,cal,event=self.load(expected.id)
        require_same(expected,current)
        if not current.version or current.version.startswith('W/'):
            raise SyncError('CalDAV did not provide a strong version tag. No overwrite performed.')
        number=int(event.get('SEQUENCE',0))+1
        event.pop('SEQUENCE',None); event.add('sequence',number)
        self.fill(event,value,busy_only=busy_only)
        self.call('PUT',expected.id,accepted=(200,201,204),data=cal.to_ical(),
                  headers={'If-Match':current.version,'Content-Type':'text/calendar; charset=utf-8'})

    def delete(self,expected):
        current=self.get(expected.id)
        require_same(expected,current)
        if not current.version or current.version.startswith('W/'):
            raise SyncError('CalDAV did not provide a strong version tag. No deletion performed.')
        self.call('DELETE',expected.id,accepted=(200,204),headers={'If-Match':current.version})
        return self.get(expected.id) is None


PROVIDERS={'outlook':Graph,'google':Google,'caldav':CalDAV}
