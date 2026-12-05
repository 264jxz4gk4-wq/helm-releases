#!/usr/bin/env python3
"""
samsung_sim.py - a simulated Samsung (Tizen) TV in developer mode, plus a
simulated Samsung account + developer-certificate service, for testing Helm's
Samsung support without a real TV.

    python3 samsung_sim.py [--tizen 6.5] [--host-ip 192.168.1.192] [--auto-allow]

It listens where a real TV does and behaves like one:

  8001  Samsung REST API (/api/v2/) - model, developer mode, developer IP, MAC
        and the plain-websocket remote channel (refused: this is a 2016+ set
        that wants the secure one)
  8002  secure websocket remote (samsung.remote.control): "Allow this
        device?" prompt on first connect, token on accept, keys, text input,
        installed apps, launching
  26101 sdbd, Samsung's adb: only from the Developer-mode "Host PC IP", one
        host at a time, only after a restart once developer mode is turned on;
        capability, getduid, push (sync), vd_appinstall / vd_applist /
        vd_appuninstall / was_execute with the TV's real output and error codes
  9/udp Wake-on-LAN
  8090  the TV's "screen" and the simulator's controls (open it in a browser)
  8095  simulated Samsung account sign-in + certificate service (svdca)

Installs are verified like a TV does (wgt_verify.py): every file's digest,
both signatures, the chain up to the TV's trusted root, and the device id in
the distributor certificate. The certificate service issues certificates from
its own simulated Samsung CA, which this TV trusts; point Helm at it with
HELM_SAMSUNG_SIGNIN_URL, HELM_SAMSUNG_CERT_URL and HELM_SAMSUNG_CA_DIR.
"""
import argparse
import base64
import datetime
import email.parser
import email.policy
import hashlib
import html
import http.server
import json
import os
import random
import secrets
import socket
import socketserver
import ssl
import string
import struct
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlparse, urlencode

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wgt_verify  # noqa: E402

# =================================================================== state
class TV:
    def __init__(self, args):
        self.lock = threading.RLock()
        self.name = args.name
        self.model = args.model
        self.tizen = args.tizen
        self.duid = args.duid or ''.join(random.choice(string.ascii_uppercase + string.digits) for _ in range(13))
        self.mac = args.mac
        self.uuid = 'uuid:' + ('%08x-sim0-4000-8000-%012x' % (random.getrandbits(32), random.getrandbits(48)))
        self.ip = args.ip
        self.auto_allow = args.auto_allow
        # Developer mode: the setting (what the menu shows / REST reports) and
        # what is in effect since the last boot (what sdbd actually does).
        self.dev_setting = {'on': args.devmode, 'ip': args.host_ip or ''}
        self.dev_active = dict(self.dev_setting)
        self.power = 'on'
        self.screen = 'home'           # home | app:<id>
        self.typed = ''
        self.tokens = {}               # token -> client name
        self.pending = {}              # pairing id -> {'name', 'event', 'result'}
        self.events = []               # log for the screen
        self.files = {}                # pushed files: path -> bytes
        self.sdb_busy = False
        self.store_apps = [
            {'appId': '3201907018807', 'name': 'Netflix'},
            {'appId': '111299001912', 'name': 'YouTube'},
            {'appId': '3201910019365', 'name': 'Prime Video'},
            {'appId': '3201901017640', 'name': 'Disney+'},
            {'appId': '3201606009684', 'name': 'Spotify'},
            {'appId': '3201807016597', 'name': 'Apple TV'},
        ]
        self.sideloaded = {}           # package id -> app info
        self.ws_clients = set()

    def log(self, kind, text):
        with self.lock:
            self.events.append({'t': time.strftime('%H:%M:%S'), 'kind': kind, 'text': text})
            del self.events[:-200]
        print('[%s] %s' % (kind, text), flush=True)

    def all_apps(self):
        apps = [dict(a, app_type=2) for a in self.store_apps]
        apps += [{'appId': a['app_id'], 'name': a['title'], 'app_type': 4} for a in self.sideloaded.values()]
        return apps

    def app_name(self, app_id):
        for a in self.all_apps():
            if a['appId'] == app_id:
                return a['name']
        return None

    def launch(self, app_id, how):
        name = self.app_name(app_id)
        if not name:
            return False
        with self.lock:
            self.screen = 'app:' + app_id
        self.log('app', '%s opened (%s)' % (name, how))
        return True

    def restart(self):
        with self.lock:
            self.dev_active = dict(self.dev_setting)
            self.power = 'on'
            self.screen = 'home'
        self.close_ws_clients()
        SDBD.update()
        self.log('power', 'TV restarted. Developer mode is %s%s' % (
            'ON' if self.dev_active['on'] else 'off',
            (' for host %s' % self.dev_active['ip']) if self.dev_active['on'] else ''))

    def close_ws_clients(self):
        for c in list(self.ws_clients):
            try:
                c.close()
            except Exception:
                pass


TVSTATE = None
CLOUD = None

# ================================================================ websocket
GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


class WsConn:
    def __init__(self, rfile, wfile, sock):
        self.rfile, self.wfile, self.sock = rfile, wfile, sock
        self.wlock = threading.Lock()
        self.closed = False

    def send(self, obj):
        data = json.dumps(obj).encode()
        hdr = bytearray([0x81])
        n = len(data)
        if n < 126:
            hdr.append(n)
        elif n < 65536:
            hdr.append(126); hdr += struct.pack('>H', n)
        else:
            hdr.append(127); hdr += struct.pack('>Q', n)
        with self.wlock:
            self.wfile.write(bytes(hdr) + data)
            self.wfile.flush()

    def recv(self):
        """Next text message (str), or None when the socket closes."""
        while True:
            h = self.rfile.read(2)
            if len(h) < 2:
                return None
            op, ln = h[0] & 0x0F, h[1] & 0x7F
            masked = h[1] & 0x80
            if ln == 126:
                ln = struct.unpack('>H', self.rfile.read(2))[0]
            elif ln == 127:
                ln = struct.unpack('>Q', self.rfile.read(8))[0]
            mask = self.rfile.read(4) if masked else b'\0\0\0\0'
            payload = bytearray(self.rfile.read(ln))
            for i in range(len(payload)):
                payload[i] ^= mask[i % 4]
            if op == 0x8:
                return None
            if op == 0x9:
                with self.wlock:
                    self.wfile.write(bytes([0x8A, len(payload)]) + bytes(payload)); self.wfile.flush()
                continue
            if op in (0x1, 0x0):
                return payload.decode('utf-8', 'replace')

    def close(self):
        self.closed = True
        try:
            with self.wlock:
                self.wfile.write(b'\x88\x00'); self.wfile.flush()
        except Exception:
            pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass


def remote_session(ws, query, secure):
    tv = TVSTATE
    name = base64.b64decode(query.get('name', ['']) [0] or 'VW5rbm93bg==').decode('utf-8', 'replace')
    token = query.get('token', [''])[0]
    if tv.power != 'on':
        ws.close(); return
    if not secure:
        ws.send({'event': 'ms.channel.unauthorized', 'data': {}})
        ws.close(); return
    if token and token in tv.tokens:
        granted = token
    else:
        # The TV shows "Allow <name> to connect?" and waits for the remote.
        pid = secrets.token_hex(4)
        ev = threading.Event()
        with tv.lock:
            tv.pending[pid] = {'name': name, 'event': ev, 'result': None}
        tv.log('pairing', '"%s" is asking to connect. Waiting for Allow/Deny on the TV.' % name)
        if tv.auto_allow:
            threading.Timer(1.0, lambda: answer_pairing(pid, True)).start()
        ev.wait(30)
        with tv.lock:
            res = tv.pending.pop(pid, {}).get('result')
        if res is None:
            tv.log('pairing', 'Nobody answered the prompt for "%s"' % name)
            ws.send({'event': 'ms.channel.timeOut', 'data': {}}); ws.close(); return
        if not res:
            ws.send({'event': 'ms.channel.unauthorized', 'data': {}}); ws.close(); return
        granted = ''.join(random.choice(string.digits) for _ in range(8))
        with tv.lock:
            tv.tokens[granted] = name
    ws.send({'event': 'ms.channel.connect', 'data': {
        'id': secrets.token_hex(8), 'token': granted,
        'clients': [{'attributes': {'name': base64.b64encode(name.encode()).decode()}, 'isHost': False}]}})
    tv.ws_clients.add(ws)
    try:
        while True:
            msg = ws.recv()
            if msg is None or tv.power != 'on':
                break
            try:
                m = json.loads(msg)
            except ValueError:
                continue
            handle_remote_message(ws, m, name)
    finally:
        tv.ws_clients.discard(ws)


def handle_remote_message(ws, m, client):
    tv = TVSTATE
    method = m.get('method')
    p = m.get('params') or {}
    if method == 'ms.remote.control':
        kind = p.get('TypeOfRemote')
        if kind == 'SendRemoteKey':
            key = p.get('DataOfCmd', '')
            tv.log('key', '%s %s (from %s)' % (p.get('Cmd'), key, client))
            if p.get('Cmd') in ('Click', 'Press'):
                if key == 'KEY_HOME':
                    with tv.lock:
                        tv.screen = 'home'
                elif key == 'KEY_POWER':
                    with tv.lock:
                        tv.power = 'standby'
                    tv.log('power', 'TV went to standby')
                    threading.Timer(0.2, tv.close_ws_clients).start()
                    threading.Timer(0.3, SDBD.update).start()
        elif kind == 'SendInputString':
            try:
                text = base64.b64decode(p.get('Cmd', '')).decode('utf-8')
            except Exception:
                text = '?'
            with tv.lock:
                tv.typed += text
            tv.log('text', 'typed "%s"' % text)
            ws.send({'event': 'ms.remote.imeUpdate', 'data': base64.b64encode(tv.typed.encode()).decode()})
    elif method == 'ms.channel.emit':
        ev = p.get('event')
        data = p.get('data') or {}
        if ev == 'ed.installedApp.get':
            ws.send({'event': 'ed.installedApp.get', 'from': 'host', 'data': {'data': [
                {'appId': a['appId'], 'name': a['name'], 'app_type': a['app_type'],
                 'icon': '/opt/share/webappservice/apps_icon/FirstScreen/%s/250x250.png' % a['appId'],
                 'is_lock': 0} for a in tv.all_apps()]}})
        elif ev == 'ed.apps.launch':
            ok = tv.launch(data.get('appId', ''), 'remote')
            ws.send({'event': 'ed.apps.launch', 'from': 'host', 'data': 200 if ok else 404})


def answer_pairing(pid, allow):
    tv = TVSTATE
    with tv.lock:
        p = tv.pending.get(pid)
        if not p:
            return False
        p['result'] = bool(allow)
        p['event'].set()
    tv.log('pairing', '%s "%s"' % ('Allowed' if allow else 'Denied', p['name']))
    return True

# ============================================================= REST (8001)
class TvHttp(http.server.BaseHTTPRequestHandler):
    secure = False
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        tv = TVSTATE
        url = urlparse(self.path)
        if self.headers.get('Upgrade', '').lower() == 'websocket':
            if not url.path.startswith('/api/v2/channels/samsung.remote.control'):
                return self._json(404, {'error': 'unknown channel'})
            key = self.headers.get('Sec-WebSocket-Key', '')
            acc = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
            self.send_response(101, 'Switching Protocols')
            self.send_header('Upgrade', 'websocket')
            self.send_header('Connection', 'Upgrade')
            self.send_header('Sec-WebSocket-Accept', acc)
            self.end_headers()
            self.wfile.flush()
            self.close_connection = True
            remote_session(WsConn(self.rfile, self.wfile, self.connection), parse_qs(url.query), self.secure)
            return
        if url.path in ('/api/v2/', '/api/v2'):
            with tv.lock:
                dev = dict(tv.dev_setting)
            return self._json(200, {
                'device': {
                    'FrameTVSupport': 'false', 'GamePadSupport': 'true', 'ImeSyncedSupport': 'true',
                    'Language': 'en_US', 'OS': 'Tizen', 'PowerState': tv.power,
                    'TokenAuthSupport': 'true', 'VoiceSupport': 'true',
                    'WallScreenRatio': '0', 'WallService': 'false',
                    'countryCode': 'US', 'description': 'Samsung DTV RCR',
                    'developerIP': dev['ip'] if dev['on'] else '0.0.0.0',
                    'developerMode': '1' if dev['on'] else '0',
                    'duid': tv.uuid, 'firmwareVersion': 'Unknown',
                    'id': tv.uuid, 'ip': tv.ip, 'model': '22_PONTUSM_UHD',
                    'modelName': tv.model, 'name': tv.name, 'networkType': 'wireless',
                    'resolution': '3840x2160', 'smartHubAgreement': 'true',
                    'type': 'Samsung SmartTV', 'udn': tv.uuid, 'wifiMac': tv.mac,
                },
                'id': tv.uuid, 'isSupport': json.dumps({'remote': 'true', 'TokenAuthSupport': 'true'}),
                'name': tv.name, 'remote': '1.0', 'type': 'Samsung SmartTV',
                'uri': 'http://%s:8001/api/v2/' % tv.ip, 'version': '2.0.25',
            })
        if url.path.startswith('/api/v2/applications/'):
            app_id = url.path.rsplit('/', 1)[1]
            name = tv.app_name(app_id)
            if not name:
                return self._json(404, {'code': 404, 'message': 'Not found'})
            return self._json(200, {'id': app_id, 'name': name, 'running': tv.screen == 'app:' + app_id,
                                    'version': '1.0', 'visible': tv.screen == 'app:' + app_id})
        self._json(404, {'code': 404})

    def do_POST(self):
        url = urlparse(self.path)
        if url.path.startswith('/api/v2/applications/'):
            app_id = url.path.rsplit('/', 1)[1]
            ok = TVSTATE.launch(app_id, 'REST')
            return self._json(200 if ok else 404, {'ok': ok})
        self._json(404, {'code': 404})


class SecureTvHttp(TvHttp):
    secure = True


class ThreadingHTTP(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

# ================================================================== sdbd
A_SYNC, A_CNXN, A_OPEN, A_OKAY, A_CLSE, A_WRTE = 0x434e5953, 0x4e584e43, 0x4e45504f, 0x59414b4f, 0x45534c43, 0x45545257
SDK_TOOLPATH = '/home/owner/share/tmp/sdk_tools'
MAXDATA = 256 * 1024


def _packet(cmd, a0, a1, data=b''):
    return struct.pack('<6I', cmd, a0, a1, len(data), sum(data) & 0xFFFFFFFF, cmd ^ 0xFFFFFFFF) + data


class SdbHandler(socketserver.BaseRequestHandler):
    def setup(self):
        self.sock = self.request
        self.sock.settimeout(120)
        self.next_id = 1
        self.streams = {}
        self.backlog = []   # packets read while waiting for an OKAY, handled next

    def recv_exact(self, n):
        buf = b''
        while len(buf) < n:
            c = self.sock.recv(n - len(buf))
            if not c:
                raise ConnectionError('host closed')
            buf += c
        return buf

    def read_packet(self, use_backlog=True):
        if use_backlog and self.backlog:
            return self.backlog.pop(0)
        cmd, a0, a1, ln, crc, magic = struct.unpack('<6I', self.recv_exact(24))
        if magic != cmd ^ 0xFFFFFFFF:
            raise ConnectionError('bad magic')
        data = self.recv_exact(ln) if ln else b''
        if (sum(data) & 0xFFFFFFFF) != crc:
            raise ConnectionError('bad checksum')
        return cmd, a0, a1, data

    def send(self, *a):
        self.sock.sendall(_packet(*a))

    def handle(self):
        tv = TVSTATE
        peer = self.client_address[0]
        with tv.lock:
            active = dict(tv.dev_active)
            busy = tv.sdb_busy
            standby = tv.power != 'on'
        if standby or not active['on']:
            return  # port isn't really open; drop at once
        if peer != active['ip']:
            tv.log('sdb', 'Refused %s: Developer mode Host PC IP is %s' % (peer, active['ip']))
            return
        if busy:
            tv.log('sdb', 'Refused %s: another host is already connected' % peer)
            return
        with tv.lock:
            tv.sdb_busy = True
        try:
            cmd, a0, a1, data = self.read_packet()
            if cmd != A_CNXN:
                return
            self.send(A_CNXN, 0x02000000, MAXDATA, ('device::%s\0' % tv.model).encode())
            tv.log('sdb', 'Host %s connected' % peer)
            while True:
                cmd, a0, a1, data = self.read_packet()
                if cmd == A_OPEN:
                    self.open_stream(a0, data.rstrip(b'\0').decode('utf-8', 'replace'))
                elif cmd == A_WRTE:
                    st = self.streams.get(a1)
                    self.send(A_OKAY, a1, a0)
                    if st and st['type'] == 'sync':
                        self.sync_data(st, data)
                elif cmd == A_CLSE:
                    self.streams.pop(a1, None)
                elif cmd == A_OKAY:
                    st = self.streams.get(a1)
                    if st:
                        st['okay'].set()
        except (ConnectionError, OSError, socket.timeout):
            pass
        finally:
            with tv.lock:
                tv.sdb_busy = False
            tv.log('sdb', 'Host %s disconnected' % peer)

    # -- streams
    def open_stream(self, host_id, service):
        my_id = self.next_id
        self.next_id += 1
        st = {'host': host_id, 'type': 'shell', 'okay': threading.Event(), 'buf': b''}
        self.streams[my_id] = st
        self.send(A_OKAY, my_id, host_id)
        if service.startswith('shell:'):
            self.run_shell(my_id, st, service[6:])
        elif service == 'capability:':
            self.write_all(my_id, st, capability_text().encode())
            self.close_stream(my_id, st)
        elif service == 'sync:':
            st['type'] = 'sync'
        else:
            self.close_stream(my_id, st)

    def write_all(self, my_id, st, data):
        for i in range(0, len(data), MAXDATA):
            st['okay'].clear()
            self.send(A_WRTE, my_id, st['host'], data[i:i + MAXDATA])
            self.wait_okay(st)

    def wait_okay(self, st):
        # Read packets until the host OKAYs our write (it may send other things).
        while not st['okay'].is_set():
            pkt = self.read_packet(use_backlog=False)
            cmd, a0, a1, data = pkt
            if cmd == A_OKAY and a1 in self.streams:
                self.streams[a1]['okay'].set()
            elif cmd == A_CLSE and self.streams.get(a1) is st:
                self.streams.pop(a1, None)
                raise ConnectionError('host closed stream')
            else:
                self.backlog.append(pkt)

    def close_stream(self, my_id, st):
        self.send(A_CLSE, my_id, st['host'])
        self.streams.pop(my_id, None)

    def run_shell(self, my_id, st, cmd):
        tv = TVSTATE
        tv.log('sdb', 'shell: %s' % cmd)
        out = lambda s: self.write_all(my_id, st, s.encode())
        parts = cmd.split()
        try:
            if parts[:2] == ['0', 'getduid']:
                out(tv.duid + '\n')
            elif parts[:2] == ['0', 'vd_applist']:
                out(applist_text())
            elif parts[:2] == ['0', 'vd_appinstall'] and len(parts) >= 4:
                self.install(out, parts[2], parts[3])
            elif parts[:2] == ['0', 'vd_appuninstall'] and len(parts) >= 3:
                uninstall(out, parts[2])
            elif parts[:2] == ['0', 'was_execute'] and len(parts) >= 3:
                app_id = parts[2]
                if tv.launch(app_id, 'sdb'):
                    out('... successfully launched pid = %d with debug 0\n' % random.randint(2000, 30000))
                else:
                    out('launch failed[400]\n')
            elif parts[:2] == ['0', 'rmfile'] and len(parts) >= 3:
                tv.files.pop(parts[2], None)
            else:
                # Samsung TVs only expose these "0 ..." commands; a normal
                # shell isn't available to developers.
                out('closed\n')
        except ConnectionError:
            return
        self.close_stream(my_id, st)

    def install(self, out, pkgid, path):
        tv = TVSTATE
        t0 = time.time()
        data = tv.files.get(path)
        if data is None:
            out('app_id[%s] install failed[118, -1], reason: file not found : %s\n' % (pkgid, path))
            out('spend time for wascmd is [%d]ms\n' % ((time.time() - t0) * 1000))
            return
        try:
            info = wgt_verify.verify(data, CLOUD.trusted_roots, tv.duid)
        except wgt_verify.InstallError as e:
            out('app_id[%s] installing[3]\n' % pkgid)
            out('app_id[%s] install failed[%s], reason: %s\n' % (pkgid, e.code, e.reason))
            out('spend time for wascmd is [%d]ms\n' % ((time.time() - t0) * 1000))
            tv.log('install', 'FAILED %s: [%s] %s' % (pkgid, e.code, e.reason))
            return
        if info['package_id'] != pkgid:
            out('app_id[%s] install failed[118]\n' % pkgid)
            out('spend time for wascmd is [%d]ms\n' % ((time.time() - t0) * 1000))
            tv.log('install', 'FAILED %s: package id in config.xml is %s' % (pkgid, info['package_id']))
            return
        if info['needs_partner'] and 'Partner' not in info['dist_issuer']:
            out('app_id[%s] installing[5]\n' % pkgid)
            out('app_id[%s] install failed[118, -4], reason: Operation not allowed : :privilege level of the '
                'certificate is too low:\n' % pkgid)
            out('spend time for wascmd is [%d]ms\n' % ((time.time() - t0) * 1000))
            tv.log('install', 'FAILED %s: needs a partner certificate' % pkgid)
            return
        if version_tuple(info['required_version']) > version_tuple(tv.tizen):
            out('app_id[%s] installing[5]\n' % pkgid)
            out('app_id[%s] install failed[118, -4], reason: Operation not allowed : :load archive info fail:\n' % pkgid)
            out('spend time for wascmd is [%d]ms\n' % ((time.time() - t0) * 1000))
            tv.log('install', 'FAILED %s: needs Tizen %s' % (pkgid, info['required_version']))
            return
        old = tv.sideloaded.get(pkgid)
        if old and old['author_key'] != info['author_key']:
            out('app_id[%s] installing[4]\n' % pkgid)
            out('app_id[%s] install failed[118012], reason: Check certificate error : '
                ':Package with the same id and different certificate has been already installed:\n' % pkgid)
            out('spend time for wascmd is [%d]ms\n' % ((time.time() - t0) * 1000))
            tv.log('install', 'FAILED %s: installed copy has a different author' % pkgid)
            return
        for pct in (9, 19, 29, 44, 61, 76, 88, 100):
            out('app_id[%s] installing[%d]\n' % (pkgid, pct))
            time.sleep(0.12)
        with tv.lock:
            tv.sideloaded[pkgid] = info
        out('app_id[%s] install completed\n' % pkgid)
        out('spend time for wascmd is [%d]ms\n' % ((time.time() - t0) * 1000))
        tv.log('install', 'Installed %s (%s %s)' % (info['title'], info['app_id'], info['version']))

    # -- sync (push)
    def sync_data(self, st, data):
        tv = TVSTATE
        st['buf'] += data
        my_id = next(k for k, v in self.streams.items() if v is st)
        while True:
            b = st['buf']
            if 'file' not in st:
                if len(b) < 8:
                    return
                tag, n = b[:4], struct.unpack('<I', b[4:8])[0]
                if tag == b'QUIT':
                    st['buf'] = b''
                    self.close_stream(my_id, st)
                    return
                if tag == b'STAT':
                    if len(b) < 8 + n:
                        return
                    st['buf'] = b[8 + n:]
                    self.write_all(my_id, st, b'STAT' + struct.pack('<III', 0, 0, 0))
                    continue
                if tag != b'SEND':
                    st['buf'] = b''
                    return
                if len(b) < 8 + n:
                    return
                spec = b[8:8 + n].decode('utf-8', 'replace')
                st['buf'] = b[8 + n:]
                path = spec.rsplit(',', 1)[0]
                st['file'] = {'path': path, 'data': bytearray()}
                continue
            if len(b) < 8:
                return
            tag, n = b[:4], struct.unpack('<I', b[4:8])[0]
            if tag == b'DATA':
                if len(b) < 8 + n:
                    return
                st['file']['data'] += b[8:8 + n]
                st['buf'] = b[8 + n:]
            elif tag == b'DONE':
                st['buf'] = b[8:]
                f = st.pop('file')
                if not f['path'].startswith(SDK_TOOLPATH + '/'):
                    self.write_all(my_id, st, self.fail('Permission denied: %s' % f['path']))
                    tv.log('sdb', 'push refused: %s is outside %s' % (f['path'], SDK_TOOLPATH))
                else:
                    with tv.lock:
                        tv.files[f['path']] = bytes(f['data'])
                    tv.log('sdb', 'pushed %s (%d KB)' % (f['path'], len(f['data']) // 1024))
                    self.write_all(my_id, st, b'OKAY' + b'\0\0\0\0')
            else:
                st['buf'] = b''
                return

    @staticmethod
    def fail(msg):
        m = msg.encode()
        return b'FAIL' + struct.pack('<I', len(m)) + m


def version_tuple(v):
    out = []
    for p in str(v).split('.'):
        try:
            out.append(int(p))
        except ValueError:
            out.append(0)
    return tuple(out + [0] * (3 - len(out)))


def capability_text():
    tv = TVSTATE
    return ('secure_protocol:disabled\nintershell_support:disabled\nfilesync_support:pushpull\n'
            'usbproto_support:disabled\nsockproto_support:enabled\nappcmd_support:disabled\n'
            'rootonoff_support:disabled\nencryption_support:disabled\nzone_support:disabled\n'
            'multiuser_support:enabled\ncpu_arch:armv7\nsdk_toolpath:%s\nprofile_name:tv\n'
            'vendor_name:Samsung\ncan_launch:tv-samsung\nplatform_version:%s\nproduct_version:3.0\n'
            'sdbd_version:2.2.31\nsdbd_plugin_version:1.0.0\nsdbd_cap_version:1.0\n'
            'log_enable:disabled\nlog_path:/tmp\nappid2pid_support:enabled\npkgcmd_debugmode:enabled\n'
            'netcoredbg_support:disabled\narchitecture:32\n' % (SDK_TOOLPATH, tv.tizen))


def applist_text():
    tv = TVSTATE
    lines = ['Application List for user 5001', 'User\'s Application ']
    for a in tv.sideloaded.values():
        lines += ['-' * 50 + 'app_title = %s' % a['title'],
                  'app_tizen_id = %s' % a['app_id'],
                  'app_version = %s' % a['version'],
                  'app_installed_path = /opt/usr/apps/%s' % a['package_id']]
    lines.append('-' * 50)
    return '\n'.join(lines) + '\n'


def uninstall(out, app_or_pkg):
    tv = TVSTATE
    pkg = app_or_pkg.split('.')[0]
    with tv.lock:
        a = tv.sideloaded.pop(pkg, None)
        if a and tv.screen == 'app:' + a['app_id']:
            tv.screen = 'home'
    if a:
        out('app_id[%s] uninstalling[50]\napp_id[%s] uninstall completed\n' % (pkg, pkg))
        tv.log('install', 'Removed %s' % a['title'])
    else:
        out('app_id[%s] uninstall failed[132]\n' % pkg)


class ThreadingTCP(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


class Sdbd(object):
    """Like a real TV, port 26101 only listens while developer mode is active
    (since the last restart) and the TV is on; otherwise connections are refused."""

    def __init__(self, bind):
        self.bind = bind
        self.server = None
        self.lock = threading.Lock()

    def update(self):
        tv = TVSTATE
        want = tv.dev_active['on'] and tv.power == 'on'
        with self.lock:
            if want and not self.server:
                self.server = ThreadingTCP((self.bind, 26101), SdbHandler)
                threading.Thread(target=self.server.serve_forever, daemon=True).start()
            elif not want and self.server:
                srv, self.server = self.server, None
                srv.shutdown()
                srv.server_close()


SDBD = None

# =========================================================== Wake-on-LAN
def wol_listener(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(('0.0.0.0', port))
    except OSError as e:
        print('Wake-on-LAN listener not started on udp/%d: %s' % (port, e))
        return
    mac = bytes.fromhex(TVSTATE.mac.replace(':', ''))
    while True:
        data, _ = s.recvfrom(1024)
        if b'\xff' * 6 + mac * 16 in data and TVSTATE.power != 'on':
            TVSTATE.log('power', 'Woken by Wake-on-LAN')
            time.sleep(1.5)
            with TVSTATE.lock:
                TVSTATE.power = 'on'
            SDBD.update()

# ============================================== simulated Samsung cloud
class Cloud:
    """Samsung account sign-in + the developer certificate service, with a
    simulated Samsung CA the simulated TV trusts."""

    def __init__(self, ca_out):
        self.tokens = {}
        now = datetime.datetime.now(datetime.timezone.utc)
        self.root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.root = self._cert('Tizen Developers Root (SIMULATED)', self.root_key, None, None, ca=True, years=30)
        self.author_ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.author_ca = self._cert('Samsung VD Author CA (SIMULATED)', self.author_ca_key, self.root, self.root_key, ca=True, years=20)
        self.dist_ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.dist_ca = self._cert('VD DEVELOPER Public CA Class (SIMULATED)', self.dist_ca_key, self.root, self.root_key, ca=True, years=20)
        self.partner_ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.partner_ca = self._cert('VD DEVELOPER Partner CA Class (SIMULATED)', self.partner_ca_key, self.root, self.root_key, ca=True, years=20)
        self.trusted_roots = [self.root]
        os.makedirs(ca_out, exist_ok=True)
        for name, c in (('sim_author_ca.cer', self.author_ca), ('sim_public_ca.crt', self.dist_ca),
                        ('sim_partner_ca.crt', self.partner_ca)):
            with open(os.path.join(ca_out, name), 'wb') as f:
                f.write(c.public_bytes(serialization.Encoding.PEM))
        self.ca_out = ca_out

    def _cert(self, cn, key, issuer_cert, issuer_key, ca=False, years=10, public_key=None, san=None, subject=None):
        now = datetime.datetime.now(datetime.timezone.utc)
        subj = subject or x509.Name([x509.NameAttribute(NameOID.COUNTRY_NAME, 'KR'),
                                     x509.NameAttribute(NameOID.ORGANIZATION_NAME, 'Samsung Electronics (simulated)'),
                                     x509.NameAttribute(NameOID.COMMON_NAME, cn)])
        b = (x509.CertificateBuilder().subject_name(subj)
             .issuer_name(issuer_cert.subject if issuer_cert else subj)
             .public_key(public_key or key.public_key())
             .serial_number(x509.random_serial_number())
             .not_valid_before(now - datetime.timedelta(days=1))
             .not_valid_after(now + datetime.timedelta(days=365 * years)))
        if ca:
            b = b.add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        if san:
            b = b.add_extension(x509.SubjectAlternativeName(san), critical=False)
        return b.sign(issuer_key or key, hashes.SHA256())

    def issue(self, csr_bytes, kind, level='public'):
        csr = x509.load_pem_x509_csr(csr_bytes) if csr_bytes.lstrip().startswith(b'-----') else x509.load_der_x509_csr(csr_bytes)
        if not csr.is_signature_valid:
            raise ValueError('CSR signature invalid')
        san = None
        try:
            ext = csr.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            san = list(ext.value)
        except x509.ExtensionNotFound:
            pass
        if kind == 'author':
            cert = self._cert(None, None, self.author_ca, self.author_ca_key, years=19,
                              public_key=csr.public_key(), subject=csr.subject)
        else:
            if not san:
                raise ValueError('Distributor request needs device ids')
            ca, ca_key = (self.partner_ca, self.partner_ca_key) if level == 'partner' else (self.dist_ca, self.dist_ca_key)
            cert = self._cert(None, None, ca, ca_key, years=3,
                              public_key=csr.public_key(), subject=csr.subject, san=san)
        return cert.public_bytes(serialization.Encoding.PEM)


SIGNIN_PAGE = '''<!doctype html><html><head><meta name="viewport" content="width=device-width">
<title>Samsung Account (simulated)</title><style>
body{font-family:-apple-system,Segoe UI,sans-serif;background:#f4f5f7;display:flex;justify-content:center;padding-top:60px}
.box{background:#fff;padding:32px;border-radius:16px;width:340px;box-shadow:0 4px 24px #0001}
h1{font-size:22px;margin:0 0 4px}p{color:#666;font-size:13px}input{width:100%%;box-sizing:border-box;padding:12px;margin:6px 0;border:1px solid #ccc;border-radius:8px;font-size:15px}
button{width:100%%;padding:13px;border:0;border-radius:24px;background:#1428a0;color:#fff;font-size:15px;margin-top:10px}
.sim{background:#fff3cd;color:#7a5b00;padding:6px 10px;border-radius:6px;font-size:12px;margin-bottom:14px}
label{font-size:12px;color:#555}</style></head><body><form class="box" method="post" action="/accounts/signInGate/submit">
<div class="sim">SIMULATED for testing &middot; not a real Samsung page</div>
<h1>Samsung account</h1><p>Sign in to continue to Tizen Developer</p>
<input name="email" id="email" placeholder="Email" value="tester@example.com">
<input name="password" type="password" placeholder="Password" value="password">
<label><input type="checkbox" name="noemail" style="width:auto"> Account has no email (test the error)</label>
<input type="hidden" name="redirect_uri" value="%(redirect)s"><input type="hidden" name="state" value="%(state)s">
<button id="signin">Sign in</button></form></body></html>'''


class CloudHttp(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype='text/html; charset=utf-8'):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path.endswith('/signInGate'):
            if q.get('clientId', [''])[0] != 'v285zxnl3h':
                return self._send(400, 'unknown client')
            return self._send(200, SIGNIN_PAGE % {
                'redirect': html.escape(q.get('redirect_uri', [''])[0]),
                'state': html.escape(q.get('state', [''])[0])})
        self._send(404, 'not found')

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(n)
        if u.path == '/accounts/signInGate/submit':
            f = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
            token = secrets.token_urlsafe(24)
            user_id = 'u' + secrets.token_hex(5)
            CLOUD.tokens[token] = user_id
            auth = {'access_token': token, 'token_type': 'bearer', 'access_token_expires_in': '3600',
                    'refresh_token': secrets.token_urlsafe(16), 'refresh_token_expires_in': '1209600',
                    'userId': user_id, 'client_id': 'v285zxnl3h',
                    'inputEmailID': '' if f.get('noemail') else f.get('email', ''),
                    'api_server_url': 'us-api.samsungosp.com', 'auth_server_url': 'us-auth2.samsungosp.com',
                    'close': True, 'closedAction': 'signInSuccess'}
            TVSTATE.log('cloud', 'Signed in %s' % (auth['inputEmailID'] or '(no email)'))
            # Like SignInGate: the browser POSTs the result to the redirect_uri.
            page = ('<!doctype html><html><body onload="document.forms[0].submit()">'
                    '<form method="post" action="%s"><input type="hidden" name="state" value="%s">'
                    '<input type="hidden" name="code" value="%s"></form>Signing in...</body></html>') % (
                html.escape(f.get('redirect_uri', '')), html.escape(f.get('state', '')),
                html.escape(json.dumps(auth)))
            return self._send(200, page)
        if u.path in ('/apis/v3/authors', '/apis/v3/distributors', '/apis/v1/distributors'):
            msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
                b'Content-Type: ' + self.headers.get('Content-Type', '').encode() + b'\r\n\r\n' + raw)
            fields = {}
            for part in msg.iter_parts():
                fields[part.get_param('name', header='content-disposition')] = part.get_payload(decode=True)
            token = (fields.get('access_token') or b'').decode()
            user = (fields.get('user_id') or b'').decode()
            if CLOUD.tokens.get(token) != user:
                return self._send(401, json.dumps({'errorCode': 'invalid_token',
                                                   'errorMessage': 'Access token is invalid'}), 'application/json')
            if (fields.get('platform') or b'') != b'VD':
                return self._send(400, json.dumps({'errorMessage': 'platform must be VD'}), 'application/json')
            kind = 'author' if 'authors' in u.path else 'distributor'
            if kind == 'distributor' and (fields.get('privilege_level') or b'') not in (b'public', b'partner'):
                return self._send(400, json.dumps({'errorMessage': 'bad privilege_level'}), 'application/json')
            try:
                pem_cert = CLOUD.issue(fields.get('csr') or b'', kind, (fields.get('privilege_level') or b'public').decode())
            except Exception as e:
                return self._send(400, json.dumps({'errorMessage': str(e)}), 'application/json')
            TVSTATE.log('cloud', 'Issued %s certificate' % kind)
            if u.path == '/apis/v1/distributors':
                return self._send(200, '<?xml version="1.0"?><profile/>', 'application/xml')
            return self._send(200, pem_cert, 'application/x-x509-ca-cert')
        self._send(404, 'not found')

# ======================================================= screen + controls
SCREEN = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'screen.html'), encoding='utf-8').read()


class ControlHttp(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        tv = TVSTATE
        if self.path in ('/', '/index.html'):
            body = SCREEN.encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == '/sim/state':
            with tv.lock:
                return self._json({
                    'name': tv.name, 'model': tv.model, 'tizen': tv.tizen, 'duid': tv.duid, 'ip': tv.ip,
                    'mac': tv.mac, 'power': tv.power, 'screen': tv.screen,
                    'screen_name': tv.app_name(tv.screen[4:]) if tv.screen.startswith('app:') else None,
                    'typed': tv.typed, 'dev_setting': tv.dev_setting, 'dev_active': tv.dev_active,
                    'needs_restart': tv.dev_setting != tv.dev_active,
                    'pairing': [{'id': k, 'name': v['name']} for k, v in tv.pending.items()],
                    'paired': sorted(set(tv.tokens.values())),
                    'apps': tv.all_apps(), 'sdb_connected': tv.sdb_busy,
                    'events': tv.events[-60:]})
        self._json({'error': 'not found'}, 404)

    def do_POST(self):
        tv = TVSTATE
        n = int(self.headers.get('Content-Length') or 0)
        body = json.loads(self.rfile.read(n) or b'{}')
        if self.path == '/sim/devmode':
            with tv.lock:
                if 'on' in body:
                    tv.dev_setting['on'] = bool(body['on'])
                if 'ip' in body:
                    tv.dev_setting['ip'] = str(body['ip'])
            tv.log('settings', 'Developer mode set to %s, Host PC IP %s (restart the TV to apply)' % (
                'ON' if tv.dev_setting['on'] else 'off', tv.dev_setting['ip'] or '-'))
            return self._json({'ok': True})
        if self.path == '/sim/restart':
            tv.restart()
            return self._json({'ok': True})
        if self.path == '/sim/power':
            with tv.lock:
                tv.power = 'on' if body.get('on') else 'standby'
            if tv.power != 'on':
                tv.close_ws_clients()
            SDBD.update()
            tv.log('power', 'TV %s' % ('on' if tv.power == 'on' else 'went to standby'))
            return self._json({'ok': True})
        if self.path == '/sim/pairing':
            return self._json({'ok': answer_pairing(body.get('id'), body.get('allow'))})
        if self.path == '/sim/forget-pairings':
            with tv.lock:
                tv.tokens.clear()
            tv.log('settings', 'Forgot all paired devices')
            return self._json({'ok': True})
        if self.path == '/sim/auto-allow':
            tv.auto_allow = bool(body.get('on'))
            return self._json({'ok': True})
        if self.path == '/sim/remove-app':
            uninstall(lambda s: None, body.get('package', ''))
            return self._json({'ok': True})
        if self.path == '/sim/tizen':
            tv.tizen = str(body.get('version', tv.tizen))
            tv.log('settings', 'Tizen version is now %s' % tv.tizen)
            return self._json({'ok': True})
        self._json({'error': 'not found'}, 404)

# =================================================================== main
def tls_context():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'SmartViewSDK')])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650)).sign(key, hashes.SHA256()))
    d = tempfile.mkdtemp()
    cp, kp = os.path.join(d, 'c.pem'), os.path.join(d, 'k.pem')
    open(cp, 'wb').write(cert.public_bytes(serialization.Encoding.PEM))
    open(kp, 'wb').write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                           serialization.NoEncryption()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cp, kp)
    return ctx


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('10.255.255.255', 1))
        return s.getsockname()[0]
    except OSError:
        return '127.0.0.1'
    finally:
        s.close()


def main():
    global TVSTATE, CLOUD
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--ip', default=None, help="address the TV reports as its own (default: this computer's)")
    ap.add_argument('--bind', default='0.0.0.0')
    ap.add_argument('--name', default='[TV] Samsung Q80 Series (65)')
    ap.add_argument('--model', default='QN65Q80CAFXZA')
    ap.add_argument('--tizen', default='7.0', help='Tizen version the TV runs (2022 sets: 6.5, 2023: 7.0, 2024: 8.0)')
    ap.add_argument('--duid', default=None)
    ap.add_argument('--mac', default='64:1c:ae:%02x:%02x:%02x' % tuple(random.randrange(256) for _ in range(3)))
    ap.add_argument('--devmode', action='store_true', help='start with developer mode already on')
    ap.add_argument('--host-ip', default=None, help='developer mode Host PC IP to start with')
    ap.add_argument('--auto-allow', action='store_true', help='answer "Allow" to remote pairing by itself')
    ap.add_argument('--ca-out', default=os.path.join(tempfile.gettempdir(), 'helm-samsung-sim-ca'))
    ap.add_argument('--screen-port', type=int, default=8090)
    ap.add_argument('--cloud-port', type=int, default=8095)
    ap.add_argument('--wol-port', type=int, default=9)
    args = ap.parse_args()
    args.ip = args.ip or local_ip()
    TVSTATE = TV(args)
    CLOUD = Cloud(args.ca_out)

    servers = [
        (ThreadingHTTP((args.bind, 8001), TvHttp), 'REST + remote (ws)'),
        (ThreadingHTTP((args.bind, 8002), SecureTvHttp), 'remote (wss)'),
        (ThreadingHTTP((args.bind, args.screen_port), ControlHttp), 'TV screen'),
        (ThreadingHTTP((args.bind, args.cloud_port), CloudHttp), 'Samsung cloud (simulated)'),
    ]
    ctx = tls_context()
    servers[1][0].socket = ctx.wrap_socket(servers[1][0].socket, server_side=True)
    for srv, _ in servers:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    global SDBD
    SDBD = Sdbd(args.bind)
    SDBD.update()
    threading.Thread(target=wol_listener, args=(args.wol_port,), daemon=True).start()

    print('Simulated Samsung TV "%s" (%s, Tizen %s) at %s' % (args.name, args.model, args.tizen, args.ip))
    print('  DUID %s  MAC %s' % (TVSTATE.duid, args.mac))
    print('  TV screen and controls:  http://%s:%d/' % (args.ip, args.screen_port))
    print('  For Helm, run it with:')
    print('    HELM_SAMSUNG_SIGNIN_URL=http://%s:%d/accounts/signInGate \\' % (args.ip, args.cloud_port))
    print('    HELM_SAMSUNG_CERT_URL=http://%s:%d \\' % (args.ip, args.cloud_port))
    print('    HELM_SAMSUNG_CA_DIR=%s' % args.ca_out)
    sys.stdout.flush()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
