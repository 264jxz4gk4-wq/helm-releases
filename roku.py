"""
roku.py - Helm for Roku TVs and players.

Rokus don't run Android either. This module gives them their own Helm:

  * finding Rokus (SSDP "roku:ecp") and reading their name, model and
    Developer Mode setting (External Control Protocol on port 8060);
  * the Roku remote: buttons, typing, the Roku's channels (ECP);
  * sideloading: in Developer Mode a Roku runs a small web installer on port
    80 (user "rokudev", the password chosen when Developer Mode was turned on).
    Helm uploads the channel's .zip there, the same way Roku's own tools do.
    A Roku holds one sideloaded channel at a time; installing another
    replaces it.

Flask blueprint, used by the Mac and Windows servers:
    make_blueprint(data_dir, send_magic_packet)
"""
import base64
import io
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from urllib.parse import quote

from flask import Blueprint, Response, jsonify, request

from tvcommon import HelmError, IP_RE, Jobs, Releases, download, ssdp_search, step_fn

ECP_PORT = int(os.environ.get('HELM_ROKU_ECP_PORT', '8060'))
DEV_PORT = int(os.environ.get('HELM_ROKU_DEV_PORT', '80'))
APP_ID_RE = re.compile(r'^(dev|[0-9]{1,10}|[A-Za-z0-9_.-]{1,64})$')

# Remote buttons Helm's UI sends -> ECP key names.
KEYS = {
    'up': 'Up', 'down': 'Down', 'left': 'Left', 'right': 'Right', 'ok': 'Select', 'back': 'Back',
    'home': 'Home', 'info': 'Info', 'menu': 'Info', 'replay': 'InstantReplay', 'search': 'Search',
    'play_pause': 'Play', 'play': 'Play', 'pause': 'Play', 'rewind': 'Rev', 'ffwd': 'Fwd',
    'vol_up': 'VolumeUp', 'vol_down': 'VolumeDown', 'mute': 'VolumeMute', 'power': 'Power',
    'ch_up': 'ChannelUp', 'ch_down': 'ChannelDown', 'del': 'Backspace', 'enter': 'Enter',
    'input': 'InputHDMI1', 'exit': 'Home',
}

# Turning on Developer Mode: Home x3, Up x2, Right, Left, Right, Left, Right.
DEV_SEQUENCE = ['Home', 'Home', 'Home', 'Up', 'Up', 'Right', 'Left', 'Right', 'Left', 'Right']

# Channels Helm offers. `asset` picks the file from the project's latest GitHub release.
CATALOG = [
    {'id': 'playlet', 'name': 'Playlet', 'repo': 'iBicha/playlet', 'asset': r'^playlet\.zip$',
     'category': 'Video', 'title_match': 'playlet',
     'desc': 'YouTube with no ads and SponsorBlock (it uses Invidious). Also in the Roku store; this is the newest build.'},
    {'id': 'jellyfin', 'name': 'Jellyfin', 'repo': 'jellyfin/jellyfin-roku', 'asset': r'^jellyfin-roku\.zip$',
     'category': 'Video', 'title_match': 'jellyfin',
     'desc': 'Your own movies and shows from a Jellyfin server. The newest build, before it reaches the Roku store.'},
    {'id': 'stitch', 'name': 'Stitch', 'repo': 'jeremy-albinet/Stitch-Revitalized-For-Roku', 'asset': r'.*\.zip$',
     'category': 'Video', 'title_match': 'stitch',
     'desc': 'Twitch for Roku, with chat and no ads.'},
    {'id': 'nuvio', 'name': 'Nuvio TV', 'repo': 'Esmequiinn/NuvioTVSmart-Roku', 'asset': r'.*\.zip$',
     'category': 'Video', 'title_match': 'nuvio',
     'desc': 'Nuvio media player for Roku (beta).'},
    {'id': 'pop', 'name': 'Prince of Persia', 'repo': 'lvcabral/Prince-of-Persia-Roku', 'asset': r'^pop-roku.*\.zip$',
     'category': 'Games', 'title_match': 'prince of persia',
     'desc': 'The classic game, remade for Roku.'},
    {'id': 'loderunner', 'name': 'Lode Runner', 'repo': 'lvcabral/Lode-Runner-Roku', 'asset': r'.*\.zip$',
     'category': 'Games', 'title_match': 'lode runner',
     'desc': 'The 1983 classic, remade for Roku.'},
]

# Popular Roku store channels (opened in the Roku Channel Store on the TV).
STORE = [
    {'id': '12', 'name': 'Netflix'}, {'id': '837', 'name': 'YouTube'}, {'id': '2285', 'name': 'Hulu'},
    {'id': '291097', 'name': 'Disney+'}, {'id': '61322', 'name': 'Max'}, {'id': '13', 'name': 'Prime Video'},
    {'id': '151908', 'name': 'The Roku Channel'}, {'id': '74519', 'name': 'Pluto TV'},
    {'id': '41468', 'name': 'Tubi'}, {'id': '13535', 'name': 'Plex'}, {'id': '592369', 'name': 'Jellyfin'},
    {'id': '703', 'name': 'Spotify'}, {'id': '593099', 'name': 'Apple TV'}, {'id': '31440', 'name': 'Paramount+'},
]


# ================================================================ ECP
def ecp(ip, path, method='GET', timeout=4, data=None):
    req = urllib.request.Request('http://%s:%d%s' % (ip, ECP_PORT, path), data=data if method == 'POST' else None,
                                 method=method, headers={'User-Agent': 'Helm'})
    if method == 'POST' and data is None:
        req.data = b''
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(4 * 1024 * 1024), r.headers.get('Content-Type') or ''
    except urllib.error.HTTPError as e:
        if e.code == 403:
            raise HelmError('The Roku is blocking Helm. On the Roku: Settings > System > Advanced system settings > '
                            'Control by mobile apps > Network access, choose Default or Permissive.', 'limited')
        raise HelmError('The Roku said no (%d).' % e.code)
    except (urllib.error.URLError, OSError, socket.timeout):
        raise HelmError("Couldn't reach the Roku at %s. Is it on and on the same Wi-Fi?" % ip, 'unreachable')


def _xml(raw):
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        raise HelmError("The Roku sent something Helm doesn't understand.")


def get_info(ip, timeout=2.0):
    """The Roku's description, or None if there's no Roku at that address."""
    try:
        raw, _ = ecp(ip, '/query/device-info', timeout=timeout)
    except HelmError as e:
        if e.kind == 'limited':
            return {'ip': ip, 'name': 'Roku', 'model': '', 'id': ip, 'serial': '', 'software': '',
                    'dev_enabled': None, 'is_tv': False, 'power': 'on', 'mac': '', 'limited': True}
        return None
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return None
    if root.tag != 'device-info':
        return None
    g = lambda k: (root.findtext(k) or '').strip()
    name = g('user-device-name') or g('friendly-device-name') or g('default-device-name') or 'Roku'
    return {
        'ip': ip, 'name': name,
        'model': ' '.join(x for x in (g('vendor-name') if g('is-tv') == 'true' else '', g('model-name')) if x),
        'id': g('serial-number') or g('device-id') or ip, 'serial': g('serial-number'),
        'software': g('software-version'), 'dev_enabled': g('developer-enabled') == 'true',
        'is_tv': g('is-tv') == 'true', 'power': 'standby' if g('power-mode') in ('DisplayOff', 'Headless', 'Ready') else 'on',
        'mac': (g('wifi-mac') or g('ethernet-mac')).lower(), 'limited': False,
        'wol': g('supports-wake-on-wlan') == 'true' or g('network-type') == 'ethernet',
    }


def scan(timeout=2.5):
    seen, out = set(), []
    for ip, _ in ssdp_search('roku:ecp', timeout=timeout, mx=2):
        if ip in seen:
            continue
        seen.add(ip)
        info = get_info(ip)
        if info:
            out.append(info)
    return out


def apps(ip):
    root = _xml(ecp(ip, '/query/apps')[0])
    out = []
    for a in root.findall('app'):
        out.append({'id': a.get('id'), 'name': (a.text or '').strip() or a.get('id'),
                    'version': a.get('version') or '', 'type': a.get('type') or '',
                    'sideloaded': a.get('id') == 'dev'})
    return out


def keypress(ip, key):
    ecp(ip, '/keypress/%s' % quote(key, safe=''), 'POST')


def type_text(ip, text):
    for ch in text:
        keypress(ip, 'Lit_' + ch)


# ============================================================ installer
class Installer(object):
    """The Roku's Developer Mode web installer (port 80, digest auth)."""

    def __init__(self, ip, password):
        self.ip = ip
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        mgr.add_password(None, 'http://%s:%d/' % (ip, DEV_PORT), 'rokudev', password or '')
        self.opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr))

    def _open(self, path, data=None, ctype=None, timeout=20):
        req = urllib.request.Request('http://%s:%d/%s' % (self.ip, DEV_PORT, path), data=data,
                                     headers={'User-Agent': 'Helm'})
        if ctype:
            req.add_header('Content-Type', ctype)
        try:
            with self.opener.open(req, timeout=timeout) as r:
                return r.status, r.read(4 * 1024 * 1024).decode('utf-8', 'replace')
        except urllib.error.HTTPError as e:
            body = ''
            try:
                body = e.read(256 * 1024).decode('utf-8', 'replace')
            except Exception:  # "digest auth failed" errors have no body (KeyError on 3.9)
                pass
            return e.code, body
        except ConnectionResetError:
            return 'reset', ''
        except (urllib.error.URLError, OSError, socket.timeout):
            return None, ''

    def check(self):
        """'ok', 'bad_password' or 'off' (installer not running)."""
        status, _ = self._open('plugin_install', timeout=6)
        if status == 200:
            return 'ok'
        if status == 401:
            return 'bad_password'
        return 'off'

    def _post(self, fields, file_bytes=None, file_name='app.zip', timeout=180):
        boundary = '----helm' + uuid.uuid4().hex
        parts = []
        for k, v in fields.items():
            parts.append(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (boundary, k, v)).encode())
        if file_bytes is not None:
            parts.append(('--%s\r\nContent-Disposition: form-data; name="archive"; filename="%s"\r\n'
                          'Content-Type: application/zip\r\n\r\n' % (boundary, file_name)).encode() + file_bytes + b'\r\n')
        else:
            parts.append(('--%s\r\nContent-Disposition: form-data; name="archive"\r\n\r\n\r\n' % boundary).encode())
        parts.append(('--%s--\r\n' % boundary).encode())
        return self._open('plugin_install', b''.join(parts), 'multipart/form-data; boundary=%s' % boundary, timeout)

    @staticmethod
    def messages(body):
        """Roku's installer reports results as Roku.Message calls or a JSON blob."""
        out = {'error': [], 'info': [], 'success': []}
        for m in re.finditer(r"Shell\.create\('Roku\.Message'\)\.trigger\('[\w\s]+',\s+'(\w+)'\)\.trigger\('[\w\s]+',\s+'(.*?)'\)", body):
            out.setdefault(m.group(1).lower(), []).append(m.group(2))
        for m in re.finditer(r"JSON\.parse\('(.+?)'\);", body):
            try:
                data = json.loads(m.group(1).replace("\\'", "'"))
            except ValueError:
                continue
            for msg in data.get('messages') or []:
                if isinstance(msg, dict) and isinstance(msg.get('text'), str):
                    out.setdefault(str(msg.get('type', '')).lower(), []).append(msg['text'])
        return out

    def install(self, data, name='app.zip'):
        status, body = self._post({'mysubmit': 'Replace'}, data, name)
        if status not in (200, 401, 577, 'reset', None):
            status, body = self._post({'mysubmit': 'Install'}, data, name)
        return classify(status, body)

    def delete(self):
        status, body = self._post({'mysubmit': 'Delete'})
        if status == 401:
            raise HelmError('The Roku rejected the Developer Mode password.', 'bad_password')
        if status != 200:
            raise HelmError("The Roku didn't remove the sideloaded channel.")
        return True


def classify(status, body):
    """(ok, message) for an install reply."""
    if status == 401:
        raise HelmError('The Roku rejected the Developer Mode password. Type the one you chose when you turned '
                        'Developer Mode on.', 'bad_password')
    if status is None:
        raise HelmError("Couldn't reach the Roku's installer. Turn on Developer Mode (Helm can start it for "
                        'you), then try again.', 'off')
    msgs = Installer.messages(body)
    text = ' '.join(msgs['error'] + msgs['info'] + msgs['success']) + ' ' + body[:20000]
    if status in (577, 'reset') or re.search(r"Failed\s*to\s*check\s*for\s*software\s*update", text, re.I):
        raise HelmError('The Roku wants to check for a system update before it accepts apps. On the Roku: '
                        'Settings > System > System update > Check now, then try again.', 'update_check')
    if re.search(r'Identical to previous version', text):
        return 'same'
    if re.search(r'Install Success', text, re.I):
        return 'installed'
    if re.search(r'invalid\s+or\s+corrupt\s+zip|unzip', text, re.I):
        raise HelmError("The Roku couldn't open that file. It may be damaged; try downloading it again.", 'damaged')
    if re.search(r'compilation\s+failed', text, re.I):
        raise HelmError("The Roku couldn't run that channel (it may need a newer Roku OS). Look for an update "
                        'from the developer.', 'compile')
    if re.search(r'manifest', text, re.I) and msgs['error']:
        raise HelmError("That file isn't a Roku channel (it has no manifest).", 'damaged')
    if msgs['error']:
        raise HelmError('The Roku said: %s' % msgs['error'][0], 'failed')
    raise HelmError("The Roku didn't say whether it installed (%s)." % status, 'failed')


def read_channel(data):
    """Title and version from a Roku channel zip's manifest."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise HelmError("That isn't a Roku channel (.zip) file.", 'damaged')
    try:
        raw = z.read('manifest').decode('utf-8', 'replace')
    except KeyError:
        raise HelmError("That .zip isn't a Roku channel (there's no manifest at the top).", 'damaged')
    f = {}
    for line in raw.splitlines():
        if '=' in line and not line.lstrip().startswith('#'):
            k, v = line.split('=', 1)
            f[k.strip()] = v.strip()
    version = '.'.join(x for x in (f.get('major_version'), f.get('minor_version'), f.get('build_version')) if x)
    return {'title': f.get('title') or 'Sideloaded channel', 'version': version}


# ============================================================= blueprint
def make_blueprint(data_dir, send_magic_packet):
    bp = Blueprint('roku', __name__)
    os.makedirs(data_dir, exist_ok=True)
    jobs = Jobs()
    releases = Releases()

    class Store(object):
        path = os.path.join(data_dir, 'rokus.json')
        lock = threading.Lock()

        def _all(self):
            try:
                with open(self.path) as f:
                    return json.load(f)
            except (OSError, ValueError):
                return {}

        def get(self, info):
            return self._all().get(info['id']) or {}

        def update(self, info, **fields):
            with self.lock:
                d = self._all()
                e = d.setdefault(info['id'], {})
                e.update({'ip': info['ip'], 'name': info.get('name')})
                for k, v in fields.items():
                    if v is None:
                        e.pop(k, None)
                    else:
                        e[k] = v
                tmp = self.path + '.tmp'
                with open(tmp, 'w') as f:
                    json.dump(d, f)
                try:
                    os.chmod(tmp, 0o600)  # holds the Developer Mode password
                except OSError:
                    pass
                os.replace(tmp, self.path)

    store = Store()

    def err(msg, code=400, **extra):
        out = {'success': False, 'error': msg}
        out.update(extra)
        return jsonify(out), code

    def body():
        return request.get_json(silent=True) or {}

    def ip_arg():
        ip = str(body().get('ip') or request.args.get('ip') or '')
        return ip if IP_RE.match(ip) else None

    def info_or_error(ip):
        info = get_info(ip)
        if not info:
            raise HelmError("Couldn't reach a Roku at %s. Is it on and on the same Wi-Fi?" % ip, 'unreachable')
        return info

    def handle(fn):
        def wrapper(*a, **k):
            try:
                return fn(*a, **k)
            except HelmError as e:
                return err(str(e), 400, kind=e.kind, **e.extra)
        wrapper.__name__ = fn.__name__
        return wrapper

    def dev_state(info, check=True):
        saved = store.get(info)
        out = {'dev_enabled': info['dev_enabled'], 'has_password': bool(saved.get('password')),
               'ready': False, 'reason': None, 'message': ''}
        if info.get('limited'):
            out.update(reason='limited', message='The Roku is blocking Helm. On the Roku: Settings > System > '
                       'Advanced system settings > Control by mobile apps > Network access, choose Default.')
            return out
        if not info['dev_enabled']:
            out.update(reason='devmode_off', message='Developer Mode is off. Turn it on to sideload channels '
                                                     '(the remote works without it).')
            return out
        if not saved.get('password'):
            out.update(reason='needs_password', message='Type the Developer Mode password you chose on the Roku.')
            return out
        if check:
            st = Installer(info['ip'], saved['password']).check()
            if st == 'bad_password':
                out.update(reason='bad_password', message="The Roku didn't accept the saved password. Type the "
                                                          'Developer Mode password again.')
                return out
            if st == 'off':
                out.update(reason='installer_off', message="The Roku's installer isn't answering. Restart the Roku "
                                                           '(Settings > System > Power > System restart).')
                return out
        out['ready'] = True
        return out

    def public(info):
        saved = store.get(info)
        return dict(info, roku=True, success=True, has_password=bool(saved.get('password')),
                    sideloaded=saved.get('sideloaded'))

    @bp.route('/roku/info', methods=['GET'])
    @handle
    def info_route():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        info = get_info(ip, timeout=float(request.args.get('timeout') or 2))
        if not info:
            return jsonify({'success': True, 'roku': False})
        return jsonify(public(info))

    @bp.route('/roku/scan', methods=['GET'])
    @handle
    def scan_route():
        return jsonify({'success': True, 'tvs': [public(i) for i in scan()]})

    @bp.route('/roku/key', methods=['POST'])
    @handle
    def key_route():
        ip = ip_arg()
        key = str(body().get('key') or '')
        if not ip or (key not in KEYS and not re.match(r'^[0-9]$', key)):
            return err('unknown key')
        keypress(ip, KEYS.get(key) or 'Lit_' + key)
        return jsonify({'success': True})

    @bp.route('/roku/text', methods=['POST'])
    @handle
    def text_route():
        ip = ip_arg()
        text = str(body().get('text') or '')
        if not ip or not text or len(text) > 500:
            return err('nothing to type')
        type_text(ip, text)
        return jsonify({'success': True})

    @bp.route('/roku/apps', methods=['GET'])
    @handle
    def apps_route():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        out = apps(ip)
        try:
            active = _xml(ecp(ip, '/query/active-app')[0]).find('app')
            active_id = active.get('id') if active is not None else None
        except HelmError:
            active_id = None
        for a in out:
            a['icon'] = '/roku/icon?ip=%s&id=%s' % (ip, quote(a['id']))
            a['active'] = a['id'] == active_id
        return jsonify({'success': True, 'apps': out})

    @bp.route('/roku/icon', methods=['GET'])
    def icon_route():
        ip = ip_arg()
        app_id = str(request.args.get('id') or '')
        if not ip or not APP_ID_RE.match(app_id):
            return Response(status=404)
        try:
            data, ctype = ecp(ip, '/query/icon/%s' % quote(app_id), timeout=5)
        except HelmError:
            return Response(status=404)
        return Response(data, mimetype=ctype or 'image/png', headers={'Cache-Control': 'max-age=86400'})

    @bp.route('/roku/launch', methods=['POST'])
    @handle
    def launch_route():
        ip = ip_arg()
        app_id = str(body().get('app') or '')
        if not ip or not APP_ID_RE.match(app_id):
            return err('invalid app')
        ecp(ip, '/launch/%s' % quote(app_id), 'POST')
        return jsonify({'success': True})

    @bp.route('/roku/store', methods=['GET', 'POST'])
    @handle
    def store_route():
        """GET: popular store channels. POST {app}: open that channel's store page on the Roku."""
        if request.method == 'GET':
            return jsonify({'success': True, 'channels': STORE})
        ip = ip_arg()
        app_id = str(body().get('app') or '')
        if not ip or not re.match(r'^[0-9]{1,10}$', app_id):
            return err('invalid app')
        ecp(ip, '/install/%s' % app_id, 'POST')
        return jsonify({'success': True})

    @bp.route('/roku/wake', methods=['POST'])
    @handle
    def wake_route():
        ip = ip_arg()
        mac = str(body().get('mac') or '')
        if not re.match(r'^([0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}$', mac):
            return err("Helm doesn't know this Roku's network address yet.")
        send_magic_packet(mac.replace('-', ':').lower(), ip)
        # Roku TVs in standby also listen for PowerOn.
        if ip:
            try:
                keypress(ip, 'PowerOn')
            except HelmError:
                pass
        return jsonify({'success': True})

    # ----------------------------------------------------- developer mode
    @bp.route('/roku/devmode', methods=['GET'])
    @handle
    def devmode_route():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        info = info_or_error(ip)
        return jsonify(dict(dev_state(info), success=True))

    @bp.route('/roku/devmode/start', methods=['POST'])
    @handle
    def devmode_start():
        """Press the secret button sequence that opens Developer Settings on the Roku."""
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        for k in DEV_SEQUENCE:
            keypress(ip, k)
            time.sleep(0.45 if k == 'Home' else 0.3)
        return jsonify({'success': True})

    @bp.route('/roku/devmode/password', methods=['POST'])
    @handle
    def devmode_password():
        ip = ip_arg()
        pw = str(body().get('password') or '')
        if not ip or not pw or len(pw) > 64:
            return err('Type the Developer Mode password.')
        info = info_or_error(ip)
        if not info['dev_enabled']:
            return err('Developer Mode is off on the Roku. Turn it on first.', kind='devmode_off')
        st = Installer(ip, pw).check()
        if st == 'bad_password':
            return err("That isn't the Roku's Developer Mode password. It's the one you chose when you turned "
                       'Developer Mode on.', kind='bad_password')
        if st == 'off':
            return err("The Roku's installer isn't answering. Restart the Roku and try again.", kind='installer_off')
        store.update(info, password=pw)
        return jsonify(dict(dev_state(info, check=False), success=True))

    @bp.route('/roku/catalog', methods=['GET'])
    @handle
    def catalog_route():
        ip = ip_arg()
        sideloaded, saved = None, {}
        if ip:
            info = info_or_error(ip)
            saved = store.get(info)
            try:
                dev = next((a for a in apps(ip) if a['id'] == 'dev'), None)
            except HelmError:
                dev = None
            if dev:
                sideloaded = {'name': dev['name'], 'version': dev['version'],
                              'catalog': (saved.get('sideloaded') or {}).get('catalog')
                              if (saved.get('sideloaded') or {}).get('title') == dev['name'] else None}
                if not sideloaded['catalog']:
                    low = dev['name'].lower()
                    sideloaded['catalog'] = next((e['id'] for e in CATALOG if e['title_match'] in low), None)
        out = [{'id': e['id'], 'name': e['name'], 'desc': e['desc'], 'category': e['category'],
                'source': 'github.com/' + e['repo'],
                'installed': bool(sideloaded and sideloaded['catalog'] == e['id'])} for e in CATALOG]
        return jsonify({'success': True, 'apps': out, 'sideloaded': sideloaded})

    def run_install(job, info, source):
        step = step_fn(job)
        saved = store.get(info)
        inst = Installer(info['ip'], saved.get('password'))
        if source.get('catalog'):
            entry = next((e for e in CATALOG if e['id'] == source['catalog']), None)
            if not entry:
                raise HelmError("Helm doesn't know that channel.")
            job['title'] = entry['name']
            step('Finding the latest %s' % entry['name'], 4)
            asset = releases.asset(entry['repo'], entry['asset'], entry['name'])
            step('Downloading %s' % entry['name'], 8)
            data = download(asset['url'], lambda p: step('Downloading %s' % entry['name'], 8 + p * 40), entry['name'])
            name = asset['name']
        else:
            entry, data, name = None, source['data'], 'app.zip'
        ch = read_channel(data)
        if not entry:
            job['title'] = ch['title']
        step('Sending it to the Roku', 55)
        result = inst.install(data, name)
        step('Checking it installed', 92)
        dev = None
        for _ in range(10):
            try:
                dev = next((a for a in apps(info['ip']) if a['id'] == 'dev'), None)
            except HelmError:
                dev = None
            if dev:
                break
            time.sleep(0.5)
        if not dev:
            raise HelmError("The Roku said it installed %s, but it isn't in the channel list." % job['title'])
        store.update(info, sideloaded={'title': dev['name'], 'catalog': entry['id'] if entry else None,
                                       'at': time.time()})
        job.update(state='done', percent=100, step='Already installed' if result == 'same' else 'Installed',
                   same=result == 'same')

    @bp.route('/roku/install', methods=['POST'])
    @handle
    def install_route():
        b = body()
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        if b.get('catalog'):
            source = {'catalog': str(b['catalog'])}
        elif b.get('data'):
            try:
                source = {'data': base64.b64decode(str(b['data']))}
            except ValueError:
                return err("That file didn't come through.")
            if len(source['data']) > 200 * 1024 * 1024:
                return err('That file is too big to be a Roku channel.')
        else:
            return err('Choose a channel to install.')
        if jobs.busy(ip):
            return err('Helm is already installing something on this Roku.')
        info = info_or_error(ip)
        st = dev_state(info)
        if not st['ready']:
            return err(st['message'], kind='not_ready', reason=st['reason'])
        jid = jobs.start(ip, b.get('name') or '', lambda job: run_install(job, info, source))
        return jsonify({'success': True, 'job': jid})

    @bp.route('/roku/job', methods=['GET'])
    @handle
    def job_route():
        j = jobs.get(str(request.args.get('id') or ''))
        if not j:
            return err('unknown job', 404)
        return jsonify(dict(j, success=True))

    @bp.route('/roku/uninstall', methods=['POST'])
    @handle
    def uninstall_route():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        info = info_or_error(ip)
        st = dev_state(info)
        if not st['ready']:
            return err(st['message'], kind='not_ready', reason=st['reason'])
        Installer(ip, store.get(info)['password']).delete()
        store.update(info, sideloaded=None)
        return jsonify({'success': True})

    return bp
