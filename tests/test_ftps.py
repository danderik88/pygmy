"""FTPS upload and the project_file payload that starts it. Run: python3 -m unittest discover -s tests"""
import ftplib
import io
import os
import sys
import unittest
import zipfile
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "src" / "pygmy"))
import ftps  # noqa: E402
from printer_link import project_file  # noqa: E402


class FakeFTP:
    """Records what upload() asks of the printer; size() reports what actually landed."""

    def __init__(self, check_cert=None):
        self.check_cert = check_cert
        self.user = None
        self.password = None
        self.stored = {}
        self.size_offset = 0

    def connect(self, host, port):
        pass

    def login(self, user, password):
        self.user, self.password = user, password

    def prot_p(self):
        pass

    def storbinary(self, cmd, fp):
        self.stored[cmd.removeprefix("STOR ")] = fp.read()

    def size(self, path):
        if self.dirs and path.rpartition("/")[0] + "/" != "//":
            folder, _, name = path.rpartition("/")
            return len(self.dirs[folder or "/"][name][0])
        return len(self.stored.get(path, b"")) + self.size_offset

    def quit(self):
        self.quit_sent = True

    def close(self):
        self.closed = True
        self.sock = None

    # Listing and download: dirs maps "/dir" -> {name: (bytes, "YYYYMMDDHHMMSS")}
    dirs = None
    no_mlsd = False

    def _dir(self, path):
        if self.dirs is None or path not in self.dirs:
            raise ftplib.error_perm("550 No such directory")
        return self.dirs[path]

    def mlsd(self, path, facts=()):
        if self.no_mlsd:
            raise ftplib.error_perm("500 Unknown command")
        return [(n, {"type": "file", "size": str(len(d)), "modify": m}) for n, (d, m) in self._dir(path).items()] + [
            ("sub", {"type": "dir"})]

    nlst_error = None

    def nlst(self, path):
        if self.nlst_error and self.nlst_error[0] == path:
            raise self.nlst_error[1]
        return list(self._dir(path))

    def sendcmd(self, cmd):
        verb, _, path = cmd.partition(" ")
        d, m = self._dir(path.rsplit("/", 1)[0] or "/")[path.rsplit("/", 1)[1]]
        return f"213 {m}"

    def retrbinary(self, cmd, callback):
        path = cmd.removeprefix("RETR ")
        folder, _, name = path.rpartition("/")
        try:
            data = self._dir(folder or "/")[name][0]
        except KeyError:
            raise ftplib.error_perm("550 Failed to open file.") from None
        for i in range(0, len(data), 4):
            self.sent += len(data[i:i + 4])
            callback(data[i:i + 4])


    # Streamed reads (read_until): `sent` counts the bytes the "printer" handed over; after a hang-up it
    # answers 426, says nothing (after_stop="silent") or drops the line (after_stop="eof").
    sent = 0
    after_stop = "426"
    hung_up = closed = quit_sent = False

    def voidcmd(self, cmd):
        return "200 OK"

    def transfercmd(self, cmd, rest=None):
        ftp, data = self, self._data(cmd)

        class Conn:
            at = 0

            def recv(self, n):
                block = data[self.at:self.at + min(n, 8192)]
                self.at += len(block)
                ftp.sent += len(block)
                return block

            def __enter__(self):
                return self

            def __exit__(self, *a):
                ftp.hung_up = self.at < len(data)

        return Conn()

    def _data(self, cmd):
        path = cmd.removeprefix("RETR ")
        folder, _, name = path.rpartition("/")
        try:
            return self._dir(folder or "/")[name][0]
        except KeyError:
            raise ftplib.error_perm("550 Failed to open file.") from None

    def voidresp(self):
        return "226 Transfer complete"

    def getresp(self):
        if self.after_stop == "silent":
            raise TimeoutError("timed out")
        if self.after_stop == "eof":
            raise EOFError
        raise ftplib.error_temp("426 Connection closed; transfer aborted.")


def _set(ftp, dirs, **attrs):
    ftp.dirs = dirs
    for k, v in attrs.items():
        setattr(ftp, k, v)
    return ftp


def fake_with(dirs, **attrs):
    def factory(**kwargs):
        ftp = FakeFTP(**kwargs)
        ftp.dirs = dirs
        for k, v in attrs.items():
            setattr(ftp, k, v)
        return ftp

    return factory


class ListDownloadTest(unittest.TestCase):
    DIRS = {
        "/": {"a.gcode.3mf": (b"aaaa", "20261201100000"), "x.txt": (b"x", "20261203100000")},
        "/cache": {"b.gcode.3mf": (b"bbbbbb", "20261205100000")},
    }

    def test_list_root_and_cache_newest_first(self):
        out = ftps.list_files("h", "c", ftp_class=fake_with(self.DIRS))
        self.assertEqual([f["path"] for f in out], ["cache/b.gcode.3mf", "a.gcode.3mf"])
        self.assertEqual(out[0]["name"], "b.gcode.3mf")
        self.assertEqual(out[0]["size"], 6)
        self.assertEqual(out[1]["mtime"], 1796119200.0)

    def test_list_skips_missing_cache(self):
        out = ftps.list_files("h", "c", ftp_class=fake_with({"/": self.DIRS["/"]}))
        self.assertEqual([f["path"] for f in out], ["a.gcode.3mf"])

    def test_list_falls_back_to_nlst(self):
        out = ftps.list_files("h", "c", ftp_class=fake_with(self.DIRS, no_mlsd=True))
        self.assertEqual([f["path"] for f in out], ["cache/b.gcode.3mf", "a.gcode.3mf"])
        self.assertEqual(out[1]["size"], 4)
        self.assertEqual(out[1]["mtime"], 1796119200.0)

    def test_list_and_download_odd_names(self):
        name = "Box v2 (0.2mm) #1 \u00e8.gcode.3mf"
        dirs = {"/": {name: (b"data!", "20261201100000")}}
        factory = fake_with(dirs)
        self.assertEqual(ftps.list_files("h", "c", ftp_class=factory)[0]["path"], name)
        self.assertEqual(ftps.download("h", "c", name, ftp_class=factory), b"data!")

    def test_download_missing_says_why(self):
        with self.assertRaisesRegex(ftps.FtpError, "not found"):
            ftps.download("h", "c", "nope.3mf", ftp_class=fake_with(self.DIRS))

    def test_download_over_limit(self):
        with self.assertRaisesRegex(ftps.FtpError, "too large"):
            ftps.download("h", "c", "cache/b.gcode.3mf", ftp_class=fake_with(self.DIRS), limit=5)

    def test_nlst_450_means_empty_cache_not_error(self):
        out = ftps.list_files("h", "c", ftp_class=fake_with(self.DIRS, no_mlsd=True, nlst_error=("/cache", ftplib.error_temp("450 No files found"))))
        self.assertEqual([f["path"] for f in out], ["a.gcode.3mf"])

    def test_nlst_450_on_empty_root_returns_empty(self):
        out = ftps.list_files("h", "c", ftp_class=fake_with({}, no_mlsd=True, nlst_error=("/", ftplib.error_temp("450 No files found"))))
        self.assertEqual(out, [])

    def test_unreadable_root_says_why(self):
        with self.assertRaisesRegex(ftps.FtpError, "Could not read the storage of the printer: 550 No such directory"):
            ftps.list_files("h", "c", ftp_class=fake_with({}))

    def test_empty_root_lists_fine(self):
        self.assertEqual(ftps.list_files("h", "c", ftp_class=fake_with({"/": {}})), [])

    def test_login_refusal_says_access_code(self):
        class Refuse(FakeFTP):
            def login(self, user, password):
                raise ftplib.error_perm("530 Login incorrect.")

        for call in (lambda: ftps.list_files("h", "c", ftp_class=Refuse),
                     lambda: ftps.download("h", "c", "a.3mf", ftp_class=Refuse)):
            with self.assertRaisesRegex(ftps.FtpError, "The printer refused the access code.*530"):
                call()

    def test_network_errors_are_not_access_code_refusals(self):
        import socket

        def broken(step, exc):
            class Broken(FakeFTP):
                pass

            setattr(Broken, step, lambda self, *a, **k: (_ for _ in ()).throw(exc))
            return Broken

        for step, exc in (("connect", socket.timeout("timed out")), ("login", ConnectionResetError("reset")),
                          ("prot_p", EOFError()), ("login", ftplib.error_temp("421 busy"))):
            for call in (lambda c: ftps.list_files("h", "c", ftp_class=c),
                         lambda c: ftps.download("h", "c", "a.3mf", ftp_class=c)):
                with self.assertRaises(ftps.FtpError) as cm:
                    call(broken(step, exc))
                self.assertIn("Could not reach the printer over FTPS", str(cm.exception))
                self.assertNotIsInstance(cm.exception, ftps.LoginError)

    def test_download_other_refusal_keeps_reply(self):
        class Denied(FakeFTP):
            def retrbinary(self, cmd, callback):
                raise ftplib.error_perm("553 Permission denied")

        with self.assertRaisesRegex(ftps.FtpError, "refused to send.*553 Permission denied"):
            ftps.download("h", "c", "a.3mf", ftp_class=Denied)

    def test_download_network_failure_is_a_network_error(self):
        import socket
        for exc in (ConnectionResetError("reset"), socket.timeout("timed out"), EOFError()):
            class Broken(FakeFTP):
                def retrbinary(self, cmd, callback, exc=exc):
                    raise exc

            with self.subTest(exc=exc), self.assertRaisesRegex(ftps.NetworkError, "download failed"):
                ftps.download("h", "c", "a.3mf", ftp_class=Broken)

    def test_download_missing_is_not_found_but_other_refusal_is_not(self):
        with self.assertRaises(ftps.NotFoundError):
            ftps.download("h", "c", "nope.3mf", ftp_class=fake_with(self.DIRS))

        class Denied(FakeFTP):
            def retrbinary(self, cmd, callback):
                raise ftplib.error_perm("553 Permission denied")

        with self.assertRaises(ftps.FtpError) as cm:
            ftps.download("h", "c", "a.3mf", ftp_class=Denied)
        self.assertNotIsInstance(cm.exception, ftps.NotFoundError)

    def test_download_rejects_bad_paths(self):
        for bad in ("a.3mf\r\nDELE x", "a\n.3mf", "/a.3mf", "../a.3mf", "cache/../a.3mf", "a.txt", "cache/"):
            with self.assertRaisesRegex(ftps.FtpError, "Invalid file path"):
                ftps.download("h", "c", bad, ftp_class=fake_with(self.DIRS))

    def test_list_skips_entry_without_modify(self):
        class NoModify(FakeFTP):
            def mlsd(self, path, facts=()):
                if path != "/":
                    raise ftplib.error_perm("550 no cache")
                return [("bad.3mf", {"type": "file", "size": "1"}),
                        ("ok.3mf", {"type": "file", "size": "2", "modify": "20261201100000"})]

        out = ftps.list_files("h", "c", ftp_class=NoModify)
        self.assertEqual([f["name"] for f in out], ["ok.3mf"])

    def test_list_skips_entry_whose_mdtm_fails(self):
        class BadMdtm(FakeFTP):
            def sendcmd(self, cmd):
                if "a.gcode" in cmd:
                    raise ftplib.error_perm("550 no mdtm")
                return super().sendcmd(cmd)

        dirs = {"/": {"a.gcode.3mf": (b"a", "20261201100000"), "z.3mf": (b"z", "20261202100000")}}
        out = ftps.list_files("h", "c", ftp_class=lambda **k: _set(BadMdtm(**k), dirs, no_mlsd=True))
        self.assertEqual([f["name"] for f in out], ["z.3mf"])

    def test_download_fits_limit(self):
        self.assertEqual(ftps.download("h", "c", "cache/b.gcode.3mf", ftp_class=fake_with(self.DIRS), limit=6), b"bbbbbb")


def make_zip(members, compression=zipfile.ZIP_DEFLATED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as z:
        for n, d in members:
            z.writestr(n, d)
    return buf.getvalue()


class ZipWalkTest(unittest.TestCase):
    PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 20

    def walk(self, blob, step=1000, stop=lambda n: n.endswith(".gcode")):
        w = ftps.ZipWalk(keep=lambda n: n.endswith(".png"), stop_at=stop)
        for i in range(0, len(blob), step):
            w.feed(blob[i:i + step])
        return w

    def blobs(self):
        """Seekable (sizes in the header) and streamed (data descriptors, like Bambu), stored and deflated."""
        members = [("Metadata/plate_1.png", self.PNG), ("Metadata/pad é #1.bin", os.urandom(50_000)),
                   ("Metadata/plate_2.png", self.PNG[::-1]), ("Metadata/plate_2.gcode", b"G28\n" * 1000)]
        for comp in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            yield comp, "seekable", make_zip(members, comp)
            raw = io.BytesIO()

            class Pipe:  # not seekable: zipfile writes data descriptors
                write, flush = raw.write, raw.flush
                def tell(self):
                    return raw.tell()
                def seekable(self):
                    return False

            with zipfile.ZipFile(Pipe(), "w", comp) as z:
                for n, d in members:
                    with z.open(n, "w") as f:
                        f.write(d)
            yield comp, "streamed", raw.getvalue()

    def test_stored_deflated_and_descriptors(self):
        for comp, kind, blob in self.blobs():
            with self.subTest(comp=comp, kind=kind):
                if kind == "streamed":
                    self.assertIn(b"PK\x07\x08", blob)
                w = self.walk(blob)
                self.assertIsNone(w.error)
                self.assertEqual(w.halted, "Metadata/plate_2.gcode")
                self.assertEqual(w.names[1], "Metadata/pad é #1.bin")
                self.assertEqual(w.kept, {"Metadata/plate_1.png": self.PNG, "Metadata/plate_2.png": self.PNG[::-1]})

    def test_resume_goes_past_a_stop(self):
        blob = make_zip([("a.json", b"{}"), ("b.png", self.PNG), ("c.gcode", b"G28")])
        w = self.walk(blob, stop=lambda n: n.endswith(".json"))
        self.assertEqual((w.halted, w.kept), ("a.json", {}))
        w.resume()
        self.assertEqual(w.kept, {"b.png": self.PNG})
        self.assertEqual(w.names, ["a.json", "b.png", "c.gcode"])
        w.resume()
        self.assertTrue(w.ended)
        self.assertIsNone(w.error)

    def test_garbage_goes_inert(self):
        w = self.walk(b"not a zip at all, just text" * 10)
        self.assertTrue(w.error)
        self.assertEqual(w.kept, {})


class ReadUntilTest(unittest.TestCase):
    DATA = bytes(range(256)) * 1000

    def run_read(self, enough, **attrs):
        made = []

        def factory(**kw):
            made.append(_set(FakeFTP(**kw), {"/": {"a.gcode.3mf": (self.DATA, "20261110120000")}}, **attrs))
            return made[-1]

        return ftps.read_until("h", "c", "a.gcode.3mf", enough, ftp_class=factory), made[0]

    def test_stops_early_and_takes_the_426(self):
        (data, stopped), ftp = self.run_read(lambda b: True)
        self.assertTrue(stopped)
        self.assertEqual(data, self.DATA[:8192])
        self.assertTrue(ftp.hung_up)
        self.assertTrue(ftp.quit_sent)  # the 426 came: the line is still good

    def test_silent_or_dropped_line_is_closed_without_quit(self):
        for after in ("silent", "eof"):
            with self.subTest(after=after):
                (data, stopped), ftp = self.run_read(lambda b: True, after_stop=after)
                self.assertTrue(stopped)
                self.assertTrue(ftp.closed)
                self.assertFalse(ftp.quit_sent)

    def test_whole_file_when_never_enough(self):
        (data, stopped), ftp = self.run_read(lambda b: False)
        self.assertEqual((data, stopped), (self.DATA, False))
        self.assertFalse(ftp.hung_up)

    def test_missing_file_is_not_found(self):
        with self.assertRaises(ftps.NotFoundError):
            ftps.read_until("h", "c", "nope.gcode.3mf", lambda b: True, ftp_class=fake_with({"/": {}}))


class UploadTest(unittest.TestCase):
    def test_upload_puts_file_in_root_and_checks_size(self):
        made = []

        def factory(**kwargs):
            made.append(FakeFTP(**kwargs))
            return made[-1]

        ftps.upload("h", "code", "x.gcode.3mf", b"payload", ftp_class=factory)
        self.assertEqual(made[0].user, "bblp")
        self.assertEqual(made[0].password, "code")
        self.assertEqual(made[0].stored, {"/x.gcode.3mf": b"payload"})

    def test_size_mismatch_raises(self):
        def factory(**kwargs):
            ftp = FakeFTP(**kwargs)
            ftp.size_offset = -1
            return ftp

        with self.assertRaises(ftps.UploadError):
            ftps.upload("h", "code", "x.gcode.3mf", b"payload", ftp_class=factory)

    def test_interrupted_upload_raises(self):
        class Broken(FakeFTP):
            def storbinary(self, cmd, fp):
                raise OSError("broken pipe")

        with self.assertRaises(ftps.UploadError):
            ftps.upload("h", "code", "x.gcode.3mf", b"payload", ftp_class=Broken)

    def test_no_storage_says_check_the_sd_card(self):
        # Bravo (P2S) without a USB stick: STOR fails, then SIZE answers 550
        import ftplib

        class NoStorage(FakeFTP):
            def storbinary(self, cmd, fp):
                raise ftplib.error_perm("553 Could not create file.")

            def size(self, path):
                raise ftplib.error_perm("550 Could not get file size.")

        with self.assertRaisesRegex(ftps.UploadError, "chiavetta USB o una scheda SD"):
            ftps.upload("h", "code", "x.gcode.3mf", b"payload", ftp_class=NoStorage)

    def test_size_refused_after_a_good_store_stays_generic(self):
        import ftplib

        class NoSize(FakeFTP):
            def size(self, path):
                raise ftplib.error_perm("550 Could not get file size.")

        with self.assertRaisesRegex(ftps.UploadError, "invio del file non riuscito"):
            ftps.upload("h", "code", "x.gcode.3mf", b"payload", ftp_class=NoSize)

    def test_project_file_uses_spool_holder(self):
        print_section = project_file("a.gcode.3mf")["print"]
        self.assertEqual(print_section["command"], "project_file")
        self.assertEqual(print_section["url"], "ftp://a.gcode.3mf")
        self.assertEqual(print_section["param"], "Metadata/plate_1.gcode")
        self.assertEqual(print_section["ams_mapping"], [-1])
        self.assertEqual(print_section["ams_mapping2"], [{"ams_id": 255, "slot_id": 0}])
        self.assertIs(print_section["use_ams"], False)

    def test_project_file_keeps_a_gap_for_an_unused_filament(self):
        print_section = project_file("a.gcode.3mf", (0, None, 2))["print"]
        self.assertEqual(print_section["ams_mapping"], [0, -1, 2])
        self.assertEqual(print_section["ams_mapping2"],
                         [{"ams_id": 0, "slot_id": 0}, {"ams_id": 255, "slot_id": 255}, {"ams_id": 0, "slot_id": 2}])
        self.assertIs(print_section["use_ams"], True)


if __name__ == "__main__":
    unittest.main()
