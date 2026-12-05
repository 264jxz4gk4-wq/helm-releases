#!/usr/bin/env python3
"""
dev_server.py - Helm's web UI and Samsung server code, without the macOS menu
bar, for testing on any computer (with samsung_sim.py as the TV).

    SIM=192.0.2.2 python3 dev_server.py [--fixtures DIR]

LG and Roku modes are served too (lg.py, roku.py); point HELM_LG_DEVMODE_URL
at lg_sim.py's session service when testing against the simulated LG TV.

Serves ui/index.html on http://localhost:5001 like the Mac app does. Routes
the UI needs that only make sense with a real Android TV answer "nothing
here". With --fixtures, GitHub release lookups and downloads for the Samsung
catalog are answered from that folder (for testing without internet).
"""
import argparse
import io
import json
import os
import sys
import tempfile
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
sys.path.insert(0, ROOT)

ap = argparse.ArgumentParser()
ap.add_argument('--fixtures', default=None)
ap.add_argument('--data', default=None)
ap.add_argument('--port', type=int, default=5001)
ap.add_argument('--adb', default=None, help='an adb to use (tools/android-sim/adb for simulated Android TVs)')
ap.add_argument('--frame-apk', default=None)
args = ap.parse_args()

SIM = os.environ.get('SIM', '127.0.0.1')
os.environ.setdefault('HELM_SAMSUNG_SIGNIN_URL', 'http://%s:8095/accounts/signInGate' % SIM)
os.environ.setdefault('HELM_SAMSUNG_CERT_URL', 'http://%s:8095' % SIM)
os.environ.setdefault('HELM_SAMSUNG_CA_DIR', os.path.join(tempfile.gettempdir(), 'helm-samsung-sim-ca'))

from flask import Flask, jsonify, send_from_directory  # noqa: E402
import samsung  # noqa: E402
import lg  # noqa: E402
import roku  # noqa: E402
import tvcommon  # noqa: E402
import tvapps  # noqa: E402
import easyconnect  # noqa: E402
import apkinfo  # noqa: E402
import subprocess  # noqa: E402

if args.fixtures:
    FAKE = {
        'reisxd/TizenTube': ('v2.1.1', ['TizenTubeCobalt.wgt', 'TizenTubeOld.wgt']),
        'reisxd/TizenBrew': ('v2.0.5', ['TizenBrew.wgt']),
        'jeppevinkel/jellyfin-tizen-builds': ('2026-10-31-1830', ['Jellyfin.wgt']),
        'Moonfin-Client/Smart-TV': ('3.0.0', ['Moonfin_Tizen_Regular_v3.0.0.wgt']),
        'iBicha/playlet': ('v0.48.10', ['playlet.zip']),
        'TeamNewPipe/NewPipe': ('v0.29.1', ['NewPipe_v0.29.1.apk']),
        'yuliskov/SmartTube': ('32.68s', ['SmartTube_stable_32.68_arm64-v8a.apk', 'SmartTube_stable_32.68_armeabi-v7a.apk']),
        'theothernt/AerialViews': ('1.8.5', ['aerial-views-1.8.5.apk']),
    }
    real_urlopen = urllib.request.urlopen

    class Resp(io.BytesIO):
        def __init__(self, data):
            super().__init__(data)
            self.headers = {'Content-Length': str(len(data))}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, *a, **k):
        url = req.full_url if hasattr(req, 'full_url') else req
        for repo, (tag, assets) in FAKE.items():
            if url == 'https://api.github.com/repos/%s/releases/latest' % repo:
                return Resp(json.dumps({'tag_name': tag, 'assets': [
                    {'name': n, 'browser_download_url': 'https://github.com/%s/releases/download/%s/%s' % (repo, tag, n)}
                    for n in assets]}).encode())
            prefix = 'https://github.com/%s/releases/download/%s/' % (repo, tag)
            if url.startswith(prefix):
                path = os.path.join(args.fixtures, url[len(prefix):])
                if not os.path.exists(path):
                    raise urllib.error.HTTPError(url, 404, 'not found', {}, None)
                with open(path, 'rb') as f:
                    return Resp(f.read())
        return real_urlopen(req, *a, **k)

    import urllib.error  # noqa: E402
    urllib.request.urlopen = fake_urlopen

app = Flask(__name__)
data_dir = args.data or tempfile.mkdtemp(prefix='helm-dev-')
print('Helm data folder:', data_dir, flush=True)
app.register_blueprint(samsung.make_blueprint(
    local_ip=lambda: SIM, data_dir=os.path.join(data_dir, 'samsung'),
    ca_dir=os.path.join(ROOT, 'samsung_ca'),
    send_magic_packet=lambda mac, ip=None: print('Wake-on-LAN', mac, ip, flush=True)))
app.register_blueprint(lg.make_blueprint(
    local_ip=lambda: SIM, data_dir=os.path.join(data_dir, 'lg'),
    send_magic_packet=lambda mac, ip=None: print('Wake-on-LAN', mac, ip, flush=True)))
app.register_blueprint(roku.make_blueprint(
    data_dir=os.path.join(data_dir, 'roku'),
    send_magic_packet=lambda mac, ip=None: print('Wake-on-LAN', mac, ip, flush=True)))
app.register_blueprint(tvcommon.make_identify_blueprint([
    ('samsung', samsung.get_info), ('lg', lg.get_info), ('roku', roku.get_info)]))


@app.route('/')
def index():
    return send_from_directory(os.path.join(ROOT, 'ui'), 'index.html')


@app.route('/status')
def status():
    return jsonify({'status': 'ok', 'adb_found': True, 'platform': 'mac', 'version': 'dev'})


@app.route('/adb', methods=['POST'])
def adb():
    from flask import request
    cmd = str((request.get_json(silent=True) or {}).get('command') or '')
    if not args.adb or not cmd.startswith('adb '):
        return jsonify({'output': '', 'error': 'no devices/emulators found'})
    a = cmd[4:].split()
    r = subprocess.run([args.adb] + a, capture_output=True, text=True, timeout=60)
    return jsonify({'output': r.stdout, 'error': r.stderr})


@app.route('/app-info')
def app_info():
    from flask import request
    if not args.adb:
        return jsonify({'error': 'no adb'}), 404
    try:
        return jsonify(apkinfo.get_app_info(args.adb, request.args.get('ip', '') + ':5555', request.args.get('pkg', ''),
                                            os.path.join(data_dir, 'appinfo')))
    except Exception as e:
        return jsonify({'error': str(e)}), 404


app.register_blueprint(easyconnect.make_blueprint(get_adb=lambda: args.adb or 'adb'))
app.register_blueprint(tvapps.make_blueprint(
    get_adb=lambda: args.adb or 'adb', data_dir=data_dir, valid_ip=lambda ip: bool(tvcommon.IP_RE.match(ip or '')),
    frame_apk_path=lambda: args.frame_apk or '', photos_dir=os.path.join(data_dir, 'photos')))


@app.route('/scan-network')
def scan_network():
    return jsonify({'devices': [], 'subnet': ''})


@app.route('/tv-remote/status')
def tv_remote_status():
    return jsonify({'available': False})


@app.route('/check-update')
def check_update():
    return jsonify({'update': False})


if __name__ == '__main__':
    app.run(host='127.0.0.1', port=args.port, threaded=True)
