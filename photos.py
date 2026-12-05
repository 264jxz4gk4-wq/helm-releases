"""
photos.py - "TV Photos": send photos from the phone to the TV's screensaver.

The TV side is Helm Frame (HelmFrame/, package com.helm.frame), a tiny
screensaver app that shows whatever is in /sdcard/Pictures/HelmFrame.
This module is a Flask blueprint used by both the Mac and Windows servers:

  GET  /photos/status?ip=     is Helm Frame installed and the active screensaver?
  POST /photos/setup  {ip}    install Helm Frame and make it the screensaver
  POST /photos/off    {ip}    put the TV's previous screensaver back
  GET  /photos/list?ip=       photos on the TV, newest first
  GET  /photos/thumb?ip=&name=   small JPEG preview of one photo
  POST /photos/upload {ip, data}  one photo, base64; resized, rotated, sent to the TV
  POST /photos/delete {ip, names} remove photos from the TV
  POST /photos/settings {ip, interval, shuffle, fit}
  POST /photos/play   {ip}    start the slideshow on the TV right now

Photos are resized to at most 2048px and re-saved as JPEG with the camera's
rotation applied, so the TV never has to deal with HEIC, EXIF rotation or
50-megapixel originals. File names start with the date the photo was taken,
so "in order" means chronological.
"""
import base64
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime

from flask import Blueprint, jsonify, request, send_file
from PIL import Image, ImageOps

FRAME_PKG = 'com.helm.frame'
FRAME_DREAM = 'com.helm.frame/.FrameDream'
TV_DIR = '/sdcard/Pictures/HelmFrame'
MAX_SIDE = 2048
THUMB_SIDE = 400
MAX_UPLOAD = 40 * 1024 * 1024
NAME_RE = re.compile(r'^[A-Za-z0-9_-]{1,80}\.(jpg|jpeg|png|webp)$')
DEFAULT_SETTINGS = {'interval': 15, 'shuffle': True, 'fit': 'fill'}


def make_blueprint(get_adb, frame_apk_path, data_dir, valid_ip):
    """get_adb(): path to adb. frame_apk_path(): bundled HelmFrame.apk.
    data_dir: where thumbnails and settings are kept. valid_ip(ip): bool."""
    bp = Blueprint('photos', __name__)

    def adb(ip, args, timeout=60):
        r = subprocess.run([get_adb(), '-s', '%s:5555' % ip] + args,
                           capture_output=True, text=True, timeout=timeout)
        return (r.stdout or '') + (r.stderr or '')

    def tv_dir(ip):
        d = os.path.join(data_dir, ip.replace('.', '_'))
        os.makedirs(os.path.join(d, 'thumbs'), exist_ok=True)
        return d

    def load_settings(ip):
        try:
            with open(os.path.join(tv_dir(ip), 'settings.json')) as f:
                return dict(DEFAULT_SETTINGS, **json.load(f))
        except Exception:
            return dict(DEFAULT_SETTINGS)

    def send_settings(ip, s):
        adb(ip, ['shell', 'am', 'broadcast', '-a', 'com.helm.frame.SETTINGS',
                 '-n', FRAME_PKG + '/.SettingsReceiver',
                 '--ei', 'interval', str(int(s['interval'])),
                 '--ez', 'shuffle', 'true' if s['shuffle'] else 'false',
                 '--es', 'fit', s['fit']])

    def list_names(ip):
        out = adb(ip, ['shell', 'ls', TV_DIR])
        return sorted((n.strip() for n in out.splitlines() if NAME_RE.match(n.strip())), reverse=True)

    def args():
        body = request.get_json(silent=True) or {}
        ip = str(body.get('ip') or request.args.get('ip') or '')
        if not valid_ip(ip):
            return None, body
        return ip, body

    def err(msg, code=400):
        return jsonify({'success': False, 'error': msg}), code

    # ------------------------------------------------------------- status/setup
    @bp.route('/photos/status', methods=['GET'])
    def status():
        ip, _ = args()
        if not ip:
            return err('invalid ip')
        installed = 'package:' in adb(ip, ['shell', 'pm', 'path', FRAME_PKG])
        current = adb(ip, ['shell', 'settings', 'get', 'secure', 'screensaver_components']).strip()
        names = list_names(ip) if installed else []
        return jsonify({'success': True, 'installed': installed,
                        'active': installed and FRAME_PKG in current,
                        'count': len(names), 'settings': load_settings(ip),
                        'bundled': os.path.exists(frame_apk_path())})

    @bp.route('/photos/setup', methods=['POST'])
    def setup():
        ip, _ = args()
        if not ip:
            return err('invalid ip')
        apk = frame_apk_path()
        if not os.path.exists(apk):
            return err("Helm Frame isn't included in this copy of Helm. Update Helm and try again.", 500)
        out = adb(ip, ['install', '-r', apk], timeout=180)
        if 'Success' not in out:
            return err("Couldn't install Helm Frame on the TV: %s" % out.strip()[:200], 500)
        # Let it read the photos folder (one of these applies, depending on Android version).
        for perm in ('android.permission.READ_MEDIA_IMAGES', 'android.permission.READ_EXTERNAL_STORAGE'):
            adb(ip, ['shell', 'pm', 'grant', FRAME_PKG, perm])
        # Remember the TV's own screensaver so "Turn off" can put it back.
        current = adb(ip, ['shell', 'settings', 'get', 'secure', 'screensaver_components']).strip()
        if FRAME_PKG not in current:
            with open(os.path.join(tv_dir(ip), 'previous_screensaver.txt'), 'w') as f:
                f.write(current)
        adb(ip, ['shell', 'mkdir', '-p', TV_DIR])
        adb(ip, ['shell', 'settings', 'put', 'secure', 'screensaver_components', FRAME_DREAM])
        adb(ip, ['shell', 'settings', 'put', 'secure', 'screensaver_enabled', '1'])
        send_settings(ip, load_settings(ip))
        now = adb(ip, ['shell', 'settings', 'get', 'secure', 'screensaver_components']).strip()
        if FRAME_PKG not in now:
            return err("The TV didn't accept Helm Frame as its screensaver.", 500)
        return jsonify({'success': True})

    @bp.route('/photos/off', methods=['POST'])
    def off():
        ip, _ = args()
        if not ip:
            return err('invalid ip')
        prev = ''
        try:
            with open(os.path.join(tv_dir(ip), 'previous_screensaver.txt')) as f:
                prev = f.read().strip()
        except OSError:
            pass
        if prev and prev != 'null' and FRAME_PKG not in prev:
            adb(ip, ['shell', 'settings', 'put', 'secure', 'screensaver_components', prev])
        else:
            adb(ip, ['shell', 'settings', 'delete', 'secure', 'screensaver_components'])
        return jsonify({'success': True})

    # ------------------------------------------------------------- photos
    @bp.route('/photos/list', methods=['GET'])
    def list_photos():
        ip, _ = args()
        if not ip:
            return err('invalid ip')
        out = []
        for n in list_names(ip):
            m = re.match(r'^(\d{4})(\d{2})(\d{2})-', n)
            out.append({'name': n, 'date': '%s-%s-%s' % m.groups() if m else None})
        return jsonify({'success': True, 'photos': out})

    def make_thumb(img, path):
        t = img.copy()
        t.thumbnail((THUMB_SIDE, THUMB_SIDE))
        t.convert('RGB').save(path, 'JPEG', quality=80)

    @bp.route('/photos/thumb', methods=['GET'])
    def thumb():
        ip, _ = args()
        name = request.args.get('name', '')
        if not ip or not NAME_RE.match(name):
            return err('invalid request')
        path = os.path.join(tv_dir(ip), 'thumbs', name.rsplit('.', 1)[0] + '.jpg')
        if not os.path.exists(path):
            # Not sent from this computer: pull it once and make a preview.
            fd, tmp = tempfile.mkstemp(suffix='.img')
            os.close(fd)
            try:
                adb(ip, ['pull', '%s/%s' % (TV_DIR, name), tmp])
                with Image.open(tmp) as im:
                    make_thumb(im, path)
            except Exception:
                return err('not found', 404)
            finally:
                os.unlink(tmp)
        resp = send_file(path, mimetype='image/jpeg')
        resp.headers['Cache-Control'] = 'max-age=86400'
        return resp

    @bp.route('/photos/upload', methods=['POST'])
    def upload():
        ip, body = args()
        if not ip:
            return err('invalid ip')
        try:
            raw = base64.b64decode(str(body.get('data') or ''), validate=False)
        except Exception:
            return err("That photo didn't come through. Try again.")
        if not raw or len(raw) > MAX_UPLOAD:
            return err('That photo is empty or too large.')
        try:
            img = Image.open(io.BytesIO(raw))
            taken = None
            exif = img.getexif()
            stamp = exif.get_ifd(0x8769).get(36867) or exif.get(306)
            if stamp:
                try:
                    taken = datetime.strptime(str(stamp).strip()[:19], '%Y:%m:%d %H:%M:%S')
                except ValueError:
                    taken = None
            img = ImageOps.exif_transpose(img).convert('RGB')
        except Exception:
            return err("Couldn't read that photo. Try sending it as a JPEG.")
        img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, 'JPEG', quality=88, optimize=True)
        data = buf.getvalue()
        digest = hashlib.sha1(raw).hexdigest()[:10]
        if body.get('taken') and not taken:
            try:
                taken = datetime.fromisoformat(str(body['taken']).replace('Z', '')[:19])
            except ValueError:
                pass
        name = '%s-%s.jpg' % ((taken or datetime.now()).strftime('%Y%m%d-%H%M%S'), digest)
        if any(n.endswith(digest + '.jpg') for n in list_names(ip)):
            return jsonify({'success': True, 'name': name, 'duplicate': True})
        fd, tmp = tempfile.mkstemp(suffix='.jpg')
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        try:
            adb(ip, ['shell', 'mkdir', '-p', TV_DIR])
            out = adb(ip, ['push', tmp, '%s/%s' % (TV_DIR, name)], timeout=120)
        finally:
            os.unlink(tmp)
        if 'error' in out.lower() or 'failed' in out.lower():
            return err("Couldn't copy the photo to the TV: %s" % out.strip()[:150], 500)
        make_thumb(img, os.path.join(tv_dir(ip), 'thumbs', name.rsplit('.', 1)[0] + '.jpg'))
        return jsonify({'success': True, 'name': name})

    @bp.route('/photos/delete', methods=['POST'])
    def delete():
        ip, body = args()
        if not ip:
            return err('invalid ip')
        names = [n for n in (body.get('names') or []) if isinstance(n, str) and NAME_RE.match(n)]
        if not names:
            return err('no photos selected')
        for i in range(0, len(names), 40):
            adb(ip, ['shell', 'rm', '-f'] + ['%s/%s' % (TV_DIR, n) for n in names[i:i + 40]])
        for n in names:
            try:
                os.unlink(os.path.join(tv_dir(ip), 'thumbs', n.rsplit('.', 1)[0] + '.jpg'))
            except OSError:
                pass
        return jsonify({'success': True, 'removed': len(names)})

    @bp.route('/photos/settings', methods=['POST'])
    def settings():
        ip, body = args()
        if not ip:
            return err('invalid ip')
        s = load_settings(ip)
        if 'interval' in body:
            try:
                s['interval'] = max(3, min(3600, int(body['interval'])))
            except (TypeError, ValueError):
                return err('invalid interval')
        if 'shuffle' in body:
            s['shuffle'] = bool(body['shuffle'])
        if body.get('fit') in ('fit', 'fill'):
            s['fit'] = body['fit']
        with open(os.path.join(tv_dir(ip), 'settings.json'), 'w') as f:
            json.dump(s, f)
        send_settings(ip, s)
        return jsonify({'success': True, 'settings': s})

    @bp.route('/photos/play', methods=['POST'])
    def play():
        ip, _ = args()
        if not ip:
            return err('invalid ip')
        out = adb(ip, ['shell', 'am', 'start', '-n', FRAME_PKG + '/.PreviewActivity'])
        if 'Error' in out:
            return err("Couldn't start the slideshow. Set up TV Photos first.", 500)
        return jsonify({'success': True})

    return bp
