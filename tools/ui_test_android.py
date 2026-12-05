#!/usr/bin/env python3
"""
Clicks through app updates and "Move to a new TV" in a real browser
(Playwright), against samsung-sim/dev_server.py with simulated Android TVs
(android-sim/fake_adb.py). Screenshots go to SHOTS.

    FAKE_ADB_HOME=/tmp/fa python3 samsung-sim/dev_server.py --fixtures FIX --adb android-sim/adb --frame-apk FIX/HelmFrame.apk &
    FAKE_ADB_HOME=/tmp/fa FIX=FIX python3 ui_test_android.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time

from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, 'android-sim'))
from make_apk import make_apk  # noqa: E402

FIX = os.environ.get('FIX', '/root/work/fixtures/android')
HOME = os.environ['FAKE_ADB_HOME']
SHOTS = os.environ.get('SHOTS', '/root/work/shots/android')
ADB = os.path.join(HERE, 'android-sim', 'adb')
OLD, NEW = '127.0.0.21', '127.0.0.22'
os.makedirs(SHOTS, exist_ok=True)
PASS, FAIL = [], []


def check(name, cond, detail=''):
    (PASS if cond else FAIL).append(name)
    print(('  ok   ' if cond else '  FAIL ') + name + ('' if cond else '  -> %s' % (detail,)), flush=True)


def adb(ip, *a):
    return subprocess.run([ADB, '-s', ip + ':5555'] + list(a), capture_output=True, text=True).stdout


def state(ip):
    return json.load(open(os.path.join(HOME, ip + '_5555', 'state.json')))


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


for ip, abis, sdk, model in ((OLD, 'arm64-v8a,armeabi-v7a', 34, 'Chromecast with Google TV'),
                             (NEW, 'armeabi-v7a,armeabi', 34, 'onn. 4K Plus Streaming')):
    subprocess.run([sys.executable, os.path.join(HERE, 'android-sim', 'fake_adb.py'), 'make-tv', ip + ':5555',
                    '--abis', abis, '--sdk', str(sdk), '--model', model, '--maker', 'Google' if ip == OLD else 'onn'],
                   check=True)
adb(OLD, 'install', '-r', os.path.join(FIX, 'NewPipe_v0.28.0.apk'))
adb(OLD, 'install', '-r', os.path.join(FIX, 'aerial-views-1.8.5.apk'))
adb(OLD, 'install', '-r', os.path.join(FIX, 'HelmFrame.apk'))
f = tempfile.NamedTemporaryFile(suffix='.apk', delete=False)
f.write(make_apk('com.stremio.one', 50000001, '1.12.1', 'Stremio'))
f.close()
adb(OLD, 'install', '-r', f.name)
p = os.path.join(HOME, OLD + '_5555', 'state.json')
s = json.load(open(p))
s['packages']['com.stremio.one']['installer'] = 'com.android.vending'
json.dump(s, open(p, 'w'))
adb(OLD, 'shell', 'settings put secure screensaver_components com.helm.frame/.FrameDream')
pics = os.path.join(HOME, OLD + '_5555', 'fs', 'sdcard', 'Pictures', 'HelmFrame')
os.makedirs(pics)
for n in ('20260704_101500_a1b2.jpg', '20260705_183000_c3d4.jpg'):
    open(os.path.join(pics, n), 'wb').write(b'\xff\xd8' + os.urandom(2000))

with sync_playwright() as pw:
    browser = pw.chromium.launch()
    ctx = browser.new_context(viewport={'width': 1280, 'height': 900}, color_scheme='dark')
    page = ctx.new_page()
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.goto('http://localhost:5001/')
    page.wait_for_timeout(500)

    print('\nUpdates')
    page.fill('#ip-input', OLD)
    page.click('#connect-btn')
    check('Helm connects to the (simulated) Google TV', wait_for(lambda: 'Chromecast' in page.inner_text('#device-name'), 20),
          page.inner_text('#device-name'))
    check('"New TV?" is on My TV', page.locator('.quick:has-text("New TV?")').is_visible())
    page.click('.nav-btn[data-page=store]')
    check('the Apps page says an update is waiting', wait_for(lambda: '1 update available' in page.inner_text('#updates-box'), 20),
          page.inner_text('#updates-box'))
    page.click('#apps-list .show-all') if page.locator('#apps-list .show-all').count() else None
    check("NewPipe's row offers the update", wait_for(lambda: page.locator('[data-upd="org.schabi.newpipe"] button:has-text("Update to v0.29.1")').count() == 1, 10))
    check('a Play Store app points to the Play Store', wait_for(lambda: page.locator('[data-upd="com.stremio.one"] button:has-text("Play Store")').count() == 1, 5))
    check('rows show the installed version', '0.28.0' in page.inner_text('#apps-list'))
    page.screenshot(path=os.path.join(SHOTS, '1-updates.png'), full_page=True)
    page.click('#updates-box button:has-text("Update all")')
    check('Update all finishes', wait_for(lambda: 'Updated 1 of 1' in page.inner_text('#onboarding-content'), 90),
          page.inner_text('#onboarding-content'))
    check('the TV has NewPipe 0.29.1', state(OLD)['packages']['org.schabi.newpipe']['version_name'] == '0.29.1')
    page.screenshot(path=os.path.join(SHOTS, '2-updated.png'))
    page.click('#onboarding-content button:has-text("Done")')
    check('then it says everything is up to date', wait_for(lambda: 'up to date' in page.inner_text('#updates-box'), 20),
          page.inner_text('#updates-box'))

    print('\nStore installs pick the build for this TV')
    btn = page.locator('#install-SmartTube')
    btn.scroll_into_view_if_needed()
    btn.click()
    check('SmartTube installs from the Store', wait_for(lambda: 'org.smarttube.stable' in state(OLD)['packages'], 90))
    check('...as the 64-bit build on a 64-bit TV', state(OLD)['packages'].get('org.smarttube.stable', {}).get('abis') == ['arm64-v8a'])

    print('\nMove to a new TV')
    page.click('.nav-btn[data-page=devices]')
    page.click('.quick:has-text("New TV?")')
    page.wait_for_selector('#bk-name')
    check('the sheet says nothing is backed up yet', 'No backups yet' in page.inner_text('#onboarding-content'))
    page.fill('#bk-name', 'Living room')
    page.click('#onboarding-content button:has-text("Back up")')
    check('the backup finishes', wait_for(lambda: 'Backed up' in page.inner_text('#onboarding-content'), 90),
          page.inner_text('#onboarding-content'))
    check('...with the apps and TV Photos', '4 apps, 2 TV Photos' in page.inner_text('#onboarding-content'),
          page.inner_text('#onboarding-content'))
    page.screenshot(path=os.path.join(SHOTS, '3-backed-up.png'))
    page.click('#onboarding-content button:has-text("Done")')
    page.click('#connected-view button:has-text("Disconnect")')
    page.fill('#ip-input', NEW)
    page.click('#connect-btn')
    check('Helm connects to the new (32-bit) TV', wait_for(lambda: 'onn' in page.inner_text('#device-name'), 20))
    page.click('.quick:has-text("New TV?")')
    page.wait_for_selector('#onboarding-content button:has-text("Restore")')
    check('the backup is listed', 'Living room' in page.inner_text('#onboarding-content') and
          '2 photos' in page.inner_text('#onboarding-content'), page.inner_text('#onboarding-content'))
    page.click('#onboarding-content button:has-text("Restore")')
    page.wait_for_selector('.rs-app')
    check('every app can be picked', page.locator('.rs-app').count() == 4)
    page.screenshot(path=os.path.join(SHOTS, '4-pick.png'))
    page.click('#onboarding-content .btn-row button:has-text("Restore")')
    check('the restore finishes', wait_for(lambda: 'Installed 4 of 4 apps' in page.inner_text('#onboarding-content'), 120),
          page.inner_text('#onboarding-content'))
    txt = page.inner_text('#onboarding-content')
    check("SmartTube's 64-bit copy is swapped for the newest 32-bit build", 'newest build for this TV' in txt and
          state(NEW)['packages']['org.smarttube.stable']['abis'] == ['armeabi-v7a'], txt)
    check('TV Photos move', 'TV Photos: 2 photos' in txt and 'com.helm.frame' in state(NEW)['packages'], txt)
    check('the screensaver setting moves', state(NEW)['settings']['secure'].get('screensaver_components') == 'com.helm.frame/.FrameDream')
    page.screenshot(path=os.path.join(SHOTS, '5-restored.png'))
    page.click('#onboarding-content button:has-text("Done")')

    print('\nPhone width')
    page.set_viewport_size({'width': 390, 'height': 844})
    page.click('.nav-btn[data-page=store]')
    page.wait_for_timeout(2500)
    check('no sideways scrolling on a phone', page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1'))
    page.screenshot(path=os.path.join(SHOTS, '6-phone.png'), full_page=True)
    page.click('.nav-btn[data-page=devices]')
    page.click('.quick:has-text("New TV?")')
    page.wait_for_timeout(800)
    check('the Move sheet fits a phone', page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1'))
    page.screenshot(path=os.path.join(SHOTS, '7-phone-move.png'))
    check('no JavaScript errors', not errors, errors)
    browser.close()

print('\n%d passed, %d failed' % (len(PASS), len(FAIL)))
sys.exit(1 if FAIL else 0)
