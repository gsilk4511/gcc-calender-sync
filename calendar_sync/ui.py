"""Authenticated, private UI for pairing, previewing and enabling two-way sync."""
import hmac
import ipaddress
import re
import logging
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import urlsplit

from flask import (Blueprint, abort, current_app, flash, redirect, render_template,
                   request, session, url_for)
from . import core, connections, microsoft, history, groups, bci_group
from .providers import SyncError

bp=Blueprint('calendar_sync',__name__,url_prefix='/sync',template_folder='templates')
LOG=logging.getLogger('calendar-sync')
LOCK=threading.Lock()
JOBS={}
POOL=ThreadPoolExecutor(max_workers=1,thread_name_prefix='calendar-sync')
FAILS=[]
LAST_PREVIEW=600

def eq(a,b):
    return hmac.compare_digest(str(a).encode('utf-8'),str(b).encode('utf-8'))

LOCAL_RANGES=tuple(ipaddress.ip_network(net) for net in (
    '127.0.0.0/8','::1/128','10.0.0.0/8','172.16.0.0/12','192.168.0.0/16','fc00::/7'))
PROXY_HEADERS=('Forwarded','Via','X-Forwarded-For','X-Forwarded-Host','X-Forwarded-Proto',
               'X-Real-IP','CF-Connecting-IP','True-Client-IP','X-Original-Forwarded-For')

def host_key(host):
    value=host.strip().lower().rstrip('.')
    if value.startswith('[') and value.endswith(']'):
        value=value[1:-1]
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}',value):
            raise ValueError('Invalid internal hostname') from None
        return value

def internal_settings():
    ranges=tuple(ipaddress.ip_network(item.strip()) for item in
                 os.getenv('SYNC_UI_ALLOWED_CIDRS','127.0.0.1/32,::1/128').split(','))
    if not all(any(net.version==private.version and net.subnet_of(private)
                   for private in LOCAL_RANGES) for net in ranges):
        raise ValueError('Non-private range')
    hosts=frozenset(host_key(item) for item in
                    os.getenv('SYNC_UI_ALLOWED_HOSTS','localhost,127.0.0.1,::1').split(','))
    return ranges,hosts

def configure(app):
    password=os.getenv('SYNC_UI_PASSWORD','')
    key=os.getenv('SYNC_SESSION_KEY','')
    mode=os.getenv('SYNC_UI_MODE','').strip().lower()
    if not mode:
        mode='password' if password or key else 'off'
    if mode=='off':
        return
    if mode=='internal':
        try:
            ranges,hosts=internal_settings()
        except ValueError:
            LOG.warning('Sync dashboard disabled: invalid LAN address or host allowlist.')
            return
        if not key:
            key=secrets.token_urlsafe(48)
        if len(key)<32:
            LOG.warning('Sync dashboard disabled: optional session key must be at least 32 characters.')
            return
        app.config.update(SYNC_ALLOWED_NETWORKS=ranges,SYNC_ALLOWED_HOSTS=hosts)
    elif mode=='password':
        if len(password)<16 or len(key)<32:
            LOG.warning('Sync dashboard disabled: set a dedicated password and session key of sufficient length.')
            return
    else:
        LOG.warning('Sync dashboard disabled: unknown access mode.')
        return
    app.config.update(SYNC_UI_ACCESS=mode,SECRET_KEY=key,SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SECURE=os.getenv('SYNC_INSECURE_LOCAL_HTTP')!='1',
                      SESSION_COOKIE_SAMESITE='Strict',SESSION_COOKIE_NAME='gcc_sync_session',
                      SESSION_COOKIE_PATH='/sync',PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
                      MAX_CONTENT_LENGTH=65536)
    app.register_blueprint(bp)

def allowed_internal_request():
    if any(header in request.headers for header in PROXY_HEADERS):
        return False
    try:
        client=ipaddress.ip_address(request.remote_addr or '')
        if isinstance(client,ipaddress.IPv6Address) and client.ipv4_mapped:
            client=client.ipv4_mapped
        parsed=urlsplit('//'+request.host)
        if not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
            return False
        host=host_key(parsed.hostname)
    except ValueError:
        return False
    return host in current_app.config['SYNC_ALLOWED_HOSTS'] and any(
        client in net for net in current_app.config['SYNC_ALLOWED_NETWORKS'])

@bp.before_request
def access():
    if current_app.config['SYNC_UI_ACCESS']=='internal':
        if not allowed_internal_request():
            abort(403)
        if request.endpoint in ('calendar_sync.login','calendar_sync.logout'):
            abort(404)
        if request.method=='GET' and not session.get('csrf'):
            session.permanent=True
            session['csrf']=secrets.token_urlsafe(32)
    elif request.endpoint!='calendar_sync.login' and not session.get('operator'):
        return redirect(url_for('calendar_sync.login'))
    if request.method=='POST':
        token=session.get('csrf')
        if not token or not eq(request.form.get('csrf',''),token):
            abort(400)

@bp.after_request
def guards(resp):
    resp.headers.update({'Cache-Control':'no-store','X-Frame-Options':'DENY',
        'X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer',
        'Content-Security-Policy':"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"})
    return resp

@bp.route('/login',methods=['GET','POST'])
def login():
    if request.method=='GET':
        session.setdefault('csrf',secrets.token_urlsafe(32))
        return render_template('sync.html',login=True)
    now=time.monotonic()
    with LOCK:
        FAILS[:]=[x for x in FAILS if now-x<300]
        if len(FAILS)>=8:
            return render_template('sync.html',login=True,notice='Too many attempts. Try again in five minutes.'),429
        if not eq(request.form.get('password',''),os.getenv('SYNC_UI_PASSWORD','')):
            FAILS.append(now)
            return render_template('sync.html',login=True,notice='Password not accepted.'),401
    session.clear()
    session.permanent=True
    session.update(operator=True,csrf=secrets.token_urlsafe(32))
    return redirect(url_for('calendar_sync.home'))

@bp.post('/logout')
def logout():
    session.clear()
    return redirect(url_for('calendar_sync.login'))

def load_job(p):
    with LOCK:
        return dict(JOBS.get(p,{}))

def enqueue(p,mode,expected=None,*,bci_choices=None,bci_deletes=()):
    def work():
        try:
            value=core.run(p,apply=mode=='apply',expected=expected,bci_choices=bci_choices,bci_deletes=bci_deletes)
            update={'value':value}
        except SyncError as e:
            update={'error':str(e)}
        except Exception as e:
            LOG.error('Calendar sync job failed (%s)',type(e).__name__)
            update={'error':'Unexpected provider or configuration error. No further operations were performed.'}
        with LOCK:
            JOBS[p].update(running=False,finished=time.monotonic(),**update)
    with LOCK:
        if any(j['running'] for j in JOBS.values()):
            raise SyncError('Another job is already running.')
        JOBS[p]={'running':True,'mode':mode,'bci_choices':bci_choices,'bci_deletes':bci_deletes}
        POOL.submit(work)

@bp.get('/',strict_slashes=False)
def home():
    try:
        config=core.configuration()
    except SyncError as e:
        config={}; flash(str(e))
    with core.db() as c:
        pairs=[dict(row) for row in c.execute('select * from pairs where archived=0 order by id')]
        archived=[dict(row) for row in c.execute('select * from pairs where archived=1 order by id')]
    for row in archived:
        row['title']=' ↔ '.join(config.get(row[s],{}).get('label',row[s]) for s in 'ab')
    for p in pairs:
        p['names']={side:config.get(p[side],{}).get('label',p[side]) for side in 'abcd' if p[side]}
        p['affixes']=core.source_affixes(p)
        p['is_bci']=config.get(p['c'],{}).get('kind')=='bci'
        p['fourth_options']={k:v for k,v in config.items()
                             if v.get('kind')=='outlook' and k not in {p[s] for s in 'abc'}}
        p['job']=load_job(p['id'])
        job=p['job']
        p['fresh']=(job.get('mode')=='preview' and job.get('value')
                    and time.monotonic()-job.get('finished',0)<LAST_PREVIEW)
    return render_template('sync.html',pairs=pairs,archived=archived,calendars=config,modes=core.MODES,copy_modes=core.COPY_MODES,group_mode=groups.MODE_LABEL,bci_mode=bci_group.MODE,
                           internal=current_app.config['SYNC_UI_ACCESS']=='internal')

def permit_credentials():
    return request.is_secure or (
        current_app.config['SYNC_UI_ACCESS']=='internal'
        and os.getenv('SYNC_ALLOW_INSECURE_CONNECTION_SETUP')=='1')

def render_connections(*,kind=None,key=None,form=None,notice=None,status=200):
    try:
        records=core.configuration()
    except SyncError as e:
        records={}
        notice=notice or str(e)
    return render_template('connections.html',records=records,kind=kind,key=key,
        values=form or {},notice=notice,kinds=connections.KINDS,fields=connections.FIELDS,
        secret_fields=connections.SECRETS,secure_setup=permit_credentials(),plain_http=not request.is_secure),status

@bp.get('/connections')
def list_connections():
    return render_connections()

@bp.route('/connections/new/<any(outlook,google,caldav,bci):kind>',methods=['GET','POST'])
def new_connection(kind):
    if request.method=='GET':
        return render_connections(kind=kind)
    if not permit_credentials():
        return render_connections(kind=kind,notice='Use HTTPS to enter credentials.',status=403)
    try:
        core.save_connection(kind,request.form)
        flash('Connection saved. Test access before pairing it.')
        return redirect(url_for('calendar_sync.list_connections'))
    except SyncError as e:
        public={k:request.form.get(k,'') for k in ('key','label',*(x[0] for x in connections.FIELDS[kind]))}
        return render_connections(kind=kind,form=public,notice=str(e),status=400)

@bp.route('/connections/<key>/edit',methods=['GET','POST'])
def edit_connection(key):
    try:
        connection=core.configuration().get(key)
    except SyncError as e:
        return render_connections(notice=str(e),status=400)
    if not connection or not connection.get('_managed') or connection.get('auth')=='delegated':
        abort(404)
    kind=connection['kind']
    if request.method=='GET':
        return render_connections(kind=kind,key=key,form=connection)
    if not permit_credentials():
        return render_connections(kind=kind,key=key,form=connection,notice='Use HTTPS to enter credentials.',status=403)
    try:
        core.save_connection(kind,request.form,existing_key=key)
        flash('Connection updated.')
        return redirect(url_for('calendar_sync.list_connections'))
    except SyncError as e:
        public={k:request.form.get(k,'') for k in ('label',*(x[0] for x in connections.FIELDS[kind]))}
        return render_connections(kind=kind,key=key,form=public,notice=str(e),status=400)

@bp.post('/connections/<key>/<any(test,remove):action>')
def connection_action(key,action):
    try:
        if action=='test':
            connection=core.configuration().get(key)
            if not connection:
                raise SyncError('Connection not found.')
            core.provider_for(key,connection).check()
            flash('Read access confirmed. Verify write access later with a small test appointment.')
        else:
            if request.form.get('confirm')!='yes':
                raise SyncError('Confirm that you want to remove this connection.')
            core.remove_connection(key)
            flash('Connection removed. No calendar events were changed.')
    except SyncError as e:
        flash(str(e))
    except Exception as e:
        LOG.warning('Connection check failed (%s)',type(e).__name__)
        flash('Provider validation failed. Check the calendar ID, credentials and access grants.')
    return redirect(url_for('calendar_sync.list_connections'))

def microsoft_owner():
    return session.get('microsoft_owner')

@bp.get('/microsoft')
def microsoft_home():
    if not microsoft_owner():
        session['microsoft_owner']=secrets.token_urlsafe(32)
    pending=microsoft.current(session.get('microsoft_pending'),microsoft_owner())
    tenant,client=microsoft.preset()
    return render_template('microsoft.html',accounts=microsoft.public_accounts(),pending=pending,
                           fixed_tenant=tenant,fixed_client=client,sign_in=microsoft.SIGN_IN)

@bp.post('/microsoft/<any(begin,finish,cancel):action>')
def microsoft_sign_in(action):
    owner=microsoft_owner()
    if not owner:
        abort(400)
    try:
        if action=='begin':
            session['microsoft_pending']=microsoft.begin(owner,request.form.get('tenant_id',''),
                                                        request.form.get('client_id',''))
        elif action=='finish':
            account=microsoft.exchange(session.get('microsoft_pending'),owner)
            if account:
                session.pop('microsoft_pending',None)
                flash('Microsoft connected. Choose a calendar to add.')
                return redirect(url_for('calendar_sync.microsoft_calendars',account=account))
            flash('Microsoft is still waiting. Finish sign-in on the Microsoft page, then try again.')
        else:
            microsoft.cancel(session.pop('microsoft_pending',None),owner)
            flash('Sign-in cancelled.')
    except SyncError as e:
        flash(str(e))
    return redirect(url_for('calendar_sync.microsoft_home'))

@bp.route('/microsoft/<account>/calendars',methods=['GET','POST'])
def microsoft_calendars(account):
    accounts=microsoft.public_accounts()
    connected=accounts.get(account)
    if not connected:
        abort(404)
    try:
        if request.method=='POST':
            microsoft.add_calendar(account,request.form.get('calendar_id',''),
                                   request.form.get('label','').strip(),
                                   request.form.get('timezone','America/New_York'),
                                   request.form.get('windows_timezone','Eastern Standard Time'))
            flash('Outlook calendar added. Return to sync pairs to pair it.')
            return redirect(url_for('calendar_sync.list_connections'))
        available=microsoft.calendars(account)
    except SyncError as e:
        flash(str(e))
        return redirect(url_for('calendar_sync.microsoft_home'))
    return render_template('microsoft.html',accounts=accounts,connected=connected,
                           account=account,available=available)

@bp.post('/microsoft/<account>/disconnect')
def microsoft_disconnect(account):
    try:
        if request.form.get('confirm')!='yes':
            raise SyncError('Confirm that you want to remove this account’s saved sign-in.')
        microsoft.disconnect(account)
        flash('Saved Microsoft sign-in removed from this app. No calendar events were changed.')
    except SyncError as e:
        flash(str(e))
    return redirect(url_for('calendar_sync.microsoft_home'))

@bp.post('/pairs')
def add():
    try:
        core.create_pair(request.form.get('a',''),request.form.get('b',''),core.configuration(),request.form,
                         third=request.form.get('c',''))
        flash('Three-calendar group created. Preview it before writing.' if request.form.get('c')
              else 'Pair created. Preview it before writing to either calendar.')
    except SyncError as e:
        flash(str(e))
    return redirect(url_for('calendar_sync.home'))

@bp.get('/pairs/<int:p>/history')
def run_history(p):
    page=max(1,min(4,request.args.get('page',1,type=int)))
    with core.db() as c:
        try:
            pair=dict(core.get_pair(c,p))
        except SyncError:
            abort(404)
        runs,has_more=history.read(c,p,page)
    try:
        config=core.configuration()
    except SyncError:
        config={}
    names=[config.get(pair[k],{}).get('label',pair[k]) for k in 'abcd' if pair[k]]
    return render_template('history.html',pair=pair,names=names,runs=runs,page=page,has_more=has_more,
                           modes={**core.MODES,'group':groups.MODE_LABEL,'bci':bci_group.MODE},limit=history.LIMIT)

@bp.post('/pairs/<int:p>/settings')
def pair_settings(p):
    try:
        if core.configure_pair(p,request.form):
            # An old preview cannot be reused after the rules have changed.
            with LOCK:
                if not JOBS.get(p,{}).get('running'):
                    JOBS.pop(p,None)
            flash('Sync settings saved. Automatic sync is paused until you review and apply a new preview.')
        else:
            flash('Sync settings are unchanged.')
    except SyncError as e:
        flash(str(e))
    return redirect(url_for('calendar_sync.home'))

@bp.post('/pairs/<int:p>/expand')
def expand(p):
    try:
        groups.expand(p,request.form.get('c',''),request.form)
        with LOCK:
            if not JOBS.get(p,{}).get('running'):
                JOBS.pop(p,None)
        flash('Third calendar added. Existing links and history were kept. Review a new preview before syncing.')
    except SyncError as e:
        flash(str(e))
    return redirect(url_for('calendar_sync.home'))

@bp.post('/pairs/<int:p>/add-fourth')
def add_fourth(p):
    from . import fourth
    try:
        fourth.attach(p,request.form.get('d',''),request.form)
        with LOCK:
            if not JOBS.get(p,{}).get('running'):
                JOBS.pop(p,None)
        flash('Fourth Outlook sender added. No calendars changed. Preview before writing.')
    except SyncError as e:
        flash(str(e))
    return redirect(url_for('calendar_sync.home'))


@bp.post('/pairs/<int:p>/relink')
def relink(p):
    try:
        key=request.form.get('relink','')
        job=load_job(p)
        value=job.get('value') or {}
        offers=value.get('bci_relinks',[])+[r for g in value.get('bci_manual_relinks',()) for r in g]
        if (request.form.get('confirm')!='yes' or not re.fullmatch(r'[0-9a-f]{64}',key)
                or job.get('mode')!='preview' or job.get('running')
                or time.monotonic()-job.get('finished',0)>LAST_PREVIEW
                or not eq(request.form.get('review',''),value.get('fingerprint','-'))
                or key not in {x['key'] for x in offers}):
            raise SyncError('Open a fresh preview and confirm the individual appointment match.')
        core.relink_bci_pair(p,key)
        with LOCK:
            if not JOBS.get(p,{}).get('running'):
                JOBS.pop(p,None)
        flash('Existing events linked without changing either calendar. Automatic sync is paused; run a fresh preview.')
    except SyncError as e:
        flash(str(e))
    return redirect(url_for('calendar_sync.home'))


@bp.post('/pairs/<int:p>/adopt-originals')
def adopt_originals(p):
    try:
        keys=request.form.getlist('original')
        job=load_job(p)
        value=job.get('value') or {}
        offered={x['key'] for x in value.get('bci_adoptions',())}
        if (request.form.get('confirm')!='yes' or not 1<=len(keys)<=35
                or len(set(keys))!=len(keys) or not set(keys)<=offered
                or job.get('mode')!='preview' or job.get('running')
                or time.monotonic()-job.get('finished',0)>LAST_PREVIEW
                or not eq(request.form.get('review',''),value.get('fingerprint','-'))):
            raise SyncError('Open a fresh preview and confirm the selected originals.')
        count=core.adopt_bci_originals(p,keys)
        with LOCK:
            if not JOBS.get(p,{}).get('running'):
                JOBS.pop(p,None)
        flash(f'Recorded {count} as original appointments. No calendars changed. Preview again to review proposed copies.')
    except SyncError as e:
        flash(str(e))
    return redirect(url_for('calendar_sync.home'))


@bp.post('/pairs/<int:p>/<any(preview,apply,enable,pause):action>')
def pair_action(p,action):
    try:
        with core.db() as c:
            pair=core.get_pair(c,p)
        if action=='preview':
            choices={k[6:]:request.form[k] for k in request.form if k.startswith('order_') and request.form[k]}
            deletes=tuple(request.form.getlist('confirm_delete'))
            if len(choices)>100 or len(deletes)>100 or any(not re.fullmatch(r'[0-9a-f]{64}',k) for k in (*choices,*deletes)):
                raise SyncError('Invalid BCI review selection. Open a fresh preview.')
            if choices or deletes:
                if not pair['c'] or core.configuration().get(pair['c'],{}).get('kind')!='bci':
                    raise SyncError('These review selections only apply to a BCI dispatch group.')
                j=load_job(p)
                val=j.get('value') or {}
                if j.get('mode')!='preview' or time.monotonic()-j.get('finished',0)>LAST_PREVIEW or not eq(request.form.get('review',''),val.get('fingerprint','-')):
                    raise SyncError('Open a fresh preview before approving individual BCI changes.')
                if set(choices)-{x['key'] for x in val.get('bci_choices',())} or set(deletes)-{x['key'] for x in val.get('bci_delete_reviews',())}:
                    raise SyncError('This booking is not part of the current BCI review.')
            enqueue(p,'preview',bci_choices=choices,bci_deletes=deletes)
        elif action=='apply':
            j=load_job(p)
            expected=request.form.get('plan','')
            if (j.get('mode')!='preview' or not j.get('value')
                or time.monotonic()-j.get('finished',0)>LAST_PREVIEW
                or not eq(expected,j['value']['fingerprint'])):
                raise SyncError('Run a fresh preview and review it before applying.')
            enqueue(p,'apply',expected,bci_choices=j.get('bci_choices'),bci_deletes=j.get('bci_deletes',()))
        else:
            with core.exclusive(),core.db() as c:
                if core.get_pair(c,p)['archived']:
                    raise SyncError('This sync was retired when its calendar joined a group.')
                if action=='enable' and (not core.get_pair(c,p)['armed'] or request.form.get('confirm')!='yes'):
                    raise SyncError('Complete a manual sync and confirm before enabling automatic writes.')
                c.execute('update pairs set auto=? where id=?',(action=='enable',p))
                if action=='pause':
                    c.execute('delete from bci_missing_originals where pair=?',(p,))
            flash('Automatic sync enabled. The worker must also be running.' if action=='enable'
                  else 'Automatic sync is paused.')
    except SyncError as e:
        flash(str(e))
    return redirect(url_for('calendar_sync.home'))
