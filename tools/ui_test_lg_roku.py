#!/usr/bin/env python3
"""
Clicks through Helm's LG and Roku modes in a real browser (Playwright),
against samsung-sim/dev_server.py (Helm), lg-sim/lg_sim.py and
roku-sim/roku_sim.py. Screenshots go to SHOTS.

    python3 lg-sim/lg_sim.py --ip 127.0.0.3 &
    python3 roku-sim/roku_sim.py --ip 127.0.0.5 &
    HELM_LG_DEVMODE_URL=http://127.0.0.3:8096/secure python3 samsung-sim/dev_server.py --fixtures FIX &
    LG=127.0.0.3 ROKU=127.0.0.5 python3 ui_test_lg_roku.py
"""
import json
import os
import sys
import tempfile
import time
import urllib.request

from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, 'lg-sim'))
from make_ipk import make_ipk  # noqa: E402

LG = os.environ.get('LG', '127.0.0.3')
ROKU = os.environ.get('ROKU', '127.0.0.5')
SHOTS = os.environ.get('SHOTS', '/root/work/shots')
os.makedirs(SHOTS, exist_ok=True)
PASS, FAIL = [], []


def check(name, cond, detail=''):
    (PASS if cond else FAIL).append(name)
    print(('  ok   ' if cond else '  FAIL ') + name + ('' if cond else '  -> %s' % (detail,)), flush=True)


def sim(host, port, path, body=None):
    url = 'http://%s:%d%s' % (host, port, path)
    if path == '/sim/state':
        return json.loads(urllib.request.urlopen(url, timeout=5).read())
    req = urllib.request.Request(url, data=json.dumps(body or {}).encode(), headers={'Content-Type': 'application/json'})
    return json.loads(urllib.request.urlopen(req, timeout=5).read())


lgs = lambda path, body=None: sim(LG, 8091, path, body)
rks = lambda path, body=None: sim(ROKU, 8092, path, body)


def wait_for(fn, timeout=20, step=0.3):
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


def visible(page, sel):
    return page.locator(sel).first.is_visible()


tmp = tempfile.mkdtemp()
IPK = os.path.join(tmp, 'Helm Hello.ipk')
open(IPK, 'wb').write(make_ipk('com.helm.hello', '1.0.0', 'Helm Hello'))
ZIP = os.path.join(tmp, 'My Channel.zip')
import zipfile  # noqa: E402
with zipfile.ZipFile(ZIP, 'w') as z:
    z.writestr('manifest', 'title=My Channel\nmajor_version=1\nminor_version=2\nbuild_version=3\n')
    z.writestr('source/main.brs', 'sub Main()\nend sub\n')

with sync_playwright() as p:
    browser = p.chromium.launch()
    ctx = browser.new_context(viewport={'width': 1280, 'height': 860}, color_scheme='dark')
    page = ctx.new_page()
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.on('dialog', lambda d: d.accept())
    page.goto('http://localhost:5001/')
    page.wait_for_timeout(600)

    # ------------------------------------------------------------ LG
    print('\nLG: connecting')
    page.fill('#ip-input', LG)
    page.click('#connect-btn')
    check('Helm switches to LG mode', wait_for(lambda: page.evaluate("document.body.classList.contains('is-lg')"), 15))
    check('TV name shows', 'webOS TV OLED65C3PUA' in page.inner_text('#device-name'), page.inner_text('#device-name'))
    st = wait_for(lambda: lgs('/sim/state')['pairing'], 10)
    check('connecting asks the TV to accept Helm', bool(st), st)
    page.screenshot(path=os.path.join(SHOTS, 'lg-1-pairing.png'))
    lgs('/sim/pairing', {'id': st[0]['id'], 'accept': True})
    check('the LG card shows the paired remote', wait_for(lambda: 'Paired' in page.inner_text('#tv-status'), 10),
          page.inner_text('#tv-status'))
    check('Android-only tiles and Photos are hidden', not visible(page, '.quick.adb-only') and
          not visible(page, '.nav-btn[data-page=photos]'))
    check('Developer Mode off shows on the card', wait_for(lambda: 'Developer Mode is off' in page.inner_text('#tv-status'), 8),
          page.inner_text('#tv-status'))
    page.screenshot(path=os.path.join(SHOTS, 'lg-2-card.png'))

    print('\nLG: remote')
    page.click('.nav-btn[data-page=remote]')
    check('remote says LG remote', 'LG remote' in page.inner_text('#remote-sub'), page.inner_text('#remote-sub'))
    page.click('[data-key=up]')
    page.click('[data-key=ok]')
    check('buttons reach the TV', wait_for(lambda: lgs('/sim/state')['buttons'][-2:] == ['UP', 'ENTER'], 5),
          lgs('/sim/state')['buttons'])
    page.fill('#tv-text', u'Jellyfin é')
    page.click('#kbd-card .btn:has-text("Send")')
    check('typing reaches the TV', wait_for(lambda: lgs('/sim/state')['typed'].endswith(u'Jellyfin é'), 5),
          lgs('/sim/state')['typed'])

    print('\nLG: apps before Developer Mode')
    page.click('.nav-btn[data-page=store]')
    check('Apps opens the LG apps page', wait_for(lambda: page.evaluate("document.getElementById('page-lg-apps').classList.contains('active')"), 5))
    check('banner explains Developer Mode is off', wait_for(lambda: 'needs Developer Mode' in page.inner_text('#lgapps-ready'), 10),
          page.inner_text('#lgapps-ready'))
    check('homebrew catalog lists Homebrew Channel and YouTube AdFree', wait_for(
        lambda: 'Homebrew Channel' in page.inner_text('#lgapps-catalog') and 'YouTube AdFree' in page.inner_text('#lgapps-catalog'), 20),
        page.inner_text('#lgapps-catalog')[:300])
    check("the TV's own apps are listed with their icons", wait_for(lambda: page.evaluate(
        "[...document.querySelectorAll('#lgapps-tv img')].some(i => i.complete && i.naturalWidth > 0)"), 10))
    check('Install waits for Developer Mode', page.locator('#lgapps-catalog button:has-text("Install")').first.is_disabled())
    page.screenshot(path=os.path.join(SHOTS, 'lg-3-apps.png'), full_page=True)

    print('\nLG: Developer Mode setup')
    page.click('#lgapps-ready button:has-text("Show me how")')
    page.wait_for_selector('#lg-phrase')
    page.click('button:has-text("Open Developer Mode on the TV")')
    check('without the app, Helm opens the LG Content Store', wait_for(
        lambda: lgs('/sim/state')['screen'] == 'app:com.webos.app.discovery', 5), lgs('/sim/state')['screen'])
    lgs('/sim/install-devmode-app')
    lgs('/sim/devmode', {'on': True})
    time.sleep(0.5)
    wait_for(lambda: lgs('/sim/state')['power'] == 'on', 10)
    lgs('/sim/devmode', {'key_server': True})
    page.fill('#lg-phrase', 'WRONG1')
    page.click('#lg-phrase-btn')
    check('a wrong passphrase is explained', wait_for(lambda: "doesn't match" in page.inner_text('#lg-phrase-status'), 15),
          page.inner_text('#lg-phrase-status'))
    page.fill('#lg-phrase', lgs('/sim/state')['dev']['passphrase'])
    page.click('#lg-phrase-btn')
    check('the passphrase connects Developer Mode', wait_for(lambda: 'Developer Mode connected' in page.inner_text('#toast'), 15),
          page.inner_text('#toast'))
    check('the banner goes away', wait_for(lambda: page.inner_text('#lgapps-ready').strip() == '', 10))
    page.screenshot(path=os.path.join(SHOTS, 'lg-4-ready.png'), full_page=True)

    print('\nLG: installing')
    btn = page.locator('#lgapps-catalog .app-card:has-text("Homebrew Channel") button:has-text("Install")')
    wait_for(lambda: not btn.is_disabled(), 10)
    btn.click()
    check('the job sheet shows progress', wait_for(lambda: 'Installing' in page.inner_text('#onboarding-content'), 5))
    check('Homebrew Channel (real, from GitHub) installs', wait_for(
        lambda: 'is installed' in page.inner_text('#onboarding-content'), 120), page.inner_text('#onboarding-content'))
    page.screenshot(path=os.path.join(SHOTS, 'lg-5-installed.png'))
    page.click('#onboarding-content button:has-text("Open on TV")')
    check('"Open on TV" opens it', wait_for(lambda: lgs('/sim/state')['screen'] == 'app:org.webosbrew.hbchannel', 5),
          lgs('/sim/state')['screen'])
    check('the catalog marks it installed', wait_for(lambda: 'Update' in page.inner_text(
        '#lgapps-catalog .app-card:has-text("Homebrew Channel")'), 15))
    page.set_input_files('#ipk-input', IPK)
    check('your own .ipk installs', wait_for(lambda: 'Helm Hello is installed' in page.inner_text('#onboarding-content'), 30),
          page.inner_text('#onboarding-content'))
    page.click('#onboarding-content button:has-text("Done")')
    wait_for(lambda: page.locator('#lgapps-tv .s-tv-app.added:has-text("Helm Hello")').count() > 0, 15)
    page.click('#lgapps-tv .s-tv-app.added:has-text("Helm Hello") .s-tv-rm')
    page.click('#dialog-ok')
    check('remove works', wait_for(lambda: 'com.helm.hello' not in lgs('/sim/state')['dev_apps'], 10))
    check('the card shows days left and keep-on', wait_for(lambda: 'days left' in page.evaluate(
        "document.getElementById('tv-status').innerText"), 5), page.evaluate("document.getElementById('tv-status').innerText"))

    print('\nLG: phone width')
    page.set_viewport_size({'width': 390, 'height': 844})
    page.wait_for_timeout(400)
    check('no sideways scrolling on a phone (LG apps)', page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1'))
    page.screenshot(path=os.path.join(SHOTS, 'lg-6-phone.png'), full_page=True)
    page.set_viewport_size({'width': 1280, 'height': 860})

    # ---------------------------------------------------------- Roku
    print('\nRoku: connecting')
    page.click('.nav-btn[data-page=devices]')
    page.click('#connected-view button:has-text("Disconnect")')
    check('disconnecting clears LG mode', not page.evaluate("document.body.classList.contains('is-lg')"))
    page.fill('#ip-input', ROKU)
    page.click('#connect-btn')
    check('Helm switches to Roku mode', wait_for(lambda: page.evaluate("document.body.classList.contains('is-roku')"), 15))
    check('the Roku card says no pairing needed', wait_for(lambda: "don't need pairing" in page.inner_text('#tv-status'), 5),
          page.inner_text('#tv-status'))
    check('Developer Mode off shows', wait_for(lambda: 'Developer Mode is off' in page.inner_text('#tv-status'), 8),
          page.inner_text('#tv-status'))
    page.screenshot(path=os.path.join(SHOTS, 'roku-1-card.png'))

    print('\nRoku: remote')
    page.click('.nav-btn[data-page=remote]')
    check('remote says Roku remote', 'Roku remote' in page.inner_text('#remote-sub'))
    page.click('[data-key=down]')
    page.click('[data-key=back]')
    check('buttons reach the Roku', wait_for(lambda: rks('/sim/state')['keys'][-2:] == ['Down', 'Back'], 5), rks('/sim/state')['keys'])
    page.fill('#tv-text', 'stranger things')
    page.click('#kbd-card .btn:has-text("Send")')
    check('typing reaches the Roku', wait_for(lambda: rks('/sim/state')['typed'] == 'stranger things', 10), rks('/sim/state')['typed'])

    print('\nRoku: apps and Developer Mode')
    page.click('.nav-btn[data-page=store]')
    check('Apps opens the Roku apps page', wait_for(lambda: page.evaluate("document.getElementById('page-roku-apps').classList.contains('active')"), 5))
    check("the Roku's channels show with icons", wait_for(lambda: page.evaluate(
        "[...document.querySelectorAll('#rokuapps-tv img')].some(i => i.complete && i.naturalWidth > 0)"), 10))
    check('the sideload list has Playlet, Jellyfin and Stitch', wait_for(lambda: all(
        x in page.inner_text('#rokuapps-catalog') for x in ('Playlet', 'Jellyfin', 'Stitch')), 10))
    check('"one channel at a time" is explained', 'one' in page.inner_text('#rokuapps-slot'))
    page.click('#rokuapps-store button:has-text("Jellyfin")')
    check('store channels open in the Roku Channel Store', wait_for(lambda: rks('/sim/state')['screen'] == 'store:Jellyfin', 5),
          rks('/sim/state')['screen'])
    page.screenshot(path=os.path.join(SHOTS, 'roku-2-apps.png'), full_page=True)
    page.click('#rokuapps-ready button:has-text("Show me how")')
    page.click('button:has-text("Open Developer Settings on the Roku")')
    check('Helm presses the secret buttons and Developer Settings opens',
          wait_for(lambda: rks('/sim/state')['screen'] == 'devsettings', 10), rks('/sim/state')['screen'])
    rks('/sim/enable-installer', {'password': 'popcorn7'})
    time.sleep(0.5)
    wait_for(lambda: rks('/sim/state')['power'] == 'on', 10)
    time.sleep(0.5)
    page.click('#onboarding-content button:has-text("Check again")')
    page.wait_for_selector('#roku-pw', timeout=10000)
    page.fill('#roku-pw', 'popcorn7')
    page.click('#roku-pw-btn')
    check('the password connects', wait_for(lambda: 'Ready to sideload' in page.inner_text('#toast'), 10), page.inner_text('#toast'))

    print('\nRoku: sideloading')
    btn = page.locator('#rokuapps-catalog .app-card:has-text("Playlet") button:has-text("Install")')
    wait_for(lambda: not btn.is_disabled(), 10)
    btn.click()
    check('Playlet installs', wait_for(lambda: 'Playlet is installed' in page.inner_text('#onboarding-content'), 60),
          page.inner_text('#onboarding-content'))
    page.click('#onboarding-content button:has-text("Done")')
    check('the slot shows Playlet', wait_for(lambda: 'Playlet' in page.inner_text('#rokuapps-slot'), 10), page.inner_text('#rokuapps-slot'))
    page.set_input_files('#zip-input', ZIP)
    check('installing another asks before replacing', wait_for(lambda: 'Replace Playlet?' in page.inner_text('#dialog-content'), 5))
    page.click('#dialog-ok')
    check('your own .zip installs', wait_for(lambda: 'My Channel is installed' in page.inner_text('#onboarding-content'), 30),
          page.inner_text('#onboarding-content'))
    page.click('#onboarding-content button:has-text("Done")')
    check('the Roku has it', rks('/sim/state')['dev']['title'] == 'My Channel')
    wait_for(lambda: 'My Channel' in page.inner_text('#rokuapps-slot'), 10)
    page.click('#rokuapps-slot button:has-text("Remove")')
    page.click('#dialog-ok')
    check('remove works', wait_for(lambda: rks('/sim/state')['dev'] is None, 10))
    page.screenshot(path=os.path.join(SHOTS, 'roku-3-done.png'), full_page=True)

    print('\nRoku: errors and reopening')
    rks('/sim/limited', {'on': True})
    page.click('.nav-btn[data-page=remote]')
    page.click('[data-key=up]')
    check('a blocked Roku says which setting to change', wait_for(lambda: 'Network access' in page.inner_text('#toast'), 5),
          page.inner_text('#toast'))
    rks('/sim/limited', {'on': False})
    page.set_viewport_size({'width': 390, 'height': 844})
    page.reload()
    check('Helm reconnects to the Roku by itself on reopen', wait_for(
        lambda: page.evaluate("document.body.classList.contains('is-roku')"), 15))
    page.click('.nav-btn[data-page=store]')
    page.wait_for_timeout(1500)
    check('no sideways scrolling on a phone (Roku apps)', page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1'))
    page.screenshot(path=os.path.join(SHOTS, 'roku-4-phone.png'), full_page=True)
    page.click('.nav-btn[data-page=guides]')
    page.wait_for_timeout(300)
    labels = [x.strip().lower() for x in page.locator('#page-guides .section-label').all_inner_texts()]
    guide_secs = [x for x in labels if x in ('rokus', 'lg tvs', 'samsung tvs') or 'stremio' in x or 'kodi' in x]
    check('Roku guides come first in Help', guide_secs[:1] == ['rokus'] and guide_secs[-2:] != ['rokus'], labels)
    check('no JavaScript errors', not errors, errors)
    browser.close()

print('\n%d passed, %d failed' % (len(PASS), len(FAIL)))
sys.exit(1 if FAIL else 0)
