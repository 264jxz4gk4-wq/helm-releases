"""
apkinfo.py - read Android APKs without any third-party dependencies.

Used by the Helm server (Mac and Windows) for two things:
  1. validate_download(): make sure a downloaded file really is an app
     (a single .apk, or an .xapk/.apks bundle of split APKs) before we try
     to install it, and tell the user in plain words when it isn't.
  2. get_app_info(): pull an installed app off the TV and read its real
     name, launcher icon and TV banner, cached per app version.

It parses Android's binary XML (AndroidManifest.xml) and the compiled
resource table (resources.arsc) directly, so it works with apps whose
resource file names are obfuscated and with split APKs whose images live
in a separate density split.
"""
import base64
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import zipfile

# ---------------------------------------------------------------- constants
RES_STRING_POOL = 0x0001
RES_TABLE = 0x0002
RES_XML = 0x0003
RES_XML_START_ELEMENT = 0x0102
RES_XML_RESOURCE_MAP = 0x0180
RES_TABLE_PACKAGE = 0x0200
RES_TABLE_TYPE = 0x0201

TYPE_NULL = 0x00
TYPE_REFERENCE = 0x01
TYPE_STRING = 0x03
TYPE_INT_DEC = 0x10
TYPE_INT_COLOR_FIRST = 0x1c
TYPE_INT_COLOR_LAST = 0x1f

# Framework attribute ids, used when attribute names were stripped.
ATTR_IDS = {
    0x01010001: 'label', 0x01010002: 'icon', 0x01010003: 'name',
    0x0101021b: 'versionCode', 0x0101021c: 'versionName',
    0x0101020c: 'minSdkVersion', 0x01010270: 'targetSdkVersion',
    0x010103f2: 'banner', 0x01010199: 'drawable',
}

PKG_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$')
IMAGE_EXT = ('.png', '.webp', '.jpg', '.jpeg')


class ApkError(Exception):
    """An error whose message is safe and friendly to show to the user."""


# ---------------------------------------------------------------- string pool
def _read_string_pool(data, off):
    _type, hsize, size, count, _styles, flags, strings_start, _ss = \
        struct.unpack_from('<HHIIIIII', data, off)
    utf8 = bool(flags & 0x100)
    offsets = struct.unpack_from('<%dI' % count, data, off + hsize)
    base = off + strings_start
    out = []
    for o in offsets:
        p = base + o
        try:
            if utf8:
                n = data[p]; p += 1
                if n & 0x80:
                    p += 1
                blen = data[p]; p += 1
                if blen & 0x80:
                    blen = ((blen & 0x7f) << 8) | data[p]; p += 1
                out.append(data[p:p + blen].decode('utf-8', 'replace'))
            else:
                n = struct.unpack_from('<H', data, p)[0]; p += 2
                if n & 0x8000:
                    n = ((n & 0x7fff) << 16) | struct.unpack_from('<H', data, p)[0]; p += 2
                out.append(data[p:p + n * 2].decode('utf-16-le', 'replace'))
        except Exception:
            out.append('')
    return out, off + size


# ---------------------------------------------------------------- binary XML
def parse_axml(data):
    """Return a list of (tag, {attr: (type, data, raw_string)}) in document order."""
    if len(data) < 8 or struct.unpack_from('<H', data, 0)[0] != RES_XML:
        raise ApkError('not a binary XML file')
    strings, resmap = [], []
    elements = []
    off = struct.unpack_from('<H', data, 2)[0]
    end = len(data)
    while off + 8 <= end:
        ctype, hsize, csize = struct.unpack_from('<HHI', data, off)
        if csize < 8:
            break
        if ctype == RES_STRING_POOL:
            strings, _ = _read_string_pool(data, off)
        elif ctype == RES_XML_RESOURCE_MAP:
            resmap = list(struct.unpack_from('<%dI' % ((csize - hsize) // 4), data, off + hsize))
        elif ctype == RES_XML_START_ELEMENT:
            p = off + hsize
            _ns, name_i, astart, asize, acount = struct.unpack_from('<iiHHH', data, p)
            tag = strings[name_i] if 0 <= name_i < len(strings) else ''
            attrs = {}
            ap = p + astart
            for _ in range(acount):
                _ans, aname, araw, _vsize, _r0, vtype, vdata = struct.unpack_from('<iiiHBBI', data, ap)
                name = strings[aname] if 0 <= aname < len(strings) else ''
                if (not name) and 0 <= aname < len(resmap):
                    name = ATTR_IDS.get(resmap[aname], '')
                elif 0 <= aname < len(resmap) and resmap[aname] in ATTR_IDS:
                    name = ATTR_IDS[resmap[aname]]
                raw = strings[araw] if 0 <= araw < len(strings) else None
                if vtype == TYPE_STRING and raw is None and 0 <= vdata < len(strings):
                    raw = strings[vdata]
                attrs[name] = (vtype, vdata, raw)
                ap += asize or 20
            elements.append((tag, attrs))
        off += csize
    return elements


# ---------------------------------------------------------------- resources.arsc
class ResTable(object):
    """Minimal resources.arsc reader: resource id -> [(config, type, data)]."""

    def __init__(self, data):
        self.entries = {}
        if struct.unpack_from('<H', data, 0)[0] != RES_TABLE:
            raise ApkError('bad resource table')
        hsize = struct.unpack_from('<H', data, 2)[0]
        off = hsize
        self.strings = []
        while off + 8 <= len(data):
            ctype, _h, csize = struct.unpack_from('<HHI', data, off)
            if csize < 8:
                break
            if ctype == RES_STRING_POOL:
                self.strings, _ = _read_string_pool(data, off)
            elif ctype == RES_TABLE_PACKAGE:
                self._read_package(data, off, csize)
            off += csize

    def _read_package(self, data, off, csize):
        hsize = struct.unpack_from('<H', data, off + 2)[0]
        pkg_id = struct.unpack_from('<I', data, off + 8)[0]
        p = off + hsize
        end = off + csize
        while p + 8 <= end:
            ctype, h, size = struct.unpack_from('<HHI', data, p)
            if size < 8:
                break
            if ctype == RES_TABLE_TYPE:
                self._read_type(data, p, h, pkg_id)
            p += size

    def _read_type(self, data, p, hsize, pkg_id):
        type_id, flags, _res, count, entries_start = struct.unpack_from('<BBHII', data, p + 8)
        cfg_off = p + 20
        cfg_size = struct.unpack_from('<I', data, cfg_off)[0]
        cfg = data[cfg_off:cfg_off + cfg_size]
        lang = cfg[8:10] if len(cfg) >= 10 else b'\0\0'
        density = struct.unpack_from('<H', cfg, 14)[0] if len(cfg) >= 16 else 0
        config = {'lang': lang.decode('latin-1').strip('\0'), 'density': density,
                  'night': (cfg[24] & 0x30) == 0x20 if len(cfg) > 24 else False,
                  'size': cfg_size}
        idx_off = p + hsize
        sparse = flags & 0x01
        off16 = flags & 0x02
        pairs = []
        if sparse:
            for i in range(count):
                idx, o = struct.unpack_from('<HH', data, idx_off + i * 4)
                pairs.append((idx, o * 4))
        elif off16:
            for i in range(count):
                o = struct.unpack_from('<H', data, idx_off + i * 2)[0]
                if o != 0xffff:
                    pairs.append((i, o * 4))
        else:
            for i in range(count):
                o = struct.unpack_from('<I', data, idx_off + i * 4)[0]
                if o != 0xffffffff:
                    pairs.append((i, o))
        base = p + entries_start
        for idx, o in pairs:
            e = base + o
            try:
                esize, eflags = struct.unpack_from('<HH', data, e)
                if eflags & 0x0008:  # compact entry
                    vtype = eflags >> 8
                    vdata = struct.unpack_from('<I', data, e + 4)[0]
                elif eflags & 0x0001:  # complex/bag entry, not useful here
                    continue
                else:
                    _vs, _r0, vtype, vdata = struct.unpack_from('<HBBI', data, e + esize)
            except struct.error:
                continue
            rid = (pkg_id << 24) | (type_id << 16) | idx
            self.entries.setdefault(rid, []).append((config, vtype, vdata))

    def string(self, i):
        return self.strings[i] if 0 <= i < len(self.strings) else ''


def _density_rank(d):
    # Prefer the highest real density; anydpi (adaptive icons) after; nodpi/none last.
    if d == 0xfffe:
        return 500
    if d in (0, 0xffff):
        return 1
    return d


class ApkSet(object):
    """One app: its base APK plus any split APKs, read straight from the zips."""

    def __init__(self, paths):
        self.zips = []
        for pth in paths:
            try:
                self.zips.append(zipfile.ZipFile(pth))
            except zipfile.BadZipFile:
                continue
        if not self.zips:
            raise ApkError('not a valid app file')
        base = None
        for z in self.zips:
            if 'AndroidManifest.xml' in z.namelist():
                m = parse_axml(z.read('AndroidManifest.xml'))
                if m and m[0][0] == 'manifest' and 'split' not in m[0][1]:
                    base = (z, m)
                    break
        if base is None:
            raise ApkError('no base APK found (only split pieces)')
        self.base_zip, self.manifest = base
        self.tables = []
        for z in self.zips:
            if 'resources.arsc' in z.namelist():
                try:
                    self.tables.append((z, ResTable(z.read('resources.arsc'))))
                except Exception:
                    pass

    # ---- manifest facts
    def _attr(self, tag, name):
        for t, a in self.manifest:
            if t == tag and name in a:
                return a[name]
        return None

    @property
    def package(self):
        v = self._attr('manifest', 'package')
        return v[2] if v else None

    @property
    def version_code(self):
        v = self._attr('manifest', 'versionCode')
        return v[1] if v else 0

    @property
    def version_name(self):
        v = self._attr('manifest', 'versionName')
        if not v:
            return None
        return v[2] if v[0] == TYPE_STRING else self._resolve_string(v)

    @property
    def min_sdk(self):
        v = self._attr('uses-sdk', 'minSdkVersion')
        return v[1] if v and v[0] == TYPE_INT_DEC else (int(v[2]) if v and (v[2] or '').isdigit() else 1)

    @property
    def native_abis(self):
        abis = set()
        for z in self.zips:
            for n in z.namelist():
                if n.startswith('lib/') and n.endswith('.so'):
                    abis.add(n.split('/')[1])
        return sorted(abis)

    def is_tv_app(self):
        for t, a in self.manifest:
            if t == 'category' and (a.get('name', (0, 0, ''))[2] or '').endswith('LEANBACK_LAUNCHER'):
                return True
        return self._attr('application', 'banner') is not None

    # ---- resource resolution
    def _values(self, rid, depth=0):
        out = []
        for z, t in self.tables:
            for cfg, vt, vd in t.entries.get(rid, []):
                if vt == TYPE_REFERENCE and depth < 5:
                    out.extend(self._values(vd, depth + 1))
                else:
                    out.append((z, t, cfg, vt, vd))
        return out

    def _resolve_string(self, v):
        vtype, vdata, raw = v
        if vtype == TYPE_STRING:
            return raw
        if vtype != TYPE_REFERENCE:
            return None
        vals = [x for x in self._values(vdata) if x[3] == TYPE_STRING]
        if not vals:
            return None
        vals.sort(key=lambda x: (x[2]['lang'] not in ('', 'en'), x[2]['lang'] != ''))
        z, t, cfg, vt, vd = vals[0]
        return t.string(vd)

    @property
    def label(self):
        v = self._attr('application', 'label')
        name = self._resolve_string(v) if v else None
        if not name:
            for t, a in self.manifest:
                if t == 'activity' and 'label' in a:
                    name = self._resolve_string(a['label'])
                    if name:
                        break
        return (name or '').strip() or None

    def _image(self, rid, depth=0):
        """Return (bytes, mime, background_color) for a drawable resource id."""
        files = []
        for z, t, cfg, vt, vd in self._values(rid):
            if vt == TYPE_STRING and not cfg['night']:
                files.append((_density_rank(cfg['density']), z, t.string(vd)))
            elif TYPE_INT_COLOR_FIRST <= vt <= TYPE_INT_COLOR_LAST:
                return None, None, '#%06x' % (vd & 0xffffff)
        files.sort(key=lambda f: -f[0])
        # First choice: a real bitmap at the best density.
        for _r, z, path in files:
            if path.lower().endswith(IMAGE_EXT) and path in z.namelist():
                mime = 'image/webp' if path.lower().endswith('.webp') else 'image/png'
                return z.read(path), mime, None
        # Otherwise an adaptive icon: use its foreground bitmap on its background colour.
        if depth == 0:
            for _r, z, path in files:
                if path.endswith('.xml') and path in z.namelist():
                    try:
                        x = parse_axml(z.read(path))
                    except Exception:
                        continue
                    fg = bg = None
                    for tag, a in x:
                        d = a.get('drawable')
                        if tag == 'foreground' and d and d[0] == TYPE_REFERENCE:
                            fg = d[1]
                        if tag == 'background' and d:
                            bg = d
                    if fg:
                        data, mime, _ = self._image(fg, 1)
                        color = None
                        if bg and bg[0] == TYPE_REFERENCE:
                            color = self._image(bg[1], 1)[2]
                        elif bg and TYPE_INT_COLOR_FIRST <= bg[0] <= TYPE_INT_COLOR_LAST:
                            color = '#%06x' % (bg[1] & 0xffffff)
                        if data:
                            return data, mime, color
        return None, None, None

    def _drawable_attr(self, name):
        v = self._attr('application', name)
        if not v:
            for t, a in self.manifest:
                if t == 'activity' and name in a:
                    v = a[name]
                    break
        if v and v[0] == TYPE_REFERENCE:
            return self._image(v[1])
        return None, None, None

    def visuals(self):
        out = {}
        for key in ('icon', 'banner'):
            data, mime, color = self._drawable_attr(key)
            if data:
                out[key] = 'data:%s;base64,%s' % (mime, base64.b64encode(data).decode())
                if color and key == 'icon':
                    out['icon_background'] = color
        return out


# ---------------------------------------------------------------- downloads
def validate_download(path, workdir):
    """
    Check a downloaded file before installing it.
    Returns {'apks': [paths to install], 'package', 'label', 'version', 'min_sdk', 'abis'}.
    Raises ApkError with a friendly message when it isn't installable.
    """
    size = os.path.getsize(path)
    if size == 0:
        raise ApkError('The download was empty. The link may be broken.')
    with open(path, 'rb') as f:
        head = f.read(512)
    low = head.lower()
    if b'<html' in low or b'<!doctype' in low or head.lstrip()[:1] == b'<':
        raise ApkError('The link gave back a web page instead of an app. '
                       'The download link has probably changed.')
    if head[:4] != b'PK\x03\x04':
        raise ApkError("The downloaded file isn't an Android app.")
    try:
        z = zipfile.ZipFile(path)
        names = z.namelist()
    except zipfile.BadZipFile:
        raise ApkError('The download is damaged or incomplete. Try again.')

    if 'AndroidManifest.xml' in names:
        apks = [path]
    else:
        # .xapk / .apks / .apkm bundle: a zip holding a base APK plus splits.
        inner = [n for n in names if n.lower().endswith('.apk') and '/' not in n.strip('/')]
        if not inner:
            raise ApkError("The download is a zip file, but there's no app inside it.")
        apks = []
        for n in inner:
            out = os.path.join(workdir, os.path.basename(n))
            with z.open(n) as src, open(out, 'wb') as dst:
                shutil.copyfileobj(src, dst)
            apks.append(out)
    try:
        s = ApkSet(apks)
    except ApkError:
        raise ApkError("The download doesn't contain a complete app.")
    if not s.package:
        raise ApkError("Couldn't read the app's details from the download.")
    # Put the base APK first, the order adb install-multiple expects.
    base_name = s.base_zip.filename
    apks.sort(key=lambda p: p != base_name)
    return {'apks': apks, 'package': s.package, 'label': s.label,
            'version': s.version_name, 'min_sdk': s.min_sdk, 'abis': s.native_abis}


_INSTALL_ERRORS = [
    ('INSTALL_FAILED_OLDER_SDK', 'This app needs a newer version of Android than this TV has.'),
    ('INSTALL_FAILED_NO_MATCHING_ABIS', "This version of the app isn't built for this TV's processor."),
    ('INSTALL_FAILED_INSUFFICIENT_STORAGE', "The TV doesn't have enough free space."),
    ('INSTALL_FAILED_UPDATE_INCOMPATIBLE', 'A different copy of this app is already installed. Uninstall it first, then try again.'),
    ('INSTALL_FAILED_VERSION_DOWNGRADE', 'A newer version of this app is already installed.'),
    ('INSTALL_FAILED_MISSING_SPLIT', 'This app comes in several pieces and the download only had some of them.'),
    ('INSTALL_PARSE_FAILED_NO_CERTIFICATES', "The app file isn't signed, so Android won't install it."),
    ('INSTALL_FAILED_USER_RESTRICTED', 'The TV blocked the install. Allow installs from unknown sources and try again.'),
    ('INSTALL_FAILED_VERIFICATION_FAILURE', 'The TV blocked the install. Allow installs from unknown sources and try again.'),
    ('device offline', "Lost the connection to the TV. Make sure it's on and try again."),
    ('not found', "Couldn't reach the TV. Reconnect it in Devices and try again."),
]


def friendly_install_error(text):
    for key, msg in _INSTALL_ERRORS:
        if key in text:
            return msg
    m = re.search(r'Failure \[([A-Z_]+)', text)
    return 'The TV refused the install (%s).' % (m.group(1) if m else (text.strip()[:120] or 'unknown error'))


def _adb(adb, serial, args, timeout=30):
    r = subprocess.run([adb, '-s', serial] + args, capture_output=True, text=True, timeout=timeout)
    return (r.stdout or '') + (r.stderr or '')


def install_download(adb, serial, path):
    """Validate, install and verify. Always returns a dict; never raises."""
    work = tempfile.mkdtemp(prefix='helm-install-')
    try:
        try:
            info = validate_download(path, work)
        except ApkError as e:
            return {'success': False, 'error': str(e)}
        sdk = _adb(adb, serial, ['shell', 'getprop', 'ro.build.version.sdk']).strip()
        if sdk.isdigit() and info['min_sdk'] > int(sdk):
            return {'success': False, 'package': info['package'],
                    'error': 'This app needs a newer version of Android than this TV has.'}
        if len(info['apks']) == 1:
            out = _adb(adb, serial, ['install', '-r', info['apks'][0]], timeout=300)
        else:
            out = _adb(adb, serial, ['install-multiple', '-r'] + info['apks'], timeout=300)
        if 'Success' not in out:
            return {'success': False, 'package': info['package'], 'output': out,
                    'error': friendly_install_error(out)}
        # Don't trust "Success" alone: confirm Android now knows the package.
        check = _adb(adb, serial, ['shell', 'pm', 'path', info['package']])
        if 'package:' not in check:
            return {'success': False, 'package': info['package'], 'output': out,
                    'error': "The TV said it installed, but the app isn't showing up. Try again."}
        return {'success': True, 'package': info['package'], 'label': info['label'],
                'version': info['version'], 'output': out}
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------- installed apps
def _version_code(adb, serial, pkg):
    out = _adb(adb, serial, ['shell', 'dumpsys', 'package', pkg])
    m = re.search(r'versionCode=(\d+)', out)
    return m.group(1) if m else None


def get_app_info(adb, serial, pkg, cache_dir):
    """Real name + icon/banner for an installed package, cached by version."""
    if not PKG_RE.match(pkg or ''):
        raise ApkError('invalid package name')
    vc = _version_code(adb, serial, pkg)
    if vc is None:
        raise ApkError('app not installed')
    os.makedirs(cache_dir, exist_ok=True)
    cache = os.path.join(cache_dir, '%s-%s.json' % (pkg, vc))
    if os.path.exists(cache):
        with open(cache) as f:
            return json.load(f)
    paths = [l[8:].strip() for l in _adb(adb, serial, ['shell', 'pm', 'path', pkg]).splitlines()
             if l.startswith('package:')]
    # The base plus density/screen splits hold the name and images;
    # CPU (abi) and language splits don't, so skip pulling those.
    want = [p for p in paths if p.endswith('/base.apk') or re.search(r'split_config\.\w*dpi\.apk$', p)]
    work = tempfile.mkdtemp(prefix='helm-info-')
    try:
        local = []
        for i, p in enumerate(want or paths[:1]):
            dst = os.path.join(work, '%d.apk' % i)
            _adb(adb, serial, ['pull', p, dst], timeout=180)
            if os.path.exists(dst):
                local.append(dst)
        s = ApkSet(local)
        info = {'package': pkg, 'label': s.label or pkg, 'version': s.version_name,
                'version_code': vc, 'tv_app': s.is_tv_app()}
        info.update(s.visuals())
    finally:
        shutil.rmtree(work, ignore_errors=True)
    # Drop older cached versions of this app, then save.
    for f in os.listdir(cache_dir):
        if f.startswith(pkg + '-') and f.endswith('.json'):
            try:
                os.remove(os.path.join(cache_dir, f))
            except OSError:
                pass
    with open(cache, 'w') as f:
        json.dump(info, f)
    return info
