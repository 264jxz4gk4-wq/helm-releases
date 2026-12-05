"""
easyconnect.py - make connecting to Android TVs as easy as it can be.

  * Finding TVs: Google TVs, onn. and Chromecasts announce themselves on the
    network (mDNS: _googlecast._tcp, _androidtvremote2._tcp) with their names,
    whether or not developer options are on. With wireless debugging on they
    also announce _adb-tls-connect._tcp, and while the TV shows "Pair device
    with pairing code" they announce _adb-tls-pairing._tcp with its address.
  * Pairing with just the code: Helm finds the pairing address itself (the
    random port the TV shows), pairs, finds the TV's (also random) connect
    port, connects, and switches the TV to the classic port 5555 that the
    rest of Helm uses (adb tcpip 5555).
  * Staying connected: after the TV restarts, 5555 closes and wireless
    debugging moves to a new port. Paired once, Helm finds the new port and
    reopens 5555 on its own, without a code.
  * A TV whose IP address changed is found again by its name, serial number
    or network (MAC) address.

Flask blueprint, used by the Mac and Windows servers:
    make_blueprint(get_adb)
"""
import os
import re
import socket
import struct
import subprocess
import threading
import time

from flask import Blueprint, jsonify, request

IP_RE = re.compile(r'^[0-9]{1,3}(\.[0-9]{1,3}){3}$')
ADDR_RE = re.compile(r'^([0-9]{1,3}(?:\.[0-9]{1,3}){3}):([0-9]{1,5})$')
CODE_RE = re.compile(r'^[0-9]{6}$')
PAIRING = '_adb-tls-pairing._tcp.local'
CONNECT = '_adb-tls-connect._tcp.local'
SERVICES = [PAIRING, CONNECT, '_googlecast._tcp.local', '_androidtvremote2._tcp.local']
# Extra addresses to ask directly (besides the multicast group); used by the simulator tests.
MDNS_TARGETS = [t for t in os.environ.get('HELM_MDNS_TARGETS', '').split(',') if t]


# ===================================================================== mDNS
def _qname(name):
    out = b''
    for part in name.rstrip('.').split('.'):
        out += bytes([len(part)]) + part.encode()
    return out + b'\0'


def _read_name(data, off, depth=0):
    labels = []
    while True:
        if off >= len(data) or depth > 20:
            raise ValueError('bad name')
        n = data[off]
        if n == 0:
            return '.'.join(labels), off + 1
        if n & 0xC0 == 0xC0:
            ptr = struct.unpack_from('>H', data, off)[0] & 0x3FFF
            rest, _ = _read_name(data, ptr, depth + 1)
            labels.append(rest)
            return '.'.join(l for l in labels if l), off + 2
        labels.append(data[off + 1:off + 1 + n].decode('utf-8', 'replace'))
        off += 1 + n


def parse_mdns(data):
    """All resource records in one mDNS message: [(name, type, value)]."""
    qd, an, ns, ar = struct.unpack_from('>HHHH', data, 4)
    off = 12
    for _ in range(qd):
        _, off = _read_name(data, off)
        off += 4
    out = []
    for _ in range(an + ns + ar):
        name, off = _read_name(data, off)
        rtype, _cls, _ttl, rdlen = struct.unpack_from('>HHIH', data, off)
        off += 10
        rd = data[off:off + rdlen]
        if rtype == 12:      # PTR
            out.append((name, 'PTR', _read_name(data, off)[0]))
        elif rtype == 33:    # SRV
            port = struct.unpack_from('>H', rd, 4)[0]
            out.append((name, 'SRV', (_read_name(data, off + 6)[0], port)))
        elif rtype == 16:    # TXT
            kv, p = {}, 0
            while p < len(rd):
                ln = rd[p]
                s = rd[p + 1:p + 1 + ln].decode('utf-8', 'replace')
                if '=' in s:
                    k, v = s.split('=', 1)
                    kv[k] = v
                p += 1 + ln
            out.append((name, 'TXT', kv))
        elif rtype == 1 and rdlen == 4:  # A
            out.append((name, 'A', socket.inet_ntoa(rd)))
        off += rdlen
    return out


def mdns_browse(services=SERVICES, timeout=1.6, targets=None):
    """Instances of the given services: [{'service', 'instance', 'ip', 'port', 'txt', 'host'}]."""
    q = struct.pack('>HHHHHH', 0, 0, len(services), 0, 0, 0)
    for s in services:
        q += _qname(s) + struct.pack('>HH', 12, 1)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    records = []
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        sock.settimeout(0.25)
        dests = [('224.0.0.251', 5353)] + [(t, 5353) for t in (targets if targets is not None else MDNS_TARGETS)]

        def ask():
            for d in dests:
                try:
                    sock.sendto(q, d)
                except OSError:
                    pass
        ask()
        end, again = time.time() + timeout, time.time() + timeout / 3
        while time.time() < end:
            if again and time.time() > again:
                ask()           # UDP: ask a second time
                again = None
            try:
                data, addr = sock.recvfrom(9000)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                records.extend((addr[0],) + r for r in parse_mdns(data))
            except (ValueError, struct.error, IndexError):
                continue
    finally:
        sock.close()
    ptr = {}
    srv, txt, a = {}, {}, {}
    for src, name, t, v in records:
        low = name.lower()
        if t == 'PTR' and low in [s.lower() for s in services]:
            ptr[v] = (name, src)
        elif t == 'SRV':
            srv[low] = v
        elif t == 'TXT':
            txt[low] = v
        elif t == 'A':
            a[low] = v
    out = []
    for inst, (svc, src) in ptr.items():
        host, port = srv.get(inst.lower(), (None, None))
        ip = a.get((host or '').lower()) or src
        out.append({'service': svc.lower().replace('.local', ''), 'instance': inst[:-len(svc) - 1] if inst.lower().endswith(svc.lower()) else inst,
                    'ip': ip, 'port': port, 'txt': txt.get(inst.lower(), {}), 'host': host})
    return out


# ====================================================================== adb
class Adb(object):
    def __init__(self, path):
        self.path = path

    def run(self, args, timeout=20):
        try:
            r = subprocess.run([self.path] + args, capture_output=True, text=True, timeout=timeout)
            return (r.stdout or '') + (r.stderr or '')
        except subprocess.TimeoutExpired:
            return 'timeout'
        except OSError:
            return 'adb not found'

    def mdns(self):
        """adb's own mDNS view (a second opinion; some networks only work through it)."""
        out = []
        for line in self.run(['mdns', 'services'], timeout=8).splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[1].startswith('_adb'):
                m = ADDR_RE.match(parts[2])
                if m:
                    out.append({'service': parts[1].rstrip('.').replace('.local', ''), 'instance': parts[0],
                                'ip': m.group(1), 'port': int(m.group(2)), 'txt': {}, 'host': None})
        return out

    def works(self, serial):
        return 'helm-ok' in self.run(['-s', serial, 'shell', 'echo', 'helm-ok'], timeout=8)

    def connect(self, addr):
        out = self.run(['connect', addr], timeout=10)
        return ('connected to' in out.lower() and not re.search(r'failed|unable|cannot|refused', out, re.I)), out


def port_open(ip, port, timeout=0.6):
    try:
        socket.create_connection((ip, port), timeout=timeout).close()
        return True
    except (OSError, socket.timeout):
        return False


def serial_from_instance(inst):
    """'adb-1A2B3C4D-xYz12' -> '1A2B3C4D'."""
    m = re.match(r'^adb-(.+)-[A-Za-z0-9]{6}$', inst or '')
    return m.group(1) if m else None


def make_blueprint(get_adb):
    bp = Blueprint('easyconnect', __name__)
    lock = threading.Lock()

    def adb():
        return Adb(get_adb())

    def body():
        return request.get_json(silent=True) or {}

    def services(a=None, timeout=1.6):
        found = mdns_browse(timeout=timeout)
        seen = {(f['service'], f['ip'], f['port']) for f in found}
        for f in (a or adb()).mdns():
            if (f['service'], f['ip'], f['port']) not in seen:
                found.append(f)
        return found

    def tvs(found):
        """One entry per TV address, merging what each service says."""
        by = {}
        for f in found:
            if not f['ip']:
                continue
            t = by.setdefault(f['ip'], {'ip': f['ip'], 'name': None, 'model': None, 'pairing': None, 'connect': None,
                                        'serial': None, 'kinds': []})
            t['kinds'].append(f['service'])
            if f['service'].startswith('_googlecast'):
                t['name'] = f['txt'].get('fn') or t['name']
                t['model'] = f['txt'].get('md') or t['model']
            elif f['service'].startswith('_androidtvremote2'):
                t['name'] = t['name'] or f['instance']
            elif not f['port']:
                continue
            elif f['service'].startswith('_adb-tls-pairing'):
                t['pairing'] = '%s:%d' % (f['ip'], f['port'])
            elif f['service'].startswith('_adb-tls-connect'):
                t['connect'] = '%s:%d' % (f['ip'], f['port'])
                t['serial'] = t['serial'] or serial_from_instance(f['instance'])
        return list(by.values())

    def wait_for(fn, seconds):
        end = time.time() + seconds
        while time.time() < end:
            v = fn()
            if v:
                return v
        return None

    def open_5555(a, ip, connect_addr):
        """Connected over wireless debugging: switch the TV to the classic port."""
        if not a.works(connect_addr):
            ok, out = a.connect(connect_addr)
            if not ok or not a.works(connect_addr):
                return False, out
        a.run(['-s', connect_addr, 'tcpip', '5555'], timeout=10)
        for _ in range(8):
            time.sleep(0.6)
            if port_open(ip, 5555):
                break
        ok, out = a.connect('%s:5555' % ip)
        if ok and a.works('%s:5555' % ip):
            a.run(['disconnect', connect_addr], timeout=5)  # one connection per TV keeps adb tidy
            return True, out
        return False, out

    def model(a, ip):
        out = a.run(['-s', '%s:5555' % ip, 'shell', 'getprop', 'ro.product.model'], timeout=6).strip()
        return out if out and 'error' not in out.lower() else 'Android TV'

    @bp.route('/connect/discover', methods=['GET'])
    def discover_route():
        a = adb()
        out = tvs(services(a))
        for t in out:
            t['adb5555'] = port_open(t['ip'], 5555)
        return jsonify({'success': True, 'tvs': out})

    @bp.route('/connect/pairing', methods=['GET'])
    def pairing_route():
        """TVs showing a pairing code right now (quick, for live updates while the person opens the screen)."""
        ip = str(request.args.get('ip') or '')
        found = [t for t in tvs(mdns_browse([PAIRING, '_googlecast._tcp.local', '_androidtvremote2._tcp.local'],
                                            timeout=1.0)) if t['pairing']]
        if not found:
            found = [t for t in tvs(adb().mdns()) if t['pairing']]
        if IP_RE.match(ip):
            found = [t for t in found if t['ip'] == ip]
        return jsonify({'success': True, 'tvs': found})

    @bp.route('/connect/pair', methods=['POST'])
    def pair_route():
        """Pair with only the 6-digit code; the address is found automatically.
        {code, ip?, address?}. Ends connected on ip:5555."""
        b = body()
        code = str(b.get('code') or '').strip().replace(' ', '')
        ip = str(b.get('ip') or '')
        addr = str(b.get('address') or '').strip()
        if not CODE_RE.match(code):
            return jsonify({'success': False, 'error': 'Type the 6-digit code the TV shows.'}), 400
        a = adb()
        with lock:
            if addr:
                m = ADDR_RE.match(addr)
                if not m:
                    return jsonify({'success': False, 'error': 'The address should look like 192.168.1.45:37829.'}), 400
                ip = m.group(1)
            else:
                def find():
                    ts = [t for t in tvs(services(a, timeout=1.2)) if t['pairing'] and (not IP_RE.match(ip) or t['ip'] == ip)]
                    return ts or None
                ts = wait_for(find, 6)
                if not ts:
                    return jsonify({'success': False, 'kind': 'no_pairing_screen',
                                    'error': "Helm can't see a TV showing a pairing code. On the TV, open Wireless "
                                             'debugging and choose "Pair device with pairing code", then try again '
                                             '(keep that screen open).'})
                if len(ts) > 1:
                    return jsonify({'success': False, 'kind': 'several', 'tvs': ts,
                                    'error': 'More than one TV is showing a pairing code. Choose which one.'})
                addr, ip = ts[0]['pairing'], ts[0]['ip']
            out = a.run(['pair', addr, code], timeout=25)
            if 'successfully paired' not in out.lower():
                if re.search(r'wrong password|incorrect|failed', out, re.I):
                    msg = "That code didn't work. Check the 6 digits on the TV (a new code appears each time the screen opens)."
                elif re.search(r'unable to connect|refused|timeout|no route', out, re.I):
                    msg = 'The pairing screen on the TV closed. Open "Pair device with pairing code" again and type the new code.'
                else:
                    msg = "Pairing didn't work: %s" % (out.strip()[:160] or 'no answer')
                return jsonify({'success': False, 'kind': 'pair_failed', 'error': msg})
            # Paired. Now find the TV's own connect port, connect, and switch to 5555.
            def connect_addr():
                for t in tvs(services(a, timeout=1.2)):
                    if t['ip'] == ip and t['connect']:
                        return t
                return None
            t = wait_for(connect_addr, 12)
            if not t:
                return jsonify({'success': False, 'kind': 'no_connect',
                                'error': 'Paired, but the TV stopped announcing wireless debugging. Make sure Wireless '
                                         'debugging is still on, then press Connect.'})
            ok, out = open_5555(a, ip, t['connect'])
            if not ok:
                return jsonify({'success': False, 'kind': 'no_5555',
                                'error': "Paired, but Helm couldn't open the TV's connection: %s" % out.strip()[:160]})
            return jsonify({'success': True, 'ip': ip, 'model': model(a, ip), 'serial': t.get('serial'),
                            'name': t.get('name')})

    @bp.route('/connect/fix', methods=['POST'])
    def fix_route():
        """The TV refused 5555 (usually: it restarted). If it's paired for wireless
        debugging, reopen 5555 without a code."""
        ip = str(body().get('ip') or '')
        if not IP_RE.match(ip):
            return jsonify({'success': False, 'error': 'invalid ip'}), 400
        a = adb()
        with lock:
            if port_open(ip, 5555):
                ok, out = a.connect('%s:5555' % ip)
                if ok and a.works('%s:5555' % ip):
                    return jsonify({'success': True, 'how': '5555', 'model': model(a, ip)})
            t = next((t for t in tvs(services(a)) if t['ip'] == ip), None)
            if not t:
                return jsonify({'success': False, 'kind': 'not_found',
                                'error': "The TV isn't answering. Is it on, with developer options on?"})
            if not t['connect']:
                return jsonify({'success': False, 'kind': 'wireless_off', 'name': t['name'],
                                'pairing': t['pairing'],
                                'error': 'Turn on Wireless debugging on the TV (Developer options), then try again.'})
            ok, out = a.connect(t['connect'])
            if not ok or not a.works(t['connect']):
                return jsonify({'success': False, 'kind': 'needs_pairing', 'name': t['name'], 'pairing': t['pairing'],
                                'error': 'Pair Helm with this TV once, with the code the TV shows.'})
            ok, out = open_5555(a, ip, t['connect'])
            if not ok:
                return jsonify({'success': False, 'kind': 'no_5555', 'error': out.strip()[:160]})
            return jsonify({'success': True, 'how': 'wireless', 'model': model(a, ip)})

    @bp.route('/connect/locate', methods=['POST'])
    def locate_route():
        """Find a saved TV whose IP address changed: by serial, name or MAC."""
        b = body()
        serial = str(b.get('serial') or '')
        name = str(b.get('name') or '').strip().lower()
        mac = str(b.get('mac') or '').lower()
        old = str(b.get('ip') or '')
        ts = tvs(services())
        for t in ts:
            if t['ip'] != old and ((serial and t['serial'] == serial) or (name and (t['name'] or '').lower() == name)):
                return jsonify({'success': True, 'ip': t['ip'], 'how': 'serial' if serial and t['serial'] == serial else 'name'})
        if re.match(r'^([0-9a-f]{2}:){5}[0-9a-f]{2}$', mac):
            try:
                out = subprocess.run(['arp', '-an'] if os.name != 'nt' else ['arp', '-a'], capture_output=True,
                                     text=True, timeout=5).stdout.lower()
            except (OSError, subprocess.TimeoutExpired):
                out = ''
            for line in out.splitlines():
                macs = re.findall(r'([0-9a-f]{1,2}(?:[:-][0-9a-f]{1,2}){5})', line)
                ips = re.findall(r'(\d{1,3}(?:\.\d{1,3}){3})', line)
                if macs and ips and ':'.join(x.zfill(2) for x in re.split('[:-]', macs[0])) == mac and ips[0] != old:
                    return jsonify({'success': True, 'ip': ips[0], 'how': 'mac'})
        return jsonify({'success': False, 'error': "Couldn't find the TV on the network."})

    @bp.route('/connect/status', methods=['GET'])
    def status_route():
        """Will Helm get back in after this TV restarts? (read-only)"""
        ip = str(request.args.get('ip') or '')
        if not IP_RE.match(ip):
            return jsonify({'success': False, 'error': 'invalid ip'}), 400
        a = adb()
        sdk = a.run(['-s', '%s:5555' % ip, 'shell', 'getprop', 'ro.build.version.sdk'], timeout=6).strip()
        serial = a.run(['-s', '%s:5555' % ip, 'shell', 'getprop', 'ro.serialno'], timeout=6).strip()
        out = {'success': True, 'sdk': int(sdk) if sdk.isdigit() else None, 'wireless': False, 'paired': False,
               'serial': serial if re.match(r'^[A-Za-z0-9]{4,40}$', serial) else None}
        t = next((t for t in tvs(services(a, timeout=1.2)) if t['ip'] == ip and t['connect']), None)
        if t:
            out['wireless'] = True
            ok, _ = a.connect(t['connect'])
            out['paired'] = bool(ok and a.works(t['connect']))
            if out['paired']:
                a.run(['disconnect', t['connect']], timeout=5)
        return jsonify(out)

    @bp.route('/connect/keep', methods=['POST'])
    def keep_route():
        """Connected over 5555 on Android 11+: turn on wireless debugging and open
        its pairing screen, so after one code Helm can reconnect after restarts."""
        ip = str(body().get('ip') or '')
        if not IP_RE.match(ip):
            return jsonify({'success': False, 'error': 'invalid ip'}), 400
        a = adb()
        serial = '%s:5555' % ip
        sdk = a.run(['-s', serial, 'shell', 'getprop', 'ro.build.version.sdk'], timeout=6).strip()
        if not sdk.isdigit() or int(sdk) < 30:
            return jsonify({'success': False, 'kind': 'old_android',
                            'error': 'This TV runs Android 10 or older, which has no wireless debugging. It keeps port '
                                     '5555 until it restarts; after a restart, turn network debugging on again.'})
        t = next((t for t in tvs(services(a)) if t['ip'] == ip and t['connect']), None)
        if t:
            ok, _ = a.connect(t['connect'])
            if ok and a.works(t['connect']):
                a.run(['disconnect', t['connect']], timeout=5)
                return jsonify({'success': True, 'state': 'paired'})
        a.run(['-s', serial, 'shell', 'settings', 'put', 'global', 'adb_wifi_enabled', '1'], timeout=6)
        a.run(['-s', serial, 'shell', 'am', 'start', '-a', 'android.settings.APPLICATION_DEVELOPMENT_SETTINGS'], timeout=8)
        return jsonify({'success': True, 'state': 'needs_code',
                        'message': 'Wireless debugging is on. On the TV, open Wireless debugging, choose "Pair device '
                                   'with pairing code", and type the code into Helm.'})

    return bp
