"""
tizen_sdb.py - talks to a Samsung (Tizen) TV's sdbd, Samsung's version of adb.

Plain Python, no Tizen Studio. A TV only accepts this connection when:
  * Developer mode is on (Apps, then 1 2 3 4 5 on the remote),
  * its "Host PC IP" is this computer's address, and
  * it has been restarted since developer mode was turned on.

It also serves one computer at a time, so callers should keep connections
short and use `sdb_session()` to serialize work per TV.

The wire format is adb's: 24-byte little-endian headers (command, arg0, arg1,
length, checksum, magic) with CNXN / OPEN / OKAY / WRTE / CLSE, and the sync
protocol (SEND / DATA / DONE) for copying files.
"""
import socket
import struct
import threading
import time
from contextlib import contextmanager

A_CNXN, A_OPEN, A_OKAY, A_CLSE, A_WRTE = 0x4e584e43, 0x4e45504f, 0x59414b4f, 0x45534c43, 0x45545257
SDB_VERSION = 0x02000000
MAX_PAYLOAD = 256 * 1024
SDB_PORT = 26101
SYNC_CHUNK = 64 * 1024


class SdbError(Exception):
    """A problem talking to the TV; the message is safe to show to the user.
    kind: 'refused' (port closed: developer mode not active yet), 'closed'
    (the TV hung up: wrong Host PC IP, or busy with another connection) or
    None for anything else."""

    def __init__(self, message, kind=None):
        super(SdbError, self).__init__(message)
        self.kind = kind


class Sdb(object):
    def __init__(self, ip, port=SDB_PORT, timeout=12):
        self.ip = ip
        self.port = port
        self.timeout = timeout
        self.sock = None
        self.max_payload = 4096
        self.banner = ''
        self._next_id = 1
        self._backlog = []

    # ------------------------------------------------------------ transport
    def connect(self):
        try:
            self.sock = socket.create_connection((self.ip, self.port), timeout=self.timeout)
        except (OSError, socket.timeout):
            raise SdbError("The TV isn't accepting installs yet. Turn on Developer mode, set Host PC IP "
                           "to this computer, then restart the TV.", 'refused')
        self.sock.settimeout(self.timeout)
        try:
            self._send(A_CNXN, SDB_VERSION, MAX_PAYLOAD, b'host::\x00')
            while True:
                cmd, a0, a1, data = self._read()
                if cmd == A_CNXN:
                    self.max_payload = max(1024, min(a1, MAX_PAYLOAD))
                    self.banner = data.rstrip(b'\x00').decode('utf-8', 'replace')
                    return self
        except (SdbError, OSError, socket.timeout):
            self.close()
            raise SdbError("The TV closed the connection. Its Developer mode Host PC IP is probably set to a "
                           "different computer, or another computer is connected to it right now.", 'closed')

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def __enter__(self):
        return self.connect()

    def __exit__(self, *exc):
        self.close()

    def _send(self, cmd, a0, a1, data=b''):
        hdr = struct.pack('<6I', cmd, a0, a1, len(data), sum(bytearray(data)) & 0xFFFFFFFF, cmd ^ 0xFFFFFFFF)
        self.sock.sendall(hdr + data)

    def _recv_exact(self, n):
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = self.sock.recv(n - len(buf))
            except socket.timeout:
                raise SdbError("The TV stopped answering.")
            if not chunk:
                raise SdbError("The TV closed the connection.")
            buf += chunk
        return bytes(buf)

    def _read(self, use_backlog=True):
        if use_backlog and self._backlog:
            return self._backlog.pop(0)
        cmd, a0, a1, ln, _crc, magic = struct.unpack('<6I', self._recv_exact(24))
        if magic != (cmd ^ 0xFFFFFFFF):
            raise SdbError("The TV sent something Helm didn't understand.")
        return cmd, a0, a1, (self._recv_exact(ln) if ln else b'')

    # -------------------------------------------------------------- streams
    def _open(self, service):
        local = self._next_id
        self._next_id += 1
        self._send(A_OPEN, local, 0, service.encode('utf-8') + b'\x00')
        while True:
            cmd, a0, a1, data = self._read()
            if a1 != local:
                continue
            if cmd == A_OKAY:
                return local, a0
            if cmd == A_CLSE:
                raise SdbError("The TV refused that request.")

    def _read_stream(self, local, remote, on_data=None, timeout=None):
        """Collect everything the TV writes until it closes the stream."""
        out = bytearray()
        deadline = time.time() + (timeout or 600)
        while True:
            if time.time() > deadline:
                raise SdbError("The TV took too long to answer.")
            cmd, a0, a1, data = self._read()
            if a1 != local:
                continue
            if cmd == A_WRTE:
                self._send(A_OKAY, local, remote)
                out += data
                if on_data:
                    on_data(data.decode('utf-8', 'replace'))
            elif cmd == A_CLSE:
                self._send(A_CLSE, local, remote)
                return bytes(out)

    def _write(self, local, remote, data):
        """Write to a stream, respecting the TV's flow control (one WRTE in flight)."""
        for i in range(0, len(data), self.max_payload) or [0]:
            self._send(A_WRTE, local, remote, data[i:i + self.max_payload])
            while True:
                cmd, a0, a1, d = self._read(use_backlog=False)
                if a1 == local and cmd == A_OKAY:
                    break
                if a1 == local and cmd == A_CLSE:
                    raise SdbError("The TV stopped the transfer.")
                self._backlog.append((cmd, a0, a1, d))

    # ----------------------------------------------------------- commands
    def shell(self, command, on_data=None, timeout=60):
        local, remote = self._open('shell:' + command)
        return self._read_stream(local, remote, on_data, timeout).decode('utf-8', 'replace')

    def capability(self):
        local, remote = self._open('capability:')
        text = self._read_stream(local, remote, timeout=20).decode('utf-8', 'replace')
        caps = {}
        for line in text.replace('\r', '').split('\n'):
            if ':' in line:
                k, v = line.split(':', 1)
                caps[k.strip()] = v.strip()
        return caps

    def duid(self):
        out = self.shell('0 getduid', timeout=20).strip()
        line = out.splitlines()[-1].strip() if out else ''
        if not line or ' ' in line or len(line) > 64:
            raise SdbError("Couldn't read the TV's device ID.")
        return line

    def push(self, data, remote_path, mode=0o644, progress=None):
        """Copy bytes to a file on the TV. progress(sent, total) is optional."""
        local, remote = self._open('sync:')
        spec = ('%s,%d' % (remote_path, 0o100000 | mode)).encode('utf-8')
        self._write(local, remote, b'SEND' + struct.pack('<I', len(spec)) + spec)
        total = len(data)
        sent = 0
        # Batch several DATA chunks per WRTE, up to the TV's packet size.
        buf = bytearray()
        for i in range(0, total, SYNC_CHUNK):
            chunk = data[i:i + SYNC_CHUNK]
            buf += b'DATA' + struct.pack('<I', len(chunk)) + chunk
            sent += len(chunk)
            if len(buf) >= self.max_payload:
                self._write(local, remote, bytes(buf))
                buf = bytearray()
                if progress:
                    progress(sent, total)
        buf += b'DONE' + struct.pack('<I', int(time.time()))
        self._write(local, remote, bytes(buf))
        if progress:
            progress(total, total)
        # The TV answers OKAY (or FAIL + reason) once the file is written.
        reply = bytearray()
        while len(reply) < 8:
            cmd, a0, a1, d = self._read()
            if a1 != local:
                continue
            if cmd == A_WRTE:
                self._send(A_OKAY, local, remote)
                reply += d
            elif cmd == A_CLSE:
                break
        tag = bytes(reply[:4])
        if tag == b'FAIL':
            n = struct.unpack('<I', bytes(reply[4:8]))[0] if len(reply) >= 8 else 0
            msg = bytes(reply[8:8 + n]).decode('utf-8', 'replace')
            raise SdbError("The TV wouldn't take the file: %s" % (msg or 'unknown reason'))
        if tag != b'OKAY':
            raise SdbError("Copying the app to the TV didn't finish.")
        try:
            self._write(local, remote, b'QUIT' + b'\x00' * 4)
        except SdbError:
            pass
        return True


# One sdb connection per TV at a time: the TV serves a single host, and a
# second connection from the same computer would knock the first off.
_locks = {}
_locks_guard = threading.Lock()


@contextmanager
def sdb_session(ip, port=SDB_PORT, timeout=12):
    with _locks_guard:
        lock = _locks.setdefault(ip, threading.Lock())
    with lock:
        # The TV serves one host at a time and sometimes drops a connection
        # that arrives right after another one closed; give it a moment.
        for attempt in range(3):
            s = Sdb(ip, port, timeout)
            try:
                s.connect()
                break
            except SdbError as e:
                if e.kind != 'closed' or attempt == 2:
                    raise
                time.sleep(0.8 * (attempt + 1))
        try:
            yield s
        finally:
            s.close()


def port_open(ip, port=SDB_PORT, timeout=1.5):
    try:
        socket.create_connection((ip, port), timeout=timeout).close()
        return True
    except (OSError, socket.timeout):
        return False
