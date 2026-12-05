"""
lg.py - Helm for LG TVs (webOS).

LG TVs don't run Android, so Helm's adb tools don't apply. This module gives
them their own version of Helm:

  * finding LG TVs (SSDP, the same way LG's phone app does) and reading their
    name, model and webOS version;
  * the LG remote: buttons, typing, the TV's apps (the TV's "second screen"
    websocket on 3001/3000; the TV asks to allow Helm once, then remembers);
  * installing homebrew apps (.ipk) in Developer Mode, the way LG's own
    developer tools do: SSH to the TV on port 9922 as "prisoner" with the key
    the TV hands out on port 9991, copy the app over and ask the TV's app
    installer (luna://com.webos.appInstallService/dev/install) to install it;
  * keeping Developer Mode on: it switches itself off (and deletes the
    homebrew apps) when its timer runs out, so Helm shows the time left and
    extends it, like webOS Dev Manager does.

The app list comes from the webOS Homebrew repository (repo.webosbrew.org).

Flask blueprint, used by the Mac and Windows servers:
    make_blueprint(local_ip, data_dir, send_magic_packet)
"""
import base64
import hashlib
import io
import json
import os
import re
import socket
import ssl
import struct
import tarfile
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import quote, urljoin, urlparse

from flask import Blueprint, Response, jsonify, request

from samsung import WebSocket
from tvcommon import (HelmError, IP_RE, Jobs, download, http_get, port_open, satisfies, ssdp_search,
                      step_fn, version_tuple)

try:  # SSH is only needed for Developer Mode installs. Keep paramiko 3.x:
    import paramiko  # 4.0 dropped the SHA-1 RSA signatures older LG TVs need.
    import logging
    logging.getLogger('paramiko').setLevel(logging.CRITICAL)  # failed attempts are expected; Helm explains them
except ImportError:  # pragma: no cover
    paramiko = None

# ------------------------------------------------------------ configuration
REPO_URL = os.environ.get('HELM_LG_REPO_URL', 'https://repo.webosbrew.org/api').rstrip('/')
DEVMODE_URL = os.environ.get('HELM_LG_DEVMODE_URL', 'https://developer.lge.com/secure').rstrip('/')
SSDP_ST = 'urn:lge-com:service:webos-second-screen:1'
DEV_PORT = 9922
KEY_PORT = 9991
DEVMODE_APP = 'com.palmdts.devmode'
TEMP_DIR = '/media/developer/temp'
LUNA = '/usr/bin/luna-send-pub'
APP_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{1,120}$')
KEEP_ON_BELOW_HOURS = 24 * 30      # extend Developer Mode when less than this is left

# Remote buttons Helm's UI sends -> LG pointer-socket button names.
BUTTONS = {
    'up': 'UP', 'down': 'DOWN', 'left': 'LEFT', 'right': 'RIGHT', 'ok': 'ENTER', 'back': 'BACK',
    'home': 'HOME', 'menu': 'MENU', 'info': 'INFO', 'exit': 'EXIT', 'mute': 'MUTE',
    'vol_up': 'VOLUMEUP', 'vol_down': 'VOLUMEDOWN', 'ch_up': 'CHANNELUP', 'ch_down': 'CHANNELDOWN',
    'play': 'PLAY', 'pause': 'PAUSE', 'stop': 'STOP', 'rewind': 'REWIND', 'ffwd': 'FASTFORWARD',
    'guide': 'GUIDE', 'red': 'RED', 'green': 'GREEN', 'yellow': 'YELLOW', 'blue': 'BLUE',
    '0': '0', '1': '1', '2': '2', '3': '3', '4': '4', '5': '5', '6': '6', '7': '7', '8': '8', '9': '9',
}
# Keys that are SSAP calls rather than buttons.
CALLS = {
    'power': ('ssap://system/turnOff', None),
    'del': ('ssap://com.webos.service.ime/deleteCharacters', {'count': 1}),
    'enter': ('ssap://com.webos.service.ime/sendEnterKey', None),
    'input': ('ssap://system.launcher/launch', {'id': 'com.webos.app.homeconnect'}),
}
KEYS = set(BUTTONS) | set(CALLS) | {'play_pause'}

# Homebrew Helm features first, with its own one-line descriptions. Anything
# else in the repository shows under "More homebrew".
FEATURED = [
    ('org.webosbrew.hbchannel', 'Homebrew', 'The homebrew app store, on the TV. Browse and update apps with the LG remote.'),
    ('youtube.leanback.v4', 'Video', 'YouTube with no ads and SponsorBlock. Remove the official YouTube app first.'),
    ('org.jellyfin.webos', 'Video', 'Watch your own movies and shows from a Jellyfin server.'),
    ('org.moonfin.webos', 'Video', 'A modern Jellyfin player with a TV-first design.'),
    ('org.xbmc.kodi', 'Video', 'Kodi media center, with add-ons.'),
    ('com.limelight.webos', 'Games', 'Stream games from your PC (Moonlight).'),
    ('com.retroarch.webos', 'Games', 'Retro game emulators.'),
    ('com.tbsniller.smarttwitchwebostv', 'Video', 'Twitch, with chat and no ads.'),
    ('com.immich.webos', 'Photos', 'Your Immich photo library on the TV.'),
    ('com.crunchyroll.stream.app', 'Video', 'Crunchyroll for older LG TVs.'),
]
FEATURED_IDS = [f[0] for f in FEATURED]

# Used when the repository can't be reached (titles and manifests only).
FALLBACK = [
    {'id': 'org.webosbrew.hbchannel', 'iconUri': 'https://raw.githubusercontent.com/webosbrew/webos-homebrew-channel/main/assets/icon160.png',
     'title': 'Homebrew Channel',
     'manifestUrl': 'https://github.com/webosbrew/webos-homebrew-channel/releases/latest/download/org.webosbrew.hbchannel.manifest.json'},
    {'id': 'youtube.leanback.v4', 'iconUri': 'https://raw.githubusercontent.com/webosbrew/youtube-webos/main/assets/largeIcon.png',
     'title': 'YouTube AdFree',
     'manifestUrl': 'https://github.com/webosbrew/youtube-webos/releases/latest/download/youtube.leanback.v4.manifest.json'},
    {'id': 'org.jellyfin.webos', 'iconUri': 'https://raw.githubusercontent.com/jellyfin/jellyfin-webos/master/frontend/assets/icon-130.png',
     'title': 'Jellyfin', 'requirements': {'webosRelease': '>=5.0'},
     'manifestUrl': 'https://github.com/jellyfin/jellyfin-webos/releases/latest/download/org.jellyfin.webos.manifest.json'},
    {'id': 'org.moonfin.webos', 'iconUri': 'https://raw.githubusercontent.com/Moonfin-Client/Smart-TV/main/packages/build-webos/webos-meta/icon-130.png',
     'title': 'Moonfin', 'requirements': {'webosRelease': '>=5.0'},
     'manifestUrl': 'https://github.com/Moonfin-Client/Smart-TV/releases/latest/download/org.moonfin.webos.manifest.json'},
    {'id': 'com.limelight.webos', 'iconUri': 'https://raw.githubusercontent.com/mariotaku/moonlight-tv/main/deploy/webos/icon_large.png',
     'title': 'Moonlight',
     'manifestUrl': 'https://github.com/mariotaku/moonlight-tv/releases/latest/download/com.limelight.webos.manifest.json'},
    {'id': 'com.retroarch.webos', 'iconUri': 'https://raw.githubusercontent.com/webosbrew/RetroArch/af7c3ec095965880b2bfc118714dad904854958b/webos/icon160.png',
     'title': 'RetroArch',
     'manifestUrl': 'https://github.com/webosbrew/RetroArch/releases/latest/download/com.retroarch.webos.manifest.json'},
    {'id': 'com.immich.webos', 'iconUri': 'https://raw.githubusercontent.com/aneeshtigga/immich-webos/main/src/assets/logo-sm.png',
     'title': 'Immich', 'requirements': {'webosRelease': '>=5.0'},
     'manifestUrl': 'https://github.com/aneeshtigga/immich-webos/releases/latest/download/com.immich.webos.manifest.json'},
]

# The TV's "second screen" registration: the permissions LG's own remote app asks for.
REGISTER = {
    'forcePairing': False, 'pairingType': 'PROMPT',
    'manifest': {
        'manifestVersion': 1, 'appVersion': '1.1',
        'signed': {
            'created': '20140509', 'appId': 'com.lge.test', 'vendorId': 'com.lge',
            'localizedAppNames': {'': 'LG Remote App', 'ko-KR': u'리모컨 앱',
                                  'zxx-XX': u'ЛГ Rэmotэ AПП'},
            'localizedVendorNames': {'': 'LG Electronics'},
            'permissions': ['TEST_SECURE', 'CONTROL_INPUT_TEXT', 'CONTROL_MOUSE_AND_KEYBOARD',
                            'READ_INSTALLED_APPS', 'READ_LGE_SDX', 'READ_NOTIFICATIONS', 'SEARCH',
                            'WRITE_SETTINGS', 'WRITE_NOTIFICATION_ALERT', 'CONTROL_POWER',
                            'READ_CURRENT_CHANNEL', 'READ_RUNNING_APPS', 'READ_UPDATE_INFO',
                            'UPDATE_FROM_REMOTE_APP', 'READ_LGE_TV_INPUT_EVENTS', 'READ_TV_CURRENT_TIME'],
            'serial': '2f930e2d2cfe083771f68e4fe7bb07',
        },
        'permissions': ['LAUNCH', 'LAUNCH_WEBAPP', 'APP_TO_APP', 'CLOSE', 'TEST_OPEN', 'TEST_PROTECTED',
                        'CONTROL_AUDIO', 'CONTROL_DISPLAY', 'CONTROL_INPUT_JOYSTICK',
                        'CONTROL_INPUT_MEDIA_RECORDING', 'CONTROL_INPUT_MEDIA_PLAYBACK', 'CONTROL_INPUT_TV',
                        'CONTROL_POWER', 'READ_APP_STATUS', 'READ_CURRENT_CHANNEL', 'READ_INPUT_DEVICE_LIST',
                        'READ_NETWORK_STATE', 'READ_RUNNING_APPS', 'READ_TV_CHANNEL_LIST',
                        'WRITE_NOTIFICATION_TOAST', 'READ_POWER_STATE', 'READ_COUNTRY_INFO', 'READ_SETTINGS',
                        'CONTROL_TV_SCREEN', 'CONTROL_TV_STANBY', 'CONTROL_FAVORITE_GROUP', 'CONTROL_USER_INFO',
                        'CHECK_BLUETOOTH_DEVICE', 'CONTROL_BLUETOOTH', 'CONTROL_TIMER_INFO',
                        'STB_INTERNAL_CONNECTION', 'CONTROL_RECORDING', 'READ_RECORDING_STATE',
                        'WRITE_RECORDING_LIST', 'READ_RECORDING_LIST', 'READ_RECORDING_SCHEDULE',
                        'WRITE_RECORDING_SCHEDULE', 'READ_STORAGE_DEVICE_LIST', 'READ_TV_PROGRAM_INFO',
                        'CONTROL_BOX_CHANNEL', 'READ_TV_ACR_AUTH_TOKEN', 'READ_TV_CONTENT_STATE',
                        'READ_TV_CURRENT_TIME', 'ADD_LAUNCHER_CHANNEL', 'SET_CHANNEL_SKIP',
                        'RELEASE_CHANNEL_SKIP', 'CONTROL_CHANNEL_BLOCK', 'DELETE_SELECT_CHANNEL',
                        'CONTROL_CHANNEL_GROUP', 'SCAN_TV_CHANNELS', 'CONTROL_TV_POWER', 'CONTROL_WOL'],
        'signatures': [{'signatureVersion': 1, 'signature': (
            'eyJhbGdvcml0aG0iOiJSU0EtU0hBMjU2Iiwia2V5SWQiOiJ0ZXN0LXNpZ25pbmctY2VydCIsInNpZ25hdHVyZVZlcnNpb24iOjF9.'
            'hrVRgjCwXVvE2OOSpDZ58hR+59aFNwYDyjQgKk3auukd7pcegmE2CzPCa0bJ0ZsRAcKkCTJrWo5iDzNhMBWRyaMOv5zWSrthlf7G1'
            '28qvIlpMT0YNY+n/FaOHE73uLrS/g7swl3/qH/BGFG2Hu4RlL48eb3lLKqTt2xKHdCs6Cd4RMfJPYnzgvI4BNrFUKsjkcu+WD4OO2'
            'A27Pq1n50cMchmcaXadJhGrOqH5YmHdOCj5NSHzJYrsW0HPlpuAx/ECMeIZYDh6RMqaFM2DXzdKX9NmmyqzJ3o/0lkk/N97gfVRLW5h'
            'A29yeAwaCViZNCP8iC9aO0q9fQojoa7NQnAtw==')}],
    },
}


# ================================================================ TV info
def _describe(location, timeout=3):
    """friendlyName/modelName/UDN from the TV's UPnP description."""
    try:
        root = ET.fromstring(http_get(location, timeout=timeout, limit=256 * 1024))
    except (urllib.error.URLError, OSError, socket.timeout, ET.ParseError, ValueError):
        return {}
    out = {}
    for el in root.iter():
        tag = el.tag.rsplit('}', 1)[-1]
        if tag in ('friendlyName', 'modelName', 'modelNumber', 'manufacturer', 'UDN') and tag not in out:
            out[tag] = (el.text or '').strip()
    return out


def _ws_ok(ip, timeout=2.5):
    """Whether the TV's second-screen websocket answers (LG's remote API)."""
    for port, secure in ((3001, True), (3000, False)):
        try:
            WS(ip, port, '/', secure, timeout=timeout).close()
            return port
        except (OSError, socket.timeout, ssl.SSLError):
            continue
    return None


def webos_from(text):
    """'webOSTV 6.0' / 'WebOS/4.1.0' -> '6.0' / '4.1.0'."""
    m = re.search(r'web\s*os(?:tv)?\s*[/ ]?\s*(\d+(?:\.\d+){0,2})', text or '', re.I)
    return m.group(1) if m else ''


def model_of(desc):
    name = desc.get('modelName') or ''
    if not name or re.match(r'^(LG|webOS)[\w ]*TV$', name, re.I):  # generic: "LG Smart TV", "webOS TV"
        return desc.get('modelNumber') or name
    return name


def get_info(ip, timeout=1.5):
    """The TV's description, or None if it isn't an LG webOS TV."""
    found = ssdp_search(SSDP_ST, timeout=timeout, target=ip)
    desc, server = {}, ''
    if found:
        headers = found[0][1]
        server = headers.get('server', '')
        if headers.get('location'):
            desc = _describe(headers['location'])
    ws_port = None
    if not found:
        # Some TVs don't answer a direct SSDP question; the remote API is a tell too.
        ws_port = _ws_ok(ip)
        if not ws_port:
            return None
    elif 'lg' not in (desc.get('manufacturer', '') + server + desc.get('friendlyName', '')).lower() \
            and 'webos' not in server.lower():
        return None
    name = desc.get('friendlyName') or 'LG TV'
    name = re.sub(r'^\[LG\]\s*', '', name)
    return {
        'ip': ip,
        'name': name,
        'model': model_of(desc),
        'id': (desc.get('UDN') or '').replace('uuid:', '') or ip,
        'dev_mode': port_open(ip, DEV_PORT, 1.0),
        'key_server': port_open(ip, KEY_PORT, 1.0),
    }


def scan(timeout=3.0):
    """LG TVs on the network (SSDP)."""
    seen, out = set(), []
    for ip, _ in ssdp_search(SSDP_ST, timeout=timeout, mx=2):
        if ip in seen:
            continue
        seen.add(ip)
        info = get_info(ip)
        if info:
            out.append(info)
    return out


# ================================================================== remote
class WS(WebSocket):
    """samsung.WebSocket plus raw text frames (the pointer socket isn't JSON)."""

    def send_text(self, text):
        data = text.encode('utf-8')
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


def open_ws(url, timeout=8):
    u = urlparse(url)
    secure = u.scheme == 'wss'
    return WS(u.hostname, u.port or (443 if secure else 80), u.path or '/', secure, timeout=timeout)


class Remote(object):
    """One open connection to the TV's second-screen API."""

    def __init__(self, store, info):
        self.store = store
        self.info = info
        self.ip = info['ip']
        self.ws = None
        self.pointer = None
        self.state = 'idle'        # idle | waiting | paired | denied | timeout | error
        self.error = ''
        self.waiters = {}
        self.lock = threading.Lock()
        self.seq = 0
        self.playing = True

    def _next_id(self):
        self.seq += 1
        return 'helm_%d' % self.seq

    def connect(self, wait=60):
        """Register with the TV. Without a saved key the TV asks to allow Helm;
        this waits up to `wait` seconds for the answer."""
        with self.lock:
            if self.ws and self.state == 'paired':
                return True
            self.state = 'waiting'
            self.error = ''
        ws = None
        for port, secure in ((3001, True), (3000, False)):
            try:
                ws = WS(self.ip, port, '/', secure, timeout=8)
                break
            except (OSError, socket.timeout, ssl.SSLError):
                continue
        if not ws:
            self.state = 'error'
            self.error = "Couldn't reach the TV's remote service. Is the TV on?"
            return False
        payload = json.loads(json.dumps(REGISTER))
        key = self.store.get(self.info).get('client_key')
        if key:
            payload['client-key'] = key
        ws.sock.settimeout(wait + 5)
        try:
            ws.send({'type': 'register', 'id': 'register_0', 'payload': payload})
            while True:
                msg = json.loads(ws.recv())
                t = msg.get('type')
                if t == 'registered':
                    ck = (msg.get('payload') or {}).get('client-key')
                    if ck:
                        self.store.update(self.info, client_key=ck)
                    break
                if t == 'error':
                    text = str(msg.get('error') or '')
                    ws.close()
                    if 'denied' in text.lower() or 'reject' in text.lower() or text.startswith('403'):
                        self.state = 'denied'
                        self.error = "The TV said no. Try again and choose Accept on the TV."
                        self.store.update(self.info, client_key=None)
                    else:
                        self.state = 'error'
                        self.error = "The TV didn't let Helm connect (%s)." % (text or 'no reason given')
                    return False
                # {"type":"response","payload":{"pairingType":"PROMPT"}}: the TV is asking; keep waiting.
        except (OSError, socket.timeout, ValueError):
            self.state = 'timeout'
            self.error = "Nobody answered on the TV. Try again and choose Accept on the TV."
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
                w = self.waiters.get(msg.get('id'))
                if w:
                    w[1] = msg
                    w[0].set()
        except (OSError, ValueError):
            pass
        with self.lock:
            if self.ws is ws:
                self.ws = None
                self.pointer = None
                if self.state == 'paired':
                    self.state = 'idle'

    def _ensure(self):
        if self.ws:
            return self.ws
        if not self.store.get(self.info).get('client_key'):
            raise HelmError('Pair Helm with the TV first.', 'not_paired')
        if not self.connect(wait=15):
            raise HelmError(self.error or "Couldn't reach the TV.", self.state)
        return self.ws

    def request(self, uri, payload=None, timeout=8):
        """One SSAP call; returns its payload."""
        for attempt in (0, 1):
            ws = self._ensure()
            mid = self._next_id()
            w = [threading.Event(), None]
            self.waiters[mid] = w
            msg = {'type': 'request', 'id': mid, 'uri': uri}
            if payload is not None:
                msg['payload'] = payload
            try:
                ws.send(msg)
            except OSError:
                self.waiters.pop(mid, None)
                with self.lock:
                    self.ws = None
                    self.pointer = None
                    self.state = 'idle'
                continue
            w[0].wait(timeout)
            self.waiters.pop(mid, None)
            res = w[1]
            if not res:
                raise HelmError("The TV didn't answer.")
            if res.get('type') == 'error':
                text = str(res.get('error') or 'error')
                if text.startswith('401'):
                    raise HelmError("The TV didn't allow that. Remove Helm from the TV's connected devices and "
                                    'pair again.', 'permission')
                raise HelmError('The TV said: %s' % text)
            p = res.get('payload') or {}
            if p.get('returnValue') is False:
                raise HelmError('The TV said: %s' % (p.get('errorText') or p.get('errorMessage') or 'no'))
            return p
        raise HelmError('Lost the connection to the TV. Is it on?')

    def _pointer(self):
        if self.pointer:
            return self.pointer
        path = self.request('ssap://com.webos.service.networkinput/getPointerInputSocket').get('socketPath')
        if not path:
            raise HelmError("The TV didn't open its button channel.")
        self.pointer = open_ws(path)
        threading.Thread(target=self._drain, args=(self.pointer,), daemon=True).start()
        return self.pointer

    def _drain(self, ws):
        try:
            while True:
                ws.recv()
        except OSError:
            pass
        if self.pointer is ws:
            self.pointer = None

    def button(self, name):
        for attempt in (0, 1):
            p = self._pointer()
            try:
                p.send_text('type:button\nname:%s\n\n' % name)
                return
            except OSError:
                self.pointer = None
        raise HelmError('Lost the connection to the TV. Is it on?')

    def key(self, key):
        if key == 'play_pause':
            self.playing = not self.playing
            self.button('PLAY' if self.playing else 'PAUSE')
        elif key in CALLS:
            uri, payload = CALLS[key]
            self.request(uri, payload)
        else:
            self.button(BUTTONS[key])

    def text(self, text):
        self.request('ssap://com.webos.service.ime/insertText', {'text': text, 'replace': 0})

    def apps(self):
        points = self.request('ssap://com.webos.applicationManager/listLaunchPoints').get('launchPoints') or []
        out = []
        for a in points:
            out.append({'id': a.get('id'), 'name': a.get('title') or a.get('id'),
                        'icon': a.get('icon') or a.get('largeIcon') or '',
                        'removable': bool(a.get('removable'))})
        return out

    def launch(self, app_id, params=None):
        payload = {'id': app_id}
        if params:
            payload['params'] = params
        self.request('ssap://system.launcher/launch', payload)

    def toast(self, message):
        try:
            self.request('ssap://system.notifications/createToast', {'message': message}, timeout=4)
        except HelmError:
            pass

    def details(self):
        """webOS version, model and network addresses (for Wake-on-LAN)."""
        out = {}
        try:
            sw = self.request('ssap://com.webos.service.update/getCurrentSWInformation', timeout=5)
            out['webos'] = webos_from(sw.get('product_name', ''))
            out['model_code'] = sw.get('model_name', '')
        except HelmError:
            pass
        try:
            net = self.request('ssap://com.webos.service.connectionmanager/getinfo', timeout=5)
            macs = [(net.get(k) or {}).get('macAddress', '') for k in ('wifiInfo', 'wiredInfo')]
            out['macs'] = [m.lower() for m in macs if m]
        except HelmError:
            pass
        return out

    def close(self):
        for ws in (self.pointer, self.ws):
            if ws:
                ws.close()
        self.ws = self.pointer = None
        self.state = 'idle'


# ======================================================= Developer Mode
class DevLink(object):
    """SSH to the TV in Developer Mode, as LG's developer tools do."""

    def __init__(self, ip, key_path):
        self.ip = ip
        self.key_path = key_path

    @staticmethod
    def fetch_key(ip, passphrase):
        """The TV's private key from its key server, decrypted with the passphrase
        the Developer Mode app shows. Returns an unencrypted PEM."""
        if not paramiko:
            raise HelmError("This copy of Helm is missing its SSH part (paramiko).")
        try:
            pem = http_get('http://%s:%d/webos_rsa' % (ip, KEY_PORT), timeout=8, limit=64 * 1024).decode('ascii', 'replace')
        except (urllib.error.URLError, OSError, socket.timeout):
            raise HelmError('Turn on "Key Server" in the Developer Mode app on the TV, then try again.', 'key_server_off')
        if 'PRIVATE KEY' not in pem:
            raise HelmError("The TV's key server sent something Helm doesn't recognize.")
        key = None
        for phrase in dict.fromkeys([passphrase.strip(), passphrase.strip().upper()]):
            try:
                key = paramiko.RSAKey.from_private_key(io.StringIO(pem), password=phrase)
                break
            except (paramiko.SSHException, ValueError, TypeError):
                continue
        if key is None:
            raise HelmError("That passphrase doesn't match. It's the 6 letters and numbers shown in the Developer "
                            'Mode app, next to Key Server.', 'bad_passphrase')
        out = io.StringIO()
        key.write_private_key(out)
        return out.getvalue()

    def _client(self):
        if not paramiko:
            raise HelmError("This copy of Helm is missing its SSH part (paramiko).")
        try:
            key = paramiko.RSAKey.from_private_key_file(self.key_path)
        except (OSError, paramiko.SSHException):
            raise HelmError('Helm needs the TV\'s Developer Mode key first.', 'needs_key')
        last = None
        # Older TVs only understand SHA-1 RSA signatures; try modern first.
        for disabled in (None, {'pubkeys': ['rsa-sha2-512', 'rsa-sha2-256']}):
            c = paramiko.SSHClient()
            c.set_missing_host_key_policy(paramiko.AutoAddPolicy())  # the TV makes a new host key on each reset
            try:
                c.connect(self.ip, port=DEV_PORT, username='prisoner', pkey=key, look_for_keys=False,
                          allow_agent=False, timeout=8, banner_timeout=15, auth_timeout=15,
                          disabled_algorithms=disabled)
                return c
            except paramiko.AuthenticationException as e:
                last = e
                c.close()
            except (OSError, socket.timeout, paramiko.SSHException) as e:
                c.close()
                if not port_open(self.ip, DEV_PORT):
                    raise HelmError('Developer Mode is off on the TV. Open the Developer Mode app and turn on Dev '
                                    'Mode Status.', 'devmode_off')
                last = e
        if isinstance(last, paramiko.AuthenticationException):
            raise HelmError("The TV doesn't accept Helm's key anymore (Developer Mode was turned off and on). "
                            'Enter the passphrase from the Developer Mode app again.', 'key_changed')
        raise HelmError("Couldn't connect to the TV's Developer Mode: %s" % last)

    def __enter__(self):
        self.c = self._client()
        return self

    def __exit__(self, *a):
        self.c.close()

    def run(self, cmd, stdin=None, timeout=60, progress=None):
        """Run a command; returns (stdout, stderr, exit code)."""
        chan = self.c.get_transport().open_session(timeout=15)
        chan.settimeout(timeout)
        chan.exec_command(cmd)
        if stdin is not None:
            total = len(stdin)
            for i in range(0, total, 64 * 1024):
                chan.sendall(stdin[i:i + 64 * 1024])
                if progress:
                    progress(min(1.0, (i + 64 * 1024) / float(max(total, 1))))
            chan.shutdown_write()
        out, err = io.BytesIO(), io.BytesIO()
        try:
            while True:
                if chan.recv_ready():
                    out.write(chan.recv(65536))
                elif chan.recv_stderr_ready():
                    err.write(chan.recv_stderr(65536))
                elif chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
                    break
                else:
                    time.sleep(0.02)
        except socket.timeout:
            chan.close()
            raise HelmError("The TV took too long to answer.")
        code = chan.recv_exit_status()
        chan.close()
        return out.getvalue().decode('utf-8', 'replace'), err.getvalue().decode('utf-8', 'replace'), code

    @staticmethod
    def _q(obj):
        # luna-send takes the JSON as one single-quoted shell argument.
        return "'" + json.dumps(obj).replace("'", '\\u0027') + "'"

    def luna(self, uri, params=None, timeout=30):
        out, err, code = self.run('%s -n 1 %s %s' % (LUNA, uri, self._q(params or {})), timeout=timeout)
        for line in out.splitlines():
            line = line.strip()
            if line.startswith('{'):
                try:
                    return json.loads(line)
                except ValueError:
                    continue
        raise HelmError("The TV didn't answer %s%s" % (uri.rsplit('/', 1)[-1], (': ' + err.strip()[:160]) if err.strip() else '.'))

    def luna_watch(self, uri, params, done, timeout=300, on_msg=None):
        """A subscribed call (install/remove): reads replies until done(msg)
        returns a result (not None)."""
        chan = self.c.get_transport().open_session(timeout=15)
        chan.settimeout(timeout)
        chan.exec_command('%s -i %s %s' % (LUNA, uri, self._q(params)))
        buf = ''
        end = time.time() + timeout
        try:
            while time.time() < end:
                data = chan.recv(65536)
                if not data:
                    break
                buf += data.decode('utf-8', 'replace')
                while '\n' in buf:
                    line, buf = buf.split('\n', 1)
                    line = line.strip()
                    if not line.startswith('{'):
                        continue
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if on_msg:
                        on_msg(msg)
                    result = done(msg)
                    if result is not None:
                        return result
        except socket.timeout:
            pass
        finally:
            chan.close()
        raise HelmError("The TV didn't say whether it finished.")

    # --------------------------------------------------- dev mode timer
    def token(self):
        out, _, _ = self.run('cat /var/luna/preferences/devmode_enabled', timeout=15)
        tok = out.strip()
        return tok if re.match(r'^[0-9A-Za-z]{8,}$', tok) else None


def devmode_call(name, token):
    """LG's Developer Mode session service (what the Developer Mode app and
    webOS Dev Manager use). Returns the JSON reply."""
    try:
        raw = http_get('%s/%s.dev?sessionToken=%s' % (DEVMODE_URL, name, quote(token)), timeout=10)
        return json.loads(raw.decode('utf-8', 'replace'))
    except (urllib.error.URLError, OSError, socket.timeout, ValueError):
        return None


def hours_left(text):
    """LG reports the time left as 'HH:MM:SS' (hours can be over 24)."""
    m = re.search(r'(\d+):(\d{2})(?::(\d{2}))?', text or '')
    if not m:
        return None
    return int(m.group(1)) + int(m.group(2)) / 60.0


# =================================================================== apps
def read_ipk(data):
    """id, version and title of a webOS .ipk (an ar archive of tarballs)."""
    if not data.startswith(b'!<arch>\n'):
        raise HelmError("That isn't a webOS app (.ipk) file.", 'damaged')
    pos, members = 8, {}
    while pos + 60 <= len(data):
        hdr = data[pos:pos + 60]
        name = hdr[:16].decode('ascii', 'replace').strip().rstrip('/')
        try:
            size = int(hdr[48:58].decode('ascii').strip())
        except ValueError:
            raise HelmError('That app file is damaged.', 'damaged')
        members[name] = data[pos + 60:pos + 60 + size]
        pos += 60 + size + (size % 2)
    ctrl_name = next((n for n in members if n.startswith('control.tar')), None)
    if not ctrl_name:
        raise HelmError('That app file is damaged (no control part).', 'damaged')
    fields = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(members[ctrl_name]), mode='r:*') as t:
            for m in t.getmembers():
                if m.name.lstrip('./') == 'control':
                    for line in t.extractfile(m).read().decode('utf-8', 'replace').splitlines():
                        if ':' in line and not line.startswith(' '):
                            k, v = line.split(':', 1)
                            fields[k.strip().lower()] = v.strip()
    except (tarfile.TarError, OSError, EOFError):
        raise HelmError('That app file is damaged.', 'damaged')
    pkg = fields.get('package')
    if not pkg:
        raise HelmError('That app file is damaged (no package name).', 'damaged')
    title = pkg
    data_name = next((n for n in members if n.startswith('data.tar')), None)
    if data_name:
        try:
            with tarfile.open(fileobj=io.BytesIO(members[data_name]), mode='r:*') as t:
                for m in t.getmembers():
                    if m.name.endswith('/appinfo.json') and '/applications/' in m.name:
                        info = json.loads(t.extractfile(m).read().decode('utf-8', 'replace'))
                        title = info.get('title') or title
                        break
        except (tarfile.TarError, OSError, EOFError, ValueError):
            pass
    return {'id': pkg, 'version': fields.get('version', ''), 'title': title}


def install_failure(msg):
    """A person-readable reason from a failed dev/install reply."""
    d = msg.get('details') or {}
    reason = str(d.get('reason') or msg.get('errorText') or d.get('state') or 'install failed')
    code = d.get('errorCode')
    if reason == 'FAILED_IPKG_INSTALL' and code in (-5, '-5'):
        return HelmError("The TV doesn't have enough free space. Remove an app or two and try again.", 'space')
    if 'FAILED_IPKG' in reason or 'ipkg' in reason.lower():
        return HelmError("The TV couldn't install that app file (%s%s). It may be damaged, or made for a "
                         'rooted TV.' % (reason, (', %s' % code) if code is not None else ''), 'failed')
    return HelmError('The TV couldn\'t install it: %s' % reason, 'failed')


# ============================================================== blueprint
def make_blueprint(local_ip, data_dir, send_magic_packet):
    """local_ip(): this computer's LAN address. data_dir: where pairing keys
    and Developer Mode keys live."""
    bp = Blueprint('lg', __name__)
    os.makedirs(os.path.join(data_dir, 'keys'), exist_ok=True)
    remotes = {}
    jobs = Jobs()
    repo_cache = {}

    class Store(object):
        path = os.path.join(data_dir, 'tvs.json')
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
                os.replace(tmp, self.path)

    store = Store()

    def key_path(info):
        return os.path.join(data_dir, 'keys', re.sub(r'[^A-Za-z0-9._-]', '_', info['id']) + '.pem')

    def err(msg, code=400, **extra):
        out = {'success': False, 'error': msg}
        out.update(extra)
        return jsonify(out), code

    def body():
        return request.get_json(silent=True) or {}

    def ip_arg():
        ip = str(body().get('ip') or request.args.get('ip') or '')
        return ip if IP_RE.match(ip) else None

    info_cache = {}

    def info_or_error(ip, fresh=False):
        hit = info_cache.get(ip)
        if hit and not fresh and time.time() - hit[0] < 20:
            return hit[1]
        info = get_info(ip)
        if not info:
            raise HelmError("Couldn't reach an LG TV at %s. Is it on and on the same Wi-Fi?" % ip, 'unreachable')
        info_cache[ip] = (time.time(), info)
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
        return remotes.get(ip) or remote_for(info_or_error(ip))

    def handle(fn):
        def wrapper(*a, **k):
            try:
                return fn(*a, **k)
            except HelmError as e:
                return err(str(e), 400, kind=e.kind, **e.extra)
        wrapper.__name__ = fn.__name__
        return wrapper

    def learn_details(r):
        """After pairing: remember the webOS version and MAC (for Wake-on-LAN)."""
        try:
            d = r.details()
        except HelmError:
            return
        fields = {}
        if d.get('webos') and not store.get(r.info).get('webos_exact'):
            fields['webos'] = d['webos']
        if d.get('macs'):
            fields['macs'] = d['macs']
        if fields:
            store.update(r.info, **fields)

    def public(info):
        saved = store.get(info)
        return dict(info, lg=True, success=True, computer_ip=local_ip(),
                    paired=bool(saved.get('client_key')), has_key=os.path.exists(key_path(info)),
                    webos=saved.get('webos') or '',
                    mac=(saved.get('macs') or [''])[0], keep_on=saved.get('keep_on', True),
                    hours_left=saved.get('hours_left'))

    # ---------------------------------------------------------- info/scan
    @bp.route('/lg/info', methods=['GET'])
    @handle
    def info_route():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        info = get_info(ip, timeout=float(request.args.get('timeout') or 1.5))
        if not info:
            return jsonify({'success': True, 'lg': False})
        info_cache[ip] = (time.time(), info)
        return jsonify(public(info))

    @bp.route('/lg/scan', methods=['GET'])
    @handle
    def scan_route():
        return jsonify({'success': True, 'tvs': [public(i) for i in scan()]})

    @bp.route('/lg/wake', methods=['POST'])
    @handle
    def wake_route():
        ip = ip_arg()
        macs = []
        mac = str(body().get('mac') or '')
        if re.match(r'^([0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}$', mac):
            macs.append(mac.replace('-', ':').lower())
        if ip:
            for e in store._all().values():
                if e.get('ip') == ip:
                    macs += [m for m in e.get('macs') or [] if m not in macs]
        if not macs:
            return err("Helm doesn't know this TV's network address yet. Turn it on once with its own remote.")
        for m in macs:
            send_magic_packet(m, ip)
        return jsonify({'success': True})

    # ------------------------------------------------------------- remote
    @bp.route('/lg/remote/pair', methods=['POST'])
    @handle
    def pair_route():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        r = remote_for(info_or_error(ip))
        if r.state == 'paired' and r.ws:
            return jsonify({'success': True, 'state': 'paired'})
        if r.state != 'waiting':
            def go():
                if r.connect():
                    learn_details(r)
            threading.Thread(target=go, daemon=True).start()
            time.sleep(0.8)
        return jsonify({'success': True, 'state': r.state, 'error': r.error})

    @bp.route('/lg/remote/status', methods=['GET'])
    @handle
    def remote_status():
        ip = ip_arg()
        r = remotes.get(ip) if ip else None
        if not r:
            return jsonify({'success': True, 'state': 'idle'})
        return jsonify({'success': True, 'state': r.state, 'error': r.error,
                        'paired': bool(store.get(r.info).get('client_key'))})

    @bp.route('/lg/remote/key', methods=['POST'])
    @handle
    def key_route():
        ip = ip_arg()
        key = str(body().get('key') or '')
        if not ip or key not in KEYS:
            return err('unknown key')
        remote_cached(ip).key(key)
        return jsonify({'success': True})

    @bp.route('/lg/remote/text', methods=['POST'])
    @handle
    def text_route():
        ip = ip_arg()
        text = str(body().get('text') or '')
        if not ip or not text or len(text) > 2000:
            return err('nothing to type')
        remote_cached(ip).text(text)
        return jsonify({'success': True})

    @bp.route('/lg/remote/apps', methods=['GET'])
    @handle
    def apps_route():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        apps = remote_cached(ip).apps()
        for a in apps:
            if a['icon']:
                a['icon'] = '/lg/icon?ip=%s&url=%s' % (ip, quote(a['icon'], safe=''))
        return jsonify({'success': True, 'apps': apps})

    @bp.route('/lg/remote/launch', methods=['POST'])
    @handle
    def launch_route():
        ip = ip_arg()
        app_id = str(body().get('app') or '')
        if not ip or not APP_ID_RE.match(app_id):
            return err('invalid app')
        remote_cached(ip).launch(app_id)
        return jsonify({'success': True})

    @bp.route('/lg/icon', methods=['GET'])
    def icon_route():
        """App icons come from the TV itself; only fetch from that TV."""
        ip = ip_arg()
        url = str(request.args.get('url') or '')
        u = urlparse(url)
        if not ip or u.scheme not in ('http', 'https') or u.hostname != ip:
            return Response(status=404)
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE  # the TV's own self-signed certificate
            # Straight to the TV on this network, never through a proxy.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                 urllib.request.HTTPSHandler(context=ctx))
            with opener.open(url, timeout=5) as r:
                data = r.read(2 * 1024 * 1024)
                ctype = r.headers.get('Content-Type') or 'image/png'
        except (urllib.error.URLError, OSError, socket.timeout, ValueError):
            return Response(status=404)
        return Response(data, mimetype=ctype, headers={'Cache-Control': 'max-age=86400'})

    # ----------------------------------------------------- developer mode
    def devmode_state(info, auto_extend=True):
        """Where Developer Mode stands, extending it if it's running low."""
        saved = store.get(info)
        out = {'dev_mode': info['dev_mode'], 'key_server': info['key_server'],
               'has_key': os.path.exists(key_path(info)), 'keep_on': saved.get('keep_on', True),
               'hours_left': None, 'extended': False, 'ready': False, 'reason': None, 'message': ''}
        if not info['dev_mode']:
            out.update(reason='devmode_off', message='Developer Mode is off. Turn it on to install homebrew apps '
                                                     '(the remote works without it).')
            return out
        if not out['has_key']:
            out.update(reason='needs_key', message='Helm needs the passphrase from the Developer Mode app to '
                                                   'connect.')
            return out
        try:
            with DevLink(info['ip'], key_path(info)) as d:
                token = d.token()
        except HelmError as e:
            out.update(reason=e.kind or 'error', message=str(e))
            return out
        out['ready'] = True
        if token:
            res = devmode_call('CheckDevModeSession', token)
            if res and res.get('result') == 'success':
                out['hours_left'] = hours_left(res.get('errorMsg'))
            if (auto_extend and out['keep_on'] and out['hours_left'] is not None
                    and out['hours_left'] < KEEP_ON_BELOW_HOURS
                    and time.time() - saved.get('extended_at', 0) > 20 * 3600):
                res = devmode_call('ResetDevModeSession', token)
                if res and res.get('result') == 'success':
                    store.update(info, extended_at=time.time())
                    out['extended'] = True
                    res = devmode_call('CheckDevModeSession', token)
                    if res and res.get('result') == 'success':
                        out['hours_left'] = hours_left(res.get('errorMsg'))
        if out['hours_left'] is not None:
            store.update(info, hours_left=round(out['hours_left'], 1))
        return out

    @bp.route('/lg/devmode', methods=['GET'])
    @handle
    def devmode_route():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        info = info_or_error(ip, fresh=True)
        return jsonify(dict(devmode_state(info), success=True))

    @bp.route('/lg/devmode/key', methods=['POST'])
    @handle
    def devmode_key():
        ip = ip_arg()
        phrase = str(body().get('passphrase') or '').strip()
        if not ip or not re.match(r'^[A-Za-z0-9]{4,16}$', phrase):
            return err("Type the passphrase from the Developer Mode app (6 letters and numbers).")
        info = info_or_error(ip, fresh=True)
        if not info['dev_mode']:
            return err('Developer Mode is off on the TV. Turn on Dev Mode Status in the Developer Mode app first.',
                       kind='devmode_off')
        pem = DevLink.fetch_key(ip, phrase)
        path = key_path(info)
        tmp = path + '.tmp'
        with open(tmp, 'w') as f:
            f.write(pem)
        os.chmod(tmp, 0o600)
        try:
            with DevLink(ip, tmp) as d:
                d.run('true', timeout=15)
        except HelmError:
            os.remove(tmp)
            raise
        os.replace(tmp, path)
        return jsonify(dict(devmode_state(info), success=True))

    @bp.route('/lg/devmode/extend', methods=['POST'])
    @handle
    def devmode_extend():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        info = info_or_error(ip, fresh=True)
        with DevLink(ip, key_path(info)) as d:
            token = d.token()
            res = devmode_call('ResetDevModeSession', token) if token else None
            if not (res and res.get('result') == 'success'):
                # LG's service didn't answer; the Developer Mode app can extend itself.
                d.luna('luna://com.webos.applicationManager/launch',
                       {'id': DEVMODE_APP, 'subscribe': False, 'params': {'extend': True}})
        store.update(info, extended_at=time.time())
        return jsonify(dict(devmode_state(info, auto_extend=False), success=True, extended=True))

    @bp.route('/lg/devmode/keep', methods=['POST'])
    @handle
    def devmode_keep():
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        info = info_or_error(ip)
        store.update(info, keep_on=bool(body().get('on')))
        return jsonify({'success': True, 'keep_on': bool(body().get('on'))})

    @bp.route('/lg/devmode/open', methods=['POST'])
    @handle
    def devmode_open():
        """Open the Developer Mode app on the TV (or the LG Content Store to get it)."""
        ip = ip_arg()
        if not ip:
            return err('invalid ip')
        r = remote_cached(ip)
        ids = {a['id'] for a in r.apps()}
        if DEVMODE_APP in ids:
            r.launch(DEVMODE_APP)
            return jsonify({'success': True, 'opened': 'devmode'})
        r.launch('com.webos.app.discovery')
        return jsonify({'success': True, 'opened': 'store'})

    # --------------------------------------------------------------- apps
    def repo_packages():
        hit = repo_cache.get('all')
        if hit and time.time() - hit[0] < 3600:
            return hit[1], hit[2]
        pkgs, online = [], True
        try:
            page = 1
            while page <= 10:
                url = '%s/%s' % (REPO_URL, 'apps.json' if page == 1 else 'apps/%d.json' % page)
                data = json.loads(http_get(url, timeout=20).decode('utf-8'))
                for p in data.get('packages') or []:
                    if isinstance(p, dict) and p.get('id') and p.get('manifestUrl'):
                        p['manifestUrl'] = urljoin(url, p['manifestUrl'])
                        pkgs.append(p)
                if page >= int((data.get('paging') or {}).get('maxPage') or 1):
                    break
                page += 1
        except (urllib.error.URLError, OSError, socket.timeout, ValueError):
            if not pkgs:
                pkgs, online = [dict(p) for p in FALLBACK], False
        repo_cache['all'] = (time.time(), pkgs, online)
        return pkgs, online

    def manifest_for(pkg):
        try:
            m = json.loads(http_get(pkg['manifestUrl'], timeout=20).decode('utf-8'))
        except (urllib.error.URLError, OSError, socket.timeout, ValueError):
            raise HelmError("Couldn't find the latest %s. Check the internet connection." % pkg.get('title', 'app'))
        if not m.get('ipkUrl'):
            raise HelmError("The latest %s doesn't have a file Helm recognizes." % pkg.get('title', 'app'))
        m['ipkUrl'] = urljoin(pkg['manifestUrl'], m['ipkUrl'])
        return m

    def learn_release(info, d):
        """The exact webOS release, from the TV itself (Developer Mode)."""
        if store.get(info).get('webos_exact'):
            return
        try:
            rel = d.luna('luna://com.palm.systemservice/osInfo/query', {'parameters': ['webos_release']})
        except HelmError:
            return
        if rel.get('webos_release'):
            store.update(info, webos=rel['webos_release'], webos_exact=True)

    def dev_apps(info):
        with DevLink(info['ip'], key_path(info)) as d:
            res = d.luna('luna://com.webos.applicationManager/dev/listApps', {})
            learn_release(info, d)
        return [{'id': a.get('id'), 'title': a.get('title') or a.get('id'), 'version': a.get('version', '')}
                for a in res.get('apps') or []]

    def tv_release(info):
        return store.get(info).get('webos') or ''

    @bp.route('/lg/catalog', methods=['GET'])
    @handle
    def catalog_route():
        ip = ip_arg()
        info = info_or_error(ip) if ip else None
        installed = None
        if info and info['dev_mode'] and os.path.exists(key_path(info)):
            try:
                installed = dev_apps(info)
            except HelmError:
                installed = None
        release = tv_release(info) if info else ''
        pkgs, online = repo_packages()
        by_id = {p['id']: p for p in pkgs}
        have = {a['id']: a for a in installed or []}
        apps = []
        order = [i for i in FEATURED_IDS if i in by_id] + sorted(
            (i for i in by_id if i not in FEATURED_IDS), key=lambda i: by_id[i].get('title', i).lower())
        featured = dict((f[0], f) for f in FEATURED)
        for pid in order:
            p = by_id[pid]
            m = p.get('manifest') or {}
            req = (p.get('requirements') or {}).get('webosRelease')
            f = featured.get(pid)
            apps.append({
                'id': pid, 'name': p.get('title') or pid,
                'desc': f[2] if f else (p.get('shortDescription') or ''),
                'category': f[1] if f else (p.get('category') or 'Other').capitalize(),
                'featured': bool(f), 'icon': p.get('iconUri') or '',
                'root': bool(m.get('rootRequired') is True), 'version': m.get('version', ''),
                'requires': req or '', 'fits': satisfies(release, req) if release else True,
                'installed': pid in have, 'installed_version': (have.get(pid) or {}).get('version', ''),
            })
        return jsonify({'success': True, 'apps': apps, 'installed': installed, 'webos': release,
                        'online': online})

    def ensure_ready(info):
        if not info['dev_mode']:
            raise HelmError('Developer Mode is off on the TV. Turn it on to install homebrew apps.', 'devmode_off')
        if not os.path.exists(key_path(info)):
            raise HelmError('Helm needs the passphrase from the Developer Mode app first.', 'needs_key')

    def run_install(job, info, source):
        step = step_fn(job)
        ensure_ready(info)
        if source.get('catalog'):
            pkgs, _ = repo_packages()
            pkg = next((p for p in pkgs if p['id'] == source['catalog']), None)
            if not pkg:
                raise HelmError('Helm doesn\'t know that app.')
            job['title'] = pkg.get('title') or pkg['id']
            step('Finding the latest %s' % job['title'], 4)
            m = manifest_for(pkg)
            if m.get('rootRequired') is True:
                raise HelmError('%s only works on a rooted LG TV, so Helm can\'t install it in Developer Mode.'
                                % job['title'], 'root')
            req = (pkg.get('requirements') or {}).get('webosRelease')
            release = tv_release(info)
            if release and req and not satisfies(release, req):
                raise HelmError('%s needs a newer LG TV (webOS %s). This TV has webOS %s.' % (
                    job['title'], req.lstrip('>='), release), 'too_old')
            step('Downloading %s' % job['title'], 8)
            ipk = download(m['ipkUrl'], lambda p: step('Downloading %s' % job['title'], 8 + p * 30), job['title'])
            want = ((m.get('ipkHash') or {}).get('sha256') or '').lower()
            if want and hashlib.sha256(ipk).hexdigest() != want:
                raise HelmError("The download of %s didn't match its checksum. Try again." % job['title'], 'damaged')
        else:
            ipk, req = source['data'], None
        pkg_info = read_ipk(ipk)
        if not source.get('catalog'):
            job['title'] = pkg_info['title']
        job['app_id'] = pkg_info['id']

        # A store app with the same id (the official YouTube, say) blocks the install.
        r = remotes.get(info['ip']) or (remote_for(info) if store.get(info).get('client_key') else None)
        with DevLink(info['ip'], key_path(info)) as d:
            step('Checking the TV', 40)
            learn_release(info, d)
            release = tv_release(info)
            if source.get('catalog') and release and req and not satisfies(release, req):
                raise HelmError('%s needs a newer LG TV (webOS %s). This TV has webOS %s.' % (
                    job['title'], req.lstrip('>='), release), 'too_old')
            devs = d.luna('luna://com.webos.applicationManager/dev/listApps', {}).get('apps') or []
            dev_ids = {a.get('id') for a in devs}
            if r and pkg_info['id'] not in dev_ids:
                try:
                    store_ids = {a['id'] for a in r.apps()}
                except HelmError:
                    store_ids = set()
                if pkg_info['id'] in store_ids:
                    raise HelmError('The TV already has its own %s app with the same name. Remove it from the '
                                    'TV first (Home, then edit apps), then install again.' % job['title'],
                                    'store_copy')
            path = '%s/helm-%s.ipk' % (TEMP_DIR, re.sub(r'[^A-Za-z0-9._-]', '_', pkg_info['id']))
            step('Copying to the TV', 45)
            d.run('mkdir -p %s' % TEMP_DIR, timeout=20)
            _, e, code = d.run("cat > '%s'" % path, stdin=ipk, timeout=600,
                               progress=lambda p: step('Copying to the TV', 45 + p * 30))
            if code != 0:
                if 'space' in e.lower():
                    raise HelmError("The TV doesn't have enough free space. Remove an app or two and try again.", 'space')
                raise HelmError("Couldn't copy the app to the TV: %s" % (e.strip()[:160] or 'error %d' % code))
            out, _, _ = d.run("wc -c < '%s'" % path, timeout=20)
            if out.strip() != str(len(ipk)):
                raise HelmError("The app didn't copy to the TV completely. Try again.")
            step('Installing on the TV', 78)

            def done(msg):
                state = str((msg.get('details') or {}).get('state') or '')
                if msg.get('returnValue') is False or re.search('fail', state, re.I):
                    raise install_failure(msg)
                if re.match(r'^(installed|success)', state, re.I):
                    return True
                if state:
                    step('Installing on the TV (%s)' % state.lower(), min(95, job.get('percent', 78) + 4))
                return None
            try:
                d.luna_watch('luna://com.webos.appInstallService/dev/install',
                             {'id': 'com.ares.defaultName', 'ipkUrl': path, 'subscribe': True}, done)
            finally:
                d.run("rm -f '%s'" % path, timeout=20)
            step('Checking it installed', 97)
            devs = d.luna('luna://com.webos.applicationManager/dev/listApps', {}).get('apps') or []
        if not any(a.get('id') == pkg_info['id'] for a in devs):
            raise HelmError("The TV said it installed %s, but it isn't in the TV's app list." % job['title'])
        job.update(state='done', percent=100, step='Installed')

    @bp.route('/lg/install', methods=['POST'])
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
            source = {'data': data}
        else:
            return err('Choose an app to install.')
        if jobs.busy(ip):
            return err('Helm is already installing something on this TV.')
        info = info_or_error(ip, fresh=True)
        ensure_ready(info)
        jid = jobs.start(ip, b.get('name') or '', lambda job: run_install(job, info, source))
        return jsonify({'success': True, 'job': jid})

    @bp.route('/lg/job', methods=['GET'])
    @handle
    def job_route():
        j = jobs.get(str(request.args.get('id') or ''))
        if not j:
            return err('unknown job', 404)
        return jsonify(dict(j, success=True))

    @bp.route('/lg/uninstall', methods=['POST'])
    @handle
    def uninstall_route():
        ip = ip_arg()
        app_id = str(body().get('app') or '')
        if not ip or not APP_ID_RE.match(app_id):
            return err('invalid app')
        info = info_or_error(ip, fresh=True)
        ensure_ready(info)

        def done(msg):
            state = str((msg.get('details') or {}).get('state') or '')
            if msg.get('returnValue') is False or re.search('fail', state, re.I):
                text = str((msg.get('details') or {}).get('reason') or msg.get('errorText') or state)
                raise HelmError("The TV didn't remove it (%s)." % text)
            return True if re.match(r'^(removed|success)', state, re.I) else None
        with DevLink(ip, key_path(info)) as d:
            if app_id not in {a.get('id') for a in d.luna('luna://com.webos.applicationManager/dev/listApps',
                                                           {}).get('apps') or []}:
                return err("That app isn't installed (it may already be gone).")
            d.luna_watch('luna://com.webos.appInstallService/dev/remove', {'id': app_id, 'subscribe': True},
                         done, timeout=120)
        return jsonify({'success': True})

    @bp.route('/lg/open', methods=['POST'])
    @handle
    def open_route():
        ip = ip_arg()
        app_id = str(body().get('app') or '')
        if not ip or not APP_ID_RE.match(app_id):
            return err('invalid app')
        r = remotes.get(ip)
        if r and r.state == 'paired':
            r.launch(app_id)
            return jsonify({'success': True})
        info = info_or_error(ip)
        with DevLink(ip, key_path(info)) as d:
            d.luna('luna://com.webos.applicationManager/launch', {'id': app_id})
        return jsonify({'success': True})

    return bp
