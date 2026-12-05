"""
samsung.py - Helm for Samsung TVs (Tizen).

Samsung TVs don't run Android, so none of Helm's adb tools apply. This module
gives them their own version of Helm:

  * finding Samsung TVs on the network and reading their model, developer
    mode setting and "Host PC IP" (REST API on port 8001);
  * the Samsung remote: buttons, typing, opening apps (the TV's secure
    websocket on 8002; the TV asks "Allow?" once, then remembers Helm);
  * installing apps (.wgt) in developer mode: Helm signs the app with the
    person's own free Samsung certificate for that TV and installs it over
    sdb (tizen_sdb.py), Samsung's version of adb.

Certificates come from Samsung's developer certificate service after signing
in to a Samsung account (the same flow Tizen Studio uses); Helm keeps them in
~/.helm/samsung. The author certificate is made once and reused so apps can be
updated; the distributor certificate lists every TV it's been used with.

Flask blueprint, used by the Mac and Windows servers:
    make_blueprint(local_ip, data_dir, ca_dir, send_magic_packet)
"""
import base64
import hashlib
import io
import json
import os
import re
import secrets
import socket
import ssl
import struct
import threading
import time
import uuid
import webbrowser
import zipfile
import concurrent.futures
import http.server
import urllib.request
import urllib.error
from urllib.parse import parse_qs, quote, unquote

from flask import Blueprint, jsonify, request

import tizen_crypto as tc
from tizen_sdb import SdbError, sdb_session, port_open

# ------------------------------------------------------------ configuration
SIGNIN_URL = os.environ.get(
    'HELM_SAMSUNG_SIGNIN_URL',
    'https://account.samsung.com/accounts/be1dce529476c1a6d407c4c7578c31bd/signInGate')
CERT_URL = os.environ.get('HELM_SAMSUNG_CERT_URL', 'https://svdca.samsungqbe.com').rstrip('/')
CLIENT_ID = 'v285zxnl3h'           # Samsung's Tizen developer tools
SIGNIN_STATE = 'accountcheckdogeneratedstatetext'
CALLBACK_PORT = 4794                # the loopback address Samsung sends the sign-in to
CALLBACK_PATH = '/signin/callback'
REMOTE_NAME = 'Helm'

IP_RE = re.compile(r'^[0-9]{1,3}(\.[0-9]{1,3}){3}$')
APP_ID_RE = re.compile(r'^[A-Za-z0-9]{10}\.[A-Za-z0-9_-]{1,52}$|^[0-9]{6,20}$|^[A-Za-z0-9._-]{3,80}$')

# Remote buttons Helm's UI sends -> Samsung key codes.
KEYS = {
    'power': 'KEY_POWER', 'input': 'KEY_SOURCE', 'mute': 'KEY_MUTE',
    'up': 'KEY_UP', 'down': 'KEY_DOWN', 'left': 'KEY_LEFT', 'right': 'KEY_RIGHT', 'ok': 'KEY_ENTER',
    'back': 'KEY_RETURN', 'home': 'KEY_HOME', 'menu': 'KEY_MENU', 'info': 'KEY_INFO', 'exit': 'KEY_EXIT',
    'vol_up': 'KEY_VOLUP', 'vol_down': 'KEY_VOLDOWN', 'ch_up': 'KEY_CHUP', 'ch_down': 'KEY_CHDOWN',
    'play_pause': 'KEY_PLAY_BACK', 'play': 'KEY_PLAY', 'pause': 'KEY_PAUSE', 'stop': 'KEY_STOP',
    'rewind': 'KEY_REWIND', 'ffwd': 'KEY_FF', 'del': 'KEY_BACKSPACE', 'enter': 'KEY_ENTER',
    'guide': 'KEY_GUIDE', 'tools': 'KEY_TOOLS',
    '0': 'KEY_0', '1': 'KEY_1', '2': 'KEY_2', '3': 'KEY_3', '4': 'KEY_4',
    '5': 'KEY_5', '6': 'KEY_6', '7': 'KEY_7', '8': 'KEY_8', '9': 'KEY_9',
}

# Apps Helm offers for Samsung TVs. `asset` picks the file from the project's
# latest GitHub release. `min_tizen` is the oldest Tizen the build supports.
CATALOG = [
    {
        'id': 'tizentube', 'name': 'TizenTube', 'repo': 'reisxd/TizenTube',
        'asset': r'^TizenTubeCobalt\.wgt$', 'asset_old': r'^TizenTubeOld\.wgt$', 'old_below': '6.0',
        'app_id': 'xvvl3S1TT1.TizenTubeStandalone', 'category': 'Video',
        'desc': 'YouTube with no ads, SponsorBlock and more, as its own app.',
        'partner': True,
    },
    {
        'id': 'tizenbrew', 'name': 'TizenBrew', 'repo': 'reisxd/TizenBrew',
        'asset': r'^TizenBrew(Standalone)?\.wgt$', 'app_id': None, 'category': 'Homebrew',
        'desc': 'A homebrew app store for Samsung TVs. Add modules like TizenTube, Stremio and TizenPortal.',
        'after': 'tizenbrew',
    },
    {
        'id': 'jellyfin', 'name': 'Jellyfin', 'repo': 'jeppevinkel/jellyfin-tizen-builds',
        'asset': r'^Jellyfin\.wgt$', 'app_id': 'AprZAARz4r.Jellyfin', 'category': 'Video',
        'desc': 'Watch your own movies and shows from a Jellyfin server.',
    },
    {
        'id': 'moonfin', 'name': 'Moonfin', 'repo': 'Moonfin-Client/Smart-TV',
        'asset': r'^Moonfin_Tizen_Regular_.*\.wgt$', 'app_id': 'MoonfinApp.moonfin', 'category': 'Video',
        'desc': 'A modern Jellyfin player with a TV-first design.',
    },
]

# TizenBrew modules: added inside TizenBrew on the TV (Add Module), not installed by Helm.
TIZENBREW_MODULES = [
    {'name': 'TizenTube', 'module': '@foxreis/tizentube', 'desc': 'Ad-free YouTube inside TizenBrew'},
    {'name': 'TizenPortal', 'module': 'axelnanol/tizenportal', 'desc': 'Open web apps like Audiobookshelf on the TV'},
    {'name': 'Stremio add-on', 'module': 'tizenbrew-stremio-addon', 'desc': 'Stremio on your Samsung'},
    {'name': 'Nuvio TV', 'module': 'NuvioMedia/NuvioTVTizen', 'desc': 'Nuvio media player (beta)'},
]

PARTNER_PRIVILEGES = ('http://tizen.org/privilege/vpnservice',
                      'http://developer.samsung.com/privilege/drminfo',
                      'http://developer.samsung.com/privilege/sso.partner')


class HelmError(Exception):
    """An error whose message is written for the person using Helm."""

    def __init__(self, message, kind=None, **extra):
        super().__init__(message)
        self.kind = kind
        self.extra = extra


def version_tuple(v):
    out = []
    for p in str(v or '0').split('.')[:3]:
        m = re.match(r'\d+', p)
        out.append(int(m.group(0)) if m else 0)
    return tuple(out + [0] * (3 - len(out)))

# ================================================================ TV info
def get_info(ip, timeout=3):
    """The TV's own description from its REST API, or None if it isn't a Samsung TV."""
    try:
        with urllib.request.urlopen('http://%s:8001/api/v2/' % ip, timeout=timeout) as r:
            raw = r.read(65536)
    except (urllib.error.URLError, OSError, socket.timeout, ValueError):
        return None
    if not raw.lstrip().startswith(b'{'):
        return None
    try:
        data = json.loads(raw.decode('utf-8', 'replace'))
    except ValueError:
        return None
    dev = data.get('device') or {}
    if 'samsung' not in (str(dev.get('type', '')) + str(data.get('type', ''))).lower():
        return None
    name = re.sub(r'^\[TV\]\s*', '', str(dev.get('name') or data.get('name') or 'Samsung TV'))
    return {
        'ip': ip,
        'name': name,
        'model': dev.get('modelName') or '',
        'id': dev.get('id') or data.get('id') or ip,
        'mac': (dev.get('wifiMac') or '').lower(),
        'power': (dev.get('PowerState') or 'on').lower(),
        'dev_mode': str(dev.get('developerMode', '0')) == '1',
        'dev_ip': dev.get('developerIP') or '',
        'token_auth': str(dev.get('TokenAuthSupport', 'false')).lower() == 'true',
        'os': dev.get('OS') or 'Tizen',
    }


RESTART_MESSAGE = ("Developer mode is on, but the TV needs a restart before it accepts installs. Hold the power "
                   "button until it turns off and back on.")


def readiness(info, local_ip, probe=True):
    """Whether Helm can install to this TV right now, and if not, what to do.
    probe=False skips knocking on the sdb port (the caller is about to connect,
    and the TV takes one connection at a time)."""
    if not info['dev_mode']:
        return {'ready': False, 'reason': 'devmode_off',
                'message': "Developer mode is off. Turn it on to install apps (the remote works without it)."}
    if info['dev_ip'] in ('127.0.0.1', 'localhost'):
        return {'ready': False, 'reason': 'ip_local',
                'message': "Developer mode's Host PC IP is 127.0.0.1 (set for TizenBrew). Change it to %s while "
                           "Helm installs, then restart the TV." % local_ip}
    if info['dev_ip'] and local_ip and info['dev_ip'] != local_ip:
        return {'ready': False, 'reason': 'ip_mismatch',
                'message': "Developer mode is set for another computer (%s). Change Host PC IP to %s, then "
                           "restart the TV." % (info['dev_ip'], local_ip)}
    if probe and not port_open(info['ip']):
        return {'ready': False, 'reason': 'restart', 'message': RESTART_MESSAGE}
    return {'ready': True, 'reason': None, 'message': ''}


def scan(local_ip, timeout=0.6):
    """Samsung TVs on this computer's /24."""
    subnet = '.'.join(local_ip.split('.')[:3])

    def probe(n):
        ip = '%s.%d' % (subnet, n)
        try:
            socket.create_connection((ip, 8001), timeout=timeout).close()
        except (OSError, socket.timeout):
            return None
        return get_info(ip, timeout=2)

    with concurrent.futures.ThreadPoolExecutor(max_workers=48) as ex:
        return [i for i in ex.map(probe, range(1, 255)) if i]

# ======================================================= minimal websocket
class WebSocket(object):
    """Just enough of a websocket client (RFC 6455) for the Samsung remote channel."""

    def __init__(self, host, port, path, secure, timeout=8):
        raw = socket.create_connection((host, port), timeout=timeout)
        if secure:
            # The TV's certificate is self-signed; this connection only ever goes to the TV.
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            raw = ctx.wrap_socket(raw)
        self.sock = raw
        key = base64.b64encode(os.urandom(16)).decode()
        req = ('GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
               'Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n') % (path, host, port, key)
        self.sock.sendall(req.encode())
        head = b''
        while b'\r\n\r\n' not in head:
            chunk = self.sock.recv(1024)
            if not chunk:
                raise OSError('the TV closed the connection')
            head += chunk
        head, self._buf = head.split(b'\r\n\r\n', 1)
        if b' 101 ' not in head.split(b'\r\n', 1)[0]:
            raise OSError('the TV refused the remote connection')
        self.lock = threading.Lock()

    def send(self, obj):
        data = json.dumps(obj).encode('utf-8')
        n = len(data)
        hdr = bytearray([0x81])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126); hdr += struct.pack('>H', n)
        else:
            hdr.append(0x80 | 127); hdr += struct.pack('>Q', n)
        mask = os.urandom(4)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        with self.lock:
            self.sock.sendall(bytes(hdr) + mask + body)

    def _read(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise OSError('closed')
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def recv(self):
        """Next text message, or raises OSError when the connection ends."""
        while True:
            b0, b1 = self._read(2)
            op, n = b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack('>H', self._read(2))[0]
            elif n == 127:
                n = struct.unpack('>Q', self._read(8))[0]
            mask = self._read(4) if b1 & 0x80 else None
            payload = self._read(n)
            if mask:
                payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
            if op == 0x8:
                raise OSError('closed')
            if op == 0x9:
                with self.lock:
                    self.sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + b'\0\0\0\0' + payload)
                continue
            if op in (0x1, 0x2, 0x0):
                return payload.decode('utf-8', 'replace')

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

# ================================================================== remote
class Remote(object):
    """One open remote connection to a TV, kept open between button presses."""

    def __init__(self, store, info):
        self.store = store
        self.info = info
        self.ip = info['ip']
        self.ws = None
        self.state = 'idle'        # idle | waiting | paired | denied | timeout | error
        self.error = ''
        self.waiters = {}          # event name -> [Event, payload]
        self.lock = threading.Lock()

    def connect(self, wait=30):
        """Open the channel. Without a saved token the TV asks "Allow Helm?"; this
        waits up to `wait` seconds for the answer."""
        with self.lock:
            if self.ws and self.state == 'paired':
                return True
            self.state = 'waiting'
            self.error = ''
        token = self.store.token(self.info)
        secure = self.info.get('token_auth', True)
        port = 8002 if secure else 8001
        path = '/api/v2/channels/samsung.remote.control?name=%s' % quote(base64.b64encode(REMOTE_NAME.encode()).decode())
        if token:
            path += '&token=%s' % quote(token)
        try:
            ws = WebSocket(self.ip, port, path, secure, timeout=8)
            ws.sock.settimeout(wait + 5)
        except (OSError, socket.timeout, ssl.SSLError) as e:
            self.state = 'error'
            self.error = "Couldn't reach the TV's remote service. Is the TV on?"
            return False
        try:
            while True:
                msg = json.loads(ws.recv())
                ev = msg.get('event')
                if ev == 'ms.channel.connect':
                    tok = ((msg.get('data') or {}).get('token'))
                    if tok:
                        self.store.save_token(self.info, tok)
                    break
                if ev == 'ms.channel.unauthorized':
                    self.state = 'denied'
                    self.error = 'The TV said no. Choose Allow on the TV when Helm asks, or remove Helm from ' \
                                 "the TV's device list (Settings > General > External Device Manager) and try again."
                    self.store.save_token(self.info, None)
                    ws.close()
                    return False
                if ev == 'ms.channel.timeOut':
                    self.state = 'timeout'
                    self.error = "Nobody answered on the TV. Try again and choose Allow on the TV."
                    ws.close()
                    return False
        except (OSError, socket.timeout, ValueError):
            self.state = 'timeout'
            self.error = "Nobody answered on the TV. Try again and choose Allow on the TV."
            ws.close()
            return False
        ws.sock.settimeout(None)
        with self.lock:
            self.ws = ws
            self.state = 'paired'
        threading.Thread(target=self._reader, args=(ws,), daemon=True).start()
        return True

    def _reader(self, ws):
        try:
            while True:
                msg = json.loads(ws.recv())
                ev = msg.get('event')
                w = self.waiters.get(ev)
                if w:
                    w[1] = msg
                    w[0].set()
        except (OSError, ValueError):
            pass
        with self.lock:
            if self.ws is ws:
                self.ws = None
                if self.state == 'paired':
                    self.state = 'idle'

    def _send(self, obj):
        for attempt in (0, 1):
            ws = self.ws
            if not ws:
                if not self.store.token(self.info) and attempt == 0:
                    raise HelmError("Pair Helm with the TV first.", 'not_paired')
                if not self.connect(wait=10):
                    raise HelmError(self.error or "Couldn't reach the TV.", self.state)
                ws = self.ws
            try:
                ws.send(obj)
                return
            except OSError:
                with self.lock:
                    self.ws = None
                    self.state = 'idle'
        raise HelmError("Lost the connection to the TV. Is it on?")

    def key(self, key, cmd='Click'):
        self._send({'method': 'ms.remote.control', 'params': {
            'Cmd': cmd, 'DataOfCmd': key, 'Option': 'false', 'TypeOfRemote': 'SendRemoteKey'}})

    def text(self, text):
        self._send({'method': 'ms.remote.control', 'params': {
            'Cmd': base64.b64encode(text.encode('utf-8')).decode(), 'DataOfCmd': 'base64',
            'TypeOfRemote': 'SendInputString'}})

    def request(self, event, data=None, timeout=6):
        w = [threading.Event(), None]
        self.waiters[event] = w
        try:
            self._send({'method': 'ms.channel.emit', 'params': {'event': event, 'to': 'host', 'data': data or ''}})
            w[0].wait(timeout)
            return w[1]
        finally:
            self.waiters.pop(event, None)

    def apps(self):
        msg = self.request('ed.installedApp.get')
        if not msg:
            raise HelmError("The TV didn't send its app list.")
        out = []
        for a in ((msg.get('data') or {}).get('data') or []):
            out.append({'id': str(a.get('appId')), 'name': a.get('name') or str(a.get('appId')),
                        'sideloaded': a.get('app_type') == 4})
        return out

    def launch(self, app_id):
        self.request('ed.apps.launch', {'appId': app_id, 'action_type': 'DEEP_LINK'}, timeout=4)

    def close(self):
        ws = self.ws
        self.ws = None
        self.state = 'idle'
        if ws:
            ws.close()

# =========================================================== certificates
class Profile(object):
    """The person's Samsung certificates, kept in data_dir/certs.

    One author certificate (made once, so apps can always be updated) and up
    to two distributor certificates, public and partner, each listing the TVs
    (DUIDs) it covers."""

    def __init__(self, folder, ca_dir):
        self.folder = os.path.join(folder, 'certs')
        self.ca_dir = ca_dir
        os.makedirs(self.folder, exist_ok=True)

    def _path(self, name):
        return os.path.join(self.folder, name)

    def _load(self, prefix):
        try:
            with open(self._path(prefix + '.key.pem'), 'rb') as f:
                key = tc.private_key_from_der(tc.pem_blocks(f.read())[0])
            with open(self._path(prefix + '.chain.pem'), 'rb') as f:
                chain = tc.pem_blocks(f.read())
            return {'key': key, 'chain': chain, 'cert': tc.parse_cert(chain[0])}
        except (OSError, IndexError, ValueError):
            return None

    def _save(self, prefix, key, chain):
        kp = self._path(prefix + '.key.pem')
        with open(kp, 'w') as f:
            f.write(tc.pem('RSA PRIVATE KEY', tc.private_key_der(key)))
        try:
            os.chmod(kp, 0o600)
        except OSError:
            pass
        with open(self._path(prefix + '.chain.pem'), 'w') as f:
            f.write(''.join(tc.pem('CERTIFICATE', c) for c in chain))

    def author(self):
        a = self._load('author')
        if a and a['cert']['not_after'] > time.time() + 86400:
            return a
        return None

    def distributor(self, level):
        d = self._load('distributor-' + level)
        if d and d['cert']['not_after'] > time.time() + 86400:
            return d
        return None

    def covers(self, duid, level):
        d = self.distributor(level)
        return bool(self.author() and d and duid in d['cert']['duids'])

    def summary(self):
        a = self.author()
        out = {'has_author': bool(a), 'tvs': {}}
        for level in ('public', 'partner'):
            d = self.distributor(level)
            if d:
                out['tvs'][level] = d['cert']['duids']
                out['expires'] = min(out.get('expires', 1e18), d['cert']['not_after'])
        try:
            with open(self._path('account.json')) as f:
                out['email'] = json.load(f).get('email')
        except (OSError, ValueError):
            pass
        return out

    # -- talking to Samsung
    def _post(self, path, fields, file_field, file_name, file_bytes):
        boundary = '----helm' + secrets.token_hex(12)
        body = io.BytesIO()
        for k, v in fields:
            body.write(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (boundary, k, v)).encode())
        body.write(('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\n'
                    'Content-Type: application/octet-stream\r\n\r\n' % (boundary, file_field, file_name)).encode())
        body.write(file_bytes)
        body.write(('\r\n--%s--\r\n' % boundary).encode())
        req = urllib.request.Request(CERT_URL + path, data=body.getvalue(), method='POST',
                                     headers={'Content-Type': 'multipart/form-data; boundary=' + boundary,
                                              'User-Agent': 'Helm'})
        try:
            with urllib.request.urlopen(req, timeout=45) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            detail = e.read(2000).decode('utf-8', 'replace')
            if e.code in (401, 403):
                raise HelmError("Samsung's sign-in expired. Sign in to Samsung again.", 'signin_expired')
            m = re.search(r'"(?:errorMessage|message|error_description)"\s*:\s*"([^"]+)"', detail)
            raise HelmError("Samsung's certificate service said no: %s" % (m.group(1) if m else 'error %d' % e.code))
        except (urllib.error.URLError, OSError, socket.timeout):
            raise HelmError("Couldn't reach Samsung's certificate service. Check the internet connection.")

    def _chain_for(self, leaf_der, extra=()):
        leaf = tc.parse_cert(leaf_der)
        cas = tc.load_ca_folder(self.ca_dir) + [tc.parse_cert(d) for d in extra]
        ca = tc.find_issuer(leaf, cas)
        if not ca:
            raise HelmError("Samsung sent a certificate Helm can't match to Samsung's authority. Update Helm and try again.")
        return [leaf_der, ca['der']]

    def create(self, auth, duid, level, progress=lambda s: None):
        """Make (or extend) the certificates so `duid` is covered at `level`."""
        email = (auth.get('inputEmailID') or '').strip()
        if not email:
            raise HelmError("Your Samsung account doesn't have an email address, which Samsung needs for "
                            "certificates. Add one at account.samsung.com, then sign in again.", 'no_email')
        common = [('access_token', auth['access_token']), ('user_id', auth['userId']), ('platform', 'VD')]
        author = self.author()
        if not author:
            progress('Creating your app-signing certificate')
            key = tc.new_key()
            resp = self._post('/apis/v3/authors', common, 'csr', 'author.csr',
                              tc.pem('CERTIFICATE REQUEST', tc.author_csr(key, 'Helm')).encode())
            blocks = tc.pem_blocks(resp)
            if not blocks:
                raise HelmError("Samsung didn't send back a certificate.")
            self._save('author', key, self._chain_for(blocks[0], blocks[1:]))
        old = self.distributor(level)
        duids = [duid] + [d for d in (old['cert']['duids'] if old else []) if d != duid]
        duids = duids[:50]
        progress('Adding this TV to your certificate')
        key = tc.new_key()
        resp = self._post('/apis/v3/distributors', common + [('privilege_level', level), ('developer_type', 'Individual')],
                          'csr', 'distributor.csr',
                          tc.pem('CERTIFICATE REQUEST', tc.distributor_csr(key, email, duids)).encode())
        blocks = tc.pem_blocks(resp)
        if not blocks:
            raise HelmError("Samsung didn't send back a certificate.")
        chain = self._chain_for(blocks[0], blocks[1:])
        if duid not in tc.parse_cert(chain[0])['duids']:
            raise HelmError("Samsung's certificate didn't include this TV.")
        self._save('distributor-' + level, key, chain)
        with open(self._path('account.json'), 'w') as f:
            json.dump({'email': email}, f)

    def signing(self, level):
        a, d = self.author(), self.distributor(level)
        return {'key': a['key'], 'chain': a['chain']}, {'key': d['key'], 'chain': d['chain']}

    def reset(self):
        for f in os.listdir(self.folder):
            try:
                os.remove(self._path(f))
            except OSError:
                pass


class SignIn(object):
    """Samsung account sign-in. Samsung's page sends the result to a small
    listener on this computer (http://localhost:4794/signin/callback)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.state = 'idle'     # idle | waiting | done | error
        self.auth = None
        self.when = 0
        self.error = ''
        self.server = None

    def url(self):
        redirect = 'http://localhost:%d%s' % (CALLBACK_PORT, CALLBACK_PATH)
        return '%s?locale=&clientId=%s&redirect_uri=%s&state=%s&tokenType=TOKEN' % (
            SIGNIN_URL, CLIENT_ID, quote(redirect, safe=''), SIGNIN_STATE)

    def fresh_auth(self):
        # Samsung's access tokens last about an hour; don't trust them much longer.
        if self.auth and time.time() - self.when < 50 * 60:
            return self.auth
        return None

    def start(self):
        with self.lock:
            self.state = 'waiting'
            self.error = ''
            if self.server:
                return self.url()
            owner = self

            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def _page(self, code, title, text):
                    body = ('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                            '<title>Helm</title><body style="font-family:-apple-system,Segoe UI,sans-serif;background:#0A0B0F;'
                            'color:#EDEFF3;display:flex;align-items:center;justify-content:center;height:90vh">'
                            '<div style="text-align:center;max-width:420px"><h2>%s</h2><p style="color:#9AA1AE">%s</p></div>'
                            % (title, text)).encode()
                    self.send_response(code)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_POST(self):
                    if self.path.split('?')[0] != CALLBACK_PATH:
                        return self._page(404, 'Not found', '')
                    n = int(self.headers.get('Content-Length') or 0)
                    form = parse_qs(self.rfile.read(min(n, 200000)).decode('utf-8', 'replace'))
                    if (form.get('state') or [''])[0] != SIGNIN_STATE:
                        return self._page(400, 'Sign-in failed', 'That reply did not come from this sign-in.')
                    try:
                        auth = json.loads((form.get('code') or [''])[0])
                        assert auth.get('access_token') and auth.get('userId')
                    except (ValueError, AssertionError, AttributeError):
                        with owner.lock:
                            owner.state, owner.error = 'error', "Samsung's sign-in reply was incomplete. Try again."
                        return self._page(400, 'Sign-in failed', 'Go back to Helm and try again.')
                    with owner.lock:
                        owner.auth, owner.when, owner.state = auth, time.time(), 'done'
                    # The listener stays up (it closes itself after 15 minutes), so
                    # signing in again right away reuses it instead of racing a restart.
                    self._page(200, "You're signed in", 'You can close this tab and go back to Helm.')

                do_GET = lambda self: self._page(200, 'Helm', 'Waiting for Samsung sign-in...')

            try:
                self.server = http.server.HTTPServer(('127.0.0.1', CALLBACK_PORT), Handler)
            except OSError:
                self.state = 'error'
                self.error = ('Another app is using port %d (Tizen Studio or another installer?). Close it and '
                              'try again.' % CALLBACK_PORT)
                raise HelmError(self.error)
            threading.Thread(target=self.server.serve_forever, daemon=True).start()
            t = threading.Timer(15 * 60, self.stop)
            t.daemon = True
            t.start()
        return self.url()

    def stop(self):
        with self.lock:
            srv, self.server = self.server, None
            if self.state == 'waiting':
                self.state = 'idle'
        if srv:
            time.sleep(0.5)
            srv.shutdown()
            srv.server_close()

# ============================================================== packages
def read_package(wgt):
    """Facts about a .wgt from its config.xml."""
    try:
        z = zipfile.ZipFile(io.BytesIO(wgt))
        cfg = z.read('config.xml').decode('utf-8', 'replace')
    except (zipfile.BadZipFile, KeyError):
        if wgt[:4] == b'PK\x03\x04':
            try:
                z = zipfile.ZipFile(io.BytesIO(wgt))
                if 'tizen-manifest.xml' in z.namelist():
                    raise HelmError("That's a native Tizen app (.tpk). Helm installs web apps (.wgt) for now.")
            except zipfile.BadZipFile:
                pass
        if wgt.lstrip()[:1] == b'<':
            raise HelmError('The download link gave back a web page instead of the app. The link has probably changed.')
        raise HelmError("That file isn't a Samsung TV app (.wgt).")
    cfg_nc = re.sub(r'<!--.*?-->', '', cfg, flags=re.S)
    m = re.search(r'<tizen:application\b([^>]*)>', cfg_nc)
    if not m:
        raise HelmError("That app is missing its Samsung TV settings (no tizen:application).")
    attrs = dict(re.findall(r'([\w:-]+)\s*=\s*"([^"]*)"', m.group(1)))
    title = re.search(r'<name[^>]*>([^<]*)</name>', cfg_nc)
    version = re.search(r'<widget\b[^>]*\bversion\s*=\s*"([^"]*)"', cfg_nc)
    privs = re.findall(r'<tizen:privilege\b[^>]*\bname\s*=\s*"([^"]+)"', cfg_nc)
    partner = (any(p in PARTNER_PRIVILEGES or p.endswith('.partner') for p in privs) or
               bool(re.search(r'\b(on-boot|auto-restart)\s*=\s*"\s*true\s*"', cfg_nc)))
    pkg = attrs.get('package', '')
    if not re.match(r'^[A-Za-z0-9]{10}$', pkg):
        raise HelmError("That app's package id (%s) isn't valid for a Samsung TV." % (pkg or 'missing'))
    return {
        'package': pkg, 'app_id': attrs.get('id') or pkg,
        'title': (title.group(1).strip() if title else '') or attrs.get('id') or pkg,
        'version': version.group(1) if version else '',
        'required': attrs.get('required_version') or '2.3',
        'partner': partner,
    }


def parse_applist(text):
    """Sideloaded apps from `0 vd_applist` output."""
    apps = []
    text = text.replace('\r', '')
    for block in re.split(r'-{3,}\s*(?=app_title)', text):
        t = re.search(r'app_title\s*=\s*([^\n]*)', block)
        i = re.search(r'app_tizen_id\s*=\s*([A-Za-z0-9._-]+?)(?=-{3,}|\s|$)', block)
        if t and i:
            v = re.search(r'app_version\s*=\s*([^\n-]*)', block)
            apps.append({'title': t.group(1).strip(), 'app_id': i.group(1),
                         'package': i.group(1).split('.')[0], 'version': (v.group(1).strip() if v else '')})
    return apps


def classify_install(out):
    """(ok, friendly message, kind) from vd_appinstall output."""
    if 'install completed' in out and 'install failed[' not in out:
        return True, '', None
    reason = re.search(r'reason:\s*([^\n]+)', out)
    reason = reason.group(1).strip() if reason else ''
    if '118012' in out or 'same id and different certificate' in out:
        return False, ('A copy of this app signed by someone else is already on the TV. Remove it and '
                       'install again.'), 'other_copy'
    if '118, -12' in out or '118011' in out or '118, -11' in out:
        if re.search(r'device|duid', reason, re.I):
            return False, "The TV isn't on your Samsung certificate yet.", 'not_covered'
        if re.search(r'expired', reason, re.I):
            return False, 'Your Samsung certificate has expired. Sign in to Samsung again to renew it.', 'expired'
        return False, ("The TV didn't accept the app's signature%s." % ((' (' + reason + ')') if reason else '')), 'cert'
    if '118, -4' in out:
        return False, ('The TV refused this app. It may need a newer Samsung TV, or a partner-level '
                       'certificate.'), 'refused'
    if '118, -19' in out or '118019' in out:
        return False, 'The app file is damaged or not a valid Samsung TV app.', 'damaged'
    if '118, -22' in out or '118022' in out:
        return False, "The TV won't install an app with this id. Remove any older copy and try again.", 'blocked'
    if re.search(r'not enough|no space|insufficient', out, re.I):
        return False, "The TV doesn't have enough free space.", 'space'
    if 'install failed[' in out:
        code = re.search(r'install failed\[([^\]]+)\]', out).group(1)
        return False, 'The TV refused the install (error %s)%s.' % (code, (': ' + reason) if reason else ''), 'failed'
    return False, "The install didn't finish. Check the TV and try again.", 'unknown'

# ========================================================= the blueprint
def make_blueprint(local_ip, data_dir, ca_dir, send_magic_packet):
    """local_ip(): this computer's LAN address. data_dir: where tokens and
    certificates live. ca_dir: Samsung's CA certificates (bundled)."""
    bp = Blueprint('samsung', __name__)
    ca_dir = os.environ.get('HELM_SAMSUNG_CA_DIR') or ca_dir
    os.makedirs(data_dir, exist_ok=True)
    profile = Profile(data_dir, ca_dir)
    signin = SignIn()
    remotes = {}
    jobs = {}
    release_cache = {}

    class Store(object):
        path = os.path.join(data_dir, 'tvs.json')
        lock = threading.Lock()

        def _all(self):
            try:
                with open(self.path) as f:
                    return json.load(f)
            except (OSError, ValueError):
                return {}

        def token(self, info):
            return (self._all().get(info['id']) or {}).get('token')

        def save_token(self, info, token):
            with self.lock:
                d = self._all()
                e = d.setdefault(info['id'], {})
                e.update({'ip': info['ip'], 'name': info.get('name')})
                if token:
                    e['token'] = token
                else:
                    e.pop('token', None)
                with open(self.path, 'w') as f:
                    json.dump(d, f)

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
            raise HelmError("Couldn't reach a Samsung TV at %s. Is it on and on the same Wi-Fi?" % ip, 'unreachable')
        return info

    def remote_for(info):
        r = remotes.get(info['ip'])
        if not r or r.info['id'] != info['id']:
            if r:
                r.close()
            r = remotes[info['ip']] = Remote(store, info)
        r.info = info
        return r

    def remote_cached(ip):
        r = remotes.get(ip)
        if r:
            return r
        return remote_for(info_or_error(ip))

    def handle(fn):
        def wrapper(*a, **k):
            try:
                return fn(*a, **k)
            except HelmError as e:
                return err(str(e), 400, kind=e.kind, **e.extra)
            except SdbError as e:
                return err(str(e), 400, kind='sdb')
        wrapper.__name__ = fn.__name__
        return wrapper

    # ---------------------------------------------------------- info/scan
    @bp.route('/samsung/info', methods=['GET'])
    @handle
    def info_route():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        info = get_info(ip, timeout=float(request.args.get('timeout') or 3))
        if not info:
            return jsonify({'success': True, 'samsung': False})
        here = local_ip()
        out = dict(info, samsung=True, success=True, computer_ip=here,
                   paired=bool(store.token(info)), install=readiness(info, here),
                   certificate=profile.summary())
        return jsonify(out)

    @bp.route('/samsung/hello', methods=['GET'])
    def hello_route():
        return jsonify({'success': True, 'computer_ip': local_ip()})

    @bp.route('/samsung/scan', methods=['GET'])
    @handle
    def scan_route():
        return jsonify({'success': True, 'tvs': scan(local_ip())})

    @bp.route('/samsung/wake', methods=['POST'])
    @handle
    def wake_route():
        b = body()
        mac = str(b.get('mac') or '')
        ip = ip_arg()
        if not re.match(r'^([0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}$', mac):
            return err("Helm doesn't know this TV's network address yet. Turn it on once with its own remote.")
        send_magic_packet(mac.replace('-', ':'), ip)
        return jsonify({'success': True})

    # ------------------------------------------------------------- remote
    @bp.route('/samsung/remote/pair', methods=['POST'])
    @handle
    def pair_route():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        r = remote_for(info_or_error(ip))
        if r.state == 'paired' and r.ws:
            return jsonify({'success': True, 'state': 'paired'})
        if r.state != 'waiting':
            threading.Thread(target=r.connect, daemon=True).start()
            time.sleep(0.8)
        return jsonify({'success': True, 'state': r.state, 'error': r.error})

    @bp.route('/samsung/remote/status', methods=['GET'])
    @handle
    def remote_status():
        ip = ip_arg()
        r = remotes.get(ip) if ip else None
        if not r:
            return jsonify({'success': True, 'state': 'idle'})
        return jsonify({'success': True, 'state': r.state, 'error': r.error,
                        'paired': bool(store.token(r.info))})

    @bp.route('/samsung/remote/key', methods=['POST'])
    @handle
    def key_route():
        ip = ip_arg()
        key = str(body().get('key') or '')
        if not ip or key not in KEYS:
            return err('unknown key')
        cmd = body().get('cmd') if body().get('cmd') in ('Click', 'Press', 'Release') else 'Click'
        remote_cached(ip).key(KEYS[key], cmd)
        return jsonify({'success': True})

    @bp.route('/samsung/remote/text', methods=['POST'])
    @handle
    def text_route():
        ip = ip_arg()
        text = str(body().get('text') or '')
        if not ip or not text or len(text) > 2000:
            return err('nothing to type')
        remote_cached(ip).text(text)
        return jsonify({'success': True})

    @bp.route('/samsung/remote/apps', methods=['GET'])
    @handle
    def apps_route():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        return jsonify({'success': True, 'apps': remote_cached(ip).apps()})

    @bp.route('/samsung/remote/launch', methods=['POST'])
    @handle
    def launch_route():
        ip = ip_arg()
        app_id = str(body().get('app') or '')
        if not ip or not APP_ID_RE.match(app_id):
            return err('invalid app')
        remote_cached(ip).launch(app_id)
        return jsonify({'success': True})

    # ------------------------------------------------------- certificates
    @bp.route('/samsung/signin/start', methods=['POST'])
    @handle
    def signin_start():
        url = signin.start()
        if body().get('open_here'):
            webbrowser.open(url)
        return jsonify({'success': True, 'url': url})

    @bp.route('/samsung/signin/status', methods=['GET'])
    @handle
    def signin_status():
        return jsonify({'success': True, 'state': signin.state, 'error': signin.error,
                        'signed_in': bool(signin.fresh_auth()),
                        'email': (signin.fresh_auth() or {}).get('inputEmailID')})

    @bp.route('/samsung/certificate', methods=['GET'])
    @handle
    def cert_status():
        return jsonify(dict(profile.summary(), success=True))

    @bp.route('/samsung/certificate/reset', methods=['POST'])
    @handle
    def cert_reset():
        profile.reset()
        return jsonify({'success': True})

    # --------------------------------------------------------------- apps
    def latest_asset(entry, tizen):
        repo = entry['repo']
        cached = release_cache.get(repo)
        if not cached or time.time() - cached[0] > 3600:
            req = urllib.request.Request('https://api.github.com/repos/%s/releases/latest' % repo,
                                         headers={'User-Agent': 'Helm', 'Accept': 'application/vnd.github+json'})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    rel = json.loads(r.read().decode('utf-8'))
            except (urllib.error.URLError, OSError, ValueError, socket.timeout):
                raise HelmError("Couldn't check for the latest %s. Check the internet connection." % entry['name'])
            cached = release_cache[repo] = (time.time(), rel)
        rel = cached[1]
        pattern = entry['asset']
        if entry.get('asset_old') and tizen and version_tuple(tizen) < version_tuple(entry['old_below']):
            pattern = entry['asset_old']
        for a in rel.get('assets') or []:
            if re.match(pattern, a.get('name', '')):
                return {'url': a['browser_download_url'], 'name': a['name'], 'version': rel.get('tag_name', '')}
        raise HelmError("The latest %s release doesn't have a Samsung TV file Helm recognizes." % entry['name'])

    @bp.route('/samsung/catalog', methods=['GET'])
    @handle
    def catalog_route():
        ip = ip_arg()
        installed = []
        tizen = None
        if ip:
            try:
                with sdb_session(ip, timeout=6) as s:
                    installed = parse_applist(s.shell('0 vd_applist', timeout=20))
                    tizen = s.capability().get('platform_version')
            except SdbError:
                installed = None
        ids = {a['app_id'] for a in (installed or [])}
        apps = []
        for e in CATALOG:
            apps.append({'id': e['id'], 'name': e['name'], 'desc': e['desc'], 'category': e['category'],
                         'installed': bool(e.get('app_id') and e['app_id'] in ids) or
                                      (e['id'] == 'tizenbrew' and any('tizenbrew' in a['title'].lower() for a in installed or [])),
                         'app_id': e.get('app_id'), 'source': 'github.com/' + e['repo']})
        return jsonify({'success': True, 'apps': apps, 'installed': installed, 'tizen': tizen,
                        'modules': TIZENBREW_MODULES})

    def run_install(job, ip, source, replace):
        def step(text, pct=None):
            job['step'] = text
            if pct is not None:
                job['percent'] = pct
        try:
            info = info_or_error(ip)
            ready = readiness(info, local_ip(), probe=False)
            if not ready['ready']:
                raise HelmError(ready['message'], 'not_ready', reason=ready['reason'])

            step('Checking the TV', 3)
            try:
                with sdb_session(ip) as s:
                    caps = s.capability()
                    duid = s.duid()
            except SdbError as e:
                if e.kind == 'refused':
                    raise HelmError(RESTART_MESSAGE, 'not_ready', reason='restart')
                raise
            tizen = caps.get('platform_version') or ''
            tool = caps.get('sdk_toolpath') or '/home/owner/share/tmp/sdk_tools'
            job['tizen'] = tizen

            # The app file
            if source.get('catalog'):
                entry = next((e for e in CATALOG if e['id'] == source['catalog']), None)
                if not entry:
                    raise HelmError('Unknown app.')
                step('Finding the latest %s' % entry['name'], 6)
                asset = latest_asset(entry, tizen)
                step('Downloading %s' % entry['name'], 8)
                wgt = download(asset['url'], lambda p: step('Downloading %s' % entry['name'], 8 + int(p * 22)))
            else:
                entry = None
                wgt = source['data']
            pkg = read_package(wgt)
            if entry:
                pkg['title'] = entry['name']  # "TizenBrew", not its manifest's "TizenBrewNextGeneration"
            job.update({'title': pkg['title'], 'app_id': pkg['app_id']})
            if entry and entry.get('partner'):
                pkg['partner'] = True
            if tizen and version_tuple(pkg['required']) > version_tuple(tizen):
                raise HelmError('%s needs a newer Samsung TV (Tizen %s or later). This TV has Tizen %s.' % (
                    pkg['title'], pkg['required'], tizen), 'too_old')

            # Certificates
            level = 'partner' if pkg['partner'] else 'public'
            if not profile.covers(duid, level):
                auth = signin.fresh_auth()
                if not auth:
                    job.update(state='needs_signin', step='Sign in to Samsung to make a certificate for this TV',
                               level=level)
                    return
                step('Getting a certificate for this TV from Samsung', 32)
                try:
                    profile.create(auth, duid, level, lambda t: step(t))
                except HelmError as e:
                    if e.kind == 'signin_expired':
                        signin.auth = None
                        job.update(state='needs_signin', step=str(e), level=level)
                        return
                    raise

            step('Signing %s for this TV' % pkg['title'], 40)
            author, dist = profile.signing(level)
            signed = tc.sign_wgt(wgt, author, dist)

            with sdb_session(ip, timeout=30) as s:
                if replace:
                    step('Removing the old copy', 45)
                    s.shell('0 vd_appuninstall %s' % pkg['app_id'], timeout=60)
                name = '%s.wgt' % pkg['package']
                last_err = None
                for remote_path in ('%s/tmp/%s' % (tool, name), '%s/%s' % (tool, name)):
                    try:
                        s.push(signed, remote_path,
                               progress=lambda a, t: step('Copying to the TV', 48 + int(a * 20 / max(t, 1))))
                        break
                    except SdbError as e:
                        last_err = e
                else:
                    raise last_err

                step('Installing on the TV', 70)
                log = []

                def on_data(text):
                    log.append(text)
                    for m in re.finditer(r'installing\[(\d{1,3})\]', text):
                        step('Installing on the TV', 70 + int(int(m.group(1)) * 0.27))
                out = s.shell('0 vd_appinstall %s %s' % (pkg['package'], remote_path), on_data=on_data, timeout=300)
                job['log'] = out[-4000:]
                ok, msg, kind = classify_install(out)
                if not ok:
                    raise HelmError(msg, kind)
                step('Checking it installed', 98)
                apps = parse_applist(s.shell('0 vd_applist', timeout=30))
            if not any(a['app_id'] == pkg['app_id'] for a in apps):
                raise HelmError("The TV said it installed %s, but it isn't in the TV's app list." % pkg['title'])
            job.update(state='done', percent=100, step='Installed', after=(entry or {}).get('after'))
        except HelmError as e:
            job.update(state='error', error=str(e), kind=e.kind, **e.extra)
        except SdbError as e:
            job.update(state='error', error=str(e), kind='sdb')
        except Exception as e:  # keep the job from hanging on anything unexpected
            job.update(state='error', error='Something went wrong: %s' % e, kind='bug')

    def download(url, progress):
        if not url.startswith('https://'):
            raise HelmError('Only secure (https) downloads are allowed.')
        req = urllib.request.Request(url, headers={'User-Agent': 'Helm'})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                total = int(r.headers.get('Content-Length') or 0)
                buf = io.BytesIO()
                while True:
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    buf.write(chunk)
                    if buf.tell() > 400 * 1024 * 1024:
                        raise HelmError('That download is too big to be a TV app.')
                    if total:
                        progress(min(1.0, buf.tell() / float(total)))
                return buf.getvalue()
        except (urllib.error.URLError, OSError, socket.timeout):
            raise HelmError("The download didn't work. Check the internet connection and try again.")

    @bp.route('/samsung/install', methods=['POST'])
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
                data = base64.b64decode(str(b['data']))
            except ValueError:
                return err("That file didn't come through.")
            if len(data) > 400 * 1024 * 1024:
                return err('That file is too big to be a TV app.')
            source = {'data': data}
        else:
            return err('Choose an app to install.')
        for j in jobs.values():
            if j['ip'] == ip and j['state'] == 'running':
                return err('Helm is already installing something on this TV.')
        jid = uuid.uuid4().hex[:12]
        job = jobs[jid] = {'id': jid, 'ip': ip, 'state': 'running', 'step': 'Starting', 'percent': 0,
                           'title': b.get('name') or '', 'started': time.time()}
        threading.Thread(target=run_install, args=(job, ip, source, bool(b.get('replace'))), daemon=True).start()
        # Keep the job list short.
        for k in sorted(jobs, key=lambda k: jobs[k]['started'])[:-20]:
            jobs.pop(k, None)
        return jsonify({'success': True, 'job': jid})

    @bp.route('/samsung/job', methods=['GET'])
    @handle
    def job_route():
        j = jobs.get(str(request.args.get('id') or ''))
        if not j:
            return err('unknown job', 404)
        return jsonify(dict(j, success=True))

    @bp.route('/samsung/uninstall', methods=['POST'])
    @handle
    def uninstall_route():
        ip = ip_arg()
        app_id = str(body().get('app') or '')
        if not ip or not re.match(r'^[A-Za-z0-9]{10}\.[A-Za-z0-9_-]+$', app_id):
            return err('invalid app')
        with sdb_session(ip) as s:
            out = s.shell('0 vd_appuninstall %s' % app_id, timeout=90)
        if 'uninstall completed' not in out:
            return err("The TV didn't remove it%s." % (
                ' (it may already be gone)' if 'failed[132]' in out else ''))
        return jsonify({'success': True})

    @bp.route('/samsung/open', methods=['POST'])
    @handle
    def open_route():
        """Open a sideloaded app over sdb (works without pairing the remote)."""
        ip = ip_arg()
        app_id = str(body().get('app') or '')
        if not ip or not re.match(r'^[A-Za-z0-9]{10}\.[A-Za-z0-9_-]+$', app_id):
            return err('invalid app')
        with sdb_session(ip) as s:
            out = s.shell('0 was_execute %s' % app_id, timeout=30).strip()
        if not re.search(r'\blaunched\b', out, re.I):
            return err("The TV didn't open it%s." % ((': ' + out[:120]) if out else ''))
        return jsonify({'success': True})

    return bp
