"""Read-only Microsoft Graph calendar bridge for Homarr (single Syncro calendar)."""
import hmac
import logging
import os
import threading
import time
from datetime import datetime, timedelta, time as dt_time, timezone
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify, request
from calendar_sync.ui import configure as configure_sync

app = Flask(__name__)
configure_sync(app)
logging.basicConfig(level=os.getenv('LOG_LEVEL', 'INFO'))
LOG = logging.getLogger('gcc-calendar')

TENANT = os.environ.get('MS_TENANT_ID', '').strip()
CLIENT = os.environ.get('MS_CLIENT_ID', '').strip()
SECRET = os.environ.get('MS_CLIENT_SECRET', '').strip()
OWNER = os.environ.get('CALENDAR_OWNER', '').strip()
CAL_NAME = os.environ.get('CALENDAR_NAME', 'Syncro').strip()
CAL_ID = os.environ.get('CALENDAR_ID', '').strip()  # Optional Graph owner-calendar ID; not a shared-calendar ID
BRIDGE_KEY = os.environ.get('BRIDGE_API_KEY', '')
TZ = ZoneInfo('America/New_York')
GRAPH = 'https://graph.microsoft.com/v1.0'
SESSION = requests.Session()
LOCK = threading.Lock()
STATE = {'token': None, 'token_until': 0, 'calendar_id': None, 'payload': None, 'payload_until': 0}


def token():
    if STATE['token'] and time.time() < STATE['token_until'] - 120:
        return STATE['token']
    r = SESSION.post(
        f'https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token',
        data={'client_id': CLIENT, 'client_secret': SECRET, 'scope': 'https://graph.microsoft.com/.default', 'grant_type': 'client_credentials'},
        timeout=12,
    )
    r.raise_for_status()
    body = r.json()
    STATE['token'] = body['access_token']
    STATE['token_until'] = time.time() + int(body.get('expires_in', 3599))
    return STATE['token']


def graph_get(url, params=None):
    for attempt in range(2):
        headers = {'Authorization': 'Bearer ' + token(), 'Accept': 'application/json'}
        r = SESSION.get(url, params=params, headers=headers, timeout=15)
        if r.status_code == 401 and attempt == 0:
            STATE['token_until'] = 0
            continue
        r.raise_for_status()
        return r.json()


def lookup_calendar():
    if not OWNER:
        raise RuntimeError('Set CALENDAR_OWNER to the owner of the Outlook calendar.')
    if CAL_ID:
        return CAL_ID
    if STATE['calendar_id']:
        return STATE['calendar_id']
    url = f'{GRAPH}/users/{requests.utils.quote(OWNER, safe="@")}/calendars'
    for _ in range(20):
        data = graph_get(url)
        for c in data.get('value', []):
            if str(c.get('name', '')).casefold() == CAL_NAME.casefold():
                STATE['calendar_id'] = c['id']
                LOG.info('Located calendar %s in owner mailbox', CAL_NAME)
                return c['id']
        url = data.get('@odata.nextLink')
        if not url:
            break
    raise RuntimeError(f'Calendar {CAL_NAME!r} not found in {OWNER!r}. Check owner and Graph permissions.')


def parse_graph_datetime(entry):
    value = entry['dateTime']
    if value.endswith('Z'):
        value = value[:-1] + '+00:00'
    d = datetime.fromisoformat(value)
    if d.tzinfo is None:
        zone = entry.get('timeZone', 'UTC')
        d = d.replace(tzinfo=timezone.utc if zone in ('UTC', 'Etc/UTC') else TZ)
    return d.astimezone(TZ)


def fetch_events(start, end):
    cid = requests.utils.quote(lookup_calendar(), safe='')
    user = requests.utils.quote(OWNER, safe='@')
    url = f'{GRAPH}/users/{user}/calendars/{cid}/calendarView'
    params = {
        'startDateTime': start.astimezone(timezone.utc).isoformat(),
        'endDateTime': end.astimezone(timezone.utc).isoformat(),
        '$top': 100,
        '$select': 'id,subject,start,end,isAllDay,location,webLink,isCancelled,sensitivity',
    }
    results = []
    for _ in range(30):
        response = graph_get(url, params)
        results.extend(response.get('value', []))
        url = response.get('@odata.nextLink')
        if not url:
            return results
        params = None  # nextLink already contains Graph query state
    raise RuntimeError('Calendar pagination limit reached; refusing incomplete results')


def build_payload():
    now = datetime.now(TZ)
    monday = (now - timedelta(days=now.weekday())).date()
    range_start = datetime.combine(monday - timedelta(weeks=2), dt_time.min, tzinfo=TZ)
    range_end = datetime.combine(monday + timedelta(weeks=3), dt_time.min, tzinfo=TZ)
    events = fetch_events(range_start, range_end)
    weeks = []
    for offset in range(-2, 3):
        first = monday + timedelta(weeks=offset)
        days = []
        for i in range(5):
            day = first + timedelta(days=i)
            daily = []
            for e in events:
                if e.get('isCancelled') or not e.get('start') or not e.get('end'):
                    continue
                st, en = parse_graph_datetime(e['start']), parse_graph_datetime(e['end'])
                # Include events that overlap this day, including all-day and overnight events.
                day_start = datetime.combine(day, dt_time.min, tzinfo=TZ)
                day_end = datetime.combine(day + timedelta(days=1), dt_time.min, tzinfo=TZ)
                if not (st < day_end and en > day_start):
                    continue
                private = e.get('sensitivity') in ('private', 'confidential')
                all_day = bool(e.get('isAllDay'))
                title = 'Private appointment' if private else (e.get('subject') or '(No subject)')
                daily.append({
                    'id': e.get('id', ''), 'title': title,
                    'time': 'All day' if all_day else f'{st.strftime("%-I:%M %p")} – {en.strftime("%-I:%M %p")}',
                    'start': st.isoformat(), 'end': en.isoformat(),
                    'location': '' if private else (e.get('location') or {}).get('displayName', ''),
                    'url': '' if private else (e.get('webLink') or ''),
                    'allDay': all_day,
                })
            daily.sort(key=lambda e: (not e['allDay'], e['start'], e['title']))
            days.append({'date': day.isoformat(), 'label': day.strftime('%a %b %-d'), 'events': daily, 'count': len(daily)})
        weeks.append({'key': ('current' if offset == 0 else ('minus'+str(-offset) if offset < 0 else 'plus'+str(offset))),
                      'label': f'{first.strftime("%b %-d")} – {(first + timedelta(days=4)).strftime("%b %-d, %Y")}',
                      'days': days, 'count': sum(d['count'] for d in days)})
    # Add an extra view without changing any of the existing five fixed-week views.
    # Weekday entries already span the current and following weeks, so Friday
    # yields Fri + next Mon-Thu and weekends start on the following Monday.
    rolling_days = [
        day for week in weeks for day in week['days']
        if day['date'] >= now.date().isoformat()
    ][:5]
    if len(rolling_days) != 5:
        raise RuntimeError('Rolling view could not find five business days')
    weeks.append({
        'key': 'rolling',
        'label': (
            'Next 5 business days: '
            + datetime.fromisoformat(rolling_days[0]['date']).strftime('%b %-d')
            + ' – '
            + datetime.fromisoformat(rolling_days[-1]['date']).strftime('%b %-d, %Y')
        ),
        'days': rolling_days,
        'count': sum(day['count'] for day in rolling_days),
    })
    return {'calendar': CAL_NAME, 'timezone': 'America/New_York', 'weeks': weeks, 'generatedAt': now.isoformat()}


@app.before_request
def authorize():
    if request.blueprint == 'calendar_sync':
        return None
    if not BRIDGE_KEY or not hmac.compare_digest(request.headers.get('X-Bridge-Key', ''), BRIDGE_KEY):
        return jsonify({'error': 'Unauthorized'}), 401


@app.get('/api/weeks')
def weeks():
    with LOCK:
        if STATE['payload'] and time.time() < STATE['payload_until']:
            return jsonify(STATE['payload'])
        try:
            payload = build_payload()
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else 502
            LOG.error('Microsoft Graph request failed (HTTP %s)', code)
            return jsonify({'error': f'Microsoft Graph HTTP {code}; check app permissions, owner and credentials'}), 502
        except Exception as exc:
            LOG.exception('Calendar refresh failed')
            return jsonify({'error': str(exc)[:200]}), 502
        STATE['payload'] = payload
        STATE['payload_until'] = time.time() + 55
        return jsonify(payload)


if __name__ == '__main__':
    if not all((TENANT, CLIENT, SECRET, BRIDGE_KEY)):
        raise SystemExit('Missing MS_TENANT_ID, MS_CLIENT_ID, MS_CLIENT_SECRET or BRIDGE_API_KEY')
    app.run(host='0.0.0.0', port=8765)
