#!/usr/bin/env python3
"""make_ipk.py - build a small test webOS app (.ipk) for the simulator.

    python3 make_ipk.py com.example.hello 1.0.0 "Hello" out.ipk
"""
import io
import json
import sys
import tarfile
import time


def _tar(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as t:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mtime = int(time.time())
            t.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def _ar(members):
    out = b'!<arch>\n'
    for name, data in members:
        hdr = '%-16s%-12d%-6d%-6d%-8s%-10d`\n' % (name, int(time.time()), 0, 0, '100644', len(data))
        out += hdr.encode() + data + (b'\n' if len(data) % 2 else b'')
    return out


def make_ipk(app_id, version='1.0.0', title='Test App', padding=0):
    appinfo = json.dumps({'id': app_id, 'version': version, 'vendor': 'Helm test', 'type': 'web',
                          'main': 'index.html', 'title': title, 'icon': 'icon.png'}).encode()
    base = './usr/palm/applications/%s/' % app_id
    data = _tar({base + 'appinfo.json': appinfo, base + 'index.html': b'<h1>%s</h1>' % title.encode(),
                 base + 'pad.bin': b'\0' * padding})
    control = ('Package: %s\nVersion: %s\nSection: misc\nPriority: optional\nArchitecture: all\n'
               'Installed-Size: %d\nMaintainer: Helm test\nDescription: %s\nwebOS-Package-Format-Version: 2\n'
               % (app_id, version, len(data) // 1024 + 1, title)).encode()
    return _ar([('debian-binary', b'2.0\n'), ('control.tar.gz', _tar({'./control': control})),
                ('data.tar.gz', data)])


if __name__ == '__main__':
    open(sys.argv[4], 'wb').write(make_ipk(sys.argv[1], sys.argv[2], sys.argv[3]))
