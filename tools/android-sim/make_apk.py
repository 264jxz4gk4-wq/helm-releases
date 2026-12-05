#!/usr/bin/env python3
"""make_apk.py - build a small test Android app (.apk) for the simulated TVs:
a real binary AndroidManifest.xml (package, version, minSdk, label) plus
optional native libraries for given ABIs. Not signed (the simulator doesn't check).
"""
import io
import struct
import zipfile

ATTR = {'label': 0x01010001, 'name': 0x01010003, 'versionCode': 0x0101021b, 'versionName': 0x0101021c,
        'minSdkVersion': 0x0101020c, 'split': 0}
ANDROID_NS = 'http://schemas.android.com/apk/res/android'


def _pool(strings):
    data = b''
    offs = []
    for s in strings:
        offs.append(len(data))
        enc = s.encode('utf-16-le')
        data += struct.pack('<H', len(s)) + enc + b'\0\0'
    while len(data) % 4:
        data += b'\0'
    hsize = 28
    start = hsize + 4 * len(strings)
    body = struct.pack('<%dI' % len(strings), *offs) + data
    return struct.pack('<HHIIIIII', 0x0001, hsize, hsize + len(body), len(strings), 0, 0, start, 0) + body


def manifest(package, version_code, version_name, min_sdk=21, label=None, split=None):
    # Attribute names with resource ids come first in the pool (resource map order).
    attr_names = ['label', 'name', 'versionCode', 'versionName', 'minSdkVersion']
    strings = attr_names + ['package', 'split', ANDROID_NS, 'android', 'manifest', 'uses-sdk', 'application',
                            package, version_name, label or package, split or '']
    idx = {s: i for i, s in enumerate(strings)}
    resmap = struct.pack('<%dI' % len(attr_names), *[ATTR[a] for a in attr_names])
    chunks = [_pool(strings), struct.pack('<HHI', 0x0180, 8, 8 + len(resmap)) + resmap]
    ns = idx[ANDROID_NS]
    chunks.append(struct.pack('<HHIIiii', 0x0100, 16, 24, 1, -1, idx['android'], ns))

    def elem(tag, attrs):
        body = b''
        for aname, (vtype, vdata, raw, in_ns) in attrs:
            body += struct.pack('<iiiHBBI', ns if in_ns else -1, idx[aname], raw, 8, 0, vtype, vdata)
        head = struct.pack('<iiHHHHHH', -1, idx[tag], 20, 20, len(attrs), 0, 0, 0)
        size = 16 + len(head) + len(body)
        return struct.pack('<HHIIi', 0x0102, 16, size, 1, -1) + head + body

    def end(tag):
        return struct.pack('<HHIIiii', 0x0103, 16, 24, 1, -1, -1, idx[tag])
    s = lambda v: (0x03, idx[v], idx[v], False)
    m_attrs = [('versionCode', (0x10, version_code, -1, True)), ('versionName', (0x03, idx[version_name], idx[version_name], True)),
               ('package', s(package))]
    if split:
        m_attrs.append(('split', s(split)))
    chunks.append(elem('manifest', m_attrs))
    if not split:
        chunks.append(elem('uses-sdk', [('minSdkVersion', (0x10, min_sdk, -1, True))]))
        chunks.append(end('uses-sdk'))
        chunks.append(elem('application', [('label', (0x03, idx[label or package], idx[label or package], True))]))
        chunks.append(end('application'))
    chunks.append(end('manifest'))
    body = b''.join(chunks)
    return struct.pack('<HHI', 0x0003, 8, 8 + len(body)) + body


def make_apk(package, version_code, version_name, label=None, abis=(), min_sdk=21, split=None, pad=0):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('AndroidManifest.xml', manifest(package, version_code, version_name, min_sdk, label, split))
        z.writestr('classes.dex', b'dex\n035\0' + b'\0' * 64)
        for a in abis:
            z.writestr('lib/%s/libapp.so' % a, b'\x7fELF' + b'\0' * 60)
        if pad:
            z.writestr('assets/pad.bin', b'\0' * pad)
    return buf.getvalue()
