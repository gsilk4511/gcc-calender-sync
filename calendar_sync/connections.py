"""Operator-managed calendar profiles and encrypted, write-only credential storage."""
import ipaddress
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.fernet import Fernet, InvalidToken

from .providers import SyncError

KINDS={'outlook':'Outlook / Microsoft 365','google':'Google Calendar','caldav':'CalDAV','bci':'BCI Ops (private)'}
# (name, visible label, hint, initial value)
FIELDS={
 'bci':(('calendar_id','BCI calendar connection ID','Must match the ID in the BCI Ops deployment. The server address is set by your Portainer administrator.',''),),
 'outlook':(
    ('tenant_id','Directory (tenant) ID','The Microsoft Entra tenant GUID.',''),
    ('client_id','Application (client) ID','The Entra app with access to this mailbox.',''),
    ('mailbox','Calendar owner email','Use the calendar owner, not the person it is shared with.',''),
    ('calendar_id','Outlook calendar ID','The exact calendar ID from the owner’s mailbox.',''),
    ('timezone','Calendar time zone','IANA time zone used for all-day dates.','America/New_York'),
    ('windows_timezone','Outlook time zone','Use the equivalent Microsoft time zone.','Eastern Standard Time')),
 'google':(
    ('client_id','OAuth client ID','Use the Google OAuth app that issued the refresh token.',''),
    ('calendar_id','Google calendar ID','Calendar settings → Integrate calendar. Do not use the alias primary.','')),
 'caldav':(
    ('url','Calendar collection URL','Use the exact HTTPS CalDAV collection URL, not an ICS link.',''),
    ('username','Account username','Often the full email address.',''),
    ('timezone','Calendar time zone','IANA time zone used for floating event times.','America/New_York')),
}
SECRETS={
 'bci':(('token','BCI service token','Use the original token, not its SHA-256 digest.'),),
 'outlook':(('client_secret','Client secret value','Use the secret value, not the secret ID.'),),
 'google':(('client_secret','OAuth client secret','Use the secret for the OAuth client above.'),
           ('refresh_token','OAuth refresh token','Use offline consent for the account with calendar access.')),
 'caldav':(('password','CalDAV app password','Use a provider-issued app password where available.'),),
}
KEY_RE=re.compile(r'[a-z][a-z0-9_-]{0,39}\Z')
GUID=re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z')
CONTROL=re.compile(r'[\x00-\x1f\x7f]')

def caldav_host(url):
    try:
        u=urlsplit(url)
        if (u.scheme!='https' or not u.hostname or u.port not in (None,443) or u.username or u.password
            or u.query or u.fragment or not u.path.strip('/')
            or re.search(r'\.\.|%2e|%2f|%5c|\\\\',u.path,re.I)):
            raise ValueError
        host=u.hostname.lower().rstrip('.')
        if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}',host):
            raise ValueError
        if host=='localhost' or host.endswith(('.localhost','.localtest.me')):
            raise ValueError
        try:
            ip=ipaddress.ip_address(host)
        except ValueError:
            ip=None
        if ip and (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast):
            raise ValueError
        return host
    except ValueError:
        raise SyncError('Enter a valid HTTPS CalDAV collection URL on port 443.') from None

def verify_caldav_host(url):
    host=caldav_host(url)
    allowed={x.strip().lower().rstrip('.') for x in os.getenv('SYNC_CALDAV_ALLOWED_HOSTS','').split(',') if x.strip()}
    if host not in allowed:
        raise SyncError('That CalDAV host is not approved. Set SYNC_CALDAV_ALLOWED_HOSTS in Portainer.')
    return host

def bounded(form,key,limit=2048):
    value=form.get(key,'').strip()
    if not value or len(value)>limit or CONTROL.search(value):
        raise SyncError('Complete the required fields with valid values.')
    return value

def public_profile(kind,form):
    if kind not in KINDS:
        raise SyncError('Choose a supported calendar provider.')
    c={'kind':kind,'label':bounded(form,'label',80)}
    for key,*unused in FIELDS[kind]:
        c[key]=bounded(form,key,253 if key in ('tenant_id','client_id','mailbox','windows_timezone','timezone','username') else 2048)
    if kind=='bci':
        from .bci import approved_origin, IDENTITY
        if not IDENTITY.fullmatch(c['calendar_id']):
            raise SyncError('Use the configured BCI calendar connection ID.')
        c['origin']=approved_origin()
    if kind=='outlook':
        if not GUID.fullmatch(c['tenant_id']) or not GUID.fullmatch(c['client_id']):
            raise SyncError('Use the directory and application GUIDs from Entra.')
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',c['mailbox']):
            raise SyncError('Enter the calendar owner’s email address.')
        if not re.fullmatch(r'[a-zA-Z0-9 ._+()\-]+',c['windows_timezone']):
            raise SyncError('Enter a valid Outlook time zone name.')
    if kind=='google' and c['calendar_id'].casefold()=='primary':
        raise SyncError('Use the exact Google calendar ID, not the primary alias.')
    if kind=='caldav':
        verify_caldav_host(c['url'])
        c['url']=c['url'].rstrip('/')+'/'
    if 'timezone' in c:
        try:
            ZoneInfo(c['timezone'])
        except (ZoneInfoNotFoundError,ValueError):
            raise SyncError('Enter a valid IANA time zone, such as America/New_York.') from None
    return c

def submitted_secrets(kind,form,previous=None):
    values={} if previous is None else dict(previous)
    for field,*unused in SECRETS[kind]:
        value=form.get(field,'').strip()
        if value:
            if len(value)>8192 or CONTROL.search(value):
                raise SyncError('A credential was too long or contained an invalid character.')
            values[field]=value
        elif not values.get(field):
            raise SyncError('Enter the required provider credential.')
    return values

def cipher(db_path,*,create=False):
    env=os.getenv('SYNC_CONNECTION_KEY')
    if env is not None:
        try:
            return Fernet(env.encode('ascii'))
        except (ValueError,UnicodeError):
            raise SyncError('SYNC_CONNECTION_KEY is not a valid Fernet key.') from None
    key_path=Path(db_path).with_name('calendar-connections.key')
    if create and not key_path.exists():
        fd,tmp=tempfile.mkstemp(prefix='.connection-key-',dir=key_path.parent)
        try:
            with os.fdopen(fd,'wb') as file:
                file.write(Fernet.generate_key());file.flush();os.fsync(file.fileno())
            try:
                os.link(tmp,key_path)
            except FileExistsError:
                pass
        finally:
            os.unlink(tmp)
    try:
        fd=os.open(key_path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,'rb') as file:
            info=os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_mode&0o077):
                raise OSError
            raw=file.read(129).strip()
        return Fernet(raw)
    except (OSError,ValueError):
        raise SyncError('The connection encryption key is unavailable. Restore it before editing or syncing.') from None

def seal(db_path,public,values,*,create):
    # Bind ciphertext to the profile's provider/identifiers, not merely to a key.
    data={'subject':{k:v for k,v in public.items() if k!='label'},'values':values}
    return cipher(db_path,create=create).encrypt(json.dumps(data,sort_keys=True).encode())

def open_secret(db_path,public,encrypted):
    try:
        data=json.loads(cipher(db_path).decrypt(encrypted))
        if data['subject']!={k:v for k,v in public.items() if k!='label'}:
            raise ValueError
        values=data['values']
        keys=('refresh_token',) if public['kind']=='microsoft-account' else tuple(k for k,*_ in SECRETS[public['kind']])
        if not all(isinstance(values.get(k),str) and values[k] for k in keys):
            raise ValueError
        return values
    except (InvalidToken,ValueError,TypeError,KeyError):
        raise SyncError('Could not decrypt the saved credentials. Check the connection encryption key.') from None
