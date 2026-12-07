"""Authenticated, private UI for pairing, previewing and enabling two-way sync."""
import hmac
import logging
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from flask import (Blueprint, abort, flash, redirect, render_template,
                   request, session, url_for)
from . import core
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

def configure(app):
    password=os.getenv('SYNC_UI_PASSWORD','')
    key=os.getenv('SYNC_SESSION_KEY','')
    if not password and not key:
        return
    if len(password)<16 or len(key)<32:
        LOG.warning('Sync dashboard disabled: set a dedicated password and session key of sufficient length.')
        return
    app.config.update(SECRET_KEY=key,SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SECURE=os.getenv('SYNC_INSECURE_LOCAL_HTTP')!='1',
                      SESSION_COOKIE_SAMESITE='Strict',SESSION_COOKIE_NAME='gcc_sync_session',
                      SESSION_COOKIE_PATH='/sync',PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
                      MAX_CONTENT_LENGTH=65536)
    app.register_blueprint(bp)

@bp.before_request
def access():
    if request.endpoint!='calendar_sync.login' and not session.get('operator'):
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

def enqueue(p,mode,expected=None):
    def work():
        try:
            value=core.run(p,apply=mode=='apply',expected=expected)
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
        JOBS[p]={'running':True,'mode':mode}
        POOL.submit(work)

@bp.get('/',strict_slashes=False)
def home():
    try:
        config=core.configuration()
    except SyncError as e:
        config={}; flash(str(e))
    with core.db() as c:
        pairs=[dict(row) for row in c.execute('select * from pairs order by id')]
    for p in pairs:
        p['job']=load_job(p['id'])
        job=p['job']
        p['fresh']=(job.get('mode')=='preview' and job.get('value')
                    and time.monotonic()-job.get('finished',0)<LAST_PREVIEW)
    return render_template('sync.html',pairs=pairs,calendars=config)

@bp.post('/pairs')
def add():
    try:
        core.create_pair(request.form.get('a',''),request.form.get('b',''),core.configuration())
        flash('Pair created. Preview it before writing to either calendar.')
    except SyncError as e:
        flash(str(e))
    return redirect(url_for('calendar_sync.home'))

@bp.post('/pairs/<int:p>/<any(preview,apply,enable,pause):action>')
def pair_action(p,action):
    try:
        with core.db() as c:
            pair=core.get_pair(c,p)
        if action=='preview':
            enqueue(p,'preview')
        elif action=='apply':
            j=load_job(p)
            expected=request.form.get('plan','')
            if (j.get('mode')!='preview' or not j.get('value')
                or time.monotonic()-j.get('finished',0)>LAST_PREVIEW
                or not eq(expected,j['value']['fingerprint'])):
                raise SyncError('Run a fresh preview and review it before applying.')
            enqueue(p,'apply',expected)
        else:
            if action=='enable' and (not pair['armed'] or request.form.get('confirm')!='yes'):
                raise SyncError('Complete a manual sync and confirm before enabling automatic writes.')
            with core.exclusive(),core.db() as c:
                c.execute('update pairs set auto=? where id=?',(action=='enable',p))
            flash('Automatic sync enabled for this pair. The worker must also be running.' if action=='enable'
                  else 'Automatic sync is paused for this pair.')
    except SyncError as e:
        flash(str(e))
    return redirect(url_for('calendar_sync.home'))
