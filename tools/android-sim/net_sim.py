#!/usr/bin/env python3
"""
net_sim.py - the network side of the simulated Android TVs (fake_adb.py):
each TV answers mDNS questions on its own address (Google Cast name, Android
TV Remote, and, with wireless debugging on, _adb-tls-connect and, while the
pairing screen is open, _adb-tls-pairing), and its ports really open and
close (5555, the wireless debugging ports), so Helm's probes see what a real
TV would show.

    FAKE_ADB_HOME=/tmp/fa python3 net_sim.py
Point Helm at the TVs with HELM_MDNS_TARGETS=127.0.0.41,127.0.0.42 (real TVs
answer the multicast group; these listen on their own addresses).
"""
import json
import os
import socket
import struct
import sys
import threading
import time

HOME = os.environ.get('FAKE_ADB_HOME', '/tmp/fake-adb')


def qname(name):
    out = b''
    for part in name.rstrip('.').split('.'):
        out += bytes([len(part)]) + part.encode()
    return out + b'\0'


def rr(name, rtype, data, ttl=120):
    return qname(name) + struct.pack('>HHIH', rtype, 0x8001, ttl, len(data)) + data


def read_questions(data):
    qd = struct.unpack_from('>H', data, 4)[0]
    off, out = 12, []
    for _ in range(qd):
        labels = []
        while data[off]:
            n = data[off]
            labels.append(data[off + 1:off + 1 + n].decode())
            off += 1 + n
        off += 1
        out.append('.'.join(labels).lower())
        off += 4
    return out


def load():
    tvs = {}
    if not os.path.isdir(HOME):
        return tvs
    for d in os.listdir(HOME):
        p = os.path.join(HOME, d, 'state.json')
        if not os.path.exists(p):
            continue
        try:
            st = json.load(open(p))
        except ValueError:
            continue
        st['_off'] = os.path.exists(os.path.join(HOME, d, 'off'))
        tvs[d.rsplit('_', 1)[0]] = st
    return tvs


def announced(ip, st):
    """[(service, instance, port, txt)] this TV announces right now."""
    if st['_off']:
        return []
    n = st.get('net', {'classic': True})
    out = []
    name = n.get('name') or st.get('model') or 'Android TV'
    if n.get('cast', True):
        out.append(('_googlecast._tcp.local', 'Google-TV-%s' % ip.replace('.', ''), 8009,
                    {'fn': name, 'md': st.get('model', ''), 'id': 'abc' + ip.replace('.', '')}))
        out.append(('_androidtvremote2._tcp.local', name, 6466, {}))
    serial = n.get('serial', 'SERIAL')
    if n.get('wd'):
        out.append(('_adb-tls-connect._tcp.local', 'adb-%s-ab12Cd' % serial, n['connect_port'], {}))
    if n.get('pairing'):
        out.append(('_adb-tls-pairing._tcp.local', 'adb-%s-ab12Cd' % serial, n['pairing']['port'], {}))
    return out


def answer(ip, st, questions):
    ans, add = [], []
    host = 'tv-%s.local' % ip.replace('.', '-')
    for svc, inst, port, txt in announced(ip, st):
        if svc.lower() not in questions:
            continue
        full = '%s.%s' % (inst, svc)
        ans.append(rr(svc, 12, qname(full)))
        add.append(rr(full, 33, struct.pack('>HHH', 0, 0, port) + qname(host)))
        t = b''.join(bytes([len(k) + 1 + len(v)]) + ('%s=%s' % (k, v)).encode() for k, v in txt.items()) or b'\0'
        add.append(rr(full, 16, t))
    if not ans:
        return None
    add.append(rr(host, 1, socket.inet_aton(ip)))
    return struct.pack('>HHHHHH', 0, 0x8400, 0, len(ans), 0, len(add)) + b''.join(ans) + b''.join(add)


def mdns_listener(ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((ip, 5353))
    while True:
        data, addr = s.recvfrom(4096)
        try:
            qs = read_questions(data)
        except (IndexError, struct.error, UnicodeDecodeError):
            continue
        st = load().get(ip)
        if not st:
            continue
        r = answer(ip, st, qs)
        if r:
            s.sendto(r, addr)


class Ports(object):
    """Opens and closes the TV's TCP ports to match its state."""

    def __init__(self):
        self.open = {}

    def want(self, tvs):
        out = set()
        for ip, st in tvs.items():
            if st['_off']:
                continue
            n = st.get('net', {'classic': True})
            if n.get('classic') or n.get('tcpip'):
                out.add((ip, 5555))
            if n.get('wd'):
                out.add((ip, n['connect_port']))
            if n.get('pairing'):
                out.add((ip, n['pairing']['port']))
        return out

    def sync(self, tvs):
        want = self.want(tvs)
        for key in list(self.open):
            if key not in want:
                sock = self.open.pop(key)
                try:
                    sock.shutdown(socket.SHUT_RDWR)  # wakes the accept() thread so the port really closes
                except OSError:
                    pass
                sock.close()
        for key in want - set(self.open):
            s = socket.socket()
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(key)
                s.listen(16)
            except OSError:
                continue
            self.open[key] = s
            threading.Thread(target=self.accept, args=(s,), daemon=True).start()

    @staticmethod
    def accept(s):
        while True:
            try:
                c, _ = s.accept()
                c.close()
            except OSError:
                return


def main():
    started = set()
    ports = Ports()
    print('Simulated Android TV network (mDNS + ports) for', HOME, flush=True)
    while True:
        tvs = load()
        for ip in tvs:
            if ip not in started:
                threading.Thread(target=mdns_listener, args=(ip,), daemon=True).start()
                started.add(ip)
        ports.sync(tvs)
        time.sleep(0.3)


if __name__ == '__main__':
    main()
