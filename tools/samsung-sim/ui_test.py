#!/usr/bin/env python3
"""
Clicks through Helm's Samsung mode in a real browser (Playwright), against
dev_server.py (Helm) and samsung_sim.py (the TV). Screenshots go to SHOTS.
"""
import json
import os
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

SIM = os.environ.get('SIM', '192.0.2.2')
SHOTS = os.environ.get('SHOTS', '/root/work/shots')
FIX = os.environ.get('FIX', '/root/work/fixtures')
os.makedirs(SHOTS, exist_ok=True)
PASS, FAIL = [], []


def check(name, cond, detail=''):
    (PASS if cond else FAIL).append(name)
    print(('  ok   ' if cond else '  FAIL ') + name + ('' if cond else '  -> %s' % (detail,)), flush=True)


def sim(path, body=None):
    url = 'http://%s:8090%s' % (SIM, path)
    if path == '/sim/state':
        return json.loads(urllib.request.urlopen(url, timeout=5).read())
    req = urllib.request.Request(url, data=json.dumps(body or {}).encode(), headers={'Content-Type': 'application/json'})
    return json.loads(urllib.request.urlopen(req, timeout=5).read())


def wait_for(fn, timeout=20, step=0.3):
    t = time.time()
    while time.time() - t < timeout:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


# A fresh TV: developer mode off, nobody paired, no added apps.
sim('/sim/devmode', {'on': False, 'ip': ''}); sim('/sim/restart'); sim('/sim/forget-pairings')
sim('/sim/auto-allow', {'on': False}); sim('/sim/power', {'on': True})
for a in sim('/sim/state')['apps']:
    if a['app_type'] == 4:
        sim('/sim/remove-app', {'package': a['appId'].split('.')[0]})

# ...and a Helm with no Samsung certificate yet.
urllib.request.urlopen(urllib.request.Request('http://localhost:5001/samsung/certificate/reset', data=b'{}',
                                              headers={'Content-Type': 'application/json'}), timeout=5)

with sync_playwright() as p:
    browser = p.chromium.launch()
    ctx = browser.new_context(viewport={'width': 1280, 'height': 860}, color_scheme='dark')
    page = ctx.new_page()
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.goto('http://localhost:5001/')
    page.wait_for_timeout(800)

    print('\nConnecting')
    page.fill('#ip-input', SIM)
    page.click('#connect-btn')
    check('Helm switches to Samsung mode', page.wait_for_function("document.body.classList.contains('is-samsung')", timeout=15000) is not None)
    check('TV name shows', 'Samsung Q80 Series (65)' in page.inner_text('#device-name'))
    pend = wait_for(lambda: sim('/sim/state')['pairing'])
    check('connecting asks the TV to allow Helm', bool(pend), pend)
    page.screenshot(path=SHOTS + '/01-connected-pairing.png')
    sim('/sim/pairing', {'id': pend[0]['id'], 'allow': True})
    page.wait_for_function("document.getElementById('samsung-status').innerText.includes('Paired')", timeout=15000)
    check('Samsung card shows paired remote', 'Paired' in page.inner_text('#samsung-status'))
    check('adb-only tiles are hidden', not page.is_visible("button.quick:has-text('Clean up')") and not page.is_visible("button.quick:has-text('Photos')"))
    check('Photos tab is hidden for Samsung', not page.is_visible(".nav-btn[data-page='photos']"))
    page.screenshot(path=SHOTS + '/02-my-tv-samsung.png', full_page=True)

    print('\nRemote')
    page.click(".nav-btn[data-page='remote']")
    page.wait_for_timeout(300)
    check('remote says Samsung remote', 'Samsung remote' in page.inner_text('#remote-sub'))
    check('sleep timer (Android only) is hidden', not page.is_visible('#sleep-btn'))
    page.click("#remote .dp-up"); page.click("#remote .dp-ok"); page.click("#remote [data-key='home']")
    page.keyboard.press('ArrowRight')
    page.fill('#tv-text', 'Stranger Things ✨')
    page.click("#kbd-card button:has-text('Send')")
    page.wait_for_timeout(700)
    st = sim('/sim/state')
    ev = ' '.join(e['text'] for e in st['events'][-12:])
    check('buttons and the keyboard arrows reach the TV', all(k in ev for k in ('KEY_UP', 'KEY_ENTER', 'KEY_HOME', 'KEY_RIGHT')), ev)
    check('typing reaches the TV, emoji included', st['typed'].endswith('Stranger Things ✨'), st['typed'])
    page.screenshot(path=SHOTS + '/03-remote.png', full_page=True)

    print('\nApps, before developer mode')
    page.click(".nav-btn[data-page='store']")
    page.wait_for_selector('#page-samsung-apps.active', timeout=5000)
    page.wait_for_selector('#sapps-catalog .app-card', timeout=20000)
    check('Apps tab opens the Samsung apps page', page.is_visible('#page-samsung-apps'))
    check('banner explains developer mode is off', 'Developer mode' in page.inner_text('#sapps-ready'))
    names = page.inner_text('#sapps-catalog')
    check('catalog lists TizenTube, TizenBrew, Jellyfin', all(n in names for n in ('TizenTube', 'TizenBrew', 'Jellyfin')), names[:200])
    check("the TV's own apps are listed", 'Netflix' in page.inner_text('#sapps-tv'))
    check('TizenBrew modules show Type on TV', page.locator("#sapps-modules button:has-text('Type on TV')").count() >= 3)
    page.screenshot(path=SHOTS + '/04-apps-devmode-off.png', full_page=True)
    page.click("#sapps-ready button:has-text('Show me how')")
    page.wait_for_selector('#onboarding-content .ip-big', timeout=5000)
    check('how-to shows this computer\'s IP to type in', page.inner_text('#onboarding-content .ip-big').strip() == SIM, page.inner_text('#onboarding-content .ip-big'))
    page.screenshot(path=SHOTS + '/05-devmode-howto.png')
    # The person does it on the TV, but forgets to restart.
    sim('/sim/devmode', {'on': True, 'ip': SIM})
    page.click("#onboarding-content button:has-text('Check again')")
    page.wait_for_timeout(1500)
    check('"Check again" before restarting says to restart', 'restart' in page.inner_text('#onboarding-content').lower())
    sim('/sim/restart')
    page.wait_for_timeout(1200)
    page.click("#onboarding-content button:has-text('Check again')")
    page.wait_for_selector('text=Ready to install apps', timeout=10000)
    check('after restarting, Helm is ready to install', True)

    print('\nFirst install from the catalog (TizenTube)')
    page.wait_for_selector('#sapps-catalog .app-card', timeout=20000)
    page.wait_for_timeout(500)
    with ctx.expect_page() as popup_info:
        page.click("#sapps-catalog .app-card:has-text('TizenTube') button:has-text('Install')")
        page.wait_for_selector("#onboarding-content h2:has-text('Sign in to Samsung')", timeout=30000)
        page.screenshot(path=SHOTS + '/06-signin-needed.png')
        page.click('#s-signin-btn')
    popup = popup_info.value
    popup.wait_for_url('**/signInGate**', timeout=15000)
    check('Samsung sign-in opens in a new window', 'signInGate' in popup.url, popup.url)
    popup.screenshot(path=SHOTS + '/07-samsung-signin.png')
    popup.click('#signin')
    popup.wait_for_selector("text=You're signed in", timeout=15000)
    check('Samsung sends the sign-in back to Helm', True)
    popup.close()
    page.wait_for_selector("#onboarding-content h2:has-text('Installing')", timeout=15000)
    page.wait_for_timeout(600)
    page.screenshot(path=SHOTS + '/08-installing.png')
    page.wait_for_selector("#onboarding-content h2:has-text('is installed')", timeout=60000)
    check('install continues by itself after sign-in and finishes', True)
    page.screenshot(path=SHOTS + '/09-installed.png')
    check('the TV has TizenTube', any(a['appId'] == 'xvvl3S1TT1.TizenTubeStandalone' for a in sim('/sim/state')['apps']))
    page.click("#onboarding-content button:has-text('Open on TV')")
    page.wait_for_timeout(1000)
    check('"Open on TV" opens it', sim('/sim/state')['screen'] == 'app:xvvl3S1TT1.TizenTubeStandalone', sim('/sim/state')['screen'])

    print('\nTizenBrew (no sign-in the second time)')
    page.wait_for_selector("#sapps-catalog .app-card:has-text('TizenTube') button:has-text('Update')", timeout=20000)
    check('catalog marks TizenTube installed', True)
    page.click("#sapps-catalog .app-card:has-text('TizenBrew') button:has-text('Install')")
    page.wait_for_selector("#onboarding-content h2:has-text('is installed')", timeout=60000)
    txt = page.inner_text('#onboarding-content')
    check('TizenBrew next steps explain 127.0.0.1 and switching back', '127.0.0.1' in txt and SIM in txt, txt[:300])
    page.screenshot(path=SHOTS + '/10-tizenbrew-next-steps.png')
    page.click("#onboarding-content button:has-text('Done')")

    print('\nOwn .wgt file, and removing it')
    page.set_input_files('#wgt-input', os.path.join(FIX, 'Hello.wgt'))
    page.wait_for_selector("#onboarding-content h2:has-text('is installed')", timeout=60000)
    page.click("#onboarding-content button:has-text('Done')")
    page.wait_for_selector("#sapps-tv .s-tv-app:has-text('Hello TV')", timeout=20000)
    check('the added app shows on the page', True)
    page.screenshot(path=SHOTS + '/11-apps-installed.png', full_page=True)
    page.click("#sapps-tv .s-tv-app:has-text('Hello TV') .s-tv-rm")
    page.click('#dialog-ok')
    page.wait_for_selector('text=Hello TV removed', timeout=20000)
    check('remove works', not any(a['appId'] == 'HeLLo12345.Hello' for a in sim('/sim/state')['apps']))

    print('\nErrors people will hit')
    page.set_input_files('#wgt-input', os.path.join(FIX, 'Future.wgt'))
    page.wait_for_selector("#onboarding-content h2:has-text(\"didn't install\")", timeout=30000)
    check('too-new app explains the Tizen version', 'Tizen 9.0' in page.inner_text('#onboarding-content'))
    page.screenshot(path=SHOTS + '/12-error-too-new.png')
    page.click("#onboarding-content button:has-text('Close')")
    sim('/sim/devmode', {'on': True, 'ip': '192.0.2.50'}); sim('/sim/restart')
    page.wait_for_timeout(500)
    page.set_input_files('#wgt-input', os.path.join(FIX, 'Hello.wgt'))
    page.wait_for_selector("#onboarding-content h2:has-text(\"didn't install\")", timeout=30000)
    t = page.inner_text('#onboarding-content')
    check('wrong Host PC IP names both addresses and offers help', '192.0.2.50' in t and SIM in t and 'Show me how' in t, t[:300])
    page.screenshot(path=SHOTS + '/13-error-wrong-ip.png')
    page.click("#onboarding-content button:has-text('Close')")
    sim('/sim/devmode', {'on': True, 'ip': SIM}); sim('/sim/restart')

    print('\nPower')
    page.click(".nav-btn[data-page='remote']")
    page.click("#remote [data-key='power']")
    page.wait_for_timeout(800)
    check('power puts the TV in standby', sim('/sim/state')['power'] == 'standby')
    page.click("#remote [data-key='power']")
    page.wait_for_selector('text=Turning your TV on', timeout=10000)
    check('power while off sends Wake-on-LAN', True)
    sim('/sim/power', {'on': True})

    print('\nPhone-sized window')
    ctx2 = browser.new_context(viewport={'width': 390, 'height': 844}, device_scale_factor=2, color_scheme='dark',
                               storage_state=ctx.storage_state())
    m = ctx2.new_page()
    m.on('pageerror', lambda e: errors.append(str(e)))
    m.goto('http://localhost:5001/')
    m.wait_for_function("document.body.classList.contains('is-samsung')", timeout=15000)
    m.wait_for_timeout(600)
    m.screenshot(path=SHOTS + '/20-phone-my-tv.png', full_page=True)
    m.click(".nav-btn[data-page='store']")
    m.wait_for_selector('#sapps-catalog .app-card', timeout=20000)
    m.wait_for_timeout(500)
    m.screenshot(path=SHOTS + '/21-phone-apps.png', full_page=True)
    over = m.evaluate("document.documentElement.scrollWidth > window.innerWidth + 1")
    check('no sideways scrolling on a phone', not over)
    check('Helm reconnects to the Samsung TV by itself on reopen', True)

    print('\nDisconnect returns to normal Helm')
    page.click(".nav-btn[data-page='devices']")
    page.click("button:has-text('Disconnect')")
    page.wait_for_timeout(300)
    check('Samsung mode is cleared', not page.evaluate("document.body.classList.contains('is-samsung')"))
    check('Photos tab is back', page.is_visible(".nav-btn[data-page='photos']"))

    check('no JavaScript errors', not errors, errors)
    browser.close()

print('\n%d passed, %d failed' % (len(PASS), len(FAIL)))
if FAIL:
    print('FAILED:', FAIL)
sys.exit(1 if FAIL else 0)
