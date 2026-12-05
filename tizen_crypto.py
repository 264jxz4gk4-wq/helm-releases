"""
tizen_crypto.py - the cryptography Samsung (Tizen) TVs need, in plain Python.

Like atvremote.py, this deliberately uses no third-party packages, so the
Mac and Windows builds don't grow and nothing needs compiling. It covers:

  * certificate requests (PKCS#10) for Samsung's developer certificate server,
    including the distributor request that names the TV's unique id (DUID);
  * reading the certificates Samsung sends back (who signed them, which TVs
    they cover, when they expire);
  * signing a Tizen app (.wgt) with the author and distributor certificates,
    in the W3C widget-signature format the TV checks before installing.

The signature layout follows Samsung's own Apache-2.0 web IDE
(github.com/Samsung/webIDE-common-tizentv), which is what Tizen Studio and the
community installers produce and what TVs accept.
"""
import base64
import hashlib
import io
import os
import re
import secrets
import time
import zipfile
from urllib.parse import quote

from atvremote import rsa_keygen  # same pure-Python RSA key generator Helm already ships

# ----------------------------------------------------------------- DER write
def _der_len(n):
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, 'big')
    return bytes([0x80 | len(b)]) + b


def tlv(tag, content):
    return bytes([tag]) + _der_len(len(content)) + content


def seq(*parts):
    return tlv(0x30, b''.join(parts))


def der_set(*parts):
    # DER requires SET OF members sorted by their encoding.
    return tlv(0x31, b''.join(sorted(parts)))


def der_int(n):
    b = n.to_bytes(max(1, (n.bit_length() + 8) // 8), 'big')
    return tlv(0x02, b)


def oid(dotted):
    nums = [int(x) for x in dotted.split('.')]
    out = bytearray([40 * nums[0] + nums[1]])
    for n in nums[2:]:
        enc = [n & 0x7F]
        n >>= 7
        while n:
            enc.append(0x80 | (n & 0x7F))
            n >>= 7
        out += bytes(reversed(enc))
    return tlv(0x06, bytes(out))


def utf8(s):
    return tlv(0x0C, s.encode('utf-8'))


def ia5(s):
    return tlv(0x16, s.encode('ascii'))


def octets(b):
    return tlv(0x04, b)


def bits(b):
    return tlv(0x03, b'\x00' + b)


NULL = b'\x05\x00'
OID_RSA = '1.2.840.113549.1.1.1'
OID_SHA256_RSA = '1.2.840.113549.1.1.11'
OID_SHA512_RSA = '1.2.840.113549.1.1.13'
OID_CN = '2.5.4.3'
OID_EMAIL = '1.2.840.113549.1.9.1'
OID_EXT_REQUEST = '1.2.840.113549.1.9.14'
OID_SAN = '2.5.29.17'

_HASH_OIDS = {
    'sha256': '2.16.840.1.101.3.4.2.1',
    'sha512': '2.16.840.1.101.3.4.2.3',
}

# ------------------------------------------------------------------ DER read
def der_read(buf, pos=0):
    """(tag, content, next_pos) for the element at buf[pos]."""
    tag = buf[pos]
    ln = buf[pos + 1]
    pos += 2
    if ln & 0x80:
        nb = ln & 0x7F
        ln = int.from_bytes(buf[pos:pos + nb], 'big')
        pos += nb
    return tag, buf[pos:pos + ln], pos + ln


def der_children(content):
    out, pos = [], 0
    while pos < len(content):
        start = pos
        tag, val, pos = der_read(content, pos)
        out.append((tag, val, content[start:pos]))
    return out


def oid_str(content):
    first = content[0]
    nums = [first // 40, first % 40]
    n = 0
    for b in content[1:]:
        n = (n << 7) | (b & 0x7F)
        if not b & 0x80:
            nums.append(n)
            n = 0
    return '.'.join(str(x) for x in nums)

# ----------------------------------------------------------------------- PEM
def pem(label, der):
    b = base64.b64encode(der).decode()
    return ('-----BEGIN %s-----\n' % label + '\n'.join(b[i:i + 64] for i in range(0, len(b), 64)) +
            '\n-----END %s-----\n' % label)


def pem_blocks(text):
    """Every DER block in a PEM file (or the bytes themselves if already DER)."""
    if isinstance(text, bytes):
        if not text.lstrip().startswith(b'-----'):
            return [text]
        text = text.decode('ascii', 'replace')
    return [base64.b64decode(re.sub(r'\s+', '', m))
            for m in re.findall(r'-----BEGIN [^-]+-----(.*?)-----END [^-]+-----', text, re.S)]

# ----------------------------------------------------------------------- RSA
def private_key_der(key):
    p, q, d = key['p'], key['q'], key['d']
    return seq(der_int(0), der_int(key['n']), der_int(key['e']), der_int(d), der_int(p), der_int(q),
               der_int(d % (p - 1)), der_int(d % (q - 1)), der_int(pow(q, -1, p)))


def private_key_from_der(der):
    _, body, _ = der_read(der)
    nums = [int.from_bytes(v, 'big') for t, v, _ in der_children(body)]
    return {'n': nums[1], 'e': nums[2], 'd': nums[3], 'p': nums[4], 'q': nums[5]}


def public_key_der(key):
    return seq(seq(oid(OID_RSA), NULL), bits(seq(der_int(key['n']), der_int(key['e']))))


def _digest_info(data, hash_name):
    h = hashlib.new(hash_name, data).digest()
    return seq(seq(oid(_HASH_OIDS[hash_name]), NULL), octets(h))


def rsa_sign(key, data, hash_name='sha512'):
    di = _digest_info(data, hash_name)
    k = (key['n'].bit_length() + 7) // 8
    em = b'\x00\x01' + b'\xff' * (k - len(di) - 3) + b'\x00' + di
    m = int.from_bytes(em, 'big')
    # CRT is ~4x faster than a plain pow(m, d, n) on 2048-bit keys.
    if 'p' in key and 'q' in key:
        p, q, d = key['p'], key['q'], key['d']
        m1 = pow(m, d % (p - 1), p)
        m2 = pow(m, d % (q - 1), q)
        h = (pow(q, -1, p) * (m1 - m2)) % p
        s = m2 + h * q
    else:
        s = pow(m, key['d'], key['n'])
    return s.to_bytes(k, 'big')


def rsa_verify(n, e, signature, data, hash_name='sha512'):
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    em = pow(int.from_bytes(signature, 'big'), e, n).to_bytes(k, 'big')
    di = _digest_info(data, hash_name)
    return em == b'\x00\x01' + b'\xff' * (k - len(di) - 3) + b'\x00' + di

# ------------------------------------------------------------- names & CSRs
def name_der(*pairs):
    """X.501 Name from (oid, value) pairs, one attribute per RDN, in order."""
    rdns = []
    for o, value in pairs:
        val = ia5(value) if o == OID_EMAIL else utf8(value)
        rdns.append(der_set(seq(oid(o), val)))
    return seq(*rdns)


def make_csr(key, subject, san_uris=None, hash_name='sha512'):
    """PKCS#10 certificate request (DER). san_uris: URIs for a SubjectAltName request."""
    attrs = b''
    if san_uris:
        general_names = seq(*[tlv(0x86, u.encode('ascii')) for u in san_uris])
        ext = seq(seq(oid(OID_SAN), octets(general_names)))
        attrs = seq(oid(OID_EXT_REQUEST), der_set(ext))
    info = seq(der_int(0), subject, public_key_der(key), tlv(0xA0, attrs))
    alg = seq(oid(OID_SHA512_RSA if hash_name == 'sha512' else OID_SHA256_RSA), NULL)
    return seq(info, alg, bits(rsa_sign(key, info, hash_name)))


def author_csr(key, common_name='Helm'):
    return make_csr(key, name_der((OID_CN, common_name)))


def distributor_csr(key, email, duids):
    uris = ['URN:tizen:packageid='] + ['URN:tizen:deviceid=%s' % d for d in duids]
    return make_csr(key, name_der((OID_CN, 'TizenSDK'), (OID_EMAIL, email)), uris)

# ------------------------------------------------------------- certificates
def _time(tag, content):
    s = content.decode('ascii')
    fmt = '%y%m%d%H%M%SZ' if tag == 0x17 else '%Y%m%d%H%M%SZ'
    return int(time.mktime(time.strptime(s, fmt)) - time.timezone)


def parse_cert(der):
    """The parts of an X.509 certificate Helm cares about."""
    _, cert, _ = der_read(der)
    parts = der_children(cert)
    tbs_raw = parts[0][2]
    sig_alg = oid_str(der_children(parts[1][1])[0][1])
    signature = parts[2][1][1:]
    items = der_children(parts[0][1])
    if items[0][0] == 0xA0:
        items = items[1:]
    serial = int.from_bytes(items[0][1], 'big')
    issuer = items[2][2]
    validity = der_children(items[3][1])
    subject = items[4][2]
    spki = der_children(items[5][1])
    rsa = der_children(der_read(spki[1][1][1:])[1])
    n, e = int.from_bytes(rsa[0][1], 'big'), int.from_bytes(rsa[1][1], 'big')
    uris = []
    for t, v, _ in items[6:]:
        if t != 0xA3:
            continue
        for ext in der_children(der_read(v)[1]):
            fields = der_children(ext[1])
            if oid_str(fields[0][1]) != OID_SAN:
                continue
            for gt, gv, _ in der_children(der_read(fields[-1][1])[1]):
                if gt == 0x86:
                    uris.append(gv.decode('ascii', 'replace'))
    return {
        'der': der, 'tbs': tbs_raw, 'sig_alg': sig_alg, 'signature': signature,
        'serial': serial, 'issuer': issuer, 'subject': subject,
        'not_before': _time(validity[0][0], validity[0][1]),
        'not_after': _time(validity[1][0], validity[1][1]),
        'n': n, 'e': e, 'san_uris': uris,
        'duids': [u.split('=', 1)[1] for u in uris if u.startswith('URN:tizen:deviceid=')],
        'common_name': _name_value(subject, OID_CN),
    }


def _name_value(name_der_bytes, want):
    for rdn in der_children(der_read(name_der_bytes)[1]):
        for atv in der_children(rdn[1]):
            f = der_children(atv[1])
            if oid_str(f[0][1]) == want:
                return f[1][1].decode('utf-8', 'replace')
    return ''


def cert_signed_by(child, parent):
    """True when `parent` (parsed) issued and signed `child` (parsed)."""
    if child['issuer'] != parent['subject']:
        return False
    h = {OID_SHA512_RSA: 'sha512', OID_SHA256_RSA: 'sha256'}.get(child['sig_alg'])
    return bool(h) and rsa_verify(parent['n'], parent['e'], child['signature'], child['tbs'], h)


def load_ca_folder(folder):
    out = []
    if not os.path.isdir(folder):
        return out
    for f in sorted(os.listdir(folder)):
        if f.lower().endswith(('.cer', '.crt', '.pem')):
            with open(os.path.join(folder, f), 'rb') as fh:
                for der in pem_blocks(fh.read()):
                    try:
                        out.append(parse_cert(der))
                    except Exception:
                        pass
    return out


def find_issuer(cert, cas):
    """The intermediate CA (from `cas`) that signed `cert`, or None."""
    for ca in cas:
        if ca['subject'] != ca['issuer'] and cert_signed_by(cert, ca):
            return ca
    return None


def new_key():
    return rsa_keygen(2048)

# ------------------------------------------------------- widget signatures
_DSIG = 'http://www.w3.org/2000/09/xmldsig#'
_SIG_FILE = re.compile(r'^(author-signature|signature\d+)\.xml$')


def _prop_object(sig_id):
    role = 'author' if sig_id == 'AuthorSignature' else 'distributor'
    return ('<Object Id="prop">'
            '<SignatureProperties xmlns:dsp="http://www.w3.org/2009/xmldsig-properties">'
            '<SignatureProperty Id="profile" Target="#%s">'
            '<dsp:Profile URI="http://www.w3.org/ns/widgets-digsig#profile"></dsp:Profile>'
            '</SignatureProperty>'
            '<SignatureProperty Id="role" Target="#%s">'
            '<dsp:Role URI="http://www.w3.org/ns/widgets-digsig#role-%s"></dsp:Role>'
            '</SignatureProperty>'
            '<SignatureProperty Id="identifier" Target="#%s">'
            '<dsp:Identifier></dsp:Identifier>'
            '</SignatureProperty></SignatureProperties></Object>') % (sig_id, sig_id, role, sig_id)


def prop_digest(sig_id):
    """sha512 of the canonical (C14N 1.1) form of the signature's <Object Id="prop">.
    In canonical form the element inherits the Signature's default namespace."""
    obj = _prop_object(sig_id).replace('<Object Id="prop">', '<Object xmlns="%s" Id="prop">' % _DSIG, 1)
    return base64.b64encode(hashlib.sha512(obj.encode('utf-8')).digest()).decode()


def _wrap76(s):
    return re.sub(r'(.{76})', '\\1\n', s)


def _reference(uri, digest_b64, prop=False):
    transform = ('<Transforms>\n<Transform Algorithm="http://www.w3.org/2006/12/xml-c14n11"></Transform>\n'
                 '</Transforms>\n') if prop else ''
    return ('<Reference URI="%s">\n%s'
            '<DigestMethod Algorithm="http://www.w3.org/2001/04/xmlenc#sha512"></DigestMethod>\n'
            '<DigestValue>%s</DigestValue>\n</Reference>\n') % (uri, transform, _wrap76(digest_b64))


def file_uri(name):
    # Matches JavaScript's encodeURIComponent, what Samsung's own signer uses.
    return quote(name, safe="-_.!~*'()")


def signature_xml(sig_id, files, key, chain):
    """One widget signature (author or distributor) over `files` [(name, bytes)].
    chain: [leaf_der, intermediate_der]."""
    refs = ''.join(_reference(file_uri(n), base64.b64encode(hashlib.sha512(d).digest()).decode())
                   for n, d in files)
    refs += _reference('#prop', prop_digest(sig_id), prop=True)
    signed_info = ('<SignedInfo>\n'
                   '<CanonicalizationMethod Algorithm="http://www.w3.org/2001/10/xml-exc-c14n#"></CanonicalizationMethod>\n'
                   '<SignatureMethod Algorithm="http://www.w3.org/2001/04/xmldsig-more#rsa-sha512"></SignatureMethod>\n'
                   + refs + '</SignedInfo>')
    # Exclusive C14N of SignedInfo: the element gains the inherited default
    # namespace; everything inside is already in canonical form (no
    # attributes to reorder, empty elements written out, nothing to escape).
    canonical = signed_info.replace('<SignedInfo>', '<SignedInfo xmlns="%s">' % _DSIG, 1)
    sig_value = base64.b64encode(rsa_sign(key, canonical.encode('utf-8'), 'sha512')).decode()
    certs = ''.join('\n<X509Certificate>\n%s\n</X509Certificate>' % _wrap76(base64.b64encode(c).decode())
                    for c in chain)
    return ('<Signature xmlns="%s" Id="%s">\n' % (_DSIG, sig_id) + signed_info + '\n'
            '<SignatureValue>\n%s\n</SignatureValue>\n' % _wrap76(sig_value) +
            '<KeyInfo>\n<X509Data>%s\n</X509Data>\n</KeyInfo>\n' % certs +
            _prop_object(sig_id) + '\n</Signature>\n').encode('utf-8')


def sign_wgt(wgt_bytes, author, distributor):
    """Re-sign a .wgt for one TV. author/distributor: {'key': rsa key, 'chain': [leaf, ca]}.
    Returns the new .wgt bytes. Any signatures already in the package are replaced."""
    src = zipfile.ZipFile(io.BytesIO(wgt_bytes))
    files = []
    for info in src.infolist():
        if info.is_dir() or _SIG_FILE.match(info.filename):
            continue
        files.append((info.filename, src.read(info)))
    if not any(n == 'config.xml' for n, _ in files):
        raise ValueError("This isn't a Samsung TV app (no config.xml inside).")
    author_xml = signature_xml('AuthorSignature', files, author['key'], author['chain'])
    dist_files = [('author-signature.xml', author_xml)] + files
    dist_xml = signature_xml('DistributorSignature', dist_files, distributor['key'], distributor['chain'])
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('signature1.xml', dist_xml)
        z.writestr('author-signature.xml', author_xml)
        for n, d in files:
            z.writestr(n, d)
    return out.getvalue()


def random_password(n=16):
    return secrets.token_urlsafe(n)
