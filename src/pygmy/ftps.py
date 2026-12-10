"""Send a sliced file to, list and fetch files from a Bambu printer over implicit FTPS (port 990)."""
import contextlib
import ftplib
import io
import socket
import ssl
import struct
import zlib
from datetime import datetime, timezone


class FtpError(Exception):
    pass


class UploadError(FtpError):
    pass


class LoginError(UploadError):
    pass


class NetworkError(UploadError):
    pass


class NotFoundError(FtpError):
    """The printer says the file is not there (550)."""


class ImplicitFTP(ftplib.FTP_TLS):
    """TLS from the first byte, on the data channel too, reusing the control session (the A1 drops it otherwise)."""

    def __init__(self, check_cert=None, timeout=60):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # Self-signed: pinned by check_cert.
        super().__init__(context=ctx, timeout=timeout, encoding="utf-8")
        self.check_cert = check_cert

    def connect(self, host="", port=990, timeout=-999, source_address=None):
        self.host, self.port = host, port
        sock = socket.create_connection((host, port), self.timeout)
        self.sock = self.context.wrap_socket(sock, server_hostname=host)
        if self.check_cert:
            self.check_cert(self.sock.getpeercert(binary_form=True))
        self.af = self.sock.family
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size

    def storbinary(self, cmd, fp, blocksize=65536, callback=None, rest=None):
        """ftplib's, minus the TLS unwrap: the A1 never answers it, so the transfer would time out."""
        self.voidcmd("TYPE I")
        with self.transfercmd(cmd, rest) as conn:
            while buf := fp.read(blocksize):
                conn.sendall(buf)
        return self.voidresp()


@contextlib.contextmanager
def _session(host, access_code, check_cert, ftp_class):
    """A logged-in, TLS-protected control+data session; always closed."""
    ftp = ftp_class(check_cert=check_cert)
    try:
        ftp.connect(host, 990)
    except (OSError, ftplib.Error, EOFError) as err:
        raise NetworkError(f"Could not reach the printer over FTPS: {err or type(err).__name__}") from err
    try:
        try:
            ftp.login("bblp", access_code)
            ftp.prot_p()
        except ftplib.error_perm as err:
            raise LoginError(f"The printer refused the access code ({err})") from err
        except (OSError, ftplib.Error, EOFError) as err:
            raise NetworkError(f"Could not reach the printer over FTPS: {err or type(err).__name__}") from err
        yield ftp
    finally:
        if getattr(ftp, "sock", "") is not None:  # None: already closed
            try:
                ftp.quit()
            except (OSError, ftplib.Error):
                ftp.close()


def upload(host, access_code, name, data, check_cert=None, ftp_class=ImplicitFTP):
    """Put `data` at /<name>; raise UploadError unless the printer holds exactly that many bytes."""
    try:
        with _session(host, access_code, check_cert, ftp_class) as ftp:
            stored = True
            try:
                ftp.storbinary(f"STOR /{name}", io.BytesIO(data))
            except ftplib.Error:
                stored = False  # Some firmwares answer the end of transfer badly: the size below decides.
            try:
                size = ftp.size(f"/{name}")
            except ftplib.error_perm:
                if stored:
                    raise
                # Bravo 2026-11-15: empty root, the file vanished after STOR = no SD card seen
                raise UploadError("memoria della stampante non disponibile: inserisci una chiavetta USB o una scheda SD") from None
    except (OSError, ftplib.Error, EOFError) as err:
        raise UploadError(f"invio del file non riuscito: {err or type(err).__name__}") from err
    if size != len(data):
        raise UploadError(f"file incompleto sulla stampante ({size} di {len(data)} byte)")


def _utc(stamp):
    return datetime.strptime(stamp[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).timestamp()


def _list_dir(ftp, folder):
    """.3mf files of one folder as (name, mtime, size). Raises ftplib.Error if it cannot be listed."""
    path = "/" + folder
    try:
        out = []
        for n, f in ftp.mlsd(path):
            if f.get("type") == "file" and n.endswith(".3mf"):
                try:
                    out.append((n, _utc(f["modify"]), int(f.get("size", 0))))
                except (KeyError, ValueError):
                    pass  # One odd entry must not hide the others.
        return out
    except (ftplib.error_perm, ftplib.error_temp):
        pass  # Missing folder, or MLSD not offered: NLST + MDTM tells which.
    try:
        names = [n.rsplit("/", 1)[-1] for n in ftp.nlst(path)]
    except ftplib.error_temp as err:
        if str(err).startswith("450"):
            return []  # "450 No files found": an empty folder.
        raise
    out = []
    for n in names:
        if n.endswith(".3mf"):
            full = f"{path.rstrip('/')}/{n}"
            try:
                out.append((n, _utc(ftp.sendcmd(f"MDTM {full}").split()[1]), ftp.size(full) or 0))
            except (ftplib.Error, ValueError, IndexError):
                pass
    return out


def list_files(host, access_code, check_cert=None, ftp_class=ImplicitFTP):
    """.3mf files in the root and in cache/, newest first: [{name, path, mtime, size}]."""
    try:
        with _session(host, access_code, check_cert, ftp_class) as ftp:
            try:
                root = _list_dir(ftp, "")
            except ftplib.Error as err:
                raise FtpError(f"Could not read the storage of the printer: {err}") from err
            try:
                cache = _list_dir(ftp, "cache")
            except ftplib.Error:
                cache = []  # No cache folder (or not listable): nothing to show from it.
            found = [{"name": n, "path": f"{folder}{n}", "mtime": m, "size": sz}
                     for folder, entries in (("", root), ("cache/", cache)) for n, m, sz in entries]
    except (OSError, ftplib.Error, EOFError) as err:
        raise FtpError(f"could not list the printer files: {err or type(err).__name__}") from err
    return sorted(found, key=lambda f: f["mtime"], reverse=True)


def _check_path(path):
    if "\r" in path or "\n" in path:
        raise FtpError("Invalid file path: line breaks are not allowed")
    if path.startswith("/"):
        raise FtpError("Invalid file path: it must be relative to the printer storage")
    if ".." in path.split("/"):
        raise FtpError("Invalid file path: '..' is not allowed")
    if not path.endswith(".3mf"):
        raise FtpError("Invalid file path: only .3mf files can be downloaded")


@contextlib.contextmanager
def _reading(path):
    """Printer replies while reading /<path>, as the errors the callers expect."""
    try:
        yield
    except FtpError:
        raise
    except ftplib.error_perm as err:
        if str(err).startswith("550"):
            raise NotFoundError(f"file not found on the printer: {path} ({err})") from err
        raise FtpError(f"the printer refused to send {path} ({err})") from err
    except (OSError, EOFError) as err:  # includes timeouts
        raise NetworkError(f"download failed: {err or type(err).__name__}") from err
    except ftplib.Error as err:
        raise FtpError(f"download failed: {err or type(err).__name__}") from err


def download(host, access_code, path, check_cert=None, ftp_class=ImplicitFTP, limit=200_000_000):
    """The bytes of /<path>; FtpError if it is missing, unreadable or bigger than `limit`."""
    _check_path(path)
    chunks, total = [], 0

    def take(block):
        nonlocal total
        total += len(block)
        if total > limit:
            raise FtpError(f"file too large (over {limit} bytes)")
        chunks.append(block)

    with _reading(path), _session(host, access_code, check_cert, ftp_class) as ftp:
        ftp.retrbinary(f"RETR /{path}", take)
    return b"".join(chunks)


def read_until(host, access_code, path, enough, check_cert=None, ftp_class=ImplicitFTP, limit=200_000_000):
    """(bytes, stopped): /<path> from the start, hanging up as soon as enough(block) says so.

    The printers refuse REST (P1S: 502), so a picture near the start of a file is read by stopping after it."""
    _check_path(path)
    chunks, total, stopped = [], 0, False
    with _reading(path), _session(host, access_code, check_cert, ftp_class) as ftp:
        ftp.voidcmd("TYPE I")
        with ftp.transfercmd(f"RETR /{path}") as conn:
            while block := conn.recv(65536):
                total += len(block)
                if total > limit:
                    raise FtpError(f"file too large (over {limit} bytes)")
                chunks.append(block)
                if enough(block):
                    stopped = True
                    break
            if not stopped and isinstance(conn, ssl.SSLSocket):
                conn.unwrap()
        if not stopped:
            ftp.voidresp()
        else:  # hung up early: a 426/451/226 reply, nothing, or (P1S) the printer drops the line; never wait long
            if getattr(ftp, "sock", None) is not None:
                ftp.sock.settimeout(3)
            try:
                ftp.getresp()
            except ftplib.Error:
                pass
            except (OSError, EOFError):
                ftp.close()  # silent or gone: no QUIT on this line, the next thumbnail opens its own session
    return b"".join(chunks), stopped


class ZipWalk:
    """Walks the local headers of a zip as it streams in, keeping the members keep(name) asks for.

    Stops (halted = that name) at each member stop_at(name) picks, before reading its data; resume() goes on. Goes inert
    (error = why) on anything it cannot follow; the caller then reads the whole file instead."""

    def __init__(self, keep, stop_at):
        self.keep, self.stop_at = keep, stop_at
        self.buf, self.names, self.kept = bytearray(), [], {}
        self.halted = self.error = None
        self.ended = False
        self._entry = self._inflate = self._resumed = None

    def resume(self):
        """Go on past the member it halted at (the caller needs more than what came before it)."""
        self._resumed, self.halted = self.halted, None
        self.feed(b"")

    def feed(self, block):
        if self.halted or self.error or self.ended:
            return
        self.buf += block
        try:
            while self._step():
                pass
        except (ValueError, struct.error, zlib.error) as err:
            self.error = str(err) or type(err).__name__

    def _step(self):
        b = self.buf
        if self._entry is None:
            if len(b) < 30:
                return False
            if b[:4] == b"PK\x01\x02":  # the central directory: every member seen
                self.ended = True
                return False
            if b[:4] != b"PK\x03\x04":
                raise ValueError("not a zip file")
            flags, method, _t, _d, crc, csize, usize, nlen, elen = struct.unpack("<HHHHIIIHH", b[6:30])
            if len(b) < 30 + nlen + elen:
                return False
            name = bytes(b[30:30 + nlen]).decode("utf-8" if flags & 0x800 else "cp437")
            if name != self._resumed:
                self.names.append(name)
                if self.stop_at(name):
                    self.halted = name
                    return False
            if flags & 1:
                raise ValueError("encrypted member")
            if method not in (0, 8):
                raise ValueError(f"compression method {method}")
            sized = not flags & 8 or csize
            self._entry = (name, flags, method, crc, csize if sized else None)
            self._inflate = zlib.decompressobj(-15) if method == 8 and not sized else None
            self._fed = 0
            del b[:30 + nlen + elen]
            return True
        name, flags, method, crc, csize = self._entry
        if csize is None and method == 8:  # deflate with a data descriptor: the stream says where it ends
            d = self._inflate
            d.decompress(bytes(b[self._fed:]))
            self._fed = len(b)
            if not d.eof:
                return False
            csize = len(b) - len(d.unused_data)
        elif csize is None:  # stored with a data descriptor: find the descriptor whose CRC and size match
            csize = self._stored_end(b)
            if csize is None:
                if len(b) > 16_000_000:
                    raise ValueError("stored member without an end")
                return False
        dlen = 0
        if flags & 8:  # the descriptor after the data: optional signature, 4- or 8-byte sizes
            sig = 4 if b[csize:csize + 4] == b"PK\x07\x08" else 0
            if len(b) < csize + sig + 20:
                return False
            c32 = struct.unpack("<I", b[csize + sig + 4:csize + sig + 8])[0]
            dlen = sig + (12 if c32 == csize else 20)
        if len(b) < csize + dlen:
            return False
        data = bytes(b[:csize])
        if self.keep(name):
            if method == 8:
                data = zlib.decompress(data, -15)
            if flags & 8:
                crc = struct.unpack("<I", b[csize + (4 if dlen in (16, 24) else 0):][:4])[0]
            if zlib.crc32(data) != crc:
                raise ValueError(f"CRC mismatch in {name}")
            self.kept[name] = data
        del b[:csize + dlen]
        self._entry = self._inflate = None
        return True

    @staticmethod
    def _stored_end(b):
        at = 0
        while (p := b.find(b"PK\x07\x08", at)) >= 0 and len(b) >= p + 16:
            c, size = struct.unpack("<II", b[p + 4:p + 12])
            if size == p and zlib.crc32(b[:p]) == c:
                return p
            at = p + 1
        q = b.find(b"PK\x03\x04", 12)  # descriptor without its signature, right before the next member
        while q >= 0:
            c, size = struct.unpack("<II", b[q - 12:q - 4])
            if size == q - 12 and zlib.crc32(b[:q - 12]) == c:
                return q - 12
            q = b.find(b"PK\x03\x04", q + 1)
        return None

