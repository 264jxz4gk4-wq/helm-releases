#!/usr/bin/env python3
"""
End-to-end test of Helm's Samsung support against samsung_sim.py.

Start the simulator first (it prints the HELM_SAMSUNG_* values), then:
    SIM=192.0.2.2 python3 test_e2e.py path/to/fixtures
"""
import base64
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urlencode

SIM = os.environ.get('SIM', '192.0.2.2')
FIX = sys.argv[1] if len(sys.argv) > 1 else os.path.expanduser('~/work/fixtures')
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
os.environ.setdefault('HELM_SAMSUNG_SIGNIN_URL', 'http://%s:8095/accounts/signInGate' % SIM)
os.environ.setdefault('HELM_SAMSUNG_CERT_URL', 'http://%s:8095' % SIM)
os.environ.setdefault('HELM_SAMSUNG_CA_DIR', '/tmp/simca')
sys.path.insert(0, ROOT)

from flask import Flask  # noqa: E402
import samsung  # noqa: E402

DATA = tempfile.mkdtemp(prefix='helm-samsung-test-')
app = Flask(__name__)
WOL = []
app.register_blueprint(samsung.make_blueprint(
    local_ip=lambda: SIM, data_dir=DATA, ca_dir=os.path.join(ROOT, 'samsung_ca'),
    send_magic_packet=lambda mac, ip=None: WOL.append((mac, ip))))
c = app.test_client()

PASS, FAIL = [], []


def check(name, cond, detail=''):
    (PASS if cond else FAIL).append(name)
    print(('  ok   ' if cond else '  FAIL ') + name + ('' if cond else '  -> %s' % (detail,)))


def sim(path, body=None):
    url = 'http://%s:8090%s' % (SIM, path)
    if body is None and path == '/sim/state':
        return json.loads(urllib.request.urlopen(url, timeout=5).read())
    body = body or {}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
    return json.loads(urllib.request.urlopen(req, timeout=5).read())


def get(path):
    return c.get(path).get_json()


def post(path, body):
    return c.post(path, json=body).get_json()


def wait_job(jid, timeout=90):
    t = time.time()
    while time.time() - t < timeout:
        j = get('/samsung/job?id=' + jid)
        if j['state'] != 'running':
            return j
        time.sleep(0.3)
    return j


def wgt(name):
    with open(os.path.join(FIX, name), 'rb') as f:
        return base64.b64encode(f.read()).decode()


def install(name, replace=False):
    r = post('/samsung/install', {'ip': SIM, 'data': wgt(name), 'replace': replace})
    assert r['success'], r
    return wait_job(r['job'])


class Form(HTMLParser):
    def __init__(self):
        super().__init__()
        self.action, self.fields = None, {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'form':
            self.action = a.get('action')
        if tag == 'input' and a.get('name') and a.get('type') != 'checkbox':
            self.fields[a['name']] = a.get('value', '')


def browser_sign_in(url, noemail=False):
    """What the person's browser does: Samsung's page, then its POST back to Helm."""
    page = urllib.request.urlopen(url, timeout=5).read().decode()
    f = Form(); f.feed(page)
    fields = dict(f.fields)
    if noemail:
        fields['noemail'] = 'on'
    action = 'http://%s:8095%s' % (SIM, f.action)
    page2 = urllib.request.urlopen(urllib.request.Request(action, data=urlencode(fields).encode()), timeout=5).read().decode()
    f2 = Form(); f2.feed(page2)
    assert f2.action.startswith('http://localhost:4794/'), f2.action
    return urllib.request.urlopen(urllib.request.Request(f2.action, data=urlencode(f2.fields).encode()), timeout=5).read().decode()


print('Helm data folder:', DATA)
st = sim('/sim/state')
sim('/sim/devmode', {'on': False, 'ip': ''}); sim('/sim/restart'); sim('/sim/forget-pairings')
sim('/sim/auto-allow', {'on': False})
for a in list(st['apps']):
    if a['app_type'] == 4:
        sim('/sim/remove-app', {'package': a['appId'].split('.')[0]})

print('\n1. Detecting the TV')
i = get('/samsung/info?ip=' + SIM)
check('it is recognised as a Samsung TV', i.get('samsung') is True, i)
check('name and model come through', i.get('name') == 'Samsung Q80 Series (65)' and i.get('model') == 'QN65Q80CAFXZA', i)
check('MAC for Wake-on-LAN', bool(re.match(r'^([0-9a-f]{2}:){5}[0-9a-f]{2}$', i.get('mac', ''))), i.get('mac'))
check('developer mode off is reported', i['install']['reason'] == 'devmode_off', i['install'])
nonsam = get('/samsung/info?ip=192.0.2.250&timeout=0.5')
check('a non-Samsung address says not Samsung', nonsam.get('samsung') is False, nonsam)

print('\n2. Developer mode problems, in the order people hit them')
sim('/sim/devmode', {'on': True, 'ip': '192.0.2.77'})
i = get('/samsung/info?ip=' + SIM)
check('Host PC IP for another computer is caught', i['install']['reason'] == 'ip_mismatch' and SIM in i['install']['message'], i['install'])
sim('/sim/devmode', {'on': True, 'ip': '127.0.0.1'})
i = get('/samsung/info?ip=' + SIM)
check('Host PC IP 127.0.0.1 (TizenBrew setting) is explained', i['install']['reason'] == 'ip_local', i['install'])
sim('/sim/devmode', {'on': True, 'ip': SIM})
i = get('/samsung/info?ip=' + SIM)
check('right IP but not restarted -> restart needed', i['install']['reason'] == 'restart', i['install'])
r = install('Hello.wgt')
check('install before restart fails with the restart message', r['state'] == 'error' and 'restart' in r['error'].lower(), r)
sim('/sim/restart')
i = get('/samsung/info?ip=' + SIM)
check('after restart it is ready', i['install']['ready'] is True, i['install'])

print('\n3. Remote pairing')
r = post('/samsung/remote/key', {'ip': SIM, 'key': 'home'})
check('keys before pairing ask to pair', r['success'] is False and r.get('kind') == 'not_paired', r)
r = post('/samsung/remote/pair', {'ip': SIM})
check('pairing starts and waits for the TV', r['state'] == 'waiting', r)
time.sleep(0.5)
pend = sim('/sim/state')['pairing']
check('the TV shows "Allow Helm to connect?"', len(pend) == 1 and pend[0]['name'] == 'Helm', pend)
sim('/sim/pairing', {'id': pend[0]['id'], 'allow': False})
time.sleep(0.6)
s = get('/samsung/remote/status?ip=' + SIM)
check('Deny is reported clearly', s['state'] == 'denied' and 'Allow' in s['error'], s)
post('/samsung/remote/pair', {'ip': SIM})
time.sleep(0.5)
pend = sim('/sim/state')['pairing']
sim('/sim/pairing', {'id': pend[0]['id'], 'allow': True})
time.sleep(0.6)
s = get('/samsung/remote/status?ip=' + SIM)
check('Allow pairs and saves the token', s['state'] == 'paired' and s['paired'], s)
for k in ('up', 'right', 'ok', 'vol_up', 'back'):
    post('/samsung/remote/key', {'ip': SIM, 'key': k})
post('/samsung/remote/text', {'ip': SIM, 'text': 'héllo wörld 🎬'})
time.sleep(0.4)
ev = [e['text'] for e in sim('/sim/state')['events']]
check('buttons reach the TV as Samsung keys', all(any(x in t for t in ev) for x in ('KEY_UP', 'KEY_RIGHT', 'KEY_ENTER', 'KEY_VOLUP', 'KEY_RETURN')), ev[-8:])
check('typing reaches the TV, accents and emoji included', sim('/sim/state')['typed'].endswith('héllo wörld 🎬'), sim('/sim/state')['typed'])
apps = get('/samsung/remote/apps?ip=' + SIM)
check("the TV's app list comes back", apps['success'] and any(a['name'] == 'Netflix' for a in apps['apps']), apps)
post('/samsung/remote/launch', {'ip': SIM, 'app': '3201907018807'})
time.sleep(0.4)
check('opening an app works', sim('/sim/state')['screen'] == 'app:3201907018807', sim('/sim/state')['screen'])

print('\n4. Reconnecting with the saved token (no prompt)')
sim('/sim/restart')  # drops the websocket
time.sleep(0.5)
r = post('/samsung/remote/key', {'ip': SIM, 'key': 'home'})
time.sleep(0.3)
check('a key after the TV restarted reconnects silently', r['success'] and not sim('/sim/state')['pairing'], r)
check('...and the key arrived', sim('/sim/state')['screen'] == 'home')

print('\n5. First install: Samsung sign-in and certificates')
r = install('Hello.wgt')
check('without a certificate Helm asks to sign in', r['state'] == 'needs_signin', r)
s = post('/samsung/signin/start', {})
check('sign-in link is Samsung SignInGate with Helm\'s callback', 'clientId=v285zxnl3h' in s['url'] and 'localhost%3A4794' in s['url'], s['url'])
page = browser_sign_in(s['url'], noemail=True)
check('the browser lands on Helm\'s "signed in" page', "signed in" in page.lower(), page[:200])
r = install('Hello.wgt')
check('an account without an email gets a clear message', r['state'] == 'error' and 'email' in r['error'], r)
s = post('/samsung/signin/start', {})
browser_sign_in(s['url'])
check('sign-in status shows signed in', get('/samsung/signin/status')['signed_in'] is True)
t0 = time.time()
r = install('Hello.wgt')
check('install succeeds after signing in', r['state'] == 'done', r)
print('       (install took %.1fs)' % (time.time() - t0))
tv = sim('/sim/state')
check('the TV lists the app', any(a['appId'] == 'HeLLo12345.Hello' for a in tv['apps']), tv['apps'])
cert = get('/samsung/certificate')
check('certificate covers this TV', tv['duid'] in cert['tvs'].get('public', []), cert)
check('certificate files are on disk', set(os.listdir(os.path.join(DATA, 'certs'))) >= {
    'author.key.pem', 'author.chain.pem', 'distributor-public.key.pem', 'distributor-public.chain.pem'}, os.listdir(os.path.join(DATA, 'certs')))

print('\n6. Real app: TizenBrew built from source')
r = install('TizenBrew.wgt')
check('TizenBrew installs', r['state'] == 'done', r)
check('...with its real title', r.get('title') == 'TizenBrewNextGeneration', r.get('title'))
cat = get('/samsung/catalog?ip=' + SIM)
check('catalog sees what is installed', any(a['app_id'] == 'xvvl3S1bvH.TizenBrewStandalone' for a in cat['installed'] or []), cat.get('installed'))
check('catalog reads the Tizen version', cat['tizen'] == '7.0', cat.get('tizen'))
check('catalog marks TizenBrew installed', next(a for a in cat['apps'] if a['id'] == 'tizenbrew')['installed'], cat['apps'])

print('\n7. Updating keeps working (same author certificate)')
r = install('Hello.wgt')
check('reinstalling the same app updates it', r['state'] == 'done', r)

print('\n8. Partner-level app')
r = install('PartnerApp.wgt')
check('partner app installs (Helm asks Samsung for a partner certificate)', r['state'] == 'done', r)
cert = get('/samsung/certificate')
check('partner certificate covers this TV', tv['duid'] in cert['tvs'].get('partner', []), cert)

print('\n9. App needs a newer TV')
r = install('Future.wgt')
check('a Tizen 9 app on a Tizen 7 TV is refused before uploading', r['state'] == 'error' and r.get('kind') == 'too_old' and '9.0' in r['error'], r)

print('\n10. Opening and removing sideloaded apps')
r = post('/samsung/open', {'ip': SIM, 'app': 'HeLLo12345.Hello'})
check('open over sdb', r['success'] and sim('/sim/state')['screen'] == 'app:HeLLo12345.Hello', r)
r = post('/samsung/uninstall', {'ip': SIM, 'app': 'HeLLo12345.Hello'})
check('uninstall', r['success'] and not any(a['appId'] == 'HeLLo12345.Hello' for a in sim('/sim/state')['apps']), r)
r = post('/samsung/uninstall', {'ip': SIM, 'app': 'HeLLo12345.Hello'})
check('uninstalling twice explains', r['success'] is False and 'already' in r['error'], r)

print('\n11. Another person\'s copy is already on the TV')
saved = os.path.join(DATA, 'certs-saved')
shutil.copytree(os.path.join(DATA, 'certs'), saved)
post('/samsung/certificate/reset', {})
s = post('/samsung/signin/start', {}); browser_sign_in(s['url'])
r = install('TizenBrew.wgt')
check('a different author over an existing install is explained', r['state'] == 'error' and r.get('kind') == 'other_copy', r)
r = install('TizenBrew.wgt', replace=True)
check('"remove and install again" fixes it', r['state'] == 'done', r)

print('\n12. Putting the original certificates back')
post('/samsung/certificate/reset', {})
shutil.rmtree(os.path.join(DATA, 'certs'))
shutil.copytree(saved, os.path.join(DATA, 'certs'))
check('the restored certificate still covers the TV', tv['duid'] in get('/samsung/certificate')['tvs'].get('public', []))

print('\n13. Wrong computer and standby')
sim('/sim/devmode', {'on': True, 'ip': '192.0.2.99'}); sim('/sim/restart')
r = install('Hello.wgt')
check('installs are blocked with the IP to type in', r['state'] == 'error' and SIM in r['error'], r)
sim('/sim/devmode', {'on': True, 'ip': SIM}); sim('/sim/restart')
sim('/sim/power', {'on': False})
r = post('/samsung/remote/key', {'ip': SIM, 'key': 'home'})
check('a key while the TV is in standby gives a clear error', r['success'] is False, r)
r = post('/samsung/wake', {'ip': SIM, 'mac': i['mac']})
check('Wake-on-LAN is sent to the TV\'s MAC', r['success'] and WOL and WOL[-1][0] == i['mac'], (r, WOL))
sim('/sim/power', {'on': True})

print('\n%d passed, %d failed' % (len(PASS), len(FAIL)))
if FAIL:
    print('FAILED:', FAIL)
sys.exit(1 if FAIL else 0)
