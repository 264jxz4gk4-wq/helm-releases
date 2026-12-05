#!/usr/bin/env python3
"""
fake_adb.py - a stand-in for `adb` talking to simulated Android TVs, for
testing Helm's app updates and "Move to a new TV" without real TVs.

Each TV lives in $FAKE_ADB_HOME/<serial>/ : state.json (processor, Android
version, installed apps, settings) and fs/ (its files). Installs behave like
Android's package manager: the TV's processor (NO_MATCHING_ABIS), Android
version (OLDER_SDK), the app's signing key (UPDATE_INCOMPATIBLE) and
downgrades are checked, with the real error strings. Kodi writes its log when
it starts; with "kodi_strict" it can't use a folder Helm unpacked (to test
Helm putting things back).

    python3 fake_adb.py make-tv 10.0.0.5:5555 --abis arm64-v8a,armeabi-v7a --sdk 30 --model "TCL 55S"
then use it as adb (Helm finds it through HELM_ADB, see the tests).
"""
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import struct
import sys
import tarfile
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, '..', '..')))
import apkinfo  # noqa: E402  (only to read app files, like Android's package parser)

HOME = os.environ.get('FAKE_ADB_HOME', '/tmp/fake-adb')
KODI = 'org.xbmc.kodi'
KODI_FILES = '/sdcard/Android/data/org.xbmc.kodi/files'


def tv_dir(serial):
    return os.path.join(HOME, re.sub(r'[^A-Za-z0-9._-]', '_', serial))


class TV(object):
    def __init__(self, serial):
        self.serial = serial
        self.dir = tv_dir(serial)
        if not os.path.exists(os.path.join(self.dir, 'state.json')):
            raise KeyError(serial)
        with open(os.path.join(self.dir, 'state.json')) as f:
            self.s = json.load(f)
        self.fs = os.path.join(self.dir, 'fs')

    def save(self):
        tmp = os.path.join(self.dir, 'state.json.tmp')
        with open(tmp, 'w') as f:
            json.dump(self.s, f, indent=1)
        os.replace(tmp, os.path.join(self.dir, 'state.json'))

    def local(self, path):
        path = os.path.normpath('/' + path.lstrip('/'))
        return os.path.join(self.fs, path.lstrip('/'))

    def log(self, text):
        self.s.setdefault('events', []).append(text)


def signer_of(path):
    """Who signed an APK: the v2/v3 signer's public key, or the v1 certificate."""
    data = open(path, 'rb').read()
    i = data.rfind(b'APK Sig Block 42')
    if i > 0:
        size = struct.unpack_from('<Q', data, i - 8)[0]
        start = i + 16 - size - 8
        p = start + 8
        while p < i - 8:
            ln, pid = struct.unpack_from('<QI', data, p)
            if pid in (0x7109871a, 0xf05368c0):
                v = data[p + 12:p + 8 + ln]
                # signers seq -> first signer -> signed data, signatures, public key
                q = 4
                sl = struct.unpack_from('<I', v, q)[0]; q += 4
                signer = v[q:q + sl]
                r = 0
                for _ in range(2):
                    r += 4 + struct.unpack_from('<I', signer, r)[0]
                pk_len = struct.unpack_from('<I', signer, r)[0]
                return hashlib.sha1(signer[r + 4:r + 4 + pk_len]).hexdigest()[:16]
            p += 8 + ln
    try:
        z = zipfile.ZipFile(path)
        for n in z.namelist():
            if re.match(r'META-INF/[^/]+\.(RSA|EC|DSA)$', n):
                return hashlib.sha1(z.read(n)).hexdigest()[:16]
    except zipfile.BadZipFile:
        pass
    return 'unsigned'


def install(tv, apks, out):
    try:
        s = apkinfo.ApkSet(apks)
    except apkinfo.ApkError:
        out.append('Failure [INSTALL_PARSE_FAILED_NOT_APK: Failed to parse]')
        return 1
    pkg = s.package
    abis = s.native_abis
    if s.min_sdk > tv.s['sdk']:
        out.append('Failure [INSTALL_FAILED_OLDER_SDK: Requires newer sdk version #%d (current version is #%d)]'
                   % (s.min_sdk, tv.s['sdk']))
        return 1
    if abis and not set(abis) & set(tv.s['abis']):
        out.append('Failure [INSTALL_FAILED_NO_MATCHING_ABIS: INSTALL_FAILED_NO_MATCHING_ABIS: Failed to extract '
                   'native libraries, res=-113]')
        return 1
    def is_base(p):
        try:
            return bool(apkinfo.ApkSet([p]).package)
        except apkinfo.ApkError:
            return False
    base = next((p for p in apks if is_base(p)), apks[0])
    signer = signer_of(base)
    cur = tv.s['packages'].get(pkg)
    if cur and cur['signer'] != signer:
        out.append('Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: Existing package %s signatures do not match newer '
                   'version; ignoring!]' % pkg)
        return 1
    if cur and s.version_code < cur['version_code']:
        out.append('Failure [INSTALL_FAILED_VERSION_DOWNGRADE: Downgrade detected]')
        return 1
    total = sum(os.path.getsize(p) for p in apks)
    if total > tv.s.get('free', 10 ** 10):
        out.append('Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]')
        return 1
    folder = '/data/app/~~%s/%s-%s' % (hashlib.md5(os.urandom(8)).hexdigest()[:12], pkg, hashlib.md5(os.urandom(8)).hexdigest()[:8])
    if cur:
        for f in cur['files']:
            try:
                os.remove(tv.local(f))
            except OSError:
                pass
    files = []
    for n, p in enumerate(apks):
        name = 'base.apk' if p == base else 'split_%s.apk' % (re.sub(r'\.apk$', '', os.path.basename(p)).replace('split_', '') or n)
        dst = tv.local(folder + '/' + name)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy(p, dst)
        files.append(folder + '/' + name)
    tv.s['packages'][pkg] = {'version_code': s.version_code, 'version_name': s.version_name or '',
                             'installer': cur['installer'] if cur else '', 'files': files, 'signer': signer,
                             'abis': abis, 'label': s.label or pkg}
    tv.log('installed %s %s' % (pkg, s.version_name))
    out.append('Performing Streamed Install')
    out.append('Success')
    return 0


# ================================================================= shell
def kodi_start(tv):
    base = tv.local(KODI_FILES)
    kodi = os.path.join(base, '.kodi')
    if tv.s.get('kodi_strict') and tv.s.get('kodi_unpacked_by_shell'):
        tv.log('kodi could not use its folder')
        return  # starts, but can't write a thing
    os.makedirs(os.path.join(kodi, 'temp'), exist_ok=True)
    os.makedirs(os.path.join(kodi, 'userdata'), exist_ok=True)
    gs = os.path.join(kodi, 'userdata', 'guisettings.xml')
    if not os.path.exists(gs):
        open(gs, 'w').write('<settings version="2"></settings>\n')
    with open(os.path.join(kodi, 'temp', 'kodi.log'), 'a') as f:
        f.write('%s Starting Kodi\n' % time.strftime('%H:%M:%S'))
    tv.log('kodi started')


def run_simple(tv, argv, stdin_out, state):
    """One command. Returns exit code; writes output (str or bytes) to stdin_out list."""
    out = stdin_out
    if not argv:
        return 0
    c = argv[0]
    if c == 'echo':
        out.append(' '.join(argv[1:]))
        return 0
    if c == 'true':
        return 0
    if c == 'getprop':
        props = {'ro.product.cpu.abilist': ','.join(tv.s['abis']), 'ro.product.cpu.abi': tv.s['abis'][0],
                 'ro.build.version.sdk': str(tv.s['sdk']), 'ro.product.manufacturer': tv.s['manufacturer'],
                 'ro.product.model': tv.s['model'], 'ro.product.brand': tv.s['manufacturer'].lower(),
                 'ro.serialno': tv.s.get('net', {}).get('serial', 'SERIAL0')}
        out.append(props.get(argv[1], ''))
        return 0
    if c == 'pm' and argv[1:3] == ['list', 'packages']:
        for p, a in sorted(tv.s['packages'].items()):
            if '-3' in argv and a.get('system'):
                continue
            line = 'package:%s' % p
            if '--show-versioncode' in argv:
                line += ' versionCode:%d' % a['version_code']
            if '-i' in argv:
                line += '  installer=%s' % (a['installer'] or 'null')
            out.append(line)
        return 0
    if c == 'pm' and argv[1] == 'path':
        a = tv.s['packages'].get(argv[2])
        if not a:
            return 1
        out.extend('package:%s' % f for f in a['files'])
        return 0
    if c == 'dumpsys' and argv[1:2] == ['package']:
        a = tv.s['packages'].get(argv[2])
        if a:
            out.append('Packages:\n  Package [%s] (1a2b3c):\n    versionCode=%d minSdk=21 targetSdk=33\n    versionName=%s\n'
                       '    installerPackageName=%s' % (argv[2], a['version_code'], a['version_name'], a['installer'] or 'null'))
        return 0
    if c == 'settings':
        ns, key = argv[2], argv[3]
        if argv[1] == 'get':
            out.append(str(tv.s['settings'].get(ns, {}).get(key, 'null')))
        elif argv[1] == 'put':
            tv.s['settings'].setdefault(ns, {})[key] = argv[4]
        elif argv[1] == 'delete':
            tv.s['settings'].get(ns, {}).pop(key, None)
        return 0
    if c == 'am' and argv[1] == 'start':
        uri = argv[argv.index('-d') + 1] if '-d' in argv else (argv[argv.index('-a') + 1] if '-a' in argv else '')
        if tv.s.get('no_store') and uri.startswith(('market:', 'amzn:')):
            out.append('Error: Activity not started, unable to resolve Intent')
            return 1
        tv.s.setdefault('opened', []).append(uri)
        out.append('Starting: Intent { act=android.intent.action.VIEW dat=%s }' % uri)
        return 0
    if c == 'am' and argv[1] == 'force-stop':
        if argv[2] in tv.s.setdefault('running', []):
            tv.s['running'].remove(argv[2])
        return 0
    if c == 'monkey':
        pkg = argv[argv.index('-p') + 1]
        if pkg not in tv.s['packages']:
            out.append('** No activities found to run, monkey aborted.')
            return 1
        tv.s.setdefault('running', []).append(pkg)
        if pkg == KODI:
            kodi_start(tv)
        out.append('Events injected: 1')
        return 0
    if c == '[':
        flag, path = argv[1], tv.local(argv[2])
        if flag == '-d':
            return 0 if os.path.isdir(path) else 1
        if flag == '-s':
            return 0 if os.path.isfile(path) and os.path.getsize(path) > 0 else 1
        return 1
    if c == 'touch':
        for p in argv[1:]:
            lp = tv.local(p)
            if tv.s.get('readonly_kodi') and lp.startswith(tv.local(KODI_FILES)):
                out.append('touch: %s: Permission denied' % p)
                return 1
            os.makedirs(os.path.dirname(lp), exist_ok=True)
            open(lp, 'a').close()
        return 0
    if c == 'rm':
        for p in [a for a in argv[1:] if not a.startswith('-')]:
            lp = tv.local(p)
            if os.path.isdir(lp):
                shutil.rmtree(lp, ignore_errors=True)
            elif os.path.exists(lp):
                os.remove(lp)
        return 0
    if c == 'mv':
        src, dst = tv.local(argv[1]), tv.local(argv[2])
        if not os.path.exists(src):
            return 1
        os.rename(src, dst)
        return 0
    if c == 'mkdir':
        for p in [a for a in argv[1:] if not a.startswith('-')]:
            os.makedirs(tv.local(p), exist_ok=True)
        return 0
    if c == 'chmod':
        return 0
    if c == 'cd':
        state['cwd'] = argv[1]
        return 0 if os.path.isdir(tv.local(argv[1])) else 1
    if c == 'tar':
        if '-cf' in argv:
            excl = [a.split('=', 1)[1] for a in argv if a.startswith('--exclude=')]
            base = tv.local(state.get('cwd', '/'))
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode='w') as t:
                def skip(ti):
                    rel = ti.name[2:] if ti.name.startswith('./') else ti.name
                    pats = [e[2:] if e.startswith('./') else e for e in excl]
                    return None if any(rel == e or rel.startswith(e + '/') for e in pats) else ti
                t.add(base, arcname='.', filter=skip)
            out.append(buf.getvalue())
            return 0
        if '-xf' in argv:
            src = tv.local(argv[argv.index('-xf') + 1])
            dst = tv.local(argv[argv.index('-C') + 1]) if '-C' in argv else tv.local(state.get('cwd', '/'))
            try:
                with tarfile.open(src) as t:
                    t.extractall(dst)
            except (tarfile.TarError, OSError) as e:
                out.append('tar: %s' % e)
                return 1
            if dst.startswith(tv.local(KODI_FILES)):
                tv.s['kodi_unpacked_by_shell'] = True
            return 0
    if c == 'ls':
        d = tv.local(argv[-1])
        if not os.path.isdir(d):
            out.append('ls: %s: No such file or directory' % argv[-1])
            return 1
        out.extend(sorted(os.listdir(d)))
        return 0
    if c == 'pm' and argv[1] == 'grant':
        tv.s['packages'].get(argv[2], {}).setdefault('granted', []).append(argv[3])
        return 0
    if c == 'am' and argv[1] == 'broadcast':
        tv.s.setdefault('broadcasts', []).append(' '.join(argv[2:]))
        out.append('Broadcast completed: result=0')
        return 0
    if c == 'pidof':
        return 0 if argv[1] in tv.s.get('running', []) else 1
    out.append('/system/bin/sh: %s: inaccessible or not found' % c)
    return 127


def run_shell(tv, cmd):
    """A tiny sh: ; && || pipes into grep, $(settings get ns key)."""
    cmd = re.sub(r'\$\(settings get (\w+) (\w+)\)',
                 lambda m: str(tv.s['settings'].get(m.group(1), {}).get(m.group(2), 'null')), cmd)
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=';&|')
    lex.whitespace_split = True
    tokens = list(lex)
    out, status, state = [], 0, {}
    seq, op = [], ';'
    groups = []  # (op_before, [pipeline of argv])
    cur, pipeline = [], []
    for t in tokens + [';']:
        if t in (';', '&&', '||', '|'):
            pipeline.append(cur)
            cur = []
            if t == '|':
                continue
            groups.append((op, pipeline))
            pipeline, op = [], t
        else:
            cur.append(t)
    for before, pipe in groups:
        if before == '&&' and status != 0:
            continue
        if before == '||' and status == 0:
            continue
        sub = []
        status = run_simple(tv, pipe[0], sub, state)
        for stage in pipe[1:]:
            text = '\n'.join(x for x in sub if isinstance(x, str))
            sub = []
            if stage[0] == 'grep':
                pat = stage[-1]
                lines = [l for l in text.splitlines() if pat in l]
                if '-m1' in stage:
                    lines = lines[:1]
                sub.extend(lines)
                status = 0 if lines else 1
        out.extend(sub)
    return out, status


# ------------------------------------------------- network / wireless debugging
# state['net']: classic (port 5555 always on, like Fire TV's ADB debugging),
# wd (wireless debugging on), connect_port, pairing {port, code} while the TV
# shows "Pair device with pairing code", paired (this computer is paired),
# tcpip (5555 opened with `adb tcpip 5555`; lost on restart).
def net(tv):
    return tv.s.setdefault('net', {'classic': True})


def tv_by_ip(ip):
    try:
        return TV(ip + ':5555')
    except KeyError:
        return None


def reachable(tv, port):
    n = net(tv)
    if os.path.exists(os.path.join(tv.dir, 'off')):
        return False
    if port == 5555:
        return bool(n.get('classic') or n.get('tcpip'))
    return bool(n.get('wd') and n.get('paired') and port == n.get('connect_port'))


def net_command(args, serial):
    """pair / connect / disconnect / tcpip / mdns. Returns an exit code, or None if not one of these."""
    c = args[0]
    if c == 'pair':
        ip, port = args[1].rsplit(':', 1)
        tv = tv_by_ip(ip)
        pr = net(tv).get('pairing') if tv else None
        if not pr or int(port) != pr['port']:
            print('Failed: Unable to start pairing client.\nerror: unable to connect to %s' % args[1])
            return 1
        if args[2] != pr['code']:
            print('Failed: Wrong password or connection was dropped.')
            return 1
        n = net(tv)
        n['paired'] = True
        n['pairing'] = None
        tv.log('paired')
        tv.save()
        print('Successfully paired to %s [guid=adb-%s-ab12Cd]' % (args[1], n.get('serial', 'SERIAL')))
        return 0
    if c == 'connect':
        ip, _, port = args[1].partition(':')
        tv = tv_by_ip(ip)
        port = int(port or 5555)
        if tv and reachable(tv, port):
            print('connected to %s' % args[1])
            return 0
        if tv and port == net(tv).get('connect_port') and net(tv).get('wd') and not net(tv).get('paired'):
            print('failed to connect to %s' % args[1])
            return 1
        print('failed to connect to \'%s\': Connection refused' % args[1])
        return 1
    if c == 'disconnect':
        print('disconnected %s' % (args[1] if len(args) > 1 else 'everything'))
        return 0
    if c == 'mdns' and args[1:2] == ['services']:
        print('List of discovered mdns services')
        for d in sorted(os.listdir(HOME)) if os.path.isdir(HOME) else []:
            if not os.path.exists(os.path.join(HOME, d, 'state.json')) or os.path.exists(os.path.join(HOME, d, 'off')):
                continue
            tv = TV(d.replace('_', ':'))
            n, ip = net(tv), d.rsplit('_', 1)[0]
            if n.get('wd'):
                print('adb-%s-ab12Cd\t_adb-tls-connect._tcp\t%s:%d' % (n.get('serial', 'S'), ip, n['connect_port']))
            if n.get('pairing'):
                print('adb-%s-ab12Cd\t_adb-tls-pairing._tcp\t%s:%d' % (n.get('serial', 'S'), ip, n['pairing']['port']))
        return 0
    if c == 'tcpip' and serial:
        ip, port = serial.rsplit(':', 1)
        tv = tv_by_ip(ip)
        if tv and reachable(tv, int(port)):
            net(tv)['tcpip'] = True
            tv.save()
            print('restarting in TCP mode port: 5555')
            return 0
        sys.stderr.write("adb: device '%s' not found\n" % serial)
        return 1
    return None


def main(argv):
    args = argv[1:]
    serial = None
    if args[:1] == ['reboot-tv']:          # simulator control: the TV restarts
        tv = TV(args[1])
        n = net(tv)
        n['tcpip'] = False
        if n.get('wd'):
            n['connect_port'] = 30000 + (n.get('connect_port', 30000) * 7 + 13) % 15000
        n['pairing'] = None
        tv.log('restarted')
        tv.save()
        return 0
    if args[:1] == ['make-tv']:
        serial = args[1]
        opts = dict(zip(args[2::2], args[3::2]))
        d = tv_dir(serial)
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(os.path.join(d, 'fs', 'sdcard'))
        json.dump({'abis': opts.get('--abis', 'arm64-v8a,armeabi-v7a').split(','), 'sdk': int(opts.get('--sdk', 30)),
                   'manufacturer': opts.get('--maker', 'TCL'), 'model': opts.get('--model', 'Android TV'),
                   'packages': {}, 'settings': {'secure': {}, 'system': {}, 'global': {}}},
                  open(os.path.join(d, 'state.json'), 'w'))
        return 0
    if args[:1] == ['-s']:
        serial, args = args[1], args[2:]
    if not args:
        return 1
    r = net_command(args, serial)
    if r is not None:
        return r
    if args[0] == 'devices':
        print('List of devices attached')
        for n in sorted(os.listdir(HOME)) if os.path.isdir(HOME) else []:
            print('%s\tdevice' % n.replace('_', ':', 1) if False else '%s\tdevice' % n)
        return 0
    ip, _, port = (serial or '').rpartition(':')
    tv = tv_by_ip(ip)
    if not tv or not reachable(tv, int(port or 0)):
        sys.stderr.write("adb: device '%s' not found\n" % serial)
        return 1
    if os.path.exists(os.path.join(tv.dir, 'off')):
        sys.stderr.write("adb: device '%s' not found\n" % serial)
        return 1
    try:
        c = args[0]
        if c in ('shell', 'exec-out'):
            out, status = run_shell(tv, ' '.join(args[1:]))
            for x in out:
                if isinstance(x, bytes):
                    sys.stdout.buffer.write(x)
                else:
                    sys.stdout.write(x + '\n')
            return status
        if c == 'pull':
            src = tv.local(args[1])
            if not os.path.exists(src):
                sys.stderr.write("adb: error: remote object '%s' does not exist\n" % args[1])
                return 1
            if os.path.isdir(src):
                shutil.copytree(src, args[2], dirs_exist_ok=True)
            else:
                shutil.copy(src, args[2])
            print('%s: 1 file pulled.' % args[1])
            return 0
        if c == 'push':
            dst = tv.local(args[2])
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy(args[1], dst)
            print('%s: 1 file pushed.' % args[1])
            return 0
        if c in ('install', 'install-multiple'):
            apks = [a for a in args[1:] if not a.startswith('-')]
            out = []
            code = install(tv, apks, out)
            print('\n'.join(out))
            return code
        if c == 'uninstall':
            if tv.s['packages'].pop(args[1], None) is None:
                print('Failure [DELETE_FAILED_INTERNAL_ERROR]')
                return 1
            print('Success')
            return 0
        sys.stderr.write('fake adb: unsupported %s\n' % c)
        return 1
    finally:
        tv.save()


if __name__ == '__main__':
    sys.exit(main(sys.argv) or 0)
