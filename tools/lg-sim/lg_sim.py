#!/usr/bin/env python3
"""
lg_sim.py - a simulated LG (webOS) TV with Developer Mode, plus a simulated
LG developer-mode session service, for testing Helm's LG support without a
real TV.

    python3 lg_sim.py [--webos 8.0] [--ip 192.168.1.192] [--auto-accept]

It listens where a real TV does and behaves like one:

  1900/udp SSDP: answers "urn:lge-com:service:webos-second-screen:1"
  1830  UPnP device description (name, model)
  3000  second-screen websocket (ws) + app icons
  3001  second-screen websocket (wss, self-signed) + app icons
        register with "Allow this device?" prompt (PROMPT pairing) and a
        client-key on accept; the pointer socket for buttons; typing; launch
        points; launching; power off; toasts; software and network info
  9991  Developer Mode key server: the TV's SSH key, encrypted with the
        passphrase the Developer Mode app shows (only with Key Server on)
  9922  SSH as "prisoner" (only in Developer Mode): luna-send-pub with
        dev/listApps, dev/install, dev/remove, launch, osInfo; cat, wc, rm
  9/udp Wake-on-LAN
  8091  the TV's "screen" and the simulator's controls (open it in a browser)
  8096  simulated LG developer-mode session service (Check/ResetDevModeSession)

Turning Developer Mode on restarts the TV and makes a new key and passphrase;
when its timer runs out Developer Mode turns off and the homebrew apps are
deleted, as on a real TV. Point Helm at the session service with
HELM_LG_DEVMODE_URL.
"""
import argparse
import io
import json
import os
import random
import secrets
import shlex
import socket
import string
import sys
import tarfile
import threading
import time
import http.server
from urllib.parse import parse_qs, urlparse

import paramiko
import logging
logging.getLogger('paramiko').setLevel(logging.CRITICAL)

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
from sim_common import (Switchable, ThreadingHTTP, ThreadingTCP, accept_websocket, icon_png, json_reply,  # noqa: E402
                        local_ip, secure_server, send_body, ssdp_responder, tls_context, wol_listener)

TV = None

STORE_APPS = [
    ('com.webos.app.livetv', 'Live TV', '#C0392B'), ('netflix', 'Netflix', '#E50914'),
    ('youtube.leanback.v4', 'YouTube', '#FF0000'), ('amazon', 'Prime Video', '#1A98FF'),
    ('com.disney.disneyplus-prod', 'Disney+', '#113CCF'), ('com.webos.app.lgchannels', 'LG Channels', '#A50034'),
    ('com.webos.app.browser', 'Web Browser', '#2E86C1'), ('com.webos.app.discovery', 'LG Content Store', '#A50034'),
    ('com.webos.app.homeconnect', 'Home Dashboard', '#566573'), ('com.webos.app.music', 'Music', '#8E44AD'),
]
DEVMODE_APP = ('com.palmdts.devmode', 'Developer Mode', '#34495E')


class Tv(object):
    def __init__(self, a):
        self.ip = a.ip
        self.name = a.name
        self.model = a.model
        self.webos = a.webos
        self.udn = 'uuid:' + '-'.join(secrets.token_hex(n) for n in (4, 2, 2, 2, 6))
        self.wifi_mac = a.mac
        self.power = 'on'
        self.lock = threading.Lock()
        self.events = []
        self.clients = {}           # client-key -> name
        self.pending = {}           # prompt id -> {'event': Event, 'answer': None}
        self.auto_accept = a.auto_accept
        self.store_apps = [list(x) for x in STORE_APPS]
        self.has_devmode_app = a.devmode_app
        self.screen = 'home'
        self.typed = ''
        self.buttons = []
        self.toasts = []
        self.sockets = []           # open websocket connections (closed on standby)
        self.dev_on = False
        self.key_server = False
        self.passphrase = ''
        self.key = None
        self.token = ''
        self.hours = float(a.hours)
        self.dev_apps = {}          # id -> {'title', 'version', 'size'}
        self.fs = {}                # path -> bytes
        self.space = int(a.space_mb) * 1024 * 1024
        self.old_ssh = a.old_ssh
        self.ssh_logins = 0
        if a.devmode:
            self._new_dev_session()
            self.dev_on = True
            self.key_server = True
            self.has_devmode_app = True

    def log(self, kind, text):
        with self.lock:
            self.events.append({'t': time.time(), 'kind': kind, 'text': text})
            self.events = self.events[-200:]

    def _new_dev_session(self):
        self.passphrase = ''.join(random.choice(string.ascii_uppercase + string.digits) for _ in range(6))
        self.key = paramiko.RSAKey.generate(2048)
        self.token = secrets.token_hex(16).upper()
        self.hours = 999.98

    def encrypted_key(self):
        out = io.StringIO()
        self.key.write_private_key(out, password=self.passphrase)
        return out.getvalue()

    def launch_points(self):
        pts = [{'id': i, 'title': t, 'removable': i not in ('com.webos.app.livetv', 'com.webos.app.discovery',
                                                              'com.webos.app.homeconnect', 'com.webos.app.browser'),
                'icon': 'http://%s:3000/resources/%s/icon.png' % (self.ip, i), 'color': c}
               for i, t, c in self.store_apps]
        if self.has_devmode_app:
            i, t, c = DEVMODE_APP
            pts.append({'id': i, 'title': t, 'removable': True, 'color': c,
                        'icon': 'https://%s:3001/resources/%s/icon.png' % (self.ip, i)})
        for i, a in self.dev_apps.items():
            pts.append({'id': i, 'title': a['title'], 'removable': True, 'color': '#16A085',
                        'icon': 'http://%s:3000/resources/%s/icon.png' % (self.ip, i)})
        return pts

    def app_title(self, app_id):
        return next((p['title'] for p in self.launch_points() if p['id'] == app_id), None)

    def launch(self, app_id, how, params=None):
        title = self.app_title(app_id)
        if not title:
            return False
        if app_id == DEVMODE_APP[0] and (params or {}).get('extend') and self.dev_on:
            self.hours = 999.98
            self.log('devmode', 'Developer Mode extended from the Developer Mode app')
        self.screen = 'app:' + app_id
        self.log('launch', 'Opened %s (%s)' % (title, how))
        return True

    def standby(self):
        with self.lock:
            self.power = 'standby'
            socks, self.sockets = self.sockets, []
        for s in socks:
            s.close()
        update_services()
        self.log('power', 'TV went to standby')

    def restart(self, why):
        self.log('power', 'TV restarting (%s)' % why)
        self.standby()
        time.sleep(2.5)
        with self.lock:
            self.power = 'on'
            self.screen = 'home'
        update_services()
        self.log('power', 'TV is back on')

    def set_devmode(self, on):
        if on == self.dev_on:
            return
        if on:
            self._new_dev_session()
            self.dev_on = True
            self.key_server = False
        else:
            self.dev_on = False
            self.key_server = False
            removed = list(self.dev_apps)
            self.dev_apps.clear()
            if removed:
                self.log('devmode', 'Developer Mode off: deleted %s' % ', '.join(removed))
        threading.Thread(target=self.restart, args=('Developer Mode %s' % ('on' if on else 'off'),),
                         daemon=True).start()

    def expire(self):
        self.hours = 0
        self.log('devmode', 'Developer Mode session ran out')
        self.set_devmode(False)

    def used(self):
        return sum(len(v) for v in self.fs.values()) + sum(a['size'] for a in self.dev_apps.values())


# ============================================================ second screen
def ssap_session(ws, secure):
    tv = TV
    registered = None
    with tv.lock:
        tv.sockets.append(ws)
    try:
        while True:
            raw = ws.recv()
            if raw is None:
                return
            try:
                m = json.loads(raw)
            except ValueError:
                continue
            mid = m.get('id')
            if m.get('type') == 'register':
                p = m.get('payload') or {}
                key = p.get('client-key')
                if key and key in tv.clients:
                    registered = key
                    ws.send({'type': 'registered', 'id': mid, 'payload': {'client-key': key}})
                    tv.log('pairing', 'Known device reconnected')
                    continue
                if p.get('pairingType') != 'PROMPT':
                    ws.send({'type': 'error', 'id': mid, 'error': '400 unsupported pairing type', 'payload': {}})
                    continue
                name = (((p.get('manifest') or {}).get('signed') or {}).get('localizedAppNames') or {}).get('', '?')
                ws.send({'type': 'response', 'id': mid, 'payload': {'pairingType': 'PROMPT', 'returnValue': True}})
                pid = secrets.token_hex(4)
                ev = threading.Event()
                with tv.lock:
                    tv.pending[pid] = {'event': ev, 'answer': None, 'name': name}
                tv.log('pairing', 'Asking: allow "%s" to connect?' % name)
                if tv.auto_accept:
                    threading.Timer(0.5, answer_prompt, args=(pid, True)).start()
                ev.wait(90)
                with tv.lock:
                    ans = tv.pending.pop(pid, {}).get('answer')
                if ans:
                    key = secrets.token_hex(16)
                    with tv.lock:
                        tv.clients[key] = name
                    registered = key
                    ws.send({'type': 'registered', 'id': mid, 'payload': {'client-key': key}})
                elif ans is False:
                    ws.send({'type': 'error', 'id': mid, 'error': '403 User denied access', 'payload': {}})
                # no answer: the prompt just goes away, like on the TV
                continue
            if m.get('type') not in ('request', 'subscribe'):
                continue
            if not registered or registered not in tv.clients:
                ws.send({'type': 'error', 'id': mid, 'error': '401 insufficient permissions (not registered)',
                         'payload': {}})
                continue
            ws.send(ssap_request(m.get('uri', ''), m.get('payload') or {}, mid, secure))
    finally:
        with tv.lock:
            if ws in tv.sockets:
                tv.sockets.remove(ws)


def ok(mid, payload=None):
    p = {'returnValue': True}
    p.update(payload or {})
    return {'type': 'response', 'id': mid, 'payload': p}


def ssap_request(uri, p, mid, secure):
    tv = TV
    if uri == 'ssap://com.webos.applicationManager/listLaunchPoints':
        pts = [dict(x) for x in tv.launch_points()]
        for x in pts:
            x.pop('color', None)
        return ok(mid, {'launchPoints': pts})
    if uri == 'ssap://system.launcher/launch':
        if tv.launch(p.get('id'), 'remote', p.get('params')):
            return ok(mid, {'id': p.get('id'), 'sessionId': secrets.token_hex(6)})
        return {'type': 'error', 'id': mid, 'error': '500 Application error',
                'payload': {'returnValue': False, 'errorCode': -101, 'errorText': '"%s" was not found' % p.get('id')}}
    if uri == 'ssap://com.webos.service.networkinput/getPointerInputSocket':
        scheme, port = ('wss', 3001) if secure else ('ws', 3000)
        return ok(mid, {'socketPath': '%s://%s:%d/resources/%s/netinput.pointer.sock' % (
            scheme, tv.ip, port, secrets.token_hex(20))})
    if uri == 'ssap://com.webos.service.ime/insertText':
        tv.typed += str(p.get('text', ''))
        tv.log('text', 'Typed "%s"' % p.get('text', ''))
        return ok(mid)
    if uri == 'ssap://com.webos.service.ime/deleteCharacters':
        tv.typed = tv.typed[:-int(p.get('count', 1))] if tv.typed else ''
        return ok(mid)
    if uri == 'ssap://com.webos.service.ime/sendEnterKey':
        tv.log('text', 'Enter')
        return ok(mid)
    if uri == 'ssap://system/turnOff':
        threading.Timer(0.3, tv.standby).start()
        return ok(mid)
    if uri == 'ssap://system.notifications/createToast':
        tv.toasts.append(str(p.get('message', '')))
        tv.log('toast', 'Toast: %s' % p.get('message', ''))
        return ok(mid, {'toastId': secrets.token_hex(4)})
    if uri == 'ssap://com.webos.service.update/getCurrentSWInformation':
        return ok(mid, {'product_name': 'webOSTV %s' % tv.webos, 'model_name': 'HE_DTV_W23O_AFABATAA',
                        'sw_type': 'FIRMWARE', 'major_ver': '03', 'minor_ver': '30.75', 'country': 'US',
                        'device_id': tv.wifi_mac, 'auth_flag': 'N', 'ignore_disable': 'N', 'eco_info': '01',
                        'config_key': '00', 'language_code': 'en-US'})
    if uri == 'ssap://com.webos.service.connectionmanager/getinfo':
        return ok(mid, {'wifiInfo': {'macAddress': tv.wifi_mac}, 'wiredInfo': {'macAddress': '74:40:be:00:00:01'},
                        'p2pInfo': {'macAddress': '76:40:be:00:00:02'}})
    if uri == 'ssap://com.webos.applicationManager/getForegroundAppInfo':
        return ok(mid, {'appId': tv.screen[4:] if tv.screen.startswith('app:') else 'com.webos.app.home'})
    if uri in ('ssap://audio/volumeUp', 'ssap://audio/volumeDown', 'ssap://media.controls/play',
               'ssap://media.controls/pause'):
        tv.log('button', uri.rsplit('/', 1)[1])
        return ok(mid)
    return {'type': 'error', 'id': mid, 'error': '404 no such service or method', 'payload': {}}


def pointer_session(ws):
    tv = TV
    with tv.lock:
        tv.sockets.append(ws)
    while True:
        raw = ws.recv()
        if raw is None:
            return
        fields = dict(line.split(':', 1) for line in raw.split('\n') if ':' in line)
        if fields.get('type') == 'button':
            name = fields.get('name', '')
            tv.buttons.append(name)
            tv.buttons = tv.buttons[-50:]
            if name in ('HOME', 'EXIT'):
                tv.screen = 'home'
            tv.log('button', name)


def answer_prompt(pid, accept):
    with TV.lock:
        p = TV.pending.get(pid)
        if not p:
            return False
        p['answer'] = bool(accept)
        p['event'].set()
    TV.log('pairing', 'Accepted' if accept else 'Declined')
    return True


class TvHttp(http.server.BaseHTTPRequestHandler):
    secure = False
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def do_GET(self):
        tv = TV
        if tv.power != 'on':
            self.close_connection = True
            return
        url = urlparse(self.path)
        if self.headers.get('Upgrade', '').lower() == 'websocket':
            if url.path.endswith('/netinput.pointer.sock'):
                return pointer_session(accept_websocket(self))
            if url.path in ('/', ''):
                return ssap_session(accept_websocket(self), self.secure)
            return send_body(self, 'not found', 'text/plain', 404)
        if url.path.startswith('/resources/') and url.path.endswith('/icon.png'):
            app_id = url.path.split('/')[2]
            color = next((p['color'] for p in tv.launch_points() if p['id'] == app_id), None)
            if not color:
                return send_body(self, 'not found', 'text/plain', 404)
            return send_body(self, icon_png(color), 'image/png')
        send_body(self, 'hello', 'text/plain')


class SecureTvHttp(TvHttp):
    secure = True


class DescHttp(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        tv = TV
        send_body(self, '''<?xml version="1.0"?>
<root xmlns="urn:schemas-upnp-org:device-1-0"><specVersion><major>1</major><minor>0</minor></specVersion>
<device><deviceType>urn:schemas-upnp-org:device:Basic:1</deviceType><friendlyName>%s</friendlyName>
<manufacturer>LG Electronics</manufacturer><modelDescription/><modelName>%s</modelName><modelNumber>%s</modelNumber>
<UDN>%s</UDN><serviceList><service><serviceType>%s</serviceType></service></serviceList></device></root>''' % (
            tv.name, 'LG Smart TV', tv.model, tv.udn, 'urn:lge-com:service:webos-second-screen:1'), 'text/xml')


def ssdp_answer(st):
    tv = TV
    if tv.power != 'on':
        return []
    want = 'urn:lge-com:service:webos-second-screen:1'
    if st not in (want, 'ssdp:all', 'urn:schemas-upnp-org:device:MediaRenderer:1'):
        return []
    return [{'CACHE-CONTROL': 'max-age=1800', 'EXT': '', 'LOCATION': 'http://%s:1830/' % tv.ip,
             'SERVER': 'WebOS/%s.0 UPnP/1.0' % tv.webos.split('.')[0], 'ST': st,
             'USN': '%s::%s' % (tv.udn, st)}]


# ===================================================== Developer Mode SSH
class KeyHttp(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        if self.path != '/webos_rsa':
            return send_body(self, 'not found', 'text/plain', 404)
        body = TV.encrypted_key().encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)
        TV.log('devmode', 'Key server sent the SSH key')


class SshIface(paramiko.ServerInterface):
    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == 'session' else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def get_allowed_auths(self, username):
        return 'publickey'

    def check_auth_publickey(self, username, key):
        if username == 'prisoner' and TV.key and key.asbytes() == TV.key.asbytes():
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_exec_request(self, channel, command):
        threading.Thread(target=run_command, args=(channel, command.decode('utf-8', 'replace')), daemon=True).start()
        return True


HOST_KEY = None


class SshHandler(object):
    def __init__(self, sock):
        kw = {}
        if TV.old_ssh:  # an older TV: SHA-1 RSA signatures only
            kw['disabled_algorithms'] = {'pubkeys': ['rsa-sha2-512', 'rsa-sha2-256'],
                                         'keys': ['rsa-sha2-512', 'rsa-sha2-256']}
        t = paramiko.Transport(sock, **kw)
        t.add_server_key(HOST_KEY)
        try:
            t.start_server(server=SshIface())
        except (paramiko.SSHException, EOFError, OSError):
            return
        TV.ssh_logins += 1
        while t.is_active():
            ch = t.accept(1)
            if ch is None:
                continue


class SshServer(ThreadingTCP):
    def finish_request(self, request, client_address):
        SshHandler(request)


def run_command(ch, cmd):
    tv = TV
    try:
        code = _run(ch, cmd)
    except Exception as e:  # make bugs in the simulator visible
        ch.sendall_stderr(('sim error: %s\n' % e).encode())
        code = 1
    try:
        ch.send_exit_status(code)
        time.sleep(0.05)
        ch.close()
    except Exception:
        pass


def _read_stdin(ch):
    buf = io.BytesIO()
    while True:
        d = ch.recv(65536)
        if not d:
            break
        buf.write(d)
    return buf.getvalue()


def _run(ch, cmd):
    tv = TV
    if cmd.strip() == 'true':
        return 0
    if cmd.strip() == 'cat /var/luna/preferences/devmode_enabled':
        ch.sendall(tv.token.encode())
        return 0
    try:
        argv = shlex.split(cmd)
    except ValueError:
        ch.sendall_stderr(b'sh: syntax error\n')
        return 2
    if argv[:2] == ['mkdir', '-p']:
        return 0
    if len(argv) == 3 and argv[0] == 'cat' and argv[1] == '>':
        data = _read_stdin(ch)
        if tv.used() + len(data) > tv.space:
            ch.sendall_stderr(b'cat: write error: No space left on device\n')
            return 1
        tv.fs[argv[2]] = data
        tv.log('devmode', 'Received %s (%d KB)' % (argv[2], len(data) // 1024))
        return 0
    if len(argv) == 4 and argv[:2] == ['wc', '-c'] and argv[2] == '<':
        if argv[3] not in tv.fs:
            ch.sendall_stderr(('sh: can\'t open %s: no such file\n' % argv[3]).encode())
            return 1
        ch.sendall(('%d\n' % len(tv.fs[argv[3]])).encode())
        return 0
    if argv[:2] == ['rm', '-f']:
        for p in argv[2:]:
            tv.fs.pop(p, None)
        return 0
    if argv and argv[0] in ('/usr/bin/luna-send-pub', 'luna-send-pub'):
        return luna(ch, argv[1:])
    ch.sendall_stderr(('sh: %s: not found\n' % (argv[0] if argv else '')).encode())
    return 127


def sim_read_ipk(data):
    """The simulator's own .ipk reader (separate from Helm's)."""
    if not data.startswith(b'!<arch>\n'):
        return None
    pos, members = 8, {}
    while pos + 60 <= len(data):
        name = data[pos:pos + 16].decode().strip().rstrip('/')
        size = int(data[pos + 48:pos + 58].decode().strip())
        members[name] = data[pos + 60:pos + 60 + size]
        pos += 60 + size + (size % 2)
    ctrl = next((v for k, v in members.items() if k.startswith('control.tar')), None)
    dat = next((v for k, v in members.items() if k.startswith('data.tar')), None)
    if ctrl is None or dat is None or members.get('debian-binary', b'').strip() != b'2.0':
        return None
    with tarfile.open(fileobj=io.BytesIO(ctrl), mode='r:*') as t:
        control = t.extractfile([m for m in t.getmembers() if m.name.lstrip('./') == 'control'][0]).read().decode()
    fields = dict((l.split(':', 1)[0].strip(), l.split(':', 1)[1].strip()) for l in control.splitlines() if ':' in l)
    title = fields.get('Package')
    with tarfile.open(fileobj=io.BytesIO(dat), mode='r:*') as t:
        for m in t.getmembers():
            if m.name.endswith('appinfo.json'):
                title = json.loads(t.extractfile(m).read().decode()).get('title') or title
    return {'id': fields.get('Package'), 'version': fields.get('Version', ''), 'title': title,
            'size': len(dat) * 2}


def luna(ch, args):
    tv = TV
    mode = 'n'
    if args and args[0] == '-i':
        mode, args = 'i', args[1:]
    elif args[:1] == ['-n']:
        args = args[2:]
    if args[:1] == ['-f']:
        args = args[1:]
    uri = args[0] if args else ''
    try:
        params = json.loads(args[1]) if len(args) > 1 else {}
    except ValueError:
        ch.sendall(b'{"returnValue":false,"errorCode":-1,"errorText":"Invalid JSON"}\n')
        return 1

    def out(obj):
        ch.sendall((json.dumps(obj) + '\n').encode())

    if uri == 'luna://com.webos.applicationManager/dev/listApps':
        out({'returnValue': True, 'apps': [
            {'id': i, 'title': a['title'], 'version': a['version'], 'type': 'web',
             'folderPath': '/media/developer/apps/usr/palm/applications/' + i} for i, a in tv.dev_apps.items()]})
        return 0
    if uri == 'luna://com.webos.applicationManager/launch':
        if tv.launch(params.get('id'), 'Developer Mode', params.get('params')):
            out({'returnValue': True, 'appId': params.get('id'), 'processId': '', 'displayId': 0})
        else:
            out({'returnValue': False, 'errorCode': -101, 'errorText': '"%s" was not found' % params.get('id')})
        return 0
    if uri == 'luna://com.palm.systemservice/osInfo/query':
        out({'returnValue': True, 'webos_release': tv.webos + '.0', 'device_name': 'o22',
             'webos_manufacturing_version': '03.30.75'})
        return 0
    if uri == 'luna://com.webos.service.tv.systemproperty/getSystemInfo':
        out({'returnValue': True, 'modelName': tv.model, 'firmwareVersion': '03.30.75', 'sdkVersion': tv.webos + '.0'})
        return 0
    if uri == 'luna://com.webos.appInstallService/dev/install':
        path = params.get('ipkUrl', '')
        out({'returnValue': True, 'subscribed': True})
        data = tv.fs.get(path)

        def fail(reason, code):
            out({'id': params.get('id'), 'details': {'state': 'install failed', 'reason': reason, 'errorCode': code},
                 'returnValue': True, 'subscribed': True})
            tv.log('install', 'Install failed: %s (%s)' % (reason, code))
        if data is None:
            fail('FAILED_IPK_NOT_FOUND', -1)
            return _wait_closed(ch)
        info = sim_read_ipk(data)
        for state in ('installing', 'installing'):
            time.sleep(0.2)
            out({'id': params.get('id'), 'details': {'state': state, 'progress': 30},
                 'returnValue': True, 'subscribed': True})
        if not info:
            fail('FAILED_IPKG_INSTALL', -1)
            return _wait_closed(ch)
        if any(a[0] == info['id'] for a in tv.store_apps):
            fail('FAILED_IPKG_INSTALL', -3)  # an app with that id is already installed from the store
            return _wait_closed(ch)
        if tv.used() + info['size'] > tv.space:
            fail('FAILED_IPKG_INSTALL', -5)
            return _wait_closed(ch)
        tv.dev_apps[info['id']] = {'title': info['title'], 'version': info['version'], 'size': info['size']}
        time.sleep(0.2)
        out({'id': params.get('id'), 'details': {'state': 'installed', 'progress': 100},
             'returnValue': True, 'subscribed': True})
        tv.log('install', 'Installed %s %s' % (info['title'], info['version']))
        return _wait_closed(ch)
    if uri == 'luna://com.webos.appInstallService/dev/remove':
        app = params.get('id')
        if app not in tv.dev_apps:
            out({'returnValue': False, 'errorCode': -1, 'errorText': 'Not installed'})
            return 1
        out({'returnValue': True, 'subscribed': True})
        time.sleep(0.2)
        out({'id': app, 'details': {'state': 'removing'}, 'returnValue': True, 'subscribed': True})
        tv.dev_apps.pop(app, None)
        if tv.screen == 'app:' + app:
            tv.screen = 'home'
        out({'id': app, 'details': {'state': 'removed'}, 'returnValue': True, 'subscribed': True})
        tv.log('install', 'Removed %s' % app)
        return _wait_closed(ch) if mode == 'i' else 0
    out({'returnValue': False, 'errorCode': -1, 'errorText': 'Unknown method "%s"' % uri})
    return 1


def _wait_closed(ch):
    """luna-send-pub -i keeps running until the caller hangs up."""
    end = time.time() + 30
    while time.time() < end and not ch.closed and ch.get_transport().is_active():
        if ch.recv_ready():
            if not ch.recv(1024):
                break
        time.sleep(0.05)
    return 0


# ============================================ simulated LG session service
class SessionHttp(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        tv = TV
        url = urlparse(self.path)
        tok = (parse_qs(url.query).get('sessionToken') or [''])[0]
        valid = tv.dev_on and tok and tok == tv.token
        if url.path.endswith('/CheckDevModeSession.dev'):
            if not valid:
                return json_reply(self, {'result': 'fail', 'errorCode': '401', 'errorMsg': 'Invalid session token'})
            h = max(0.0, tv.hours)
            return json_reply(self, {'result': 'success', 'errorCode': '200',
                                     'errorMsg': '%02d:%02d:%02d' % (int(h), int(h * 60) % 60, int(h * 3600) % 60)})
        if url.path.endswith('/ResetDevModeSession.dev'):
            if not valid:
                return json_reply(self, {'result': 'fail', 'errorCode': '401', 'errorMsg': 'Invalid session token'})
            tv.hours = 999.98
            tv.log('devmode', 'Developer Mode extended (session reset)')
            return json_reply(self, {'result': 'success', 'errorCode': '200', 'errorMsg': 'GMT'})
        send_body(self, 'not found', 'text/plain', 404)


# ======================================================= screen + controls
SCREEN = open(os.path.join(HERE, 'screen.html'), encoding='utf-8').read()


class ControlHttp(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def do_GET(self):
        tv = TV
        if self.path in ('/', '/index.html'):
            return send_body(self, SCREEN, 'text/html; charset=utf-8')
        if self.path == '/sim/state':
            with tv.lock:
                pts = tv.launch_points()
                return json_reply(self, {
                    'name': tv.name, 'model': tv.model, 'webos': tv.webos, 'ip': tv.ip, 'mac': tv.wifi_mac,
                    'power': tv.power, 'screen': tv.screen,
                    'screen_name': tv.app_title(tv.screen[4:]) if tv.screen.startswith('app:') else None,
                    'typed': tv.typed, 'buttons': tv.buttons[-12:], 'toasts': tv.toasts[-5:],
                    'pairing': [{'id': k, 'name': v['name']} for k, v in tv.pending.items()],
                    'paired': len(tv.clients), 'apps': pts, 'dev_apps': tv.dev_apps,
                    'has_devmode_app': tv.has_devmode_app,
                    'dev': {'on': tv.dev_on, 'key_server': tv.key_server, 'passphrase': tv.passphrase if tv.dev_on else '',
                            'hours': round(tv.hours, 2), 'ssh_logins': tv.ssh_logins},
                    'space_free_mb': round((tv.space - tv.used()) / 1048576.0, 1),
                    'events': tv.events[-60:]})
        json_reply(self, {'error': 'not found'}, 404)

    def do_POST(self):
        tv = TV
        n = int(self.headers.get('Content-Length') or 0)
        body = json.loads(self.rfile.read(n) or b'{}')
        p = self.path
        if p == '/sim/devmode':
            if 'on' in body:
                if not tv.has_devmode_app:
                    return json_reply(self, {'ok': False, 'error': 'Install the Developer Mode app first'}, 400)
                tv.set_devmode(bool(body['on']))
            if 'key_server' in body and tv.dev_on:
                tv.key_server = bool(body['key_server'])
                update_services()
                tv.log('devmode', 'Key Server %s' % ('on' if tv.key_server else 'off'))
            if 'hours' in body:
                tv.hours = float(body['hours'])
                if tv.hours <= 0 and tv.dev_on:
                    tv.expire()
            return json_reply(self, {'ok': True})
        if p == '/sim/install-devmode-app':
            tv.has_devmode_app = True
            tv.log('store', 'Installed Developer Mode from the LG Content Store')
            return json_reply(self, {'ok': True})
        if p == '/sim/power':
            if body.get('on'):
                with tv.lock:
                    tv.power = 'on'
                update_services()
                tv.log('power', 'TV on')
            else:
                tv.standby()
            return json_reply(self, {'ok': True})
        if p == '/sim/restart':
            threading.Thread(target=tv.restart, args=('restart',), daemon=True).start()
            return json_reply(self, {'ok': True})
        if p == '/sim/pairing':
            return json_reply(self, {'ok': answer_prompt(body.get('id'), body.get('accept'))})
        if p == '/sim/forget-pairings':
            with tv.lock:
                tv.clients.clear()
            tv.log('settings', 'Forgot all connected devices')
            return json_reply(self, {'ok': True})
        if p == '/sim/auto-accept':
            tv.auto_accept = bool(body.get('on'))
            return json_reply(self, {'ok': True})
        if p == '/sim/remove-store-app':
            tv.store_apps = [a for a in tv.store_apps if a[0] != body.get('id')]
            tv.log('store', 'Removed %s' % body.get('id'))
            return json_reply(self, {'ok': True})
        if p == '/sim/space':
            tv.space = int(float(body.get('mb', 1000)) * 1048576)
            return json_reply(self, {'ok': True})
        if p == '/sim/webos':
            tv.webos = str(body.get('version', tv.webos))
            return json_reply(self, {'ok': True})
        json_reply(self, {'error': 'not found'}, 404)


# =================================================================== main
KEYSRV = SSHSRV = None


def update_services():
    for s in (KEYSRV, SSHSRV):
        if s:
            s.update()


def main():
    global TV, KEYSRV, SSHSRV, HOST_KEY
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--ip', default=None, help="address the TV reports as its own (default: this computer's)")
    ap.add_argument('--bind', default=None, help='address to listen on (default: --ip, or all)')
    ap.add_argument('--name', default='[LG] webOS TV OLED65C3PUA')
    ap.add_argument('--model', default='OLED65C3PUA')
    ap.add_argument('--webos', default='8.0', help='webOS release (2021: 6.0, 2022: 7.0, 2023: 8.0, 2024: 9.0)')
    ap.add_argument('--mac', default='a8:23:fe:%02x:%02x:%02x' % tuple(random.randrange(256) for _ in range(3)))
    ap.add_argument('--devmode', action='store_true', help='start with Developer Mode and Key Server on')
    ap.add_argument('--devmode-app', action='store_true', help='start with the Developer Mode app installed')
    ap.add_argument('--auto-accept', action='store_true', help='accept pairing prompts by itself')
    ap.add_argument('--hours', default='999.98', help='Developer Mode time left (hours)')
    ap.add_argument('--space-mb', default='1000')
    ap.add_argument('--old-ssh', action='store_true', help='an older TV that only does SHA-1 RSA signatures')
    ap.add_argument('--screen-port', type=int, default=8091)
    ap.add_argument('--session-port', type=int, default=8096)
    ap.add_argument('--wol-port', type=int, default=9)
    a = ap.parse_args()
    a.ip = a.ip or local_ip()
    bind = a.bind or ('0.0.0.0' if not a.ip.startswith('127.') else a.ip)
    TV = Tv(a)
    HOST_KEY = paramiko.RSAKey.generate(2048)

    ctx = tls_context('LG webOS TV')
    for srv in (ThreadingHTTP((bind, 3000), TvHttp), secure_server((bind, 3001), SecureTvHttp, ctx),
                ThreadingHTTP((bind, 1830), DescHttp), ThreadingHTTP((bind, a.screen_port), ControlHttp),
                ThreadingHTTP((bind, a.session_port), SessionHttp)):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    KEYSRV = Switchable(lambda: ThreadingHTTP((bind, 9991), KeyHttp),
                        lambda: TV.power == 'on' and TV.dev_on and TV.key_server)
    SSHSRV = Switchable(lambda: SshServer((bind, 9922), None), lambda: TV.power == 'on' and TV.dev_on)
    update_services()
    ssdp_responder(bind, ssdp_answer)

    def wake():
        if TV.power != 'on':
            TV.log('power', 'Woken by Wake-on-LAN')
            time.sleep(1.0)
            with TV.lock:
                TV.power = 'on'
            update_services()
    wol_listener(a.wol_port, a.mac, wake)

    print('Simulated LG TV "%s" (%s, webOS %s) at %s' % (a.name, a.model, a.webos, a.ip))
    print('  MAC %s' % a.mac)
    print('  TV screen and controls:  http://%s:%d/' % (a.ip, a.screen_port))
    print('  For Helm, run it with:')
    print('    HELM_LG_DEVMODE_URL=http://%s:%d/secure' % (a.ip, a.session_port))
    sys.stdout.flush()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
