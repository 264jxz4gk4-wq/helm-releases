#!/usr/bin/env python3
"""
End-to-end test of Helm's LG support (lg.py) against lg_sim.py.

Start the simulator first, then:
    SIM=127.0.0.3 python3 test_e2e.py
Optionally a second, older TV (SHA-1 SSH) for the old-TV checks:
    python3 lg_sim.py --ip 127.0.0.4 --old-ssh --devmode --devmode-app --auto-accept --wol-port 9012
    SIM=127.0.0.3 OLD=127.0.0.4 python3 test_e2e.py
Needs the internet for the real YouTube AdFree download (GitHub).
"""
import base64
import json
import os
import sys
import tempfile
import time
import urllib.request

SIM = os.environ.get('SIM', '127.0.0.3')
OLD = os.environ.get('OLD')
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
os.environ.setdefault('HELM_LG_DEVMODE_URL', 'http://%s:8096/secure' % SIM)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from flask import Flask  # noqa: E402
import lg  # noqa: E402
import tvcommon  # noqa: E402
from make_ipk import make_ipk  # noqa: E402

DATA = tempfile.mkdtemp(prefix='helm-lg-test-')
print('Helm data folder:', DATA)
app = Flask(__name__)
WOL = []
app.register_blueprint(lg.make_blueprint(local_ip=lambda: '127.0.0.1', data_dir=DATA,
                                         send_magic_packet=lambda mac, ip=None: WOL.append((mac, ip))))
c = app.test_client()
PASS, FAIL = [], []


def check(name, cond, detail=''):
    (PASS if cond else FAIL).append(name)
    print(('  ok   ' if cond else '  FAIL ') + name + ('' if cond else '  -> %s' % (detail,)))


def sim(path, body=None, host=None):
    url = 'http://%s:8091%s' % (host or SIM, path)
    if body is None and path == '/sim/state':
        return json.loads(urllib.request.urlopen(url, timeout=5).read())
    req = urllib.request.Request(url, data=json.dumps(body or {}).encode(), headers={'Content-Type': 'application/json'})
    return json.loads(urllib.request.urlopen(req, timeout=5).read())


def get(path):
    return c.get(path).get_json()


def post(path, body):
    return c.post(path, json=body).get_json()


def wait(fn, timeout=10, step=0.2):
    t = time.time()
    while time.time() - t < timeout:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


def wait_job(jid, timeout=180):
    t = time.time()
    while time.time() - t < timeout:
        j = get('/lg/job?id=' + jid)
        if j['state'] != 'running':
            return j
        time.sleep(0.3)
    return j


def wait_power(on=True, host=None):
    return wait(lambda: sim('/sim/state', host=host)['power'] == ('on' if on else 'standby'), 15)


def ipk64(*a, **k):
    return base64.b64encode(make_ipk(*a, **k)).decode()


Q = '?ip=' + SIM

print('\n1. Detecting the TV')
i = get('/lg/info' + Q)
check('it is recognised as an LG TV', i.get('lg') is True, i)
check('name and model come through', i.get('name') == 'webOS TV OLED65C3PUA' and i.get('model') == 'OLED65C3PUA', i)
check('Developer Mode off is reported', i.get('dev_mode') is False and i.get('key_server') is False, i)
check('not paired yet', i.get('paired') is False, i)
check('a non-LG address says not LG', get('/lg/info?ip=127.0.0.9').get('lg') is False)

print('\n2. Pairing the remote')
r = post('/lg/remote/key', {'ip': SIM, 'key': 'up'})
check('keys before pairing ask to pair', r.get('kind') == 'not_paired', r)
r = post('/lg/remote/pair', {'ip': SIM})
check('pairing starts and waits for the TV', r.get('state') == 'waiting', r)
st = wait(lambda: sim('/sim/state')['pairing'])
check('the TV asks to allow the device', bool(st), st)
sim('/sim/pairing', {'id': st[0]['id'], 'accept': False})
r = wait(lambda: (lambda s: s if s['state'] != 'waiting' else None)(get('/lg/remote/status' + Q)))
check('Decline is reported clearly', r and r['state'] == 'denied' and 'Accept' in r['error'], r)
post('/lg/remote/pair', {'ip': SIM})
st = wait(lambda: sim('/sim/state')['pairing'])
sim('/sim/pairing', {'id': st[0]['id'], 'accept': True})
r = wait(lambda: (lambda s: s if s['state'] == 'paired' else None)(get('/lg/remote/status' + Q)))
check('Accept pairs and saves the key', r and r.get('paired') is True, r)
time.sleep(1.0)
i = get('/lg/info' + Q)
check('webOS version and MAC are learned', i.get('webos') == '8.0' and i.get('mac', '').startswith('a8:23:fe'), i)

print('\n3. Remote')
for k in ('up', 'right', 'ok', 'back', 'vol_up', 'play_pause'):
    r = post('/lg/remote/key', {'ip': SIM, 'key': k})
s = wait(lambda: (lambda s: s if len(s['buttons']) >= 6 else None)(sim('/sim/state')), 5) or sim('/sim/state')
check('buttons reach the TV as LG buttons', s['buttons'][-6:] == ['UP', 'RIGHT', 'ENTER', 'BACK', 'VOLUMEUP', 'PAUSE'],
      s['buttons'])
post('/lg/remote/text', {'ip': SIM, 'text': u'Café \U0001F600'})
post('/lg/remote/key', {'ip': SIM, 'key': 'del'})
s = sim('/sim/state')
check('typing reaches the TV, accents and emoji included', s['typed'] == u'Café ', s['typed'])
a = get('/lg/remote/apps' + Q)
names = [x['name'] for x in a.get('apps', [])]
check("the TV's apps come back", 'Netflix' in names and 'YouTube' in names, a)
icon = c.get(a['apps'][0]['icon'])
check('app icons load through Helm', icon.status_code == 200 and icon.data[:4] == b'\x89PNG', icon.status_code)
bad = c.get('/lg/icon?ip=%s&url=%s' % (SIM, 'http%3A%2F%2Fexample.com%2Fx.png'))
check('icons are only fetched from the TV itself', bad.status_code == 404)
r = post('/lg/remote/launch', {'ip': SIM, 'app': 'netflix'})
check('opening an app works', r.get('success') and sim('/sim/state')['screen'] == 'app:netflix', r)
post('/lg/remote/key', {'ip': SIM, 'key': 'home'})

print('\n4. Power, Wake-on-LAN and reconnecting')
post('/lg/remote/key', {'ip': SIM, 'key': 'power'})
check('power turns the TV off', wait_power(False))
r = post('/lg/remote/key', {'ip': SIM, 'key': 'up'})
check('a key while the TV is off gives a clear error', r.get('success') is False and 'TV' in r.get('error', ''), r)
r = post('/lg/wake', {'ip': SIM})
check('Wake-on-LAN goes to the learned MAC addresses', r.get('success') and any(m.startswith('a8:23:fe') for m, _ in WOL),
      (r, WOL))
sim('/sim/power', {'on': True})
wait_power(True)
r = post('/lg/remote/key', {'ip': SIM, 'key': 'down'})
check('after the TV comes back, a key reconnects silently', r.get('success') and sim('/sim/state')['buttons'][-1] == 'DOWN'
      and not sim('/sim/state')['pairing'], r)

print('\n5. Developer Mode setup')
d = get('/lg/devmode' + Q)
check('Developer Mode off is explained', d.get('reason') == 'devmode_off', d)
r = post('/lg/install', {'ip': SIM, 'data': ipk64('com.helm.test', '1.0.0', 'Helm Test')})
check('installs are blocked until Developer Mode is on', r.get('kind') == 'devmode_off', r)
r = post('/lg/devmode/open', {'ip': SIM})
check('without the Developer Mode app, Helm opens the Content Store',
      r.get('opened') == 'store' and sim('/sim/state')['screen'] == 'app:com.webos.app.discovery', r)
sim('/sim/install-devmode-app')
r = post('/lg/devmode/open', {'ip': SIM})
check('with it, Helm opens the Developer Mode app', r.get('opened') == 'devmode' and
      sim('/sim/state')['screen'] == 'app:com.palmdts.devmode', r)
sim('/sim/devmode', {'on': True})
time.sleep(0.5)
wait_power(True)
time.sleep(0.5)
d = get('/lg/devmode' + Q)
check('after the restart Helm asks for the passphrase', d.get('reason') == 'needs_key' and d.get('dev_mode'), d)
r = post('/lg/devmode/key', {'ip': SIM, 'passphrase': 'ABC123'})
check('with Key Server off, Helm says to turn it on', r.get('kind') == 'key_server_off', r)
sim('/sim/devmode', {'key_server': True})
r = post('/lg/devmode/key', {'ip': SIM, 'passphrase': 'ZZZ999'})
check('a wrong passphrase is explained', r.get('kind') == 'bad_passphrase', r)
phrase = sim('/sim/state')['dev']['passphrase']
r = post('/lg/devmode/key', {'ip': SIM, 'passphrase': phrase.lower()})
check('the right passphrase (any case) connects', r.get('success') and r.get('ready'), r)
check('time left is shown', r.get('hours_left') and r['hours_left'] > 990, r)
check('the key is saved on disk, private', oct(os.stat(os.path.join(DATA, 'keys', os.listdir(os.path.join(DATA, 'keys'))[0])).st_mode)[-3:] == '600')

print('\n6. Installing your own app')
j = post('/lg/install', {'ip': SIM, 'data': ipk64('com.helm.test', '1.0.0', 'Helm Test')})
j = wait_job(j['job'])
check('it installs', j['state'] == 'done', j)
check('...with its real title', j.get('title') == 'Helm Test', j)
s = sim('/sim/state')
check('the TV lists it and the copy is cleaned up', 'com.helm.test' in s['dev_apps'] and s['space_free_mb'] > 999, s['dev_apps'])
cat = get('/lg/catalog' + Q)
check('the catalog lists what is installed', any(a['id'] == 'com.helm.test' for a in cat.get('installed') or []), cat.get('installed'))
check('the exact webOS release is read from the TV', cat.get('webos') == '8.0.0', cat.get('webos'))
j = wait_job(post('/lg/install', {'ip': SIM, 'data': ipk64('com.helm.test', '1.1.0', 'Helm Test')})['job'])
check('installing again updates it', j['state'] == 'done' and sim('/sim/state')['dev_apps']['com.helm.test']['version'] == '1.1.0', j)
r = post('/lg/open', {'ip': SIM, 'app': 'com.helm.test'})
check('Open on TV works', r.get('success') and sim('/sim/state')['screen'] == 'app:com.helm.test', r)
r = post('/lg/install', {'ip': SIM, 'data': base64.b64encode(b'not an app').decode()})
j = wait_job(r['job'])
check('a file that is not an app is explained', j['state'] == 'error' and j.get('kind') == 'damaged', j)

print('\n7. Homebrew catalog and a real app (YouTube AdFree from GitHub)')
cat = get('/lg/catalog' + Q)
ids = [a['id'] for a in cat['apps']]
check('the catalog has the featured homebrew apps first', ids[:2] == ['org.webosbrew.hbchannel', 'youtube.leanback.v4'], ids[:4])
jf = next(a for a in cat['apps'] if a['id'] == 'org.jellyfin.webos')
check('requirements are checked against this TV', jf['requires'] == '>=5.0' and jf['fits'] is True, jf)
check('older webOS fails the requirement', tvcommon.satisfies('4.5.0', '>=5.0') is False and tvcommon.satisfies('6.3.1', '>=5.0'))
j = wait_job(post('/lg/install', {'ip': SIM, 'catalog': 'youtube.leanback.v4'})['job'])
check('the official YouTube app blocking it is explained', j['state'] == 'error' and j.get('kind') == 'store_copy', j)
sim('/sim/remove-store-app', {'id': 'youtube.leanback.v4'})
j = wait_job(post('/lg/install', {'ip': SIM, 'catalog': 'youtube.leanback.v4'})['job'])
check('after removing it, the real YouTube AdFree installs (checksum verified)', j['state'] == 'done', j)
s = sim('/sim/state')
check('...and the TV has it', 'youtube.leanback.v4' in s['dev_apps'], s['dev_apps'])

print('\n8. Errors people will hit')
sim('/sim/space', {'mb': 0.05})
j = wait_job(post('/lg/install', {'ip': SIM, 'data': ipk64('com.helm.big', '1.0.0', 'Big', padding=300000)})['job'])
check('a full TV is explained', j['state'] == 'error' and j.get('kind') == 'space', j)
sim('/sim/space', {'mb': 1000})
r = post('/lg/uninstall', {'ip': SIM, 'app': 'com.helm.test'})
check('remove works', r.get('success') and 'com.helm.test' not in sim('/sim/state')['dev_apps'], r)
r = post('/lg/uninstall', {'ip': SIM, 'app': 'com.helm.test'})
check('removing twice explains', r.get('success') is False and 'already' in r.get('error', ''), r)

print('\n9. Keeping Developer Mode on')
sim('/sim/devmode', {'hours': 100})
d = get('/lg/devmode' + Q)
check('when it runs low, Helm extends it', d.get('extended') is True and d.get('hours_left', 0) > 990, d)
sim('/sim/devmode', {'hours': 100})
d = get('/lg/devmode' + Q)
check("...but not again the same day", d.get('extended') is False and d.get('hours_left', 999) < 101, d)
r = post('/lg/devmode/extend', {'ip': SIM})
check('Extend now works', r.get('success') and r.get('hours_left', 0) > 990, r)
post('/lg/devmode/keep', {'ip': SIM, 'on': False})
sim('/sim/devmode', {'hours': 100})
for e in json.load(open(os.path.join(DATA, 'tvs.json'))).values():
    e['extended_at'] = 0
d = get('/lg/devmode' + Q)
check('with "keep on" off, Helm leaves it alone', d.get('extended') is False, d)
post('/lg/devmode/keep', {'ip': SIM, 'on': True})

print('\n10. When Developer Mode runs out')
sim('/sim/devmode', {'hours': 0})
time.sleep(0.5)
wait_power(True)
time.sleep(0.5)
d = get('/lg/devmode' + Q)
check('Helm says Developer Mode is off again', d.get('reason') == 'devmode_off', d)
check('...and the TV deleted the homebrew apps', not sim('/sim/state')['dev_apps'])
sim('/sim/devmode', {'on': True})
time.sleep(0.5)
wait_power(True)
time.sleep(0.5)
d = get('/lg/devmode' + Q)
check('turned on again, the old key is refused and Helm asks for the new passphrase', d.get('reason') == 'key_changed', d)
sim('/sim/devmode', {'key_server': True})
r = post('/lg/devmode/key', {'ip': SIM, 'passphrase': sim('/sim/state')['dev']['passphrase']})
check('the new passphrase works', r.get('ready') is True, r)

if OLD:
    print('\n11. An older TV (SHA-1 SSH only)')
    lg_app = Flask('old')
    lg_app.register_blueprint(lg.make_blueprint(local_ip=lambda: '127.0.0.1', data_dir=tempfile.mkdtemp(),
                                                send_magic_packet=lambda *a: None))
    oc = lg_app.test_client()
    st = sim('/sim/state', host=OLD)
    r = oc.post('/lg/devmode/key', json={'ip': OLD, 'passphrase': st['dev']['passphrase']}).get_json()
    check('the key works on an older TV', r.get('ready') is True, r)
    j = oc.post('/lg/install', json={'ip': OLD, 'data': ipk64('com.helm.old', '1.0.0', 'Old')}).get_json()
    t = time.time()
    while time.time() - t < 60:
        jj = oc.get('/lg/job?id=' + j['job']).get_json()
        if jj['state'] != 'running':
            break
        time.sleep(0.3)
    check('...and installs work', jj['state'] == 'done', jj)

print('\n12. Reading the homebrew repository')
REPO = {'paging': {'page': 1, 'count': 2, 'maxPage': 2, 'itemsTotal': 3}, 'packages': [
    {'id': 'youtube.leanback.v4', 'title': 'YouTube AdFree', 'iconUri': 'https://x/i.png',
     'manifestUrl': 'https://github.com/webosbrew/youtube-webos/releases/latest/download/youtube.leanback.v4.manifest.json',
     'manifest': {'version': '0.5.3', 'rootRequired': False}, 'category': 'multimedia', 'shortDescription': 'yt'},
    {'id': 'org.webosbrew.custom-screensaver', 'title': 'Custom Screensaver', 'manifestUrl': '../m.json',
     'manifest': {'version': '1.0', 'rootRequired': True}, 'category': 'screensaver', 'shortDescription': 'saver'}]}
REPO2 = {'paging': {'page': 2, 'count': 1, 'maxPage': 2, 'itemsTotal': 3}, 'packages': [
    {'id': 'com.example.zzz', 'title': 'Zed', 'manifestUrl': 'https://e/z.json', 'manifest': {'version': '2.0'},
     'requirements': {'webosRelease': '>=9.0'}, 'category': 'game'}]}
real_get = lg.http_get


def fake_get(url, *a, **k):
    if url == lg.REPO_URL + '/apps.json':
        return json.dumps(REPO).encode()
    if url == lg.REPO_URL + '/apps/2.json':
        return json.dumps(REPO2).encode()
    return real_get(url, *a, **k)
lg.http_get = fake_get
rapp = Flask('repo')
rapp.register_blueprint(lg.make_blueprint(local_ip=lambda: '127.0.0.1', data_dir=DATA, send_magic_packet=lambda *a: None))
cat = rapp.test_client().get('/lg/catalog' + Q).get_json()
lg.http_get = real_get
by = {a['id']: a for a in cat.get('apps', [])}
check('every page of the repository is read', set(by) == {'youtube.leanback.v4', 'org.webosbrew.custom-screensaver',
                                                          'com.example.zzz'} and cat.get('online') is True, list(by))
check('root-only apps are marked', by['org.webosbrew.custom-screensaver']['root'] is True and
      by['youtube.leanback.v4']['root'] is False)
check('an app for a newer webOS is marked as not fitting', by['com.example.zzz']['fits'] is False, by['com.example.zzz'])

print('\n%d passed, %d failed' % (len(PASS), len(FAIL)))
sys.exit(1 if FAIL else 0)
