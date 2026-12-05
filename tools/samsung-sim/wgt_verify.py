"""
wgt_verify.py - checks a signed Tizen widget the way a Samsung TV does.

Deliberately written with different tools from Helm's signer (lxml for XML
canonicalization, `cryptography` for RSA and X.509), so a mistake in Helm's
signer can't be repeated here and slip through.

verify(wgt_bytes, trusted_roots, duid) -> dict with the package id, app id,
required version and the author certificate's public key, or raises
InstallError(code, reason) using the codes real TVs print.
"""
import base64
import hashlib
import io
import re
import zipfile
from urllib.parse import unquote

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from lxml import etree

DS = 'http://www.w3.org/2000/09/xmldsig#'
NS = {'ds': DS}
W3C_WIDGET = 'http://www.w3.org/ns/widgets'
TIZEN = 'http://tizen.org/ns/widgets'


class InstallError(Exception):
    def __init__(self, code, reason=''):
        super().__init__(code, reason)
        self.code = code
        self.reason = reason


def _c14n(el, exclusive=False):
    # Canonicalize a standalone copy: libxml2, serializing a subtree of a
    # larger document, wrongly adds xmlns="" to children when an ancestor
    # declares another prefix (as SignatureProperties does). Signature
    # verifiers resolve "#prop" properly; this gives the same bytes.
    return etree.tostring(etree.fromstring(etree.tostring(el)), method='c14n', exclusive=exclusive)


def _cert_error(text, n):
    return InstallError('118, -12', 'Check certificate error : :%s:<%d>' % (text, n))


def _check_signature(z, name, expected_files, roots, role):
    try:
        xml = z.read(name)
    except KeyError:
        raise _cert_error('Signature file %s is missing' % name, -1)
    doc = etree.fromstring(xml)
    if doc.tag != '{%s}Signature' % DS:
        raise _cert_error('Invalid signature file %s' % name, -1)
    signed_info = doc.find('ds:SignedInfo', NS)
    refs = {}
    for ref in signed_info.findall('ds:Reference', NS):
        uri = ref.get('URI')
        alg = ref.find('ds:DigestMethod', NS).get('Algorithm')
        value = base64.b64decode(''.join(ref.find('ds:DigestValue', NS).text.split()))
        refs[uri] = (alg, value)

    # Every file in the package must be covered, and match.
    covered = {unquote(u) for u in refs if not u.startswith('#')}
    missing = sorted(set(expected_files) - covered)
    if missing:
        raise _cert_error('Signature does not cover %s' % ', '.join(missing[:3]), -1)
    for uri, (alg, value) in refs.items():
        if uri.startswith('#'):
            continue
        h = {'http://www.w3.org/2001/04/xmlenc#sha512': hashlib.sha512,
             'http://www.w3.org/2001/04/xmlenc#sha256': hashlib.sha256}[alg]
        if h(z.read(unquote(uri))).digest() != value:
            raise _cert_error('Digest of %s does not match' % unquote(uri), -1)

    # #prop: the Object Id="prop", canonicalized with C14N 1.1.
    if '#prop' not in refs:
        raise _cert_error('Signature properties are missing', -1)
    obj = doc.find('ds:Object[@Id="prop"]', NS)
    canon_obj = _c14n(obj)
    if hashlib.sha512(canon_obj).digest() != refs['#prop'][1]:
        raise _cert_error('Signature properties digest does not match', -1)
    role_el = obj.find('.//{http://www.w3.org/2009/xmldsig-properties}Role')
    if role_el is None or not role_el.get('URI', '').endswith('role-' + role):
        raise _cert_error('Wrong signature role', -1)

    # The SignedInfo signature, checked with the leaf certificate.
    certs = [x509.load_der_x509_certificate(base64.b64decode(''.join(c.text.split())))
             for c in doc.findall('ds:KeyInfo/ds:X509Data/ds:X509Certificate', NS)]
    if not certs:
        raise _cert_error('Invalid format of certificate in signature.', -2)
    canon = _c14n(signed_info, exclusive=True)
    sig = base64.b64decode(''.join(doc.find('ds:SignatureValue', NS).text.split()))
    try:
        certs[0].public_key().verify(sig, canon, padding.PKCS1v15(), hashes.SHA512())
    except InvalidSignature:
        raise _cert_error('Signature value is invalid', -1)

    # Chain: leaf <- intermediate <- one of the TV's trusted roots.
    import time
    now = time.time()
    for c in certs:
        if c.not_valid_before_utc.timestamp() > now:
            raise _cert_error('Certificate is not valid yet', -7)
        if c.not_valid_after_utc.timestamp() < now:
            raise _cert_error('Certificate has expired', -6)
    chain = certs + roots
    for child in certs:
        parent = next((p for p in chain if p.subject == child.issuer and p is not child), None)
        if parent is None:
            raise _cert_error('Invalid certificate chain', -3)
        try:
            parent.public_key().verify(child.signature, child.tbs_certificate_bytes,
                                       padding.PKCS1v15(), child.signature_hash_algorithm)
        except InvalidSignature:
            raise _cert_error('Invalid certificate chain', -3)
    top = certs[-1]
    if not any(r.subject == top.issuer for r in roots):
        raise _cert_error('Invalid certificate chain', -3)
    return certs


def verify(wgt_bytes, roots, duid):
    try:
        z = zipfile.ZipFile(io.BytesIO(wgt_bytes))
    except zipfile.BadZipFile:
        raise InstallError('118, -19', 'Parsing error : :not a widget package:')
    names = [i.filename for i in z.infolist() if not i.is_dir()]
    if 'config.xml' not in names:
        raise InstallError('118, -19', 'Parsing error : :config.xml not found:')
    cfg = etree.fromstring(z.read('config.xml'))
    app = cfg.find('{%s}application' % TIZEN)
    if app is None:
        raise InstallError('118, -19', 'Parsing error : :no tizen:application:')
    title_el = cfg.find('{%s}name' % W3C_WIDGET)
    info = {
        'package_id': app.get('package'),
        'app_id': app.get('id'),
        'required_version': app.get('required_version') or '2.3',
        'version': cfg.get('version') or '1.0.0',
        'title': (title_el.text or '').strip() if title_el is not None else app.get('id'),
    }
    content = [n for n in names if not re.match(r'^(author-signature|signature\d+)\.xml$', n)]
    if 'author-signature.xml' not in names or 'signature1.xml' not in names:
        raise _cert_error('Package is not signed', -1)
    author = _check_signature(z, 'author-signature.xml', content, roots, 'author')
    dist = _check_signature(z, 'signature1.xml', content + ['author-signature.xml'], roots, 'distributor')

    # The distributor certificate must name this TV.
    try:
        san = dist[0].extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        uris = san.get_values_for_type(x509.UniformResourceIdentifier)
    except x509.ExtensionNotFound:
        uris = []
    if 'URN:tizen:deviceid=%s' % duid not in uris:
        raise _cert_error('Device unique ID is not registered in the distributor certificate', -14)
    info['author_key'] = author[0].public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    info['author_cn'] = author[0].subject.rfc4514_string()
    info['dist_issuer'] = dist[0].issuer.rfc4514_string()
    privs = [p.get('name', '') for p in cfg.findall('{%s}privilege' % TIZEN)]
    info['needs_partner'] = any(p.endswith('.partner') or p.endswith('/vpnservice') or p.endswith('/drminfo')
                                for p in privs)
    return info
