#!/usr/bin/env python3
"""
End-to-end test of Helm's Roku support (roku.py) against roku_sim.py.

Start the simulator first, then:
    SIM=127.0.0.5 python3 test_e2e.py
Needs the internet for the real Playlet download (GitHub). The GitHub API
lookup is answered locally so the test also runs where api.github.com is
blocked.
"""
import base64
import io
import json
import os
import sys
import tempfile
import time
import urllib.request
import zipfile

SIM = os.environ.get('SIM', '127.0.0.5')
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
sys.path.insert(0, ROOT)

from flask import Flask  # noqa: E402
import roku  # noqa: E402
import tvcommon  # noqa: E402

RELEASES = {
    'iBicha/playlet': {'tag_name': 'v0.48.10', 'assets': [
        {'name': 'playlet-lib.zip', 'browser_download_url': 'https://github.com/iBicha/playlet/releases/download/v0.48.10/playlet-lib.zip'},
        {'name': 'playlet.zip', 'browser_download_url': 'https://github.com/iBicha/playlet/releases/download/v0.48.10/playlet.zip'}]},
}
_real_latest = tvcommon.Releases.latest


def fake_latest(self, repo, name):
    if repo in RELEASES:
        return RELEASES[repo]
    return _real_latest(self, repo, name)
tvcommon.Releases.latest = fake_latest

DATA = tempfile.mkdtemp(prefix='helm-roku-test-')
print('Helm data folder:', DATA)
app = Flask(__name__)
WOL = []
app.register_blueprint(roku.make_blueprint(data_dir=DATA, send_magic_packet=lambda mac, ip=None: WOL.append((mac, ip))))
c = app.test_client()
PASS, FAIL = [], []


def check(name, cond, detail=''):
    (PASS if cond else FAIL).append(name)
    print(('  ok   ' if cond else '  FAIL ') + name + ('' if cond else '  -> %s' % (detail,)))


def sim(path, body=None):
    url = 'http://%s:8092%s' % (SIM, path)
    if body is None and path == '/sim/state':
        return json.loads(urllib.request.urlopen(url, timeout=5).read())
    req = urllib.request.Request(url, data=json.dumps(body or {}).encode(), headers={'Content-Type': 'application/json'})
    return json.loads(urllib.request.urlopen(req, timeout=5).read())


def get(path):
    return c.get(path).get_json()


def post(path, body):
    return c.post(path, json=body).get_json()


def wait(fn, timeout=10):
    t = time.time()
    while time.time() - t < timeout:
        v = fn()
        if v:
            return v
        time.sleep(0.2)
    return None


def wait_job(jid, timeout=120):
    t = time.time()
    while time.time() - t < timeout:
        j = get('/roku/job?id=' + jid)
        if j['state'] != 'running':
            return j
        time.sleep(0.3)
    return j


def channel(title='Helm Test', version=(1, 0, 3), brs=b'sub Main()\n  print "hi"\nend sub\n'):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('manifest', 'title=%s\nmajor_version=%d\nminor_version=%d\nbuild_version=%05d\n' % ((title,) + version))
        z.writestr('source/main.brs', brs)
        z.writestr('images/pad.bin', os.urandom(2048))
    return base64.b64encode(buf.getvalue()).decode()


def back_up():
    time.sleep(0.4)
    return wait(lambda: get('/roku/info?ip=' + SIM).get('roku'), 15)


Q = '?ip=' + SIM

print('\n1. Detecting the Roku')
i = get('/roku/info' + Q)
check('it is recognised as a Roku', i.get('roku') is True, i)
check('name, model and serial come through', i.get('name') == 'Living Room Roku TV' and i.get('model') == 'TCL 55S455'
      and len(i.get('serial', '')) == 12, i)
check('Developer Mode off is reported', i.get('dev_enabled') is False, i)
check('a non-Roku address says not Roku', get('/roku/info?ip=127.0.0.9').get('roku') is False)

print('\n2. Remote')
for k in ('up', 'ok', 'back', 'play_pause', 'vol_up'):
    post('/roku/key', {'ip': SIM, 'key': k})
check('buttons reach the Roku as ECP keys', sim('/sim/state')['keys'][-5:] == ['Up', 'Select', 'Back', 'Play', 'VolumeUp'],
      sim('/sim/state')['keys'])
post('/roku/text', {'ip': SIM, 'text': u'Café & tea'})
check('typing reaches the Roku, accents and symbols included', sim('/sim/state')['typed'] == u'Café & tea',
      sim('/sim/state')['typed'])
a = get('/roku/apps' + Q)
check("the Roku's channels come back", any(x['name'] == 'Netflix' for x in a.get('apps', [])), a)
icon = c.get(a['apps'][0]['icon'])
check('channel icons load through Helm', icon.status_code == 200 and icon.data[:4] == b'\x89PNG', icon.status_code)
r = post('/roku/launch', {'ip': SIM, 'app': '12'})
check('opening a channel works', r.get('success') and sim('/sim/state')['screen'] == 'app:12', r)
a = get('/roku/apps' + Q)
check('the open channel is marked', next(x for x in a['apps'] if x['id'] == '12')['active'] is True)
r = post('/roku/store', {'ip': SIM, 'app': '592369'})
check('store channels open in the Roku Channel Store', r.get('success') and sim('/sim/state')['screen'] == 'store:Jellyfin', r)
check('the store list comes from Helm', len(get('/roku/store').get('channels', [])) >= 10)

print('\n3. Power')
post('/roku/key', {'ip': SIM, 'key': 'power'})
check('power puts the Roku TV in standby', sim('/sim/state')['power'] == 'standby')
check('Helm sees it in standby', get('/roku/info' + Q).get('power') == 'standby')
r = post('/roku/wake', {'ip': SIM, 'mac': i['mac']})
check('wake sends Wake-on-LAN and PowerOn', r.get('success') and WOL and WOL[-1][0] == i['mac'] and
      sim('/sim/state')['power'] == 'on', (r, WOL))

print('\n4. Network access: Limited')
sim('/sim/limited', {'on': True})
r = post('/roku/key', {'ip': SIM, 'key': 'up'})
check('a blocked Roku says which setting to change', r.get('kind') == 'limited' and 'Network access' in r.get('error', ''), r)
sim('/sim/limited', {'on': False})

print('\n5. Turning on Developer Mode')
d = get('/roku/devmode' + Q)
check('Developer Mode off is explained', d.get('reason') == 'devmode_off', d)
r = post('/roku/install', {'ip': SIM, 'data': channel()})
check('installs are blocked until it is on', r.get('reason') == 'devmode_off', r)
r = post('/roku/devmode/start', {'ip': SIM})
check('Helm presses the secret sequence and Developer Settings opens', r.get('success') and
      sim('/sim/state')['screen'] == 'devsettings', sim('/sim/state')['screen'])
sim('/sim/enable-installer', {'password': 'sunny42'})
back_up()
d = get('/roku/devmode' + Q)
check('after the restart Helm asks for the password', d.get('reason') == 'needs_password' and d.get('dev_enabled'), d)
r = post('/roku/devmode/password', {'ip': SIM, 'password': 'wrong'})
check('a wrong password is explained', r.get('kind') == 'bad_password', r)
r = post('/roku/devmode/password', {'ip': SIM, 'password': 'sunny42'})
check('the right password is accepted', r.get('success') and r.get('ready'), r)
check('the password is stored privately', oct(os.stat(os.path.join(DATA, 'rokus.json')).st_mode)[-3:] == '600')

print('\n6. Sideloading')
mine = channel()
j = wait_job(post('/roku/install', {'ip': SIM, 'data': mine})['job'])
check('your own channel installs', j['state'] == 'done' and j.get('title') == 'Helm Test', j)
s = sim('/sim/state')
check('the Roku has it and opens it', s['dev'] and s['dev']['title'] == 'Helm Test' and s['screen'] == 'app:dev', s['dev'])
j = wait_job(post('/roku/install', {'ip': SIM, 'data': mine})['job'])
check('the same file again is "already installed"', j['state'] == 'done' and j.get('same') is True, j)
cat = get('/roku/catalog' + Q)
check('the catalog shows what is sideloaded', (cat.get('sideloaded') or {}).get('name') == 'Helm Test', cat.get('sideloaded'))
check('the catalog lists Playlet, Jellyfin and Stitch', all(x in [a['id'] for a in cat['apps']] for x in ('playlet', 'jellyfin', 'stitch')))
j = wait_job(post('/roku/install', {'ip': SIM, 'catalog': 'playlet'})['job'])
check('the real Playlet from GitHub installs, replacing it', j['state'] == 'done', j)
s = sim('/sim/state')
check('...one sideloaded channel at a time', s['dev']['title'] == 'Playlet' and sum(a['id'] == 'dev' for a in s['apps']) == 1, s['dev'])
cat = get('/roku/catalog' + Q)
check('the catalog marks Playlet installed', next(a for a in cat['apps'] if a['id'] == 'playlet')['installed'] is True)

print('\n7. Errors people will hit')
j = wait_job(post('/roku/install', {'ip': SIM, 'data': base64.b64encode(b'not a zip').decode()})['job'])
check('a file that is not a channel is explained', j['state'] == 'error' and j.get('kind') == 'damaged', j)
j = wait_job(post('/roku/install', {'ip': SIM, 'data': channel('Broken', brs=b'COMPILE_ERROR')})['job'])
check('a channel this Roku cannot run is explained', j['state'] == 'error' and j.get('kind') == 'compile', j)
sim('/sim/update-check', {'on': True})
j = wait_job(post('/roku/install', {'ip': SIM, 'data': channel('Another')})['job'])
check('"check for a system update first" is explained', j['state'] == 'error' and j.get('kind') == 'update_check', j)
sim('/sim/update-check', {'on': False})
r = post('/roku/uninstall', {'ip': SIM})
check('remove works', r.get('success') and sim('/sim/state')['dev'] is None, r)
sim('/sim/disable-installer')
back_up()
sim('/sim/home')
post('/roku/devmode/start', {'ip': SIM})
sim('/sim/enable-installer', {'password': 'newpass'})
back_up()
d = get('/roku/devmode' + Q)
check('a changed password is caught', d.get('reason') == 'bad_password', d)

print('\n%d passed, %d failed' % (len(PASS), len(FAIL)))
sys.exit(1 if FAIL else 0)
