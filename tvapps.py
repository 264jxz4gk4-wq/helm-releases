"""
tvapps.py - app updates, and moving to a new TV, for Android TVs (adb).

Updates
  Helm knows where the newest release of each sideloaded app it offers lives
  (GitHub releases, or a project's own download server). For every such app
  on the TV it compares the installed version with the newest one and can
  update it in one tap, choosing the build for this TV's processor (many
  Fire TV and onn. sticks run 32-bit Android even on 64-bit chips). Apps that
  came from the Play Store or Amazon Appstore keep updating there.

Move to a new TV
  A backup on this computer holds every added app exactly as installed (the
  base APK and all its split APKs), a few TV settings (screensaver, sleep,
  animation speed) and Kodi's setup (add-ons, sources, settings). Restoring
  installs the apps on another TV; when a copy doesn't fit the new TV (a
  different processor or Android version) Helm installs the newest build for
  it instead. Other apps' sign-ins can't be moved: Android keeps app data
  private.

TV Photos (Helm Frame's screensaver photos, which live on the TV) move too.

Flask blueprint, used by the Mac and Windows servers:
    make_blueprint(get_adb, data_dir, valid_ip, frame_apk_path, photos_dir)
"""
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid

from flask import Blueprint, jsonify, request

import apkinfo
from tvcommon import HelmError, Jobs, Releases, download, step_fn

PKG_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$')
STORE_INSTALLERS = {
    'com.android.vending': 'Google Play Store',
    'com.amazon.venezia': 'Amazon Appstore',
}
FRAME_PKG = 'com.helm.frame'
FRAME_DREAM = 'com.helm.frame/.FrameDream'
FRAME_DIR = '/sdcard/Pictures/HelmFrame'
PHOTO_RE = re.compile(r'^[A-Za-z0-9_-]{1,80}\.(jpg|jpeg|png|webp)$')
KODI = 'org.xbmc.kodi'
KODI_FILES = '/sdcard/Android/data/org.xbmc.kodi/files'
KODI_SKIP = ('.kodi/temp', '.kodi/userdata/Thumbnails', '.kodi/cache')

# Where the newest release of each app lives. `assets` maps a processor
# (ABI) to the release file for it; None is a build for every processor.
# 'tag' sources build the download link from the newest release's tag.
SOURCES = {
    'com.phlox.tvwebbrowser': {'name': 'TV Bro', 'repo': 'truefedex/tv-bro',
                               'assets': {None: r'^tvbro-[\d.]+-generic-geckoExcluded\.apk$'}},
    'org.localsend.localsend_app': {'name': 'LocalSend', 'repo': 'localsend/localsend', 'assets': {
        'arm64-v8a': r'^LocalSend-[\d.]+-android-arm64v8\.apk$',
        'armeabi-v7a': r'^LocalSend-[\d.]+-android-arm32v7\.apk$',
        'x86_64': r'^LocalSend-[\d.]+-android-x64\.apk$'}},
    'com.neilturner.aerialviews': {'name': 'Aerial Views', 'repo': 'theothernt/AerialViews',
                                   'assets': {None: r'^aerial-views-[\d.]+\.apk$'}},
    'org.jellyfin.androidtv': {'name': 'Jellyfin', 'repo': 'jellyfin/jellyfin-androidtv',
                               'assets': {None: r'^jellyfin-androidtv-v?[\d.]+-release\.apk$'}},
    'com.brouken.player': {'name': 'Just Player', 'repo': 'moneytoo/Player',
                           'assets': {None: r'^Just\.Player\.v[\d.]+\.apk$'}},
    'org.smarttube.stable': {'name': 'SmartTube', 'repo': 'yuliskov/SmartTube', 'assets': {
        'arm64-v8a': r'^SmartTube_stable_[\d.]+_arm64-v8a\.apk$',
        'armeabi-v7a': r'^SmartTube_stable_[\d.]+_armeabi-v7a\.apk$',
        'x86': r'^SmartTube_stable_[\d.]+_x86\.apk$',
        None: r'^SmartTube_stable_[\d.]+_universal\.apk$'}},
    'org.schabi.newpipe': {'name': 'NewPipe', 'repo': 'TeamNewPipe/NewPipe',
                           'assets': {None: r'^NewPipe_v[\d.]+\.apk$'}},
    'com.spocky.projengmenu': {'name': 'Projectivy', 'repo': 'spocky/miproja1',
                               'assets': {None: r'^ProjectivyLauncher-[\d.]+-c\d+-xda-release\.apk$'}},
    'app.couchtv.launcher': {'name': 'Couch TV Home', 'repo': 'Seagey/couch-tv',
                             'assets': {None: r'^couch-tv-home\.apk$'}},
    'dev.couchtv.ontv': {'name': 'Couch TV On-TV', 'repo': 'Seagey/couch-tv',
                         'assets': {None: r'^couch-tv-ontv\.apk$'}},
    'com.limelight': {'name': 'Moonlight', 'repo': 'moonlight-stream/moonlight-android',
                      'assets': {None: r'^app-nonRoot-release\.apk$'}},
    'com.swordfish.lemuroid': {'name': 'Lemuroid', 'repo': 'Swordfish90/Lemuroid',
                               'assets': {None: r'^lemuroid-app-free-dynamic-release\.apk$'}},
    'org.xbmc.kodi': {'name': 'Kodi', 'repo': 'xbmc/xbmc', 'tag': {
        'arm64-v8a': 'https://mirrors.kodi.tv/releases/android/arm64-v8a/kodi-{tag}-arm64-v8a.apk',
        'armeabi-v7a': 'https://mirrors.kodi.tv/releases/android/arm/kodi-{tag}-armeabi-v7a.apk'}},
    'com.retroarch.ra32': {'name': 'RetroArch', 'repo': 'libretro/RetroArch', 'tag': {
        None: 'https://buildbot.libretro.com/stable/{v}/android/RetroArch_ra32.apk'}},
    'com.retroarch.aarch64': {'name': 'RetroArch (64-bit)', 'repo': 'libretro/RetroArch', 'tag': {
        'arm64-v8a': 'https://buildbot.libretro.com/stable/{v}/android/RetroArch_aarch64.apk'}},
    'org.ppsspp.ppsspp': {'name': 'PPSSPP', 'repo': 'hrydgard/ppsspp', 'tag': {
        None: 'https://www.ppsspp.org/files/{v_}/ppsspp.apk'}},
}

# TV settings a backup carries (namespace, key). Only ones that make sense on
# any Android TV; screensavers are only restored when their app is there.
SETTINGS = [
    ('secure', 'screensaver_components'), ('secure', 'screensaver_enabled'),
    ('secure', 'screensaver_activate_on_sleep'), ('secure', 'screensaver_activate_on_dock'),
    ('secure', 'sleep_timeout'), ('system', 'screen_off_timeout'),
    ('global', 'animator_duration_scale'), ('global', 'transition_animation_scale'),
    ('global', 'window_animation_scale'),
]
SETTING_NAMES = {'screensaver_components': 'Screensaver', 'sleep_timeout': 'Sleep timer',
                 'screen_off_timeout': 'Screen off timer', 'animator_duration_scale': 'Animation speed'}


def numbers(v):
    """'v0.19.10' -> (0, 19, 10); '32.68s' -> (32, 68); '21.3-Omega' -> (21, 3)."""
    return tuple(int(x) for x in re.findall(r'\d+', str(v or ''))[:4])


def newer(latest, installed):
    a, b = numbers(latest), numbers(installed)
    if not a or not b:
        return False
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


class Tv(object):
    """adb to one TV."""

    def __init__(self, adb, ip):
        self.adb = adb
        self.ip = ip
        self.serial = '%s:5555' % ip
        self._facts = None

    def run(self, args, timeout=60):
        try:
            r = subprocess.run([self.adb, '-s', self.serial] + args, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise HelmError("The TV took too long to answer. Is it still on?")
        except OSError:
            raise HelmError("Helm couldn't run adb on this computer.")
        out = (r.stdout or '') + (r.stderr or '')
        if re.search(r"device '.*' not found|device offline|no devices/emulators|unauthorized", out):
            raise HelmError("Lost the connection to the TV. Reconnect it on the My TV page.", 'offline')
        return out

    def shell(self, cmd, timeout=60):
        return self.run(['shell', cmd], timeout)

    def facts(self):
        if self._facts:
            return self._facts
        out = self.shell('getprop ro.product.cpu.abilist; echo @; getprop ro.product.cpu.abi; echo @; '
                         'getprop ro.build.version.sdk; echo @; getprop ro.product.manufacturer; echo @; '
                         'getprop ro.product.model')
        parts = [p.strip() for p in out.split('@')] + [''] * 5
        abis = [a for a in parts[0].split(',') if a] or [a for a in [parts[1]] if a]
        self._facts = {'abis': abis or ['armeabi-v7a'], 'sdk': int(parts[2]) if parts[2].isdigit() else 0,
                       'amazon': 'amazon' in parts[3].lower(), 'model': parts[4]}
        return self._facts

    def packages(self):
        """{pkg: {'version_code': int, 'installer': str}} for apps the person added."""
        out = self.shell('pm list packages -3 -i --show-versioncode')
        pkgs = {}
        for line in out.splitlines():
            m = re.match(r'package:(\S+)', line.strip())
            if not m:
                continue
            vc = re.search(r'versionCode:(\d+)', line)
            inst = re.search(r'installer=(\S+)', line)
            pkgs[m.group(1)] = {'version_code': int(vc.group(1)) if vc else 0,
                                'installer': '' if not inst or inst.group(1) == 'null' else inst.group(1)}
        return pkgs

    def version_names(self, pkgs):
        """versionName of each package, in one adb call."""
        pkgs = [p for p in pkgs if PKG_RE.match(p)]
        if not pkgs:
            return {}
        cmd = '; '.join("echo @@%s; dumpsys package %s | grep -m1 versionName=" % (p, p) for p in pkgs)
        out, cur, names = self.shell(cmd, timeout=120), None, {}
        for line in out.splitlines():
            line = line.strip()
            if line.startswith('@@'):
                cur = line[2:]
            elif cur and 'versionName=' in line and cur not in names:
                names[cur] = line.split('versionName=', 1)[1].strip()
        return names

    def paths(self, pkg):
        return [l[8:].strip() for l in self.shell('pm path %s' % pkg).splitlines() if l.startswith('package:')]

    def install(self, apks):
        if len(apks) == 1:
            out = self.run(['install', '-r', apks[0]], timeout=600)
        else:
            out = self.run(['install-multiple', '-r'] + apks, timeout=600)
        return 'Success' in out, out

    def open_store(self, pkg, installer=''):
        amazon = installer == 'com.amazon.venezia' or (not installer and self.facts()['amazon'])
        uri = ('amzn://apps/android?p=%s' if amazon else 'market://details?id=%s') % pkg
        out = self.shell('am start -a android.intent.action.VIEW -d %s' % uri)
        return 'Error' not in out


# ===================================================================== updates
def latest_for(releases, pkg, abis):
    """{'url', 'version', 'file'} of the newest build of pkg for a TV with these ABIs."""
    src = SOURCES.get(pkg)
    if not src:
        return None
    rel = releases.latest(src['repo'], src['name'])
    tag = rel.get('tag_name') or ''
    if 'tag' in src:
        tmpl = next((src['tag'][a] for a in abis if a in src['tag']), src['tag'].get(None))
        if not tmpl:
            raise HelmError("%s doesn't have a build for this TV's processor." % src['name'], 'abi')
        v = tag.lstrip('vV')
        url = tmpl.format(tag=tag, v=v, v_=v.replace('.', '_'))
        return {'url': url, 'version': tag, 'file': url.rsplit('/', 1)[1]}
    pattern = next((src['assets'][a] for a in abis if a in src['assets']), src['assets'].get(None))
    if not pattern:
        raise HelmError("%s doesn't have a build for this TV's processor." % src['name'], 'abi')
    for a in rel.get('assets') or []:
        if re.match(pattern, a.get('name', '')):
            return {'url': a['browser_download_url'], 'version': tag, 'file': a['name']}
    raise HelmError("The newest %s release doesn't have a file Helm recognizes." % src['name'])


def fetch_and_install(tv, releases, pkg, step, replace=False, expect_newer_than=None):
    """Download the newest build of pkg for this TV and install it."""
    src = SOURCES[pkg]
    step('Finding the newest %s' % src['name'])
    rel = latest_for(releases, pkg, tv.facts()['abis'])
    work = tempfile.mkdtemp(prefix='helm-update-')
    try:
        step('Downloading %s %s' % (src['name'], rel['version']))
        data = download(rel['url'], lambda p: step('Downloading %s %s' % (src['name'], rel['version']), 5 + p * 55),
                        src['name'])
        path = os.path.join(work, rel['file'] if rel['file'].endswith('.apk') else 'app.apk')
        with open(path, 'wb') as f:
            f.write(data)
        try:
            info = apkinfo.validate_download(path, work)
        except apkinfo.ApkError as e:
            raise HelmError(str(e), 'damaged')
        if info['package'] != pkg:
            raise HelmError("The download is a different app (%s), not %s." % (info['package'], src['name']), 'damaged')
        if replace:
            step('Removing the old copy', 62)
            tv.run(['uninstall', pkg], timeout=120)
        step('Installing on the TV', 65)
        result = apkinfo.install_download(tv.adb, tv.serial, path)
        if not result.get('success'):
            err = result.get('error') or 'The TV refused the install.'
            if 'UPDATE_INCOMPATIBLE' in (result.get('output') or ''):
                raise HelmError('The %s on your TV came from somewhere else, so Android won\'t update it with the '
                                'official build. Helm can replace it, but that clears its settings and sign-ins.'
                                % src['name'], 'signature')
            if 'VERSION_DOWNGRADE' in (result.get('output') or ''):
                # e.g. a nightly build, whose internal version number is higher than the release's.
                raise HelmError('The %s on your TV is a test build Android counts as newer, so it won\'t swap it for '
                                'the release. Helm can replace it, but that clears its settings.' % src['name'],
                                'signature')
            raise HelmError(err, 'install')
        return {'version': info['version'] or rel['version']}
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ================================================================== backups
def _safe_name(s):
    return re.sub(r'[^A-Za-z0-9._-]+', '_', s)[:80] or 'tv'


def make_blueprint(get_adb, data_dir, valid_ip, frame_apk_path=lambda: '', photos_dir=None):
    """photos_dir: photos.py's data folder (its slideshow settings, per TV)."""
    bp = Blueprint('tvapps', __name__)

    def photo_settings_path(ip):
        return os.path.join(photos_dir, ip.replace('.', '_'), 'settings.json') if photos_dir else None
    backups_dir = os.path.join(data_dir, 'backups')
    os.makedirs(backups_dir, exist_ok=True)
    releases = Releases()
    jobs = Jobs()

    def err(msg, code=400, **extra):
        out = {'success': False, 'error': msg}
        out.update(extra)
        return jsonify(out), code

    def body():
        return request.get_json(silent=True) or {}

    def ip_arg():
        ip = str(body().get('ip') or request.args.get('ip') or '')
        return ip if valid_ip(ip) else None

    def handle(fn):
        def wrapper(*a, **k):
            try:
                return fn(*a, **k)
            except HelmError as e:
                return err(str(e), 400, kind=e.kind, **e.extra)
        wrapper.__name__ = fn.__name__
        return wrapper

    def tv_for(ip):
        return Tv(get_adb(), ip)

    # ------------------------------------------------------------- updates
    def check_updates(tv):
        pkgs = tv.packages()
        names = tv.version_names(list(pkgs))
        abis = tv.facts()['abis']
        out = []
        for pkg, p in sorted(pkgs.items()):
            if pkg == 'com.helm.frame':
                continue
            entry = {'pkg': pkg, 'installed': names.get(pkg, ''), 'version_code': p['version_code'],
                     'installer': p['installer'], 'store': STORE_INSTALLERS.get(p['installer'], '')}
            src = SOURCES.get(pkg)
            if entry['store']:
                entry.update(how='store', name=src['name'] if src else '')
            elif src:
                entry.update(how='helm', name=src['name'], source='github.com/' + src['repo'])
                try:
                    rel = latest_for(releases, pkg, abis)
                    entry['latest'] = rel['version']
                    entry['update'] = newer(rel['version'], entry['installed'])
                except HelmError as e:
                    entry['problem'] = str(e)
            else:
                entry['how'] = 'unknown'
            out.append(entry)
        return out

    @bp.route('/apps/updates', methods=['GET'])
    @handle
    def updates_route():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        apps = check_updates(tv_for(ip))
        return jsonify({'success': True, 'apps': apps, 'count': sum(1 for a in apps if a.get('update'))})

    @bp.route('/apps/sources', methods=['GET'])
    def sources_route():
        return jsonify({'success': True, 'packages': sorted(SOURCES)})

    def start(ip, title, fn):
        if jobs.busy(ip):
            raise HelmError('Helm is already working on this TV. Wait for it to finish.')
        return jobs.start(ip, title, fn)

    @bp.route('/apps/update', methods=['POST'])
    @handle
    def update_route():
        """Update one app (or install it, if it isn't on the TV yet) to the newest build for this TV."""
        ip, pkg = ip_arg(), str(body().get('pkg') or '')
        if not ip or pkg not in SOURCES:
            return err("Helm doesn't know where to get updates for that app.")
        replace = bool(body().get('replace'))

        def run(job):
            step = step_fn(job)
            r = fetch_and_install(tv_for(ip), releases, pkg, step, replace=replace)
            job.update(version=r['version'], step='Updated to %s' % r['version'] if r['version'] else 'Installed')
        return jsonify({'success': True, 'job': start(ip, SOURCES[pkg]['name'], run)})

    @bp.route('/apps/update-all', methods=['POST'])
    @handle
    def update_all_route():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')

        def run(job):
            step = step_fn(job)
            tv = tv_for(ip)
            step('Checking for updates', 2)
            todo = [a for a in check_updates(tv) if a.get('update')]
            job['results'] = []
            for n, a in enumerate(todo):
                base = 5 + 90 * n / max(len(todo), 1)
                sub = lambda text, pct=None: step('%s (%d of %d)' % (text, n + 1, len(todo)),
                                                   base + (pct or 0) * 0.9 / max(len(todo), 1))
                try:
                    r = fetch_and_install(tv, releases, a['pkg'], sub)
                    job['results'].append({'pkg': a['pkg'], 'name': a['name'], 'ok': True, 'version': r['version']})
                except HelmError as e:
                    job['results'].append({'pkg': a['pkg'], 'name': a['name'], 'ok': False, 'error': str(e),
                                           'kind': e.kind})
            ok = sum(1 for r in job['results'] if r['ok'])
            job.update(state='done', percent=100, step='Updated %d of %d' % (ok, len(todo)) if todo else
                       'Everything is up to date')
        return jsonify({'success': True, 'job': start(ip, 'Updates', run)})

    @bp.route('/apps/open-store', methods=['POST'])
    @handle
    def open_store_route():
        ip, pkg = ip_arg(), str(body().get('pkg') or '')
        if not ip or not PKG_RE.match(pkg):
            return err('invalid app')
        tv = tv_for(ip)
        inst = tv.packages().get(pkg, {}).get('installer', '')
        if not tv.open_store(pkg, inst):
            return err("The TV couldn't open the store.")
        return jsonify({'success': True})

    @bp.route('/apps/job', methods=['GET'])
    @handle
    def job_route():
        j = jobs.get(str(request.args.get('id') or ''))
        if not j:
            return err('unknown job', 404)
        return jsonify(dict(j, success=True))

    # ----------------------------------------------------- move to a new TV
    def read_manifest(bid):
        if not re.match(r'^[A-Za-z0-9_-]+$', bid or ''):
            return None
        try:
            with open(os.path.join(backups_dir, bid, 'manifest.json')) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def run_backup(job, ip, name):
        step = step_fn(job)
        tv = tv_for(ip)
        facts = tv.facts()
        step('Looking at the TV', 2)
        pkgs = tv.packages()
        has_frame = pkgs.pop(FRAME_PKG, None) is not None  # Helm installs its own Frame; photos move below
        names = tv.version_names(list(pkgs))
        bid = time.strftime('%Y%m%d-%H%M%S') + '-' + _safe_name(name or facts['model'])
        folder = os.path.join(backups_dir, bid)
        tmp = folder + '.partial'
        os.makedirs(os.path.join(tmp, 'apps'))
        manifest = {'id': bid, 'name': name or facts['model'] or 'TV', 'created': time.time(),
                    'tv': {'model': facts['model'], 'abis': facts['abis'], 'sdk': facts['sdk'], 'ip': ip},
                    'apps': [], 'settings': {}, 'kodi': None, 'photos': None}
        try:
            order = sorted(pkgs)
            for n, pkg in enumerate(order):
                pct = 5 + 75 * n / max(len(order), 1)
                step('Copying apps (%d of %d)' % (n + 1, len(order)), pct)
                dst = os.path.join(tmp, 'apps', pkg)
                os.makedirs(dst)
                files = []
                for p in tv.paths(pkg):
                    fname = os.path.basename(p)
                    if not re.match(r'^[A-Za-z0-9._-]+\.apk$', fname):
                        continue
                    tv.run(['pull', p, os.path.join(dst, fname)], timeout=600)
                    if os.path.exists(os.path.join(dst, fname)):
                        files.append(fname)
                if not files:
                    shutil.rmtree(dst, ignore_errors=True)
                    continue
                files.sort(key=lambda f: f != 'base.apk')
                label = pkg
                try:
                    label = apkinfo.ApkSet([os.path.join(dst, f) for f in files if f == 'base.apk' or 'dpi' in f]
                                           or [os.path.join(dst, files[0])]).label or pkg
                except apkinfo.ApkError:
                    pass
                size = sum(os.path.getsize(os.path.join(dst, f)) for f in files)
                manifest['apps'].append({'pkg': pkg, 'label': label, 'version': names.get(pkg, ''),
                                         'version_code': pkgs[pkg]['version_code'], 'installer': pkgs[pkg]['installer'],
                                         'store': STORE_INSTALLERS.get(pkgs[pkg]['installer'], ''),
                                         'files': files, 'size': size})
            step('Saving TV settings', 82)
            vals = tv.shell('; '.join('echo "@@%s/%s=$(settings get %s %s)"' % (ns, k, ns, k) for ns, k in SETTINGS))
            for line in vals.splitlines():
                m = re.match(r'^@@(\w+)/(\w+)=(.*)$', line.strip())
                if m and m.group(3) not in ('', 'null'):
                    manifest['settings']['%s/%s' % (m.group(1), m.group(2))] = m.group(3)
            if has_frame:
                step('Copying TV Photos', 83)
                manifest['photos'] = backup_photos(tv, tmp, ip)
            if KODI in pkgs:
                step("Copying Kodi's add-ons and settings", 85)
                manifest['kodi'] = backup_kodi(tv, tmp)
            manifest['size'] = sum(a['size'] for a in manifest['apps']) + ((manifest['kodi'] or {}).get('size') or 0) + \
                ((manifest['photos'] or {}).get('size') or 0)
            with open(os.path.join(tmp, 'manifest.json'), 'w') as f:
                json.dump(manifest, f, indent=1)
            os.rename(tmp, folder)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        job.update(state='done', percent=100, step='Backed up %d apps' % len(manifest['apps']), backup=bid,
                   apps=len(manifest['apps']), kodi=bool(manifest['kodi']),
                   photos=(manifest['photos'] or {}).get('count', 0))

    def backup_photos(tv, folder, ip):
        """TV Photos: the pictures on the TV, and the slideshow settings."""
        dst = os.path.join(folder, 'photos')
        os.makedirs(dst)
        names = [n.strip() for n in tv.shell('ls %s' % FRAME_DIR).splitlines() if PHOTO_RE.match(n.strip())]
        for n in names:
            tv.run(['pull', '%s/%s' % (FRAME_DIR, n), os.path.join(dst, n)], timeout=120)
        got = [n for n in names if os.path.exists(os.path.join(dst, n))]
        settings = None
        sp = photo_settings_path(ip)
        if sp and os.path.exists(sp):
            try:
                with open(sp) as f:
                    settings = json.load(f)
            except (OSError, ValueError):
                settings = None
        return {'count': len(got), 'size': sum(os.path.getsize(os.path.join(dst, n)) for n in got),
                'settings': settings}

    def restore_photos(tv, folder, info, ip, step):
        apk = frame_apk_path()
        if not apk or not os.path.exists(apk):
            return {'ok': False, 'error': "This copy of Helm doesn't include Helm Frame, so TV Photos didn't move."}
        ok, out = tv.install([apk])
        if not ok:
            return {'ok': False, 'error': "Couldn't install Helm Frame: %s" % apkinfo.friendly_install_error(out)}
        for perm in ('android.permission.READ_MEDIA_IMAGES', 'android.permission.READ_EXTERNAL_STORAGE'):
            tv.shell('pm grant %s %s' % (FRAME_PKG, perm))
        tv.shell('mkdir -p %s' % FRAME_DIR)
        src = os.path.join(folder, 'photos')
        names = sorted(n for n in os.listdir(src) if PHOTO_RE.match(n)) if os.path.isdir(src) else []
        for i, n in enumerate(names):
            step('Copying TV Photos (%d of %d)' % (i + 1, len(names)), 80 + 4 * i / max(len(names), 1))
            tv.run(['push', os.path.join(src, n), '%s/%s' % (FRAME_DIR, n)], timeout=120)
        s = info.get('settings')
        if s:
            sp = photo_settings_path(ip)
            if sp:
                os.makedirs(os.path.dirname(sp), exist_ok=True)
                with open(sp, 'w') as f:
                    json.dump(s, f)
            try:
                tv.shell('am broadcast -a com.helm.frame.SETTINGS -n %s/.SettingsReceiver --ei interval %d '
                         '--ez shuffle %s --es fit %s' % (FRAME_PKG, int(s.get('interval', 15)),
                                                          'true' if s.get('shuffle', True) else 'false',
                                                          re.sub(r'[^a-z]', '', str(s.get('fit', 'fill')))))
            except (ValueError, TypeError):
                pass
        return {'ok': True, 'count': len(names)}

    def backup_kodi(tv, folder):
        """Kodi's folder as a tar (without caches and thumbnails, which Kodi rebuilds)."""
        out = os.path.join(folder, 'kodi.tar')
        excludes = ' '.join("--exclude='%s' --exclude='./%s'" % (x, x) for x in KODI_SKIP)
        with open(out, 'wb') as f:
            try:
                subprocess.run([tv.adb, '-s', tv.serial, 'exec-out',
                                "cd %s && tar -cf - %s ." % (KODI_FILES, excludes)],
                               stdout=f, stderr=subprocess.DEVNULL, timeout=1800)
            except subprocess.TimeoutExpired:
                pass
        try:
            with tarfile.open(out) as t:
                names = t.getnames()
        except (tarfile.TarError, OSError):
            names = []
        names = [n[2:] if n.startswith('./') else n for n in names]
        if not any(n.startswith('.kodi/') for n in names):
            os.remove(out)
            return None
        addons = {n.split('/')[2] for n in names if n.startswith('.kodi/addons/') and n.count('/') == 3
                  and n.endswith('/addon.xml')}
        return {'file': 'kodi.tar', 'size': os.path.getsize(out), 'addons': len(addons)}

    def run_restore(job, ip, manifest, want_apps, want_settings, want_kodi, want_photos=True):
        step = step_fn(job)
        tv = tv_for(ip)
        folder = os.path.join(backups_dir, manifest['id'])
        step('Looking at the new TV', 2)
        have = tv.packages()
        results = job['results'] = []
        apps = [a for a in manifest['apps'] if a['pkg'] in want_apps]
        for n, a in enumerate(apps):
            pct = 5 + 75 * n / max(len(apps), 1)
            step('Installing %s (%d of %d)' % (a['label'], n + 1, len(apps)), pct)
            res = {'pkg': a['pkg'], 'name': a['label']}
            cur = have.get(a['pkg'])
            if cur and cur['version_code'] >= a['version_code']:
                results.append(dict(res, ok=True, how='already'))
                continue
            ok, out = tv.install([os.path.join(folder, 'apps', a['pkg'], f) for f in a['files']])
            if ok:
                results.append(dict(res, ok=True, how='copy'))
                continue
            reason = apkinfo.friendly_install_error(out)
            if a['pkg'] in SOURCES and re.search(r'NO_MATCHING_ABIS|OLDER_SDK|MISSING_SPLIT', out):
                # The copy is built for the old TV: get the build for this one.
                try:
                    fetch_and_install(tv, releases, a['pkg'], lambda text, p=None: step(
                        '%s: %s' % (a['label'], text), pct))
                    results.append(dict(res, ok=True, how='newest'))
                    continue
                except HelmError as e:
                    reason = str(e)
            if a['store']:
                results.append(dict(res, ok=False, how='store', store=a['store'], error=reason))
            else:
                results.append(dict(res, ok=False, how='failed', error=reason))
        if want_photos and manifest.get('photos'):
            step('Copying TV Photos', 80)
            job['photos'] = restore_photos(tv, folder, manifest['photos'], ip, step)
        have = tv.packages()
        if want_settings and manifest.get('settings'):
            step('Copying TV settings', 82)
            done = []
            for key, val in manifest['settings'].items():
                ns, k = key.split('/', 1)
                if (ns, k) not in SETTINGS or not re.match(r'^[A-Za-z0-9._/:,-]{1,200}$', val):
                    continue
                if k == 'screensaver_components':
                    comp_pkg = val.split('/', 1)[0]
                    if comp_pkg not in have and comp_pkg.startswith('com.') and not comp_pkg.startswith('com.google'):
                        continue
                tv.shell('settings put %s %s %s' % (ns, k, val))
                if k in SETTING_NAMES:
                    done.append(SETTING_NAMES[k])
            job['settings'] = done
        if want_kodi and manifest.get('kodi'):
            step("Moving Kodi's add-ons and settings", 86)
            job['kodi'] = restore_kodi(tv, os.path.join(folder, manifest['kodi']['file']), KODI in have, step)
        ok = sum(1 for r in results if r['ok'])
        job.update(state='done', percent=100, step='Installed %d of %d apps' % (ok, len(results)))

    def restore_kodi(tv, tar_path, installed, step):
        """Put Kodi's folder on the new TV, then make sure Kodi really works with
        it; if it can't, put things back as they were."""
        if not installed:
            return {'ok': False, 'error': "Kodi isn't on the new TV, so its settings weren't moved."}
        base = KODI_FILES
        aside = '.kodi-before-helm'
        # Kodi makes its own folder the first time it runs.
        if 'yes' not in tv.shell('[ -d %s ] && echo yes' % base):
            tv.shell('monkey -p %s -c android.intent.category.LAUNCHER 1' % KODI)
            for _ in range(30):
                time.sleep(1)
                if 'yes' in tv.shell('[ -d %s/.kodi ] && echo yes' % base):
                    break
        tv.shell('am force-stop %s' % KODI)
        time.sleep(1)
        if 'yes' not in tv.shell('[ -d %s ] && echo yes' % base):
            return {'ok': False, 'error': "Kodi didn't make its folder on the new TV. Open Kodi once, then use Move "
                                          "to a new TV again with only Kodi."}
        if 'ok' not in tv.shell('touch %s/.helm-check && rm %s/.helm-check && echo ok' % (base, base)):
            return {'ok': False, 'error': "This TV doesn't let Helm write Kodi's folder, so Kodi's settings stay on "
                                          "the old TV."}
        tv.shell('rm -rf %s/%s; [ -d %s/.kodi ] && mv %s/.kodi %s/%s' % (base, aside, base, base, base, aside))
        remote_tar = '/data/local/tmp/helm-kodi.tar'
        tv.run(['push', tar_path, remote_tar], timeout=1800)
        out = tv.shell('tar -xf %s -C %s && chmod -R ug+rwX %s/.kodi && echo extracted; rm -f %s'
                       % (remote_tar, base, base, remote_tar), timeout=1800)

        def put_back(why):
            tv.shell('am force-stop %s; rm -rf %s/.kodi; [ -d %s/%s ] && mv %s/%s %s/.kodi'
                     % (KODI, base, base, aside, base, aside, base))
            return {'ok': False, 'error': why}
        if 'extracted' not in out:
            return put_back("Kodi's settings couldn't be unpacked on the new TV. Kodi is as it was.")
        # Kodi writes its log as it starts; if it can, it can use the restored folder.
        step('Starting Kodi to check it', 92)
        tv.shell('monkey -p %s -c android.intent.category.LAUNCHER 1' % KODI)
        started = False
        for _ in range(45):
            time.sleep(1)
            if 'yes' in tv.shell('[ -s %s/.kodi/temp/kodi.log ] && echo yes' % base):
                started = True
                break
        if not started:
            return put_back("Kodi couldn't use its moved settings on this TV, so Helm put Kodi back as it was.")
        tv.shell('rm -rf %s/%s' % (base, aside))
        return {'ok': True}

    @bp.route('/transfer/backups', methods=['GET'])
    @handle
    def backups_route():
        out = []
        for bid in sorted(os.listdir(backups_dir), reverse=True):
            m = read_manifest(bid)
            if m:
                out.append({'id': m['id'], 'name': m['name'], 'created': m['created'], 'model': m['tv'].get('model'),
                            'size': m.get('size', 0), 'kodi': m.get('kodi'), 'settings': len(m.get('settings') or {}),
                            'photos': (m.get('photos') or {}).get('count', 0),
                            'apps': [{k: a[k] for k in ('pkg', 'label', 'version', 'store', 'size')} for a in m['apps']]})
        return jsonify({'success': True, 'backups': out, 'folder': backups_dir})

    @bp.route('/transfer/backup', methods=['POST'])
    @handle
    def backup_route():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        name = re.sub(r'[\x00-\x1f]', '', str(body().get('name') or ''))[:60]
        jid = start(ip, 'Backup', lambda job: run_backup(job, ip, name))
        return jsonify({'success': True, 'job': jid})

    @bp.route('/transfer/restore', methods=['POST'])
    @handle
    def restore_route():
        b = body()
        ip = ip_arg()
        m = read_manifest(str(b.get('id') or ''))
        if not ip or not m:
            return err("That backup isn't on this computer anymore.")
        want = set(b.get('apps') if isinstance(b.get('apps'), list) else [a['pkg'] for a in m['apps']])
        jid = start(ip, 'Restore', lambda job: run_restore(job, ip, m, want, b.get('settings', True) is not False,
                                                          b.get('kodi', True) is not False,
                                                          b.get('photos', True) is not False))
        return jsonify({'success': True, 'job': jid})

    @bp.route('/transfer/delete', methods=['POST'])
    @handle
    def delete_route():
        bid = str(body().get('id') or '')
        if not read_manifest(bid):
            return err("That backup isn't on this computer anymore.")
        shutil.rmtree(os.path.join(backups_dir, bid), ignore_errors=True)
        return jsonify({'success': True})

    return bp
