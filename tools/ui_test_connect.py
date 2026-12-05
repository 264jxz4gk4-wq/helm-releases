#!/usr/bin/env python3
"""
Clicks through easy connecting in a real browser (Playwright): finding a
Google TV by name, pairing with only the code, reconnecting by itself after
the TV restarts or gets a new address, and "Stay connected after restarts".
Uses samsung-sim/dev_server.py with simulated Android TVs (android-sim).

    FAKE_ADB_HOME=/tmp/fc python3 android-sim/net_sim.py &
    FAKE_ADB_HOME=/tmp/fc HELM_MDNS_TARGETS=127.0.0.51,127.0.0.52,127.0.0.53 \
        python3 samsung-sim/dev_server.py --adb android-sim/adb &
    FAKE_ADB_HOME=/tmp/fc python3 ui_test_connect.py
"""
import json
import os
import shutil
import subprocess
import sys
import time

from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ['FAKE_ADB_HOME']
SHOTS = os.environ.get('SHOTS', '/root/work/shots/connect')
ADB = os.path.join(HERE, 'android-sim', 'adb')
A, E, MOVED = '127.0.0.51', '127.0.0.52', '127.0.0.53'
os.makedirs(SHOTS, exist_ok=True)
PASS, FAIL = [], []


def check(name, cond, detail=''):
    (PASS if cond else FAIL).append(name)
    print(('  ok   ' if cond else '  FAIL ') + name + ('' if cond else '  -> %s' % (detail,)), flush=True)


def path(ip):
    return os.path.join(HOME, ip + '_5555', 'state.json')


def state(ip):
    return json.load(open(path(ip)))


def edit(ip, fn):
    s = json.load(open(path(ip)))
    fn(s)
    json.dump(s, open(path(ip), 'w'))


def make_tv(ip, sdk, model, maker, net):
    subprocess.run([sys.executable, os.path.join(HERE, 'android-sim', 'fake_adb.py'), 'make-tv', ip + ':5555', '--sdk',
                    str(sdk), '--model', model, '--maker', maker], check=True)
    edit(ip, lambda st: st.update(net=net))


def wait_for(fn, timeout=30, step=0.3):
    t = time.time()
    while time.time() - t < timeout:
        try:
            v = fn()
        except Exception:
            v = None
        if v:
            return v
        time.sleep(step)
    return None


make_tv(A, 34, 'Chromecast HD', 'Google', {'classic': False, 'wd': True, 'connect_port': 37051, 'paired': False,
                                          'serial': 'GTV0051', 'name': 'Living Room TV'})
make_tv(E, 34, 'TCL 55S', 'TCL', {'classic': True, 'wd': False, 'serial': 'TCL0052', 'name': 'Den TV'})
time.sleep(1.0)

with sync_playwright() as pw:
    browser = pw.chromium.launch()
    ctx = browser.new_context(viewport={'width': 1280, 'height': 900}, color_scheme='dark')
    page = ctx.new_page()
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.goto('http://localhost:5001/')
    page.wait_for_timeout(500)

    print('\nFinding and pairing a Google TV')
    page.click('button:has-text("Find my TV")')
    check('Find my TV lists the Google TV by name', wait_for(lambda: 'Living Room TV' in page.inner_text('#onboarding-content'), 40),
          page.inner_text('#onboarding-content'))
    check('...saying it needs to be paired once', 'Pair once with a code' in page.inner_text('#onboarding-content'))
    page.screenshot(path=os.path.join(SHOTS, '1-found.png'))
    page.click('#onboarding-content .saved-device:has-text("Living Room TV")')
    check('choosing it opens the pairing screen', wait_for(lambda: page.locator('#pair-code').count() == 1, 15))
    check('Helm waits for the TV to show a code', wait_for(lambda: 'Looking for Living Room TV' in page.inner_text('#pair-find'), 5),
          page.inner_text('#pair-find'))
    edit(A, lambda st: st['net'].update(pairing={'port': 41051, 'code': '640218'}))
    check('when the TV shows the code, Helm says so by name', wait_for(
        lambda: 'Living Room TV is showing a code' in page.inner_text('#pair-find'), 15), page.inner_text('#pair-find'))
    page.screenshot(path=os.path.join(SHOTS, '2-pairing.png'))
    page.fill('#pair-code', '640219')
    page.click('#pair-btn')
    check('a wrong code is explained', wait_for(lambda: "didn't work" in page.inner_text('#pair-status'), 30), page.inner_text('#pair-status'))
    edit(A, lambda st: st['net'].update(pairing={'port': 41052, 'code': '640218'}))
    time.sleep(0.6)
    page.fill('#pair-code', '640218')
    page.click('#pair-btn')
    check('the right code pairs and connects, no address typed', wait_for(
        lambda: 'Chromecast HD' in page.inner_text('#device-name'), 40), page.inner_text('#device-name'))
    check('the TV is on port 5555 for the rest of Helm', state(A)['net'].get('tcpip') is True)
    page.wait_for_timeout(2500)
    check('no "stay connected" card: it already reconnects after restarts', page.inner_text('#stay-box').strip() == '')
    page.screenshot(path=os.path.join(SHOTS, '3-connected.png'))

    print('\nAfter a restart, and after a new address')
    subprocess.run([ADB, 'reboot-tv', A + ':5555'])
    time.sleep(0.8)
    page.reload()
    check('reopening Helm reconnects to the restarted TV by itself', wait_for(
        lambda: page.evaluate("document.body.className").find('conn-on') >= 0 and 'Chromecast' in page.inner_text('#device-name'), 40))
    check('...without asking for a code', page.locator('#pair-code').count() == 0)
    shutil.copytree(os.path.join(HOME, A + '_5555'), os.path.join(HOME, MOVED + '_5555'))
    open(os.path.join(HOME, A + '_5555', 'off'), 'w').close()
    edit(MOVED, lambda st: st['net'].update(tcpip=False))
    time.sleep(0.8)
    page.reload()
    check('a TV with a new address is found again by itself', wait_for(
        lambda: MOVED in page.inner_text('#device-ip'), 60), page.inner_text('#connected-view') if page.locator('#connected-view').is_visible() else 'not connected')
    check('...and Helm remembers the new address', wait_for(lambda: any(d['ip'] == MOVED for d in json.loads(
        page.evaluate("localStorage.getItem('savedDevices')"))), 5))

    print('\nStay connected after restarts (a TV on port 5555)')
    page.click('#connected-view button:has-text("Disconnect")')
    page.fill('#ip-input', E)
    page.click('#connect-btn')
    check('a TV with network debugging connects as before', wait_for(lambda: 'TCL 55S' in page.inner_text('#device-name'), 30))
    check('Helm offers "Stay connected after the TV restarts"', wait_for(
        lambda: 'Stay connected' in page.inner_text('#stay-box'), 20), page.inner_text('#stay-box'))
    page.screenshot(path=os.path.join(SHOTS, '4-stay.png'))
    page.click('#stay-box button:has-text("Set up")')
    check('Set up turns on wireless debugging and opens Developer options on the TV', wait_for(
        lambda: state(E)['settings']['global'].get('adb_wifi_enabled') == '1' and page.locator('#pair-code').count() == 1, 20))
    edit(E, lambda st: st['net'].update(wd=True, connect_port=38052, pairing={'port': 41053, 'code': '112358'}))
    check('...then the pairing screen finds the TV', wait_for(lambda: 'showing a code' in page.inner_text('#pair-find'), 15))
    page.fill('#pair-code', '112358')
    page.click('#pair-btn')
    check('after the code, the card goes away', wait_for(lambda: state(E)['net'].get('paired') and
                                                         page.inner_text('#stay-box').strip() == '', 40))

    print('\nPhone width')
    page.set_viewport_size({'width': 390, 'height': 844})
    page.click('button:has-text("Pair with a code")') if page.locator('button:has-text("Pair with a code")').is_visible() else None
    page.evaluate('openOverlay(); openPairingFlow()')
    page.wait_for_timeout(500)
    check('the pairing sheet fits a phone', page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1'))
    page.screenshot(path=os.path.join(SHOTS, '5-phone-pair.png'))
    check('no JavaScript errors', not errors, errors)
    browser.close()

print('\n%d passed, %d failed' % (len(PASS), len(FAIL)))
sys.exit(1 if FAIL else 0)
