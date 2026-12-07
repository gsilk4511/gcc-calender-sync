"""Delegated Microsoft connections, using Microsoft's official device sign-in."""
import json
import os
import re
import threading
import time
from secrets import token_urlsafe

from . import connections
from .providers import Graph, HTTP, OAuth, SyncError, part

SCOPES=' '.join(['offline_access'] + ['https://graph.microsoft.com/'+s for s in
             ('User.Read','Calendars.ReadWrite','Calendars.ReadWrite.Shared')])
SIGN_IN='https://microsoft.com/devicelogin'
LOCK=threading.Lock()
PENDING={}
ALLOWED_ERRORS={'authorization_pending','slow_down','authorization_declined',
                'access_denied','expired_token','invalid_grant','interaction_required'}

def preset():
    return os.getenv('SYNC_MICROSOFT_TENANT_ID','').strip(),os.getenv('SYNC_MICROSOFT_CLIENT_ID','').strip()

def public_ids(tenant,client):
    fixed_tenant,fixed_client=preset()
    tenant=(fixed_tenant or tenant or ('organizations' if fixed_client else '')).strip().lower()
    client=(fixed_client or client).strip().lower()
    if (tenant!='organizations' and not connections.GUID.fullmatch(tenant)) or not connections.GUID.fullmatch(client):
        raise SyncError('Enter the Microsoft Entra directory and application IDs.')
    return tenant,client

def login_url(tenant,method):
    if tenant!='organizations' and not connections.GUID.fullmatch(tenant):
        raise SyncError('Invalid Microsoft tenant.')
    return f'https://login.microsoftonline.com/{tenant}/oauth2/v2.0/{method}'

def integer(value,default,low,high):
    try:return max(low,min(high,int(value)))
    except (TypeError,ValueError):return default

def begin(owner,tenant,client):
    tenant,client=public_ids(tenant,client)
    http=HTTP('Microsoft sign-in')
    response=http.request('POST',login_url(tenant,'devicecode'),accepted=(200,400,403),
                          data={'client_id':client,'scope':SCOPES})
    if response.status_code!=200:
        raise SyncError('Microsoft did not start sign-in. Verify the Entra application and public-client configuration.')
    payload=http.json(response)
    code=payload.get('user_code','')
    device=payload.get('device_code','')
    if not isinstance(code,str) or not re.fullmatch(r'[A-Z0-9-]{4,32}',code) or not isinstance(device,str) or not device:
        raise SyncError('Microsoft returned an unexpected sign-in response.')
    ttl=integer(payload.get('expires_in'),900,1,900)
    interval=integer(payload.get('interval'),5,5,60)
    now=time.monotonic()
    nonce=token_urlsafe(32)
    with LOCK:
        for stale in [k for k,v in PENDING.items() if v['expires']<=now or v['owner']==owner]:
            PENDING.pop(stale,None)
        if len(PENDING)>=16:
            raise SyncError('Too many sign-ins are already open. Try again later.')
        PENDING[nonce]={'tenant':tenant,'client':client,'code':code,'device':device,
                        'owner':owner,'expires':now+ttl,'next':now+interval,'interval':interval,'busy':False}
    return nonce

def current(nonce,owner):
    now=time.monotonic()
    with LOCK:
        p=PENDING.get(nonce)
        if p and p['expires']<=now:
            PENDING.pop(nonce,None)
            return None
        return {'code':p['code']} if p and p['owner']==owner else None

def cancel(nonce,owner):
    with LOCK:
        if nonce in PENDING and PENDING[nonce]['owner']==owner:
            PENDING.pop(nonce,None)

def exchange(nonce,owner):
    now=time.monotonic()
    with LOCK:
        original=PENDING.get(nonce)
        if not original or original['owner']!=owner or original['expires']<=now:
            raise SyncError('This sign-in expired. Start a new Microsoft sign-in.')
        if original['busy'] or original['next']>now:
            return None
        original['busy']=True
        original['next']=now+original['interval']
        p=dict(original)
    try:
        http=HTTP('Microsoft sign-in')
        r=http.request('POST',login_url(p['tenant'],'token'),accepted=(200,400,403),
                       data={'grant_type':'urn:ietf:params:oauth:grant-type:device_code',
                             'client_id':p['client'],'device_code':p['device']})
        payload=http.json(r)
        if r.status_code!=200:
            error=payload.get('error')
            if error in ('authorization_pending','slow_down'):
                if error=='slow_down':
                    with LOCK:
                        if nonce in PENDING:
                            original['interval']=min(60,original['interval']+5)
                            original['next']=time.monotonic()+original['interval']
                return None
            cancel(nonce,owner)
            raise SyncError('Microsoft did not complete sign-in. Check consent or tenant policy and try again.')
        with LOCK:
            if PENDING.get(nonce) is not original:
                raise SyncError('This Microsoft sign-in is no longer active.')
            PENDING.pop(nonce,None)
        refresh,access=payload.get('refresh_token'),payload.get('access_token')
        if not refresh or not access:
            raise SyncError('Microsoft did not grant offline access. Recheck the app’s delegated permissions.')
        api=DelegatedAPI(None)
        api.token=access
        who=api.json(api.api('GET',api.origin+'/v1.0/me',
                    params={'$select':'id,displayName,userPrincipalName'}))
        if not who.get('id') or not who.get('userPrincipalName'):
            raise SyncError('Microsoft did not identify the signed-in account.')
        tenant=p['tenant']
        if tenant=='organizations':
            # Read the tenant identifier from Graph using the same verified access token;
            # never derive trust from an unsigned client-supplied claim.
            try:
                orgs=api.json(api.api('GET',api.origin+'/v1.0/organization',params={'$select':'id'})).get('value',[])
                tenant=orgs[0]['id'] if len(orgs)==1 else ''
            except SyncError:
                tenant=''
            if not connections.GUID.fullmatch(tenant):
                raise SyncError('Tenant discovery was not available. Start again and enter the directory tenant ID.')
        public={'kind':'microsoft-account','tenant_id':tenant.lower(),'client_id':p['client'],
                 'user_id':who['id'],'mailbox':who['userPrincipalName'],'label':who.get('displayName') or who['userPrincipalName']}
        return persist_account(public,refresh)
    finally:
        with LOCK:
            if PENDING.get(nonce) is original:
                original['busy']=False

def public_accounts():
    from . import core
    with core.db() as c:
        return {r['key']:json.loads(r['public_json']) for r in c.execute(
            'select key,public_json from microsoft_accounts order by key')}

def persist_account(public,refresh):
    from . import core
    key=core.digest([public['tenant_id'],public['user_id']])[:32]
    with core.exclusive(),core.db() as c:
        sealed=connections.seal(core.db_path(),public,{'refresh_token':refresh},create=not core.has_secrets(c))
        c.execute('insert into microsoft_accounts values(?,?,?) on conflict(key) do update set public_json=excluded.public_json,sealed=excluded.sealed',
                  (key,core.serialize(public),sealed))
    return key

def load_account(key):
    from . import core
    with core.db() as c:
        row=c.execute('select * from microsoft_accounts where key=?',(key,)).fetchone()
    if not row:
        raise SyncError('Microsoft account not found. Connect it again.')
    public=json.loads(row['public_json'])
    private=connections.open_secret(core.db_path(),public,row['sealed'])
    return public,private['refresh_token'],row['sealed']

def refresh_access(key,http):
    from . import core
    public,refresh,previous=load_account(key)
    r=http.request('POST',login_url(public['tenant_id'],'token'),accepted=(200,400,403),
                   data={'client_id':public['client_id'],'grant_type':'refresh_token',
                         'refresh_token':refresh,'scope':SCOPES})
    if r.status_code!=200:
        error=http.json(r).get('error')
        if error in ALLOWED_ERRORS:
            raise SyncError('Microsoft sign-in expired or was revoked. Reconnect this account from Connections.')
        raise SyncError('Microsoft could not renew calendar access. Check tenant policy and app configuration.')
    payload=http.json(r)
    token=payload.get('access_token')
    if not token:
        raise SyncError('Microsoft returned no calendar access token.')
    new=payload.get('refresh_token')
    if new and new!=refresh:
        blob=connections.seal(core.db_path(),public,{'refresh_token':new},create=False)
        with core.db() as c:
            c.execute('update microsoft_accounts set sealed=? where key=? and sealed=?',(blob,key,previous))
    return token

class DelegatedAPI(OAuth):
    origin='https://graph.microsoft.com'
    def __init__(self,key):
        super().__init__('Microsoft Graph')
        self.key=key
    def fetch_token(self):
        if not self.key:
            raise SyncError('Microsoft sign-in could not be verified.')
        return refresh_access(self.key,self)

class DelegatedGraph(Graph):
    def __init__(self,c):
        config={**c,'mailbox':c['mailbox']}
        super().__init__(config)
        self.base=self.origin+'/v1.0/me/calendars/'+part(config['calendar_id'])
    def fetch_token(self):
        return refresh_access(self.c['account_key'],self)

def calendars(key):
    api=DelegatedAPI(key)
    url=api.origin+'/v1.0/me/calendars'
    params={'$select':'id,name,canEdit,owner','$top':100}
    found={}
    for _ in range(12):
        doc=api.json(api.api('GET',url,params=params,headers=Graph.pref))
        for row in doc.get('value',[]):
            if row.get('id'):
                found[row['id']]={'name':str(row.get('name') or 'Calendar'),'can_edit':row.get('canEdit') is True,
                                  'owner':str((row.get('owner') or {}).get('address') or '').strip()}
        url,params=doc.get('@odata.nextLink'),None
        if not url:return found
    raise SyncError('Microsoft returned more calendar pages than the app can safely process.')

def add_calendar(account_key,calendar_id,label,zone,windows_zone):
    from . import core
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    if not calendar_id or len(calendar_id)>2048:
        raise SyncError('Choose an editable Outlook calendar.')
    if not re.fullmatch(r'[a-zA-Z0-9 ._+()\-]{1,120}',windows_zone):
        raise SyncError('Enter a valid Microsoft time zone.')
    try:
        ZoneInfo(zone)
    except (ValueError,ZoneInfoNotFoundError):
        raise SyncError('Enter a valid IANA time zone, such as America/New_York.') from None
    available=calendars(account_key)
    entry=available.get(calendar_id)
    if not entry or not entry['can_edit']:
        raise SyncError('The selected calendar is not available with edit access.')
    with core.exclusive(),core.db() as c:
        account=c.execute('select public_json from microsoft_accounts where key=?',(account_key,)).fetchone()
        if not account:
            raise SyncError('Microsoft account no longer connected.')
        a=json.loads(account['public_json'])
        public={'kind':'outlook','auth':'delegated','account_key':account_key,'tenant_id':a['tenant_id'],
                'mailbox':entry['owner'] or a['mailbox'],'calendar_id':calendar_id,
                'timezone':zone,'windows_timezone':windows_zone,'label':(label or entry['name'])[:80]}
        key='outlook-'+core.identity(public)[:20]
        configured=core.configuration(c)
        if key in configured or any(core.identity(x)==core.identity(public) for x in configured.values()):
            raise SyncError('This Outlook calendar already has a connection.')
        c.execute('insert into connections values(?,?,?)',(key,core.serialize(public),b''))
        return key

def disconnect(account_key):
    from . import core
    with core.exclusive(),core.db() as c:
        for row in c.execute('select public_json from connections'):
            if json.loads(row['public_json']).get('account_key')==account_key:
                raise SyncError('Remove this account’s calendar connections before disconnecting it.')
        if not c.execute('delete from microsoft_accounts where key=?',(account_key,)).rowcount:
            raise SyncError('Microsoft account not found.')
