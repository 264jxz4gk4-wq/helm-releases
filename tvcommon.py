"""
tvcommon.py - pieces shared by Helm's non-Android TV modes (lg.py, roku.py):
downloads, GitHub release lookups, background install jobs, and SSDP.

samsung.py predates this file and keeps its own copies.
"""
import io
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid

from samsung import HelmError, version_tuple  # noqa: F401  (re-exported)

IP_RE = re.compile(r'^[0-9]{1,3}(\.[0-9]{1,3}){3}$')
MAX_APP = 400 * 1024 * 1024


def http_get(url, timeout=20, headers=None, limit=8 * 1024 * 1024):
    req = urllib.request.Request(url, headers=dict({'User-Agent': 'Helm'}, **(headers or {})))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit)


def download(url, progress=lambda p: None, what='the app'):
    """Bytes of an https download, with progress 0..1."""
    if not url.startswith('https://'):
        raise HelmError('Only secure (https) downloads are allowed.')
    req = urllib.request.Request(url, headers={'User-Agent': 'Helm'})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            total = int(r.headers.get('Content-Length') or 0)
            buf = io.BytesIO()
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                buf.write(chunk)
                if buf.tell() > MAX_APP:
                    raise HelmError('That download is too big to be a TV app.')
                if total:
                    progress(min(1.0, buf.tell() / float(total)))
            return buf.getvalue()
    except (urllib.error.URLError, OSError, socket.timeout):
        raise HelmError("Couldn't download %s. Check the internet connection and try again." % what)


class Releases(object):
    """Latest GitHub release of a repo, cached for an hour."""

    def __init__(self):
        self.cache = {}

    def latest(self, repo, name):
        hit = self.cache.get(repo)
        if hit and time.time() - hit[0] < 3600:
            return hit[1]
        try:
            rel = json.loads(http_get('https://api.github.com/repos/%s/releases/latest' % repo,
                                      headers={'Accept': 'application/vnd.github+json'}).decode('utf-8'))
        except (urllib.error.URLError, OSError, ValueError, socket.timeout):
            raise HelmError("Couldn't check for the latest %s. Check the internet connection." % name)
        self.cache[repo] = (time.time(), rel)
        return rel

    def asset(self, repo, pattern, name):
        rel = self.latest(repo, name)
        for a in rel.get('assets') or []:
            if re.match(pattern, a.get('name', ''), re.I):
                return {'url': a['browser_download_url'], 'name': a['name'], 'version': rel.get('tag_name', '')}
        raise HelmError("The latest %s release doesn't have a file Helm recognizes." % name)


class Jobs(object):
    """Installs run in the background; the page polls /<tv>/job?id=."""

    def __init__(self):
        self.jobs = {}

    def busy(self, ip):
        return any(j['ip'] == ip and j['state'] == 'running' for j in self.jobs.values())

    def start(self, ip, title, fn):
        jid = uuid.uuid4().hex[:12]
        job = self.jobs[jid] = {'id': jid, 'ip': ip, 'state': 'running', 'step': 'Starting', 'percent': 0,
                                'title': title or '', 'started': time.time()}

        def run():
            try:
                fn(job)
                if job['state'] == 'running':
                    job.update(state='done', percent=100, step='Installed')
            except HelmError as e:
                job.update(state='error', error=str(e), kind=e.kind, **e.extra)
            except Exception as e:  # never leave a job spinning
                job.update(state='error', error='Something went wrong: %s' % e, kind='bug')

        threading.Thread(target=run, daemon=True).start()
        for k in sorted(self.jobs, key=lambda k: self.jobs[k]['started'])[:-20]:
            self.jobs.pop(k, None)
        return jid

    def get(self, jid):
        return self.jobs.get(jid)


def step_fn(job):
    def step(text, pct=None):
        job['step'] = text
        if pct is not None:
            job['percent'] = int(pct)
    return step


def ssdp_search(st, timeout=2.0, target=None, mx=1):
    """SSDP M-SEARCH. With target, asks that one address (unicast);
    otherwise the local network. Returns [(ip, headers)]."""
    msg = ('M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\n'
           'MX: %d\r\nST: %s\r\n\r\n' % (mx, st)).encode()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    out = []
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.settimeout(0.3)
        dest = (target, 1900) if target else ('239.255.255.250', 1900)
        s.sendto(msg, dest)
        end = time.time() + timeout
        resent = False
        while time.time() < end:
            try:
                data, addr = s.recvfrom(4096)
            except socket.timeout:
                if not resent and time.time() > end - timeout / 2:
                    s.sendto(msg, dest)  # UDP: ask twice
                    resent = True
                continue
            if target and addr[0] != target:
                continue
            headers = {}
            for line in data.decode('utf-8', 'replace').split('\r\n')[1:]:
                if ':' in line:
                    k, v = line.split(':', 1)
                    headers[k.strip().lower()] = v.strip()
            out.append((addr[0], headers))
            if target:
                break
    except OSError:
        pass
    finally:
        s.close()
    return out


def port_open(ip, port, timeout=1.5):
    try:
        socket.create_connection((ip, port), timeout=timeout).close()
        return True
    except (OSError, socket.timeout):
        return False


def satisfies(version, spec):
    """Tiny semver range check for specs like '>=5.0', '>=4.0 <9', '^6'."""
    if not spec or not version:
        return True
    v = version_tuple(version)
    for part in re.split(r'[\s,]+', str(spec).strip()):
        m = re.match(r'^(>=|<=|>|<|=|\^|~)?\s*v?([\d.]+)', part)
        if not m:
            continue
        op, want = m.group(1) or '=', version_tuple(m.group(2))
        if op == '>=' and not v >= want: return False
        if op == '>' and not v > want: return False
        if op == '<=' and not v <= want: return False
        if op == '<' and not v < want: return False
        if op == '^' and not (v >= want and v[0] == want[0]): return False
        if op == '~' and not (v >= want and v[:2] == want[:2]): return False
        if op == '=' and not v[:len(m.group(2).split('.'))] == want[:len(m.group(2).split('.'))]: return False
    return True


def make_identify_blueprint(probes):
    """/tv/identify?ip= : which kind of non-Android TV is at an address.
    probes: [(type, fn(ip) -> info or None)], asked at the same time."""
    import concurrent.futures
    from flask import Blueprint, jsonify, request
    bp = Blueprint('tvidentify', __name__)

    @bp.route('/tv/identify', methods=['GET'])
    def identify():
        ip = str(request.args.get('ip') or '')
        if not IP_RE.match(ip):
            return jsonify({'success': False, 'error': 'invalid ip'}), 400
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(probes)) as ex:
            futs = [(t, ex.submit(fn, ip)) for t, fn in probes]
            for t, f in futs:  # in order: the first that recognises the TV wins
                try:
                    info = f.result(timeout=8)
                except Exception:
                    info = None
                if info:
                    return jsonify({'success': True, 'type': t, 'info': info})
        return jsonify({'success': True, 'type': None})

    return bp
