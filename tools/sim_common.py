"""
sim_common.py - plumbing shared by the simulated LG TV and Roku
(tools/lg-sim, tools/roku-sim): a websocket server connection, threaded
HTTP servers, a self-signed TLS context, SSDP and Wake-on-LAN listeners.
Test tools only; not part of Helm's builds.
"""
import base64
import datetime
import hashlib
import http.server
import json
import os
import socket
import socketserver
import ssl
import struct
import tempfile
import threading
import time

GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


class ThreadingHTTP(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class ThreadingTCP(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


class Switchable(object):
    """A server that only listens while want() is true, like a TV service that
    only runs in Developer Mode (connections are refused otherwise)."""

    def __init__(self, make, want):
        self.make, self.want = make, want
        self.server = None
        self.lock = threading.Lock()

    def update(self):
        on = self.want()
        with self.lock:
            if on and not self.server:
                self.server = self.make()
                threading.Thread(target=self.server.serve_forever, daemon=True).start()
            elif not on and self.server:
                srv, self.server = self.server, None
                srv.shutdown()
                srv.server_close()


def accept_websocket(handler):
    """Finish a websocket upgrade inside a BaseHTTPRequestHandler; returns a WsConn."""
    key = handler.headers.get('Sec-WebSocket-Key', '')
    acc = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    handler.send_response(101, 'Switching Protocols')
    handler.send_header('Upgrade', 'websocket')
    handler.send_header('Connection', 'Upgrade')
    handler.send_header('Sec-WebSocket-Accept', acc)
    handler.end_headers()
    handler.wfile.flush()
    handler.close_connection = True
    return WsConn(handler.rfile, handler.wfile, handler.connection)


class WsConn(object):
    def __init__(self, rfile, wfile, sock):
        self.rfile, self.wfile, self.sock = rfile, wfile, sock
        self.wlock = threading.Lock()
        self.closed = False

    def send_text(self, text):
        data = text.encode()
        hdr = bytearray([0x81])
        n = len(data)
        if n < 126:
            hdr.append(n)
        elif n < 65536:
            hdr.append(126); hdr += struct.pack('>H', n)
        else:
            hdr.append(127); hdr += struct.pack('>Q', n)
        with self.wlock:
            self.wfile.write(bytes(hdr) + data)
            self.wfile.flush()

    def send(self, obj):
        self.send_text(json.dumps(obj))

    def recv(self):
        """Next text message (str), or None when the socket closes."""
        while True:
            h = self.rfile.read(2)
            if len(h) < 2:
                return None
            op, ln = h[0] & 0x0F, h[1] & 0x7F
            masked = h[1] & 0x80
            if ln == 126:
                ln = struct.unpack('>H', self.rfile.read(2))[0]
            elif ln == 127:
                ln = struct.unpack('>Q', self.rfile.read(8))[0]
            mask = self.rfile.read(4) if masked else b'\0\0\0\0'
            payload = bytearray(self.rfile.read(ln))
            for i in range(len(payload)):
                payload[i] ^= mask[i % 4]
            if op == 0x8:
                return None
            if op == 0x9:
                with self.wlock:
                    self.wfile.write(bytes([0x8A, len(payload)]) + bytes(payload)); self.wfile.flush()
                continue
            if op in (0x1, 0x0):
                return payload.decode('utf-8', 'replace')

    def close(self):
        self.closed = True
        try:
            with self.wlock:
                self.wfile.write(b'\x88\x00'); self.wfile.flush()
        except Exception:
            pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass


def tls_context(cn='TV'):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650)).sign(key, hashes.SHA256()))
    d = tempfile.mkdtemp()
    cp, kp = os.path.join(d, 'c.pem'), os.path.join(d, 'k.pem')
    open(cp, 'wb').write(cert.public_bytes(serialization.Encoding.PEM))
    open(kp, 'wb').write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                           serialization.NoEncryption()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cp, kp)
    return ctx


def secure_server(addr, handler, ctx):
    """An HTTPS server that does each TLS handshake on the request's own
    thread (so one slow client can't stall the others)."""
    class S(ThreadingHTTP):
        def get_request(self):
            sock, a = self.socket.accept()
            return ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), a

        def process_request_thread(self, request, client_address):
            try:
                request.settimeout(10)
                request.do_handshake()
                request.settimeout(None)
            except (OSError, ssl.SSLError):
                self.shutdown_request(request)
                return
            super().process_request_thread(request, client_address)
    return S(addr, handler)


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('10.255.255.255', 1))
        return s.getsockname()[0]
    except OSError:
        return '127.0.0.1'
    finally:
        s.close()


def ssdp_responder(bind_ip, answer, port=1900):
    """Answers SSDP M-SEARCH. answer(st) -> list of header dicts (one reply each)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, 'SO_REUSEPORT'):
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    # A specific address (one of several simulators on this computer) only
    # hears questions sent straight to it; otherwise also the multicast group.
    specific = bind_ip not in ('0.0.0.0', '')
    try:
        s.bind((bind_ip if specific else '', port))
    except OSError as e:
        print('SSDP listener not started on udp/%d: %s' % (port, e))
        return
    if not specific:
        try:
            mreq = socket.inet_aton('239.255.255.250') + socket.inet_aton('0.0.0.0')
            s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        except OSError:
            pass

    def loop():
        while True:
            try:
                data, addr = s.recvfrom(4096)
            except OSError:
                return
            text = data.decode('utf-8', 'replace')
            if not text.startswith('M-SEARCH'):
                continue
            st = ''
            for line in text.split('\r\n'):
                if line.lower().startswith('st:'):
                    st = line.split(':', 1)[1].strip()
            for h in answer(st) or []:
                reply = 'HTTP/1.1 200 OK\r\n' + ''.join('%s: %s\r\n' % kv for kv in h.items()) + '\r\n'
                try:
                    # Reply from the simulated TV's own address so Helm sees it as the sender.
                    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    try:
                        out.bind((bind_ip, 0))
                    except OSError:
                        pass
                    out.sendto(reply.encode(), addr)
                    out.close()
                except OSError:
                    pass
    threading.Thread(target=loop, daemon=True).start()


def wol_listener(port, mac, on_wake):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, 'SO_REUSEPORT'):
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    try:
        s.bind(('0.0.0.0', port))
    except OSError as e:
        print('Wake-on-LAN listener not started on udp/%d: %s' % (port, e))
        return
    want = b'\xff' * 6 + bytes.fromhex(mac.replace(':', '')) * 16

    def loop():
        while True:
            data, _ = s.recvfrom(1024)
            if want in data:
                on_wake()
    threading.Thread(target=loop, daemon=True).start()


def json_reply(handler, obj, code=200):
    body = json.dumps(obj).encode()
    handler.send_response(code)
    handler.send_header('Content-Type', 'application/json')
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def send_body(handler, body, ctype, code=200, headers=None):
    if isinstance(body, str):
        body = body.encode()
    handler.send_response(code)
    handler.send_header('Content-Type', ctype)
    handler.send_header('Content-Length', str(len(body)))
    for k, v in (headers or {}).items():
        handler.send_header(k, v)
    handler.end_headers()
    handler.wfile.write(body)


def icon_png(color, letter=''):
    """A tiny solid-colour PNG (no image libraries needed)."""
    import zlib
    w = h = 32
    r, g, b = int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)
    raw = b''.join(b'\0' + bytes([r, g, b]) * w for _ in range(h))

    def chunk(t, d):
        c = struct.pack('>I', len(d)) + t + d
        import binascii
        return c + struct.pack('>I', binascii.crc32(t + d) & 0xffffffff)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)) +
            chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))
