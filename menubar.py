import rumps
import sys
import subprocess
import ipaddress
import threading
import shutil
import os
import json
import re
import urllib.request
import tempfile
import webbrowser
import time
import socket
import concurrent.futures
from flask import Flask, request, jsonify, send_from_directory
from zeroconf import ServiceInfo, Zeroconf
import apkinfo
import photos
import samsung
import lg
import roku
import tvcommon
import tvapps
import easyconnect


def _use_mac_trust_store():
    """Make https downloads verify against certificates this Mac trusts.

    The packaged app's Python looks for its certificate list in a folder that
    only exists on the computer Helm was built on, so on other Macs every
    https download failed with CERTIFICATE_VERIFY_FAILED ("unable to get local
    issuer certificate"). This loads the Mac's own root certificates instead.
    Verification stays on; only the list of trusted authorities changes."""
    import ssl
    try:
        if ssl.create_default_context().cert_store_stats().get('x509_ca', 0) > 0:
            return  # this Python already has a working certificate list
    except Exception:
        pass
    pem = ''
    for keychain in ('/System/Library/Keychains/SystemRootCertificates.keychain',
                     '/Library/Keychains/System.keychain'):
        try:
            out = subprocess.run(['/usr/bin/security', 'find-certificate', '-a', '-p', keychain],
                                 capture_output=True, text=True, timeout=20)
            if out.returncode == 0:
                pem += out.stdout
        except Exception:
            pass
    if 'BEGIN CERTIFICATE' not in pem:
        return
    def _context(*args, **kwargs):
        ctx = ssl.create_default_context(*args, **kwargs)
        try:
            ctx.load_verify_locations(cadata=pem)
        except Exception:
            pass
        return ctx
    ssl._create_default_https_context = _context

_use_mac_trust_store()

def resource_path(relative_path):
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(BASE_DIR, relative_path)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UI_DIR = os.path.join(BASE_DIR, 'ui')
CURRENT_VERSION = "1.3.12"
VERSION_URL = "https://raw.githubusercontent.com/264jxz4gk4-wq/helm-releases/main/version.json"
PORT = 5001

# ── Security: constrain /adb to real adb invocations ────────────────────────
# The /adb route used to pass any string that did not start with "adb " to
# subprocess untouched, which made it an arbitrary-command endpoint.
# Only what Helm's UI sends. The server is reachable from the LAN (Bonjour
# advertises it), so nothing here may touch this computer's files: no
# push/pull, no local-path install, no port forwarding.
ALLOWED_ADB_SUBCOMMANDS = {
    'connect', 'disconnect', 'devices', 'get-state', 'shell', 'uninstall',
    'reboot', 'version',
}
_IP_RE = re.compile(r'^[0-9]{1,3}(\.[0-9]{1,3}){3}$')
_PAIR_RE = re.compile(r'^[0-9]{1,3}(\.[0-9]{1,3}){3}:[0-9]{1,5}$')
_CODE_RE = re.compile(r'^[0-9]{6}$')
_ADB_FLAGS_WITH_VALUE = {'-s', '-P', '-H', '-L', '-t'}

def validate_adb_command(raw):
    """Return (ok, argv_after_adb, error). Never returns a program name."""
    cmd = (raw or '').strip()
    if not cmd.startswith('adb '):
        return False, None, 'only adb commands are allowed'
    args = cmd[4:].split()
    if not args:
        return False, None, 'empty adb command'
    i = 0
    while i < len(args) and args[i].startswith('-'):
        i += 2 if args[i] in _ADB_FLAGS_WITH_VALUE else 1
    if i >= len(args):
        return False, None, 'no adb subcommand given'
    if args[i] not in ALLOWED_ADB_SUBCOMMANDS:
        return False, None, 'adb subcommand not allowed: %s' % args[i]
    return True, args, None

APP_INFO_CACHE = os.path.join(os.path.expanduser('~'), '.helm', 'appinfo')
APP_INFO_LOCK = threading.Lock()

LAUNCH_AGENT_PATH = os.path.expanduser('~/Library/LaunchAgents/com.helm.server.plist')

def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except:
        return '127.0.0.1'

def find_adb():
    locations = [
        '/usr/local/bin/adb',
        '/opt/homebrew/bin/adb',
        os.path.expanduser('~/Library/Android/sdk/platform-tools/adb'),
    ]
    for loc in locations:
        if os.path.exists(loc):
            return loc
    result = subprocess.run(['which', 'adb'], capture_output=True, text=True)
    if result.stdout.strip():
        return result.stdout.strip()
    return None

def install_adb():
    brew = shutil.which('brew')
    if brew:
        subprocess.run([brew, 'install', 'android-platform-tools'])
        return find_adb()
    return None

def mac_download_url(data):
    """The Mac build for this computer's chip. Intel Macs can't open the
    Apple Silicon build. (Under Rosetta this reports x86_64, and the Intel
    build runs there too.)"""
    import platform
    if platform.machine() == 'x86_64' and data.get('mac_intel_download'):
        return data['mac_intel_download']
    return data.get('mac_download')

def check_for_update():
    try:
        with urllib.request.urlopen(VERSION_URL, timeout=5) as r:
            data = json.loads(r.read())
        latest = data.get('version', CURRENT_VERSION)
        if latest != CURRENT_VERSION:
            return data
    except:
        pass
    return None

def is_launch_at_login():
    return os.path.exists(LAUNCH_AGENT_PATH)

def enable_launch_at_login():
    app_path = os.path.abspath(os.path.join(BASE_DIR, '..', '..', '..', '..'))
    executable = os.path.join(app_path, 'Contents', 'MacOS', 'Helm')
    if not os.path.exists(executable):
        executable = os.path.abspath(sys.executable)
    plist = f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.helm.server</string>
    <key>ProgramArguments</key>
    <array>
        <string>{executable}</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <false/>
</dict>
</plist>'''
    os.makedirs(os.path.dirname(LAUNCH_AGENT_PATH), exist_ok=True)
    with open(LAUNCH_AGENT_PATH, 'w') as f:
        f.write(plist)
    subprocess.run(['launchctl', 'load', LAUNCH_AGENT_PATH])

def disable_launch_at_login():
    if os.path.exists(LAUNCH_AGENT_PATH):
        subprocess.run(['launchctl', 'unload', LAUNCH_AGENT_PATH])
        os.remove(LAUNCH_AGENT_PATH)

def start_bonjour():
    try:
        ip = get_local_ip()
        hostname = socket.gethostname()
        zc = Zeroconf()
        info = ServiceInfo(
            "_helm._tcp.local.",
            "Helm Server._helm._tcp.local.",
            addresses=[socket.inet_aton(ip)],
            port=PORT,
            properties={
                'version': CURRENT_VERSION,
                'name': hostname,
                'platform': 'mac'
            },
        )
        zc.register_service(info)
        return zc
    except Exception as e:
        print(f"Bonjour failed: {e}")
        return None

flask_app = Flask(__name__, static_folder=UI_DIR)

@flask_app.route('/')
def index():
    return send_from_directory(UI_DIR, 'index.html')

@flask_app.route('/status')
def status():
    adb = find_adb()
    return jsonify({'status': 'ok', 'adb_found': adb is not None, 'adb_path': adb, 'platform': 'mac', 'version': CURRENT_VERSION})

@flask_app.route('/check-update')
def check_update():
    update = check_for_update()
    if update:
        return jsonify({'update': True, 'version': update.get('version'), 'notes': update.get('notes'), 'url': mac_download_url(update)})
    return jsonify({'update': False})

@flask_app.route('/install-adb')
def install_adb_route():
    result = install_adb()
    return jsonify({'success': result is not None, 'adb_path': result})

@flask_app.route('/adb', methods=['POST'])
def adb_route():
    body = request.json or {}
    adb = find_adb() or 'adb'
    if 'command' in body:
        ok, args, err = validate_adb_command(body['command'])
        if not ok:
            return jsonify({'output': '', 'error': err}), 400
        try:
            result = subprocess.run([adb] + args, capture_output=True, text=True, timeout=30)
            return jsonify({'output': result.stdout, 'error': result.stderr})
        except Exception as e:
            return jsonify({'output': '', 'error': str(e)})
    elif 'install_url' in body:
        url = str(body.get('install_url') or '')
        ip = str(body.get('ip') or '')
        # Store downloads are all https; anything else (file:, ftp:, http:)
        # could read local files or be swapped in transit.
        if not url.startswith('https://'):
            return jsonify({'output': '', 'error': 'only https downloads are allowed'}), 400
        if not _IP_RE.match(ip):
            return jsonify({'output': '', 'error': 'invalid ip'}), 400
        try:
            tmp = tempfile.NamedTemporaryFile(suffix='.apk', delete=False)
            # Follow redirects (needed for mirror-based URLs like mirrors.kodi.tv)
            import urllib.request as _ur
            opener = _ur.build_opener(_ur.HTTPRedirectHandler())
            # Some download sites refuse Python's default "Python-urllib" label.
            opener.addheaders = [('User-Agent', 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Helm/' + CURRENT_VERSION)]
            with opener.open(url, timeout=60) as resp, open(tmp.name, 'wb') as f:
                f.write(resp.read())
            # Check it's really an app (or a split-APK bundle), install it,
            # then confirm the TV actually has it before reporting success.
            result = apkinfo.install_download(adb, f'{ip}:5555', tmp.name)
            os.unlink(tmp.name)
            result.setdefault('output', '')
            result.setdefault('error', '')
            return jsonify(result)
        except Exception as e:
            return jsonify({'success': False, 'output': '', 'error': "Couldn't download the app: %s" % e})
    return jsonify({'output': '', 'error': 'Unknown command'})

@flask_app.route('/app-info', methods=['GET'])
def app_info_route():
    """Real name, icon and TV banner for an app installed on the TV."""
    ip = request.args.get('ip', '')
    pkg = request.args.get('pkg', '')
    if not _IP_RE.match(ip) or not apkinfo.PKG_RE.match(pkg):
        return jsonify({'error': 'invalid ip or package'}), 400
    try:
        with APP_INFO_LOCK:
            info = apkinfo.get_app_info(find_adb() or 'adb', f'{ip}:5555', pkg, APP_INFO_CACHE)
        return jsonify(info)
    except apkinfo.ApkError as e:
        return jsonify({'error': str(e)}), 404
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# TV Photos (screensaver slideshow), see photos.py
flask_app.register_blueprint(photos.make_blueprint(
    get_adb=lambda: find_adb() or 'adb',
    frame_apk_path=lambda: resource_path('HelmFrame.apk'),
    data_dir=os.path.join(os.path.expanduser('~'), '.helm', 'photos'),
    valid_ip=lambda ip: bool(_IP_RE.match(ip or '')),
))

# Samsung TVs (Tizen): remote, and app installs in developer mode. See samsung.py
flask_app.register_blueprint(samsung.make_blueprint(
    local_ip=get_local_ip,
    data_dir=os.path.join(os.path.expanduser('~'), '.helm', 'samsung'),
    ca_dir=resource_path('samsung_ca'),
    send_magic_packet=lambda mac, ip=None: send_magic_packet(mac, ip),
))
# LG TVs (webOS) and Rokus: remotes, and homebrew installs in Developer Mode. See lg.py and roku.py
flask_app.register_blueprint(lg.make_blueprint(
    local_ip=get_local_ip,
    data_dir=os.path.join(os.path.expanduser('~'), '.helm', 'lg'),
    send_magic_packet=lambda mac, ip=None: send_magic_packet(mac, ip),
))
flask_app.register_blueprint(roku.make_blueprint(
    data_dir=os.path.join(os.path.expanduser('~'), '.helm', 'roku'),
    send_magic_packet=lambda mac, ip=None: send_magic_packet(mac, ip),
))
# Easier connecting: find TVs by name, pair with just the code, reconnect after restarts. See easyconnect.py
flask_app.register_blueprint(easyconnect.make_blueprint(get_adb=lambda: find_adb() or 'adb'))
# App updates and "Move to a new TV" for Android TVs. See tvapps.py
flask_app.register_blueprint(tvapps.make_blueprint(
    get_adb=lambda: find_adb() or 'adb',
    data_dir=os.path.join(os.path.expanduser('~'), '.helm'),
    valid_ip=lambda ip: bool(_IP_RE.match(ip or '')),
    frame_apk_path=lambda: resource_path('HelmFrame.apk'),
    photos_dir=os.path.join(os.path.expanduser('~'), '.helm', 'photos'),
))
flask_app.register_blueprint(tvcommon.make_identify_blueprint([
    ('samsung', samsung.get_info), ('lg', lg.get_info), ('roku', roku.get_info)]))

@flask_app.route('/scan-network', methods=['GET'])
def scan_network_route():
    adb = find_adb() or 'adb'

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('8.8.8.8', 80))
        local_ip = s.getsockname()[0]
    except Exception:
        local_ip = '192.168.1.1'
    finally:
        s.close()

    subnet = '.'.join(local_ip.split('.')[:3])

    def try_connect(host_num):
        ip = f'{subnet}.{host_num}'
        try:
            result = subprocess.run(
                [adb, 'connect', f'{ip}:5555'],
                capture_output=True, text=True, timeout=1.5
            )
            if 'connected to' in result.stdout.lower():
                model = subprocess.run(
                    [adb, '-s', f'{ip}:5555', 'shell', 'getprop', 'ro.product.model'],
                    capture_output=True, text=True, timeout=2
                )
                return {'ip': ip, 'model': model.stdout.strip() or 'Unknown device'}
        except Exception:
            return None
        return None

    found = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=40) as executor:
        results = executor.map(try_connect, range(1, 255))
        for r in results:
            if r:
                found.append(r)

    return jsonify({'devices': found, 'subnet': subnet})

@flask_app.route('/pair', methods=['POST'])
def pair_route():
    data = request.json or {}
    pair_address = data.get('pair_address', '')  # e.g. "192.168.1.45:37829"
    code = data.get('code', '')                  # e.g. "123456"
    adb = find_adb() or 'adb'

    if not pair_address or not code:
        return jsonify({'success': False, 'error': 'pair_address and code required'})
    pair_address, code = str(pair_address).strip(), str(code).strip()
    if not _PAIR_RE.match(pair_address):
        return jsonify({'success': False, 'error': 'pair_address must look like 192.168.1.45:37829'}), 400
    if not _CODE_RE.match(code):
        return jsonify({'success': False, 'error': 'code must be the 6 digits shown on the TV'}), 400

    ip = pair_address.split(':')[0]

    # Step 1: pair
    try:
        pair_result = subprocess.run(
            [adb, 'pair', pair_address, code],
            capture_output=True, text=True, timeout=15
        )
        pair_out = pair_result.stdout + pair_result.stderr
        if 'failed' in pair_out.lower() or 'error' in pair_out.lower():
            return jsonify({'success': False, 'error': pair_out.strip()})
    except subprocess.TimeoutExpired:
        return jsonify({'success': False, 'error': 'Pairing timed out — make sure the code on screen matches'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})

    # Step 2: connect (standard port 5555 opens after pairing)
    import time as _time
    _time.sleep(1)
    try:
        conn_result = subprocess.run(
            [adb, 'connect', f'{ip}:5555'],
            capture_output=True, text=True, timeout=10
        )
        conn_out = conn_result.stdout + conn_result.stderr
        connected = 'connected to' in conn_out.lower()

        if connected:
            model_result = subprocess.run(
                [adb, '-s', f'{ip}:5555', 'shell', 'getprop', 'ro.product.model'],
                capture_output=True, text=True, timeout=5
            )
            model = model_result.stdout.strip() or 'Unknown device'
            return jsonify({'success': True, 'ip': ip, 'model': model})
        else:
            return jsonify({'success': False, 'error': f'Paired but could not connect: {conn_out.strip()}'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})

# ---- Wake-on-LAN ----
# Some TVs keep listening for a "magic packet" while they're off. The onn.
# 4K Plus runs a vendor service for exactly this (magic_wake_daemon, started
# from /vendor/etc/init/magic_wake_daemon.rc), so Helm's Power button can
# turn the TV on even after it has stopped answering adb. The packet is 6
# bytes of 0xFF then the TV's MAC address 16 times, sent as a UDP broadcast
# (ports 9 and 7, the two that WoL listeners use).
_MAC_RE = re.compile(r'^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$')

def send_magic_packet(mac, ip=None):
    packet = b'\xff' * 6 + bytes.fromhex(mac.replace(':', '')) * 16
    targets = ['255.255.255.255']
    if ip:
        targets.append('.'.join(ip.split('.')[:3] + ['255']))  # the TV's own /24
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for target in targets:
            for port in (9, 7):
                try:
                    s.sendto(packet, (target, port))
                except OSError:
                    pass
    finally:
        s.close()

@flask_app.route('/wake', methods=['POST'])
def wake_route():
    data = request.json or {}
    mac = str(data.get('mac', '')).strip()
    ip = str(data.get('ip', '')).strip().split(':')[0]
    if not _MAC_RE.match(mac) or mac.lower() in ('00:00:00:00:00:00', '02:00:00:00:00:00', 'ff:ff:ff:ff:ff:ff'):
        return jsonify({'success': False, 'error': 'mac must look like 88:42:d0:f4:48:76'}), 400
    if ip and not _IP_RE.match(ip):
        return jsonify({'success': False, 'error': 'invalid ip'}), 400
    try:
        send_magic_packet(mac, ip or None)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})

# ---- TV remote without developer mode (Google TV / Android TV) ----
# Google's own remote protocol: pair once with a code on the TV screen, then
# keys and app links work with no developer options. See atvremote.py.
import atvremote
TV_REMOTE = atvremote.TvRemoteManager(os.path.join(os.path.expanduser('~'), '.helm'))
_TVR_CODE_RE = re.compile(r'^[0-9A-Fa-f]{6}$')

def _tvr_ip(data):
    ip = str(data.get('ip', '')).strip().split(':')[0]
    return ip if _IP_RE.match(ip) else None

@flask_app.route('/tv-remote/status', methods=['GET'])
def tv_remote_status():
    return jsonify({'available': True})

@flask_app.route('/tv-remote/pair-start', methods=['POST'])
def tv_remote_pair_start():
    ip = _tvr_ip(request.json or {})
    if not ip:
        return jsonify({'success': False, 'error': 'invalid ip'}), 400
    try:
        TV_REMOTE.pair_start(ip)
        return jsonify({'success': True})
    except atvremote.PairingError as e:
        return jsonify({'success': False, 'error': str(e)})
    except OSError as e:
        return jsonify({'success': False, 'error': "Couldn't reach the TV's remote service (%s). Is it a Google TV or Android TV, and on the same Wi-Fi?" % e})

@flask_app.route('/tv-remote/pair-finish', methods=['POST'])
def tv_remote_pair_finish():
    data = request.json or {}
    ip, code = _tvr_ip(data), str(data.get('code', '')).strip()
    if not ip or not _TVR_CODE_RE.match(code):
        return jsonify({'success': False, 'error': 'the code is 6 characters: numbers and the letters A to F'}), 400
    try:
        device = TV_REMOTE.pair_finish(ip, code)
        return jsonify({'success': True, 'device': device})
    except (atvremote.PairingError, atvremote.NotPaired) as e:
        return jsonify({'success': False, 'error': str(e)})
    except OSError as e:
        return jsonify({'success': False, 'error': str(e)})

@flask_app.route('/tv-remote/key', methods=['POST'])
def tv_remote_key():
    data = request.json or {}
    ip = _tvr_ip(data)
    try:
        key = int(data.get('key'))
    except (TypeError, ValueError):
        key = -1
    if not ip or not 0 < key < 400:
        return jsonify({'success': False, 'error': 'invalid ip or key'}), 400
    try:
        TV_REMOTE.press(ip, key)
        return jsonify({'success': True})
    except atvremote.NotPaired:
        return jsonify({'success': False, 'error': 'not_paired'})
    except OSError as e:
        return jsonify({'success': False, 'error': 'unreachable', 'detail': str(e)})

@flask_app.route('/tv-remote/text', methods=['POST'])
def tv_remote_text():
    data = request.json or {}
    ip, text = _tvr_ip(data), str(data.get('text', ''))
    if not ip or not text or len(text) > 500:
        return jsonify({'success': False, 'error': 'invalid ip or text'}), 400
    try:
        TV_REMOTE.type_text(ip, text)
        return jsonify({'success': True})
    except atvremote.NoTextBox:
        return jsonify({'success': False, 'error': 'no_text_box'})
    except atvremote.NotPaired:
        return jsonify({'success': False, 'error': 'not_paired'})
    except OSError as e:
        return jsonify({'success': False, 'error': 'unreachable', 'detail': str(e)})

@flask_app.route('/tv-remote/state', methods=['POST'])
def tv_remote_state():
    ip = _tvr_ip(request.json or {})
    if not ip:
        return jsonify({'success': False, 'error': 'invalid ip'}), 400
    try:
        return jsonify(dict(success=True, **TV_REMOTE.state(ip)))
    except atvremote.NotPaired:
        return jsonify({'success': False, 'error': 'not_paired'})
    except OSError as e:
        return jsonify({'success': False, 'error': 'unreachable', 'detail': str(e)})

@flask_app.route('/tv-remote/launch', methods=['POST'])
def tv_remote_launch():
    data = request.json or {}
    ip, url = _tvr_ip(data), str(data.get('url', '')).strip()
    if not ip or len(url) > 500 or not re.match(r'^(https?|market)://', url):
        return jsonify({'success': False, 'error': 'invalid ip or link'}), 400
    try:
        TV_REMOTE.launch(ip, url)
        return jsonify({'success': True})
    except atvremote.NotPaired:
        return jsonify({'success': False, 'error': 'not_paired'})
    except OSError as e:
        return jsonify({'success': False, 'error': 'unreachable', 'detail': str(e)})

@flask_app.before_request
def block_dns_rebinding():
    # No CORS headers are sent at all: the UI is served by this same server
    # (same origin), and the React Native app is not a browser so CORS does
    # not apply to it. Without a wildcard ACAO header, a hostile web page
    # cannot read our responses -- but it could still reach us by pointing
    # its own domain at 127.0.0.1 (DNS rebinding), so check Host directly.
    # DNS rebinding works by getting the browser to send a *hostname* that
    # resolves to us. A bare IP literal in Host cannot be rebound that way,
    # so allow any IP and reject names. This also avoids breaking users on
    # unusual LAN ranges (Tailscale's 100.x, and so on).
    host = (request.host or '').split(':')[0].strip('[]')
    if host not in ('localhost', '::1'):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return jsonify({'error': 'invalid Host header'}), 403
    if request.method == 'POST':
        refused = post_refused()
        if refused:
            return jsonify({'error': refused}), 403
    return None

def post_refused():
    """Why a POST must be refused, or None.

    A web page can send a "simple" cross-site POST (a form, or text/plain)
    without a CORS preflight, so requests must say they are JSON, which a
    cross-site page can only do after a preflight we never answer. And when
    a browser names the page that sent it (Origin), it must be our own page.
    """
    if not request.is_json:
        return 'requests must be JSON'
    origin = request.headers.get('Origin')
    if origin is not None and origin.rstrip('/') != request.host_url.rstrip('/'):
        return 'cross-origin request refused'
    return None

class HelmServer(rumps.App):
    def __init__(self):
        paths = [os.path.join(os.path.dirname(sys.executable), "..", "Resources", "helm_icon.png"), os.path.join(os.path.dirname(sys.executable), "helm_icon.png"), os.path.join(BASE_DIR, "helm_icon.png"), "/Users/sethdoornbos/Desktop/Helm.app/Contents/Resources/helm_icon.png"]
        icon_path = next((p for p in paths if os.path.exists(p)), None)
        open(os.path.expanduser("~/helm_debug.log"), "w").write(f"icon_path: {icon_path}\nexists: {os.path.exists(icon_path) if icon_path else False}\nsys.executable: {sys.executable}\n")
        if icon_path is None or not os.path.exists(icon_path):
            icon_path = None
        super().__init__('', icon=icon_path, template=False, quit_button=None)
        if icon_path:
            self.title = ''
        login_check = '✓ Launch at Login' if is_launch_at_login() else 'Launch at Login'
        self.menu = [
            rumps.MenuItem('Helm', callback=None),
            None,
            rumps.MenuItem('● Running on port 5001', callback=None),
            rumps.MenuItem('ADB: Checking...', callback=None),
            rumps.MenuItem(f'Version {CURRENT_VERSION}', callback=None),
            None,
            rumps.MenuItem('Open Helm', callback=self.open_ui),
            rumps.MenuItem(login_check, callback=self.toggle_launch_at_login),
            rumps.MenuItem('Install ADB', callback=self.install_adb_action),
            None,
            rumps.MenuItem('Quit Helm', callback=self.quit_app),
        ]
        self.zeroconf = None
        self.start_server()
        self.check_adb()
        threading.Thread(target=self.auto_open, daemon=True).start()
        threading.Thread(target=self.update_check, daemon=True).start()
        threading.Thread(target=self.start_bonjour_thread, daemon=True).start()

    def auto_open(self):
        time.sleep(1.5)
        webbrowser.open('http://localhost:5001')

    def update_check(self):
        time.sleep(5)
        update = check_for_update()
        if update:
            rumps.notification(
                'Helm Update Available',
                f"Version {update.get('version')} is ready!",
                update.get('notes', 'Open Helm to update')
            )

    def start_bonjour_thread(self):
        time.sleep(2)
        self.zeroconf = start_bonjour()

    def start_server(self):
        def run():
            flask_app.run(host='0.0.0.0', port=PORT, debug=False, use_reloader=False)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()

    def check_adb(self):
        adb = find_adb()
        self.menu['ADB: Checking...'].title = 'ADB: ✓ Found' if adb else 'ADB: ✗ Not found'

    def open_ui(self, _):
        webbrowser.open('http://localhost:5001')

    def toggle_launch_at_login(self, sender):
        if is_launch_at_login():
            disable_launch_at_login()
            sender.title = 'Launch at Login'
            rumps.notification('Helm', 'Launch at Login disabled', 'Helm won\'t start automatically')
        else:
            enable_launch_at_login()
            sender.title = '✓ Launch at Login'
            rumps.notification('Helm', 'Launch at Login enabled!', 'Helm will start automatically on login')

    def install_adb_action(self, _):
        rumps.notification('Helm', 'Installing ADB...', 'This may take a minute')
        result = install_adb()
        if result:
            rumps.notification('Helm', 'ADB Installed!', 'Ready to connect to devices')
            self.check_adb()
        else:
            rumps.notification('Helm', 'ADB Install Failed', 'Install Homebrew first from brew.sh')

    def quit_app(self, _):
        if self.zeroconf:
            self.zeroconf.close()
        rumps.quit_application()

if __name__ == '__main__':
    os.makedirs(UI_DIR, exist_ok=True)
    HelmServer().run()
