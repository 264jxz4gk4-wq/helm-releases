#!/usr/bin/env python3
"""
End-to-end test of easy connecting (easyconnect.py): finding TVs by mDNS,
pairing with only the code, reconnecting after a restart, finding a TV that
moved. Runs its own net_sim.py.

    python3 test_connect.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
HOME = tempfile.mkdtemp(prefix='fake-adb-net-')
os.environ['FAKE_ADB_HOME'] = HOME
A, B, C, E = '127.0.0.41', '127.0.0.42', '127.0.0.43', '127.0.0.45'
os.environ['HELM_MDNS_TARGETS'] = ','.join((A, B, C, E))
sys.path.insert(0, ROOT)

from flask import Flask  # noqa: E402
import easyconnect  # noqa: E402

ADB = os.path.join(HERE, 'adb')
app = Flask(__name__)
app.register_blueprint(easyconnect.make_blueprint(get_adb=lambda: ADB))
c = app.test_client()
PASS, FAIL = [], []


def check(name, cond, detail=''):
    (PASS if cond else FAIL).append(name)
    print(('  ok   ' if cond else '  FAIL ') + name + ('' if cond else '  -> %s' % (detail,)), flush=True)


def make_tv(ip, sdk, model, maker, net):
    subprocess.run([sys.executable, os.path.join(HERE, 'fake_adb.py'), 'make-tv', ip + ':5555', '--sdk', str(sdk),
                    '--model', model, '--maker', maker], check=True)
    edit(ip, lambda st: st.update(net=net))


def path(ip):
    return os.path.join(HOME, ip + '_5555', 'state.json')


def state(ip):
    return json.load(open(path(ip)))


def edit(ip, fn):
    s = json.load(open(path(ip)))
    fn(s)
    json.dump(s, open(path(ip), 'w'))


def get(p):
    return c.get(p).get_json()


def post(p, b):
    return c.post(p, json=b).get_json()


make_tv(A, 34, 'Chromecast HD', 'Google', {'classic': False, 'wd': True, 'connect_port': 37001, 'paired': False,
                                          'serial': '28031HFDD0041', 'name': 'Living Room TV'})
make_tv(B, 28, 'AFTKA', 'Amazon', {'classic': True, 'cast': False})
make_tv(C, 34, 'onn. 4K Plus', 'onn', {'classic': False, 'wd': False, 'name': 'Bedroom TV'})
make_tv(E, 34, 'TCL 55S', 'TCL', {'classic': True, 'wd': False, 'name': 'Den TV', 'serial': 'TCL0045'})
sim = subprocess.Popen([sys.executable, os.path.join(HERE, 'net_sim.py')], env=dict(os.environ))
time.sleep(1.5)
try:
    print('\n1. Finding TVs')
    t0 = time.time()
    d = get('/connect/discover')
    took = time.time() - t0
    by = {t['ip']: t for t in d['tvs']}
    check('Google TVs are found by name, even before pairing', by.get(A, {}).get('name') == 'Living Room TV' and
          by.get(C, {}).get('name') == 'Bedroom TV', by)
    check("a TV with wireless debugging shows its connect port", by[A]['connect'] == A + ':37001' and
          by[A]['serial'] == '28031HFDD0041' and by[A]['adb5555'] is False, by[A])
    check('a TV with wireless debugging off has no adb port', by[C]['connect'] is None and by[C]['adb5555'] is False)
    check("a Fire TV (classic network debugging) answers on 5555", get('/connect/discover') and
          easyconnect.port_open(B, 5555))
    check('finding takes a couple of seconds', took < 6, took)

    print('\n2. Pairing with only the code')
    r = post('/connect/fix', {'ip': A})
    check('a TV that was never paired asks for the code', r.get('kind') == 'needs_pairing' and r.get('name') == 'Living Room TV', r)
    r = post('/connect/pair', {'code': '123456', 'ip': A})
    check('without the pairing screen open, Helm says what to open', r.get('kind') == 'no_pairing_screen', r)
    check('...and the TV list shows nobody pairing', get('/connect/pairing')['tvs'] == [])
    edit(A, lambda st: st['net'].update(pairing={'port': 41234, 'code': '482913'}))
    p = get('/connect/pairing')['tvs']
    check('when the TV opens its pairing screen, Helm sees it (name and address)', len(p) == 1 and p[0]['ip'] == A and
          p[0]['pairing'] == A + ':41234' and p[0]['name'] == 'Living Room TV', p)
    r = post('/connect/pair', {'code': '111111'})
    check('a wrong code is explained', r.get('kind') == 'pair_failed' and "didn't work" in r.get('error', ''), r)
    r = post('/connect/pair', {'code': '482913'})
    check('the right code pairs and connects: no address to type', r.get('success') and r.get('ip') == A and
          r.get('model') == 'Chromecast HD', r)
    st = state(A)['net']
    check('the TV is switched to port 5555 for the rest of Helm', st.get('paired') and st.get('tcpip') and
          easyconnect.port_open(A, 5555), st)

    print('\n3. After the TV restarts')
    subprocess.run([ADB, 'reboot-tv', A + ':5555'])
    time.sleep(0.8)
    check('5555 is closed again (as on a real TV)', not easyconnect.port_open(A, 5555))
    r = post('/connect/fix', {'ip': A})
    check('Helm reconnects on its own, no code', r.get('success') and r.get('how') == 'wireless', r)
    check('...on the new wireless debugging port', state(A)['net']['connect_port'] != 37001 and state(A)['net']['tcpip'])
    r = post('/connect/fix', {'ip': A})
    check('and when 5555 is already open it just connects', r.get('success') and r.get('how') == '5555', r)

    print('\n4. TVs that need a step first')
    r = post('/connect/fix', {'ip': C})
    check('wireless debugging off is explained, with the TV name', r.get('kind') == 'wireless_off' and r.get('name') == 'Bedroom TV', r)
    r = post('/connect/fix', {'ip': '127.0.0.49'})
    check('nothing at the address is explained', r.get('kind') == 'not_found', r)
    edit(A, lambda st: st['net'].update(pairing={'port': 41235, 'code': '000111'}))
    edit(C, lambda st: st['net'].update(wd=True, connect_port=38002, pairing={'port': 41236, 'code': '222333'}, serial='ONN43'))
    time.sleep(0.6)
    r = post('/connect/pair', {'code': '222333'})
    check('two TVs showing codes: Helm asks which one', r.get('kind') == 'several' and len(r.get('tvs', [])) == 2, r)
    r = post('/connect/pair', {'code': '222333', 'ip': C})
    check('...and pairs the chosen one', r.get('success') and r.get('ip') == C, r)
    edit(A, lambda st: st['net'].update(pairing=None))
    edit(E, lambda st: st['net'].update(wd=True, connect_port=39003, pairing={'port': 41300, 'code': '777888'}))
    time.sleep(0.6)
    r = post('/connect/pair', {'code': '777888', 'address': E + ':41300'})
    check('typing the address yourself still works', r.get('success') and r.get('ip') == E, r)

    print('\n5. A TV whose address changed')
    r = post('/connect/locate', {'ip': '127.0.0.40', 'serial': '28031HFDD0041'})
    check('found again by its serial number', r.get('success') and r.get('ip') == A and r.get('how') == 'serial', r)
    r = post('/connect/locate', {'ip': '127.0.0.40', 'name': 'bedroom tv'})
    check('or by its name', r.get('success') and r.get('ip') == C, r)
    r = post('/connect/locate', {'ip': A, 'serial': 'NOPE', 'name': 'nobody'})
    check('a TV that is nowhere is explained', r.get('success') is False)

    print('\n6. Staying connected after restarts')
    r = post('/connect/keep', {'ip': B})
    check('Android 9 (no wireless debugging) is explained', r.get('kind') == 'old_android', r)
    edit(E, lambda st: st['net'].update(pairing=None, paired=False))
    r = post('/connect/keep', {'ip': E})
    st = state(E)
    check('on Android 11+, Helm turns on wireless debugging and opens Developer options', r.get('state') == 'needs_code' and
          st['settings']['global'].get('adb_wifi_enabled') == '1' and
          any('APPLICATION_DEVELOPMENT_SETTINGS' in x or 'android.settings' in x for x in st.get('opened', []) + [json.dumps(st.get('events'))]),
          (r, st['settings']['global'], st.get('opened')))
    st = get('/connect/status?ip=' + A)
    check('status: a paired TV will reconnect after restarts', st.get('paired') is True and st.get('sdk') == 34 and
          st.get('serial') == '28031HFDD0041', st)
    st = get('/connect/status?ip=' + B)
    check('status: an older Fire TV has no wireless debugging', st.get('paired') is False and st.get('sdk') == 28, st)
    r = post('/connect/keep', {'ip': A})
    check('a TV that is already paired says so', r.get('state') == 'paired', r)
finally:
    sim.terminate()

print('\n%d passed, %d failed' % (len(PASS), len(FAIL)))
sys.exit(1 if FAIL else 0)
