#!/usr/bin/env python3
"""
roku_sim.py - a simulated Roku TV with Developer Mode, for testing Helm's
Roku support without a real Roku.

    python3 roku_sim.py [--ip 192.168.1.192] [--dev-port 80]

It listens where a real Roku does and behaves like one:

  1900/udp SSDP: answers "roku:ecp"
  8060  External Control Protocol: device-info, apps, icons, active-app,
        keypress (including the secret Developer Mode sequence: Home x3,
        Up x2, Right, Left, Right, Left, Right), launch, install (store page);
        "Limited" network access answers 403 like a real Roku
  80    Developer Mode installer (only once Developer Mode is on): digest
        auth as "rokudev", plugin_install Install / Replace / Delete with the
        Roku's real messages; one sideloaded channel at a time
  9/udp Wake-on-LAN
  8092  the Roku's "screen" and the simulator's controls (open it in a browser)
"""
import argparse
import email.parser
import email.policy
import hashlib
import http.server
import io
import json
import os
import random
import re
import secrets
import sys
import threading
import time
import zipfile
from urllib.parse import unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
from sim_common import (Switchable, ThreadingHTTP, icon_png, json_reply, local_ip, send_body,  # noqa: E402
                        ssdp_responder, wol_listener)

R = None
DEV_SEQUENCE = ['Home', 'Home', 'Home', 'Up', 'Up', 'Right', 'Left', 'Right', 'Left', 'Right']
CHANNELS = [
    ('12', 'Netflix', '#E50914'), ('837', 'YouTube', '#FF0000'), ('2285', 'Hulu', '#1CE783'),
    ('291097', 'Disney+', '#113CCF'), ('151908', 'The Roku Channel', '#6C3C97'), ('13535', 'Plex', '#E5A00D'),
    ('tvinput.hdmi1', 'HDMI 1', '#555555'), ('tvinput.dtv', 'Live TV', '#2E86C1'),
]
STORE_NAMES = {'12': 'Netflix', '837': 'YouTube', '592369': 'Jellyfin', '41468': 'Tubi', '74519': 'Pluto TV'}


class Roku(object):
    def __init__(self, a):
        self.ip = a.ip
        self.name = a.name
        self.model = a.model
        self.serial = a.serial or ''.join(random.choice('ABCDEFGHJKLMNPQRSTUVWXYZ0123456789') for _ in range(12))
        self.mac = a.mac
        self.software = a.software
        self.power = 'on'          # on | standby | rebooting
        self.lock = threading.Lock()
        self.events = []
        self.channels = [list(c) for c in CHANNELS]
        self.screen = 'home'
        self.keys = []
        self.typed = ''
        self.dev_enabled = a.devmode
        self.password = a.password if a.devmode else ''
        self.dev = None             # {'title', 'version', 'md5', 'size'}
        self.limited = False
        self.update_check = False
        self.dev_id = secrets.token_hex(20)

    def log(self, kind, text):
        with self.lock:
            self.events.append({'t': time.time(), 'kind': kind, 'text': text})
            self.events = self.events[-200:]

    def apps(self):
        out = [{'id': i, 'name': n, 'version': '%d.%d.%d' % (1 + len(n) % 5, len(i) % 10, 1000 + len(n) * 7),
                'type': 'tvin' if i.startswith('tvinput') else 'appl', 'color': c} for i, n, c in self.channels]
        if self.dev:
            out.append({'id': 'dev', 'name': self.dev['title'], 'version': self.dev['version'], 'type': 'appl',
                        'color': '#16A085'})
        return out

    def app_name(self, app_id):
        return next((a['name'] for a in self.apps() if a['id'] == app_id), None)

    def restart(self, why):
        self.log('power', 'Roku restarting (%s)' % why)
        with self.lock:
            self.power = 'rebooting'
        update_services()
        time.sleep(2.5)
        with self.lock:
            self.power = 'on'
            self.screen = 'home'
        update_services()
        self.log('power', 'Roku is back')

    def press(self, key):
        self.keys.append(key)
        self.keys = self.keys[-40:]
        if key.startswith('Lit_'):
            self.typed += key[4:]
            return
        if key == 'Backspace':
            self.typed = self.typed[:-1]
        elif key == 'Home':
            self.screen = 'home'
        elif key in ('PowerOff',) or (key == 'Power' and self.power == 'on'):
            with self.lock:
                self.power = 'standby'
            update_services()
            self.log('power', 'Standby')
        elif key in ('PowerOn',) or (key == 'Power' and self.power == 'standby'):
            with self.lock:
                self.power = 'on'
            update_services()
            self.log('power', 'On')
        if [k for k in self.keys if not k.startswith('Lit_')][-10:] == DEV_SEQUENCE:
            self.screen = 'devsettings'
            self.log('devmode', 'Developer Settings opened (secret button sequence)')


# =================================================================== ECP
class EcpHttp(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def _blocked(self, path):
        return R.limited and not path.startswith('/query/device-info')

    def do_GET(self):
        r = R
        if r.power == 'rebooting':
            self.close_connection = True
            return
        path = urlparse(self.path).path
        if self._blocked(path):
            return send_body(self, 'ECP command not allowed in Limited mode', 'text/plain', 403)
        if path == '/query/device-info':
            f = {
                'udn': '29600009-5406-1005-80%s' % r.serial[:10].lower(), 'serial-number': r.serial,
                'device-id': r.serial[::-1], 'vendor-name': 'TCL', 'model-name': r.model, 'model-number': '7105X',
                'model-region': 'US', 'is-tv': 'true', 'is-stick': 'false', 'screen-size': '55',
                'wifi-mac': r.mac, 'ethernet-mac': '', 'network-type': 'wifi', 'user-device-name': r.name,
                'friendly-device-name': r.name, 'friendly-model-name': 'TCL Roku TV', 'default-device-name': 'TCL Roku TV',
                'software-version': r.software, 'software-build': '4170', 'power-mode': 'PowerOn' if r.power == 'on' else 'DisplayOff',
                'supports-wake-on-wlan': 'true', 'developer-enabled': 'true' if r.dev_enabled else 'false',
                'keyed-developer-id': r.dev_id if r.dev_enabled else '', 'search-enabled': 'true',
            }
            body = '<?xml version="1.0" encoding="UTF-8" ?>\n<device-info>\n' + ''.join(
                '\t<%s>%s</%s>\n' % (k, v, k) for k, v in f.items()) + '</device-info>\n'
            return send_body(self, body, 'text/xml; charset="utf-8"')
        if path == '/query/apps':
            body = '<?xml version="1.0" encoding="UTF-8" ?>\n<apps>\n' + ''.join(
                '\t<app id="%s" type="%s" version="%s">%s</app>\n' % (a['id'], a['type'], a['version'], a['name'])
                for a in r.apps()) + '</apps>\n'
            return send_body(self, body, 'text/xml; charset="utf-8"')
        if path == '/query/active-app':
            if r.screen.startswith('app:'):
                i = r.screen[4:]
                inner = '<app id="%s" type="appl" version="1.0">%s</app>' % (i, r.app_name(i))
            else:
                inner = '<app>Roku</app>'
            return send_body(self, '<?xml version="1.0" encoding="UTF-8" ?>\n<active-app>\n\t%s\n</active-app>\n' % inner,
                             'text/xml; charset="utf-8"')
        if path.startswith('/query/icon/'):
            i = unquote(path[len('/query/icon/'):])
            a = next((a for a in r.apps() if a['id'] == i), None)
            if not a:
                return send_body(self, '', 'text/plain', 404)
            return send_body(self, icon_png(a['color']), 'image/png')
        if path == '/':
            return send_body(self, '<?xml version="1.0"?><root xmlns="urn:schemas-upnp-org:device-1-0"><device>'
                             '<deviceType>urn:roku-com:device:player:1-0</deviceType><friendlyName>%s</friendlyName>'
                             '<manufacturer>Roku</manufacturer><modelName>%s</modelName><serialNumber>%s</serialNumber>'
                             '</device></root>' % (r.name, r.model, r.serial), 'text/xml')
        send_body(self, '', 'text/plain', 404)

    def do_POST(self):
        r = R
        n = int(self.headers.get('Content-Length') or 0)
        if n:
            self.rfile.read(n)
        if r.power == 'rebooting':
            self.close_connection = True
            return
        path = urlparse(self.path).path
        if self._blocked(path):
            return send_body(self, 'ECP command not allowed in Limited mode', 'text/plain', 403)
        if path.startswith('/keypress/'):
            key = unquote(path[len('/keypress/'):])
            r.press(key)
            if not key.startswith('Lit_'):
                r.log('key', key)
            return send_body(self, '', 'text/plain')
        if path.startswith('/launch/'):
            i = unquote(path[len('/launch/'):])
            name = r.app_name(i)
            if not name:
                return send_body(self, '', 'text/plain', 404)
            r.screen = 'app:' + i
            r.log('launch', 'Opened %s' % name)
            return send_body(self, '', 'text/plain')
        if path.startswith('/install/'):
            i = path[len('/install/'):]
            r.screen = 'store:' + STORE_NAMES.get(i, 'channel %s' % i)
            r.log('launch', 'Channel Store: %s' % STORE_NAMES.get(i, i))
            return send_body(self, '', 'text/plain')
        send_body(self, '', 'text/plain', 404)


# ==================================================== developer installer
NONCES = {}


def page(messages=None, status=200):
    r = R
    pkgs = []
    if r.dev:
        pkgs.append({'appType': 'channel', 'archiveFileName': 'dev.zip', 'fileType': 'zip', 'id': '0',
                     'location': 'nvram', 'md5': r.dev['md5'], 'pkgPath': '', 'size': str(r.dev['size'])})
    data = json.dumps({'messages': messages, 'metadata': {'dev_id': r.dev_id, 'dev_key': True, 'voice_sdk': False},
                       'packages': pkgs}).replace("'", "\\'")
    return status, ('<html><head><title>Roku Development Application Installer</title></head><body>'
                    '<div id="root"></div><script>var params = JSON.parse(\'%s\');</script></body></html>' % data)


def msg(kind, text):
    return {'text': text, 'text_type': 'text', 'type': kind}


class DevHttp(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def _auth_ok(self):
        h = self.headers.get('Authorization', '')
        if not h.startswith('Digest '):
            return False
        f = dict((k, v.strip('"')) for k, v in re.findall(r'(\w+)=("[^"]*"|[^,]+)', h[7:]))
        if f.get('username') != 'rokudev' or f.get('nonce') not in NONCES:
            return False
        md5 = lambda s: hashlib.md5(s.encode()).hexdigest()
        ha1 = md5('rokudev:rokudev:%s' % R.password)
        ha2 = md5('%s:%s' % (self.command, f.get('uri', '')))
        if f.get('qop'):
            want = md5('%s:%s:%s:%s:%s:%s' % (ha1, f['nonce'], f.get('nc', ''), f.get('cnonce', ''), f['qop'], ha2))
        else:
            want = md5('%s:%s:%s' % (ha1, f['nonce'], ha2))
        return f.get('response') == want

    def _challenge(self):
        nonce = secrets.token_hex(16)
        NONCES[nonce] = time.time()
        body = b'<html><body>401 Unauthorized</body></html>'
        self.send_response(401)
        self.send_header('WWW-Authenticate', 'Digest qop="auth", realm="rokudev", nonce="%s"' % nonce)
        self.send_header('Content-Type', 'text/html')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        if not self._auth_ok():
            return self._challenge()
        self.send_response(200)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self):
        if not self._auth_ok():
            return self._challenge()
        if urlparse(self.path).path in ('/', '/plugin_install'):
            code, body = page()
            return send_body(self, body, 'text/html', code)
        send_body(self, 'not found', 'text/plain', 404)

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(n) if n else b''
        if not self._auth_ok():
            return self._challenge()
        if urlparse(self.path).path != '/plugin_install':
            return send_body(self, 'not found', 'text/plain', 404)
        if R.update_check:
            return send_body(self, '<html><script>var params = JSON.parse(\'{"messages":[{"text":"Failed to check for '
                             'software update","text_type":"text","type":"error"}]}\');</script></html>', 'text/html', 577)
        m = email.parser.BytesParser(policy=email.policy.default).parsebytes(
            b'Content-Type: ' + self.headers.get('Content-Type', '').encode() + b'\r\n\r\n' + raw)
        fields, archive = {}, None
        for part in m.iter_parts():
            name = part.get_param('name', header='content-disposition')
            if name == 'archive' and part.get_filename():
                archive = part.get_payload(decode=True) or b''
            elif name:
                fields[name] = (part.get_payload(decode=True) or b'').decode('utf-8', 'replace').strip()
        sub = fields.get('mysubmit', '')
        if sub == 'Delete':
            R.dev = None
            if R.screen == 'app:dev':
                R.screen = 'home'
            R.log('install', 'Deleted the sideloaded channel')
            code, body = page([msg('success', 'Delete Succeeded.')])
            return send_body(self, body, 'text/html', code)
        if sub not in ('Install', 'Replace'):
            code, body = page([msg('error', 'Failure: Form Error: "mysubmit" Field Not Found')])
            return send_body(self, body, 'text/html', code)
        if archive is None:
            code, body = page([msg('error', 'Failure: Form Error: "archive" Field Not Found')])
            return send_body(self, body, 'text/html', code)
        received = msg('success', 'Application Received: %d bytes stored.' % len(archive))
        try:
            z = zipfile.ZipFile(io.BytesIO(archive))
            names = z.namelist()
        except zipfile.BadZipFile:
            code, body = page([received, msg('error', 'Install Failure: Unzip failed. Invalid or corrupt zip archive.  Unloading.')])
            return send_body(self, body, 'text/html', code)
        if 'manifest' not in names:
            code, body = page([received, msg('error', 'Install Failure: No manifest. Invalid package.')])
            return send_body(self, body, 'text/html', code)
        mf = dict(l.split('=', 1) for l in z.read('manifest').decode('utf-8', 'replace').splitlines() if '=' in l)
        brs = [nm for nm in names if nm.startswith('source/') and nm.endswith('.brs')]
        if not brs and not any(nm.endswith('.pkg') or nm.endswith('.squashfs') for nm in names):
            code, body = page([received, msg('error', 'Install Failure: Compilation Failed.')])
            return send_body(self, body, 'text/html', code)
        if any(b'COMPILE_ERROR' in z.read(nm) for nm in brs):
            code, body = page([received, msg('error', 'Install Failure: Compilation Failed.')])
            R.log('install', 'Compilation failed')
            return send_body(self, body, 'text/html', code)
        md5 = hashlib.md5(archive).hexdigest()
        if R.dev and R.dev['md5'] == md5:
            code, body = page([received, msg('info', 'Identical to previous version -- not replacing.')])
            return send_body(self, body, 'text/html', code)
        version = '.'.join(x for x in (mf.get('major_version', '').strip(), mf.get('minor_version', '').strip(),
                                       mf.get('build_version', '').strip()) if x)
        old = R.dev['title'] if R.dev else None
        R.dev = {'title': mf.get('title', 'dev').strip(), 'version': version, 'md5': md5, 'size': len(archive)}
        R.screen = 'app:dev'
        R.log('install', 'Installed %s %s%s' % (R.dev['title'], version, (' (replaced %s)' % old) if old else ''))
        code, body = page([received, msg('success', 'Install Success.')])
        send_body(self, body, 'text/html', code)


# ======================================================= screen + controls
SCREEN = open(os.path.join(HERE, 'screen.html'), encoding='utf-8').read()


class ControlHttp(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def do_GET(self):
        r = R
        if self.path in ('/', '/index.html'):
            return send_body(self, SCREEN, 'text/html; charset=utf-8')
        if self.path == '/sim/state':
            return json_reply(self, {
                'name': r.name, 'model': r.model, 'serial': r.serial, 'ip': r.ip, 'mac': r.mac, 'software': r.software,
                'power': r.power, 'screen': r.screen,
                'screen_name': r.app_name(r.screen[4:]) if r.screen.startswith('app:') else None,
                'keys': r.keys[-14:], 'typed': r.typed, 'apps': r.apps(), 'dev_enabled': r.dev_enabled,
                'password': r.password, 'dev': r.dev, 'limited': r.limited, 'update_check': r.update_check,
                'dev_port': DEV_PORT, 'events': r.events[-60:]})
        json_reply(self, {'error': 'not found'}, 404)

    def do_POST(self):
        r = R
        n = int(self.headers.get('Content-Length') or 0)
        body = json.loads(self.rfile.read(n) or b'{}')
        p = self.path
        if p == '/sim/enable-installer':
            pw = str(body.get('password') or '')
            if not pw:
                return json_reply(self, {'ok': False, 'error': 'choose a password'}, 400)
            r.dev_enabled, r.password = True, pw
            r.log('devmode', 'Developer Mode: installer enabled (license accepted)')
            threading.Thread(target=r.restart, args=('Developer Mode on',), daemon=True).start()
            return json_reply(self, {'ok': True})
        if p == '/sim/disable-installer':
            r.dev_enabled, r.password, r.dev = False, '', None
            r.log('devmode', 'Developer Mode: installer disabled')
            threading.Thread(target=r.restart, args=('Developer Mode off',), daemon=True).start()
            return json_reply(self, {'ok': True})
        if p == '/sim/limited':
            r.limited = bool(body.get('on'))
            r.log('settings', 'Network access: %s' % ('Limited' if r.limited else 'Default'))
            return json_reply(self, {'ok': True})
        if p == '/sim/update-check':
            r.update_check = bool(body.get('on'))
            return json_reply(self, {'ok': True})
        if p == '/sim/power':
            r.press('PowerOn' if body.get('on') else 'PowerOff')
            return json_reply(self, {'ok': True})
        if p == '/sim/restart':
            threading.Thread(target=r.restart, args=('restart',), daemon=True).start()
            return json_reply(self, {'ok': True})
        if p == '/sim/home':
            r.screen = 'home'
            return json_reply(self, {'ok': True})
        json_reply(self, {'error': 'not found'}, 404)


ECPSRV = DEVSRV = None
DEV_PORT = 80


def update_services():
    for s in (ECPSRV, DEVSRV):
        if s:
            s.update()


def ssdp_answer(st):
    if R.power == 'rebooting' or st not in ('roku:ecp', 'ssdp:all'):
        return []
    return [{'Cache-Control': 'max-age=3600', 'ST': 'roku:ecp', 'USN': 'uuid:roku:ecp:%s' % R.serial,
             'Ext': '', 'Server': 'Roku/%s UPnP/1.0 Roku/%s' % (R.software, R.software),
             'LOCATION': 'http://%s:8060/' % R.ip, 'device-group.roku.com': secrets.token_hex(10).upper()}]


def main():
    global R, ECPSRV, DEVSRV, DEV_PORT
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--ip', default=None)
    ap.add_argument('--bind', default=None)
    ap.add_argument('--name', default='Living Room Roku TV')
    ap.add_argument('--model', default='55S455')
    ap.add_argument('--software', default='14.1.4')
    ap.add_argument('--serial', default=None)
    ap.add_argument('--mac', default='d8:31:34:%02x:%02x:%02x' % tuple(random.randrange(256) for _ in range(3)))
    ap.add_argument('--devmode', action='store_true', help='start with Developer Mode on')
    ap.add_argument('--password', default='helm1234', help='Developer Mode password (with --devmode)')
    ap.add_argument('--dev-port', type=int, default=80, help='installer port (80 on a real Roku)')
    ap.add_argument('--screen-port', type=int, default=8092)
    ap.add_argument('--wol-port', type=int, default=9)
    a = ap.parse_args()
    a.ip = a.ip or local_ip()
    bind = a.bind or ('0.0.0.0' if not a.ip.startswith('127.') else a.ip)
    DEV_PORT = a.dev_port
    R = Roku(a)
    ECPSRV = Switchable(lambda: ThreadingHTTP((bind, 8060), EcpHttp), lambda: R.power != 'rebooting')
    DEVSRV = Switchable(lambda: ThreadingHTTP((bind, a.dev_port), DevHttp),
                        lambda: R.power != 'rebooting' and R.dev_enabled)
    update_services()
    srv = ThreadingHTTP((bind, a.screen_port), ControlHttp)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    ssdp_responder(bind, ssdp_answer)

    def wake():
        if R.power == 'standby':
            R.log('power', 'Woken by Wake-on-LAN')
            R.press('PowerOn')
    wol_listener(a.wol_port, a.mac, wake)
    print('Simulated Roku "%s" (%s, Roku OS %s) at %s' % (a.name, a.model, a.software, a.ip))
    print('  Serial %s  MAC %s' % (R.serial, a.mac))
    print('  Roku screen and controls:  http://%s:%d/' % (a.ip, a.screen_port))
    if a.dev_port != 80:
        print('  For Helm, run it with:  HELM_ROKU_DEV_PORT=%d' % a.dev_port)
    sys.stdout.flush()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
