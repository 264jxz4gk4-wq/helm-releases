#!/usr/bin/env python3
"""
End-to-end test of app updates and "Move to a new TV" (tvapps.py) against
simulated Android TVs (fake_adb.py), with real app files from GitHub.

    FIX=/path/to/android-fixtures python3 test_e2e.py

FIX holds NewPipe_v0.28.0.apk, NewPipe_v0.29.1.apk,
SmartTube_stable_32.68_arm64-v8a.apk, SmartTube_stable_32.68_armeabi-v7a.apk
and aerial-views-1.8.5.apk (downloaded from each project's GitHub releases).
GitHub's release list is answered locally; Kodi's download server is too.
"""
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
FIX = os.environ.get('FIX', '/root/work/fixtures/android')
HOME = tempfile.mkdtemp(prefix='fake-adb-')
os.environ['FAKE_ADB_HOME'] = HOME
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from flask import Flask  # noqa: E402
import tvapps  # noqa: E402
import tvcommon  # noqa: E402
from make_apk import make_apk  # noqa: E402

ADB = os.path.join(HERE, 'adb')
GH = 'https://github.com/%s/releases/download/%s/%s'
RELEASES = {
    'TeamNewPipe/NewPipe': ('v0.29.1', ['NewPipe_v0.29.1.apk']),
    'yuliskov/SmartTube': ('32.68s', ['SmartTube_stable_32.68_arm64-v8a.apk', 'SmartTube_stable_32.68_armeabi-v7a.apk',
                                      'SmartTube_stable_32.68_universal.apk', 'SmartTube_stable_32.68_x86.apk']),
    'theothernt/AerialViews': ('1.8.5', ['aerial-views-1.8.5.apk']),
    'xbmc/xbmc': ('21.3-Omega', []),
}


def fake_latest(self, repo, name):
    tag, assets = RELEASES[repo]
    return {'tag_name': tag, 'assets': [{'name': a, 'browser_download_url': GH % (repo, tag, a)} for a in assets]}
tvcommon.Releases.latest = fake_latest

DOWNLOADS = []


def fake_download(url, progress=lambda p: None, what='the app'):
    DOWNLOADS.append(url)
    if url.startswith('https://mirrors.kodi.tv/'):
        abi = 'arm64-v8a' if '/arm64-v8a/' in url else 'armeabi-v7a'
        return make_apk('org.xbmc.kodi', 2103000, '21.3', 'Kodi', abis=[abi], min_sdk=24)
    path = os.path.join(FIX, url.rsplit('/', 1)[1])
    if not os.path.exists(path):
        raise tvcommon.HelmError("Couldn't download %s." % what)
    progress(1.0)
    return open(path, 'rb').read()
tvapps.download = fake_download

DATA = tempfile.mkdtemp(prefix='helm-apps-test-')
PHOTOS = os.path.join(DATA, 'photos')
app = Flask(__name__)
app.register_blueprint(tvapps.make_blueprint(get_adb=lambda: ADB, data_dir=DATA, valid_ip=lambda ip: bool(
    tvcommon.IP_RE.match(ip or '')), frame_apk_path=lambda: os.path.join(FIX, 'HelmFrame.apk'), photos_dir=PHOTOS))
c = app.test_client()
PASS, FAIL = [], []


def check(name, cond, detail=''):
    (PASS if cond else FAIL).append(name)
    print(('  ok   ' if cond else '  FAIL ') + name + ('' if cond else '  -> %s' % (detail,)), flush=True)


def adb(serial, *args):
    return subprocess.run([ADB, '-s', serial] + list(args), capture_output=True, text=True).stdout


def state(ip):
    return json.load(open(os.path.join(HOME, ip.replace(':', '_') + '_5555', 'state.json')))


def edit(ip, fn):
    p = os.path.join(HOME, ip.replace(':', '_') + '_5555', 'state.json')
    s = json.load(open(p))
    fn(s)
    json.dump(s, open(p, 'w'))


def tvfile(ip, path):
    return os.path.join(HOME, ip + '_5555', 'fs', path.lstrip('/'))


def make_tv(ip, **opts):
    args = []
    for k, v in opts.items():
        args += ['--' + k, str(v)]
    subprocess.run([sys.executable, os.path.join(HERE, 'fake_adb.py'), 'make-tv', ip + ':5555'] + args, check=True)


def tmp_apk(data):
    f = tempfile.NamedTemporaryFile(suffix='.apk', delete=False)
    f.write(data)
    f.close()
    return f.name


def get(path):
    return c.get(path).get_json()


def post(path, body):
    return c.post(path, json=body).get_json()


def wait_job(jid, timeout=300):
    t = time.time()
    while time.time() - t < timeout:
        j = get('/apps/job?id=' + jid)
        if j['state'] != 'running':
            return j
        time.sleep(0.2)
    return j


OLD, NEW, THIRD, STRICT = '10.0.0.5', '10.0.0.6', '10.0.0.7', '10.0.0.8'
make_tv(OLD, abis='arm64-v8a,armeabi-v7a', sdk=34, model='TCL 55S Google TV', maker='TCL')
make_tv(NEW, abis='armeabi-v7a,armeabi', sdk=28, model='onn. 4K Streaming', maker='onn')
make_tv(THIRD, abis='armeabi-v7a', sdk=30, model='Fire TV Stick 4K', maker='Amazon')
make_tv(STRICT, abis='arm64-v8a', sdk=33, model='Strict TV', maker='Sony')

# The old TV: what someone has after a year with Helm.
s = OLD + ':5555'
for f in ('NewPipe_v0.28.0.apk', 'SmartTube_stable_32.68_arm64-v8a.apk', 'aerial-views-1.8.5.apk'):
    adb(s, 'install', '-r', os.path.join(FIX, f))
adb(s, 'install', '-r', tmp_apk(make_apk('org.xbmc.kodi', 2102000, '21.2', 'Kodi', abis=['arm64-v8a'], min_sdk=24)))
adb(s, 'install', '-r', tmp_apk(make_apk('com.stremio.one', 50000001, '1.12.1', 'Stremio')))
adb(s, 'install', '-r', tmp_apk(make_apk('com.example.future', 3, '3.0', 'Future App', min_sdk=31)))
edit(OLD, lambda st: st['packages']['com.stremio.one'].update(installer='com.android.vending'))
adb(s, 'shell', 'settings put secure screensaver_components com.neilturner.aerialviews/.ui.screensaver.DreamActivity')
adb(s, 'shell', 'settings put secure sleep_timeout 1800000')
adb(s, 'shell', 'settings put global animator_duration_scale 0.5')
adb(s, 'shell', 'monkey -p org.xbmc.kodi -c android.intent.category.LAUNCHER 1')
k = tvfile(OLD, tvapps.KODI_FILES + '/.kodi')
os.makedirs(k + '/addons/plugin.video.umbrella')
open(k + '/addons/plugin.video.umbrella/addon.xml', 'w').write('<addon id="plugin.video.umbrella"/>')
open(k + '/userdata/sources.xml', 'w').write('<sources><video><source>umbrella</source></video></sources>')
os.makedirs(k + '/userdata/Thumbnails/0')
open(k + '/userdata/Thumbnails/0/big.jpg', 'wb').write(b'\0' * 1000)
os.makedirs(tvfile(OLD, tvapps.KODI_FILES + '/thecrew_settings_backup'))
# TV Photos: Helm Frame as the screensaver, with vacation photos on the TV.
adb(s, 'install', '-r', os.path.join(FIX, 'HelmFrame.apk'))
adb(s, 'shell', 'settings put secure screensaver_components com.helm.frame/.FrameDream')
os.makedirs(tvfile(OLD, tvapps.FRAME_DIR))
for n in ('20260704_101500_a1b2.jpg', '20260705_183000_c3d4.jpg', '20260706_090000_e5f6.jpg'):
    open(tvfile(OLD, tvapps.FRAME_DIR + '/' + n), 'wb').write(b'\xff\xd8' + os.urandom(3000))
os.makedirs(os.path.join(PHOTOS, OLD.replace('.', '_')))
json.dump({'interval': 30, 'shuffle': False, 'fit': 'fit'}, open(os.path.join(PHOTOS, OLD.replace('.', '_'), 'settings.json'), 'w'))

print('\n1. Checking for updates')
u = get('/apps/updates?ip=' + OLD)
by = {a['pkg']: a for a in u.get('apps', [])}
check('every added app is listed', set(by) == {'org.schabi.newpipe', 'org.smarttube.stable', 'com.neilturner.aerialviews',
                                               'org.xbmc.kodi', 'com.stremio.one', 'com.example.future'}, list(by))
check('NewPipe 0.28.0 has an update to v0.29.1', by['org.schabi.newpipe'].get('update') is True and
      by['org.schabi.newpipe']['installed'] == '0.28.0' and by['org.schabi.newpipe']['latest'] == 'v0.29.1', by['org.schabi.newpipe'])
check('SmartTube 32.68 is up to date (tag 32.68s)', by['org.smarttube.stable'].get('update') is False, by['org.smarttube.stable'])
check('Kodi 21.2 has an update to 21.3', by['org.xbmc.kodi'].get('update') is True, by['org.xbmc.kodi'])
check('a Play Store app updates in the Play Store', by['com.stremio.one']['how'] == 'store' and
      by['com.stremio.one']['store'] == 'Google Play Store', by['com.stremio.one'])
check('an app Helm has no source for says so', by['com.example.future']['how'] == 'unknown')
check('the count of updates', u.get('count') == 2, u.get('count'))

print('\n2. Updating')
j = wait_job(post('/apps/update', {'ip': OLD, 'pkg': 'org.schabi.newpipe'})['job'])
check('NewPipe updates (real file, same signing key)', j['state'] == 'done' and
      state(OLD)['packages']['org.schabi.newpipe']['version_name'] == '0.29.1', j)
DOWNLOADS.clear()
j = wait_job(post('/apps/update-all', {'ip': OLD})['job'])
check('Update all updates what is left (Kodi)', j['state'] == 'done' and [r['pkg'] for r in j['results'] if r['ok']] ==
      ['org.xbmc.kodi'] and state(OLD)['packages']['org.xbmc.kodi']['version_name'] == '21.3', j)
check("...using Kodi's 64-bit build on a 64-bit TV", DOWNLOADS == [
    'https://mirrors.kodi.tv/releases/android/arm64-v8a/kodi-21.3-Omega-arm64-v8a.apk'], DOWNLOADS)
j = wait_job(post('/apps/update-all', {'ip': OLD})['job'])
check('then everything is up to date', j['state'] == 'done' and j['step'] == 'Everything is up to date', j)
r = post('/apps/open-store', {'ip': OLD, 'pkg': 'com.stremio.one'})
check('"Update in Play Store" opens its store page', r.get('success') and
      state(OLD)['opened'][-1] == 'market://details?id=com.stremio.one', r)

print('\n3. Picking the right build for each TV')
DOWNLOADS.clear()
j = wait_job(post('/apps/update', {'ip': THIRD, 'pkg': 'org.smarttube.stable'})['job'])
check('installing SmartTube on a 32-bit Fire TV picks the armeabi-v7a build', j['state'] == 'done' and
      DOWNLOADS[-1].endswith('_armeabi-v7a.apk') and state(THIRD)['packages']['org.smarttube.stable']['abis'] == ['armeabi-v7a'],
      (j, DOWNLOADS))
adb(THIRD + ':5555', 'install', '-r', os.path.join(FIX, 'NewPipe_v0.28.0.apk'))
edit(THIRD, lambda st: st['packages']['org.schabi.newpipe'].update(signer='someone-else'))
j = wait_job(post('/apps/update', {'ip': THIRD, 'pkg': 'org.schabi.newpipe'})['job'])
check('a copy signed by someone else is explained', j['state'] == 'error' and j.get('kind') == 'signature', j)
j = wait_job(post('/apps/update', {'ip': THIRD, 'pkg': 'org.schabi.newpipe', 'replace': True})['job'])
check('"Replace it" installs the official build', j['state'] == 'done' and
      state(THIRD)['packages']['org.schabi.newpipe']['version_name'] == '0.29.1', j)
edit(THIRD, lambda st: st['packages']['org.smarttube.stable'].update(installer='com.amazon.venezia'))
post('/apps/open-store', {'ip': THIRD, 'pkg': 'org.smarttube.stable'})
check('an Amazon Appstore app opens in the Amazon Appstore', state(THIRD)['opened'][-1] ==
      'amzn://apps/android?p=org.smarttube.stable', state(THIRD).get('opened'))

edit(THIRD, lambda st: st['packages']['org.schabi.newpipe'].update(version_code=1717552537, version_name='0.28.6_GIT'))
j = wait_job(post('/apps/update', {'ip': THIRD, 'pkg': 'org.schabi.newpipe'})['job'])
check('a test build Android counts as newer is explained, with Replace', j['state'] == 'error' and j.get('kind') == 'signature'
      and 'test build' in j.get('error', ''), j)
print('\n4. Backing up the old TV')
j = wait_job(post('/transfer/backup', {'ip': OLD, 'name': 'Living room'})['job'])
check('the backup finishes', j['state'] == 'done' and j.get('apps') == 6 and j.get('kodi') is True, j)
b = get('/transfer/backups')['backups'][0]
check('it is listed with its apps', b['name'] == 'Living room' and len(b['apps']) == 6 and b['model'] == 'TCL 55S Google TV', b)
check('apps keep their real names', {a['label'] for a in b['apps']} >= {'NewPipe', 'SmartTube', 'Aerial Views', 'Kodi'})
check('TV settings are saved', b['settings'] == 3, b['settings'])
check('TV Photos are saved (3 photos)', b['photos'] == 3 and j.get('photos') == 3, (b['photos'], j))
check('Helm Frame itself is not copied (Helm installs its own)', 'com.helm.frame' not in [a['pkg'] for a in b['apps']])
folder = os.path.join(DATA, 'backups', b['id'])
with tarfile.open(os.path.join(folder, 'kodi.tar')) as t:
    names = [n[2:] if n.startswith('./') else n for n in t.getnames()]
check("Kodi's add-ons and sources are in it", '.kodi/userdata/sources.xml' in names and
      '.kodi/addons/plugin.video.umbrella/addon.xml' in names and b['kodi']['addons'] == 1, b['kodi'])
check("...but not its thumbnails or log", not any('Thumbnails' in n or n.startswith('.kodi/temp') for n in names))
check('the copies are the exact installed files', os.path.getsize(os.path.join(folder, 'apps', 'org.schabi.newpipe', 'base.apk'))
      == os.path.getsize(os.path.join(FIX, 'NewPipe_v0.29.1.apk')))

print('\n5. Moving to a new TV (32-bit, older Android)')
DOWNLOADS.clear()
j = wait_job(post('/transfer/restore', {'ip': NEW, 'id': b['id']})['job'])
res = {r['pkg']: r for r in j.get('results', [])}
check('the restore finishes', j['state'] == 'done', j)
check('NewPipe and Aerial Views install from the copies', res['org.schabi.newpipe']['how'] == 'copy' and
      res['com.neilturner.aerialviews']['how'] == 'copy', res)
check("SmartTube's 64-bit copy doesn't fit, so Helm installs the 32-bit build", res['org.smarttube.stable']['how'] == 'newest'
      and state(NEW)['packages']['org.smarttube.stable']['abis'] == ['armeabi-v7a'], res['org.smarttube.stable'])
check('Kodi too (its 32-bit build)', res['org.xbmc.kodi']['how'] == 'newest' and
      'https://mirrors.kodi.tv/releases/android/arm/kodi-21.3-Omega-armeabi-v7a.apk' in DOWNLOADS, DOWNLOADS)
check('the Play Store app is copied too', res['com.stremio.one']['how'] == 'copy')
check('an app that needs newer Android is explained', res['com.example.future']['ok'] is False and
      'newer version of Android' in res['com.example.future']['error'], res['com.example.future'])
st = state(NEW)
check('TV Photos move: Helm Frame, the 3 photos and the slideshow settings', (j.get('photos') or {}).get('count') == 3 and
      'com.helm.frame' in st['packages'] and len(os.listdir(tvfile(NEW, tvapps.FRAME_DIR))) == 3 and
      json.load(open(os.path.join(PHOTOS, NEW.replace('.', '_'), 'settings.json')))['interval'] == 30 and
      any('--ei interval 30' in x for x in st.get('broadcasts', [])), (j.get('photos'), st.get('broadcasts')))
check('the screensaver (TV Photos), sleep timer and animation speed move', st['settings']['secure'].get('screensaver_components') ==
      'com.helm.frame/.FrameDream' and st['settings']['secure'].get('sleep_timeout') == '1800000'
      and st['settings']['global'].get('animator_duration_scale') == '0.5' and 'Screensaver' in j.get('settings', []), st['settings'])
check("Kodi's add-ons and sources move and Kodi starts with them", (j.get('kodi') or {}).get('ok') is True and
      os.path.exists(tvfile(NEW, tvapps.KODI_FILES + '/.kodi/userdata/sources.xml')) and
      os.path.exists(tvfile(NEW, tvapps.KODI_FILES + '/.kodi/addons/plugin.video.umbrella/addon.xml')), j.get('kodi'))
check("...and Kodi's own first-run folder is cleaned up", not os.path.exists(tvfile(NEW, tvapps.KODI_FILES + '/.kodi-before-helm')))
check('nothing extra is left on the TV', not os.path.exists(tvfile(NEW, '/data/local/tmp/helm-kodi.tar')))
j = wait_job(post('/transfer/restore', {'ip': NEW, 'id': b['id'], 'kodi': False})['job'])
check('restoring again skips what is already there', all(r['how'] == 'already' for r in j['results'] if r['ok']), j['results'])

print("\n6. A TV that won't let Kodi use moved settings")
edit(STRICT, lambda st: st.update(kodi_strict=True))
j = wait_job(post('/transfer/restore', {'ip': STRICT, 'id': b['id'], 'apps': ['org.xbmc.kodi'], 'settings': False})['job'])
check('Kodi installs', j['state'] == 'done' and j['results'][0]['ok'], j)
check('Helm notices Kodi can\'t use them and says so', (j.get('kodi') or {}).get('ok') is False and
      'put Kodi back' in j['kodi']['error'], j.get('kodi'))
check("...and Kodi's own folder is back as it was", os.path.exists(tvfile(STRICT, tvapps.KODI_FILES + '/.kodi/userdata/guisettings.xml'))
      and not os.path.exists(tvfile(STRICT, tvapps.KODI_FILES + '/.kodi/userdata/sources.xml')) and
      not os.path.exists(tvfile(STRICT, tvapps.KODI_FILES + '/.kodi-before-helm')))
edit(STRICT, lambda st: st.update(kodi_strict=False, readonly_kodi=True))
j = wait_job(post('/transfer/restore', {'ip': STRICT, 'id': b['id'], 'apps': [], 'settings': False})['job'])
check("a TV that doesn't allow writing Kodi's folder is explained", 'write' in (j.get('kodi') or {}).get('error', ''), j.get('kodi'))

print('\n7. Problems')
open(os.path.join(HOME, OLD + '_5555', 'off'), 'w').close()
r = get('/apps/updates?ip=' + OLD)
check('a TV that went away is explained', r.get('success') is False and 'Reconnect' in r.get('error', ''), r)
os.remove(os.path.join(HOME, OLD + '_5555', 'off'))
r = post('/apps/update', {'ip': OLD, 'pkg': 'com.example.future'})
check('updating an app Helm has no source for is refused', r.get('success') is False, r)
r = post('/transfer/restore', {'ip': NEW, 'id': 'nope'})
check('a missing backup is explained', r.get('success') is False and 'backup' in r.get('error', ''), r)
r = post('/transfer/delete', {'id': b['id']})
check('a backup can be deleted', r.get('success') and not os.path.exists(folder) and not get('/transfer/backups')['backups'])

shutil.rmtree(HOME, ignore_errors=True)
print('\n%d passed, %d failed' % (len(PASS), len(FAIL)))
sys.exit(1 if FAIL else 0)
