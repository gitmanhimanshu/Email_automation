"""Links and paths given by a remote user must never expose this server.

    python -m unittest discover -s tests -v

Needs no internet, database or Google account. Two local servers stand in for
the outside world: 127.0.0.2 plays a public site, 127.0.0.1 the internal network.
"""
import gzip
import os
import socket
import sys
import tempfile
import threading
import tracemalloc
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp()
os.environ.update(
    GOOGLE_CLIENT_ID="test", GOOGLE_CLIENT_SECRET="test", ENV="test",
    DATABASE_URL="", DATABASE_PATH=str(Path(_TMP) / "test.db"),
    PUBLIC_BASE_URL="http://localhost:1",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from remote import attachments, config, crawler, gmail, storage, tools, verify  # noqa: E402

PDF = b"%PDF-1.4\n" + b"x" * 3000
SECRET = b"INTERNAL-SECRET " * 100
BOMB = gzip.compress(b"\0" * (60 * 1024 * 1024), 9)
OVERSIZE = b"%PDF" + b"x" * config.MAX_FILE_BYTES
HITS = []


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, body=b"", ctype="application/pdf", **headers):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass  # the client stopped reading at its size cap

    def do_GET(self):
        path = self.path
        HITS.append((self.server.server_address[0], path))
        port = self.server.server_port
        redirects = {
            "/f/redirect": "/secret", "/to-pdf": "/ok.pdf", "/loop": "/loop",
            "/to-internal": f"http://127.0.0.1:{port}/secret",
            "/to-metadata": "http://169.254.169.254/latest/meta-data/",
            "/to-shared": "http://100.100.100.200/latest/meta-data/",
            "/to-file": "file:///etc/passwd", "/to-bad": "http://[::1",
        }
        if path in redirects:
            return self._send(302, Location=redirects[path])
        if path in ("/404", "/403"):
            return self._send(int(path[1:]))
        body = {"/secret": SECRET, "/over": OVERSIZE}.get(path, PDF)
        if path == "/bomb":
            return self._send(200, BOMB, Content_Encoding="gzip")
        if path == "/gzip.pdf":
            return self._send(200, gzip.compress(PDF), Content_Encoding="gzip")
        if path == "/broken-gzip":
            return self._send(200, b"not gzip" * 50, Content_Encoding="gzip")
        return self._send(200, body)


_real_getaddrinfo = socket.getaddrinfo
_real_is_public = crawler._is_public_ip


class FetchSecurityTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.internal = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.internal.server_port
        cls.public = ThreadingHTTPServer(("127.0.0.2", cls.port), _Handler)
        for server in (cls.internal, cls.public):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        cls.pub = f"http://public.test:{cls.port}"
        cls.own = f"http://localhost:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        for server in (cls.internal, cls.public):
            server.shutdown()
            server.server_close()

    def setUp(self):
        HITS.clear()
        self.rebind_lookups = 0

        def lookup(host, port, *args, **kwargs):
            name = host.decode() if isinstance(host, bytes) else host
            if name == "public.test":
                address = "127.0.0.2"
            elif name == "rebind.test":  # public when checked, internal when used
                self.rebind_lookups += 1
                address = "127.0.0.2" if self.rebind_lookups == 1 else "127.0.0.1"
            else:
                return _real_getaddrinfo(host, port, *args, **kwargs)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, int(port or 80)))]

        for patcher in (
            mock.patch.object(socket, "getaddrinfo", lookup),
            mock.patch.object(crawler, "_is_public_ip", lambda ip: ip == "127.0.0.2" or _real_is_public(ip)),
            mock.patch.object(config, "BASE_URL", self.own),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def assertNoInternalHit(self):
        self.assertEqual([h for h in HITS if h[0] == "127.0.0.1"], [])

    async def assertRefused(self, url):
        body, _name, error = await attachments.fetch_pdf(url)
        self.assertIsNone(body, url)
        self.assertTrue(error)
        self.assertNoInternalHit()

    async def assertFetched(self, url, expected=PDF):
        body, name, error = await attachments.fetch_pdf(url, "Test User")
        self.assertEqual((body, name, error), (expected, "Resume_Test_User.pdf", None))

    # --- files on the server -------------------------------------------------

    async def test_server_files_are_never_read(self):
        secret = Path(_TMP) / "environ"
        secret.write_text("GOOGLE_CLIENT_SECRET=fake")
        for path in (str(secret), secret.as_uri(), f"  {secret} ", "/proc/self/environ", "remote/config.py"):
            with self.subTest(path=path):
                await self.assertRefused(path)

    async def test_send_tools_cannot_attach_a_server_file(self):
        secret = Path(_TMP) / "environ2"
        secret.write_text("GOOGLE_CLIENT_SECRET=fake")
        identity = {"sub": "u1", "email": "user@example.com", "name": "User"}
        storage.upsert_user("u1", identity["email"], identity["name"])
        storage.save_named_link("u1", "default", f"{self.own}/f/abc", make_default=True)
        sent = []

        def send(_token, to, _subject, _body, **kwargs):
            sent.append(kwargs)
            return {"success": True, "to": to, "message_id": "m", "thread_id": "t"}

        with mock.patch.object(gmail, "send", send):
            for cache in (None, {}):  # single send, then the batch path
                for path, expected in ((str(secret), None), (None, PDF)):
                    with self.subTest(path=path, batch=cache is not None):
                        sent.clear()
                        await tools._send_one(
                            "token", identity, storage.get_user("u1"), to="a@example.com",
                            subject="s", body="b", pdf_path=path, pdf_cache=cache,
                        )
                        self.assertEqual(sent[0]["attachment_bytes"], expected)

    async def test_local_stdio_server_still_reads_the_users_own_file(self):
        resume = Path(_TMP) / "resume.pdf"
        resume.write_bytes(PDF)
        self.assertEqual(attachments.fetch_pdf_sync(str(resume)), (PDF, "resume.pdf", None))

    # --- internal network ----------------------------------------------------

    async def test_internal_addresses_are_refused(self):
        p = self.port
        for url in (
            f"http://127.0.0.1:{p}/secret", f"http://localhost:{p}/secret", f"http://user@127.0.0.1:{p}/secret",
            f"http://[::ffff:127.0.0.1]:{p}/secret", "http://169.254.169.254/latest/meta-data/",
            "http://100.100.100.200/latest/meta-data/", "http://metadata.google.internal/", "http://10.0.0.1/",
        ):
            with self.subTest(url=url):
                await self.assertRefused(url)
                self.assertEqual(
                    await verify.check_resume_link(url),
                    (False, "The resume link must be a public web address."),
                )
        self.assertEqual(HITS, [])

    async def test_redirects_into_the_internal_network_are_refused(self):
        for path in ("/to-internal", "/to-metadata", "/to-shared", "/to-file", "/loop"):
            with self.subTest(path=path):
                await self.assertRefused(self.pub + path)
        for path in ("/to-internal", "/to-metadata", "/to-shared"):
            self.assertFalse((await verify.check_resume_link(self.pub + path))[0], path)
        self.assertNoInternalHit()

    async def test_dns_rebinding_is_refused(self):
        url = f"http://rebind.test:{self.port}/secret"
        await self.assertRefused(url)
        self.assertEqual(self.rebind_lookups, 2)
        self.rebind_lookups = 0
        self.assertFalse((await verify.check_resume_link(url))[0])
        self.assertNoInternalHit()

    async def test_address_rules(self):
        blocked = (
            "127.0.0.1 0.0.0.0 10.0.0.1 172.16.0.1 192.168.1.1 169.254.169.254 100.64.0.1 100.100.100.200 "
            "224.0.0.1 255.255.255.255 ::1 :: ::ffff:127.0.0.1 fd00:ec2::254 fe80::1 fec0::1 not-an-ip"
        )
        for ip in blocked.split():
            self.assertFalse(_real_is_public(ip), ip)
        for ip in ("8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"):
            self.assertTrue(_real_is_public(ip), ip)

    # --- the user's own uploads ----------------------------------------------

    async def test_own_uploads_work_but_nothing_else_on_the_server(self):
        await self.assertFetched(f"{self.own}/f/abc_DEF-123")
        self.assertTrue((await verify.check_resume_link(f"{self.own}/f/abc"))[0])
        for path in ("/f/redirect", "/f/../secret", "/f/a/b", "/f/a?x=1", "/f/", "/secret"):
            with self.subTest(path=path):
                self.assertIsNone((await attachments.fetch_pdf(self.own + path))[0])
        self.assertNotIn("/secret", [h[1] for h in HITS])

    # --- normal links, size and bad input ------------------------------------

    async def test_public_pdfs_work(self):
        for path in ("/ok.pdf", "/to-pdf", "/gzip.pdf"):
            with self.subTest(path=path):
                await self.assertFetched(self.pub + path)

    async def test_link_check_answers(self):
        for path, ok in (("/ok.pdf", True), ("/404", False), ("/403", False)):
            self.assertEqual((await verify.check_resume_link(self.pub + path))[0], ok, path)

    async def test_oversized_and_compressed_bodies_stay_small_in_memory(self):
        await self.assertRefused(self.pub + "/over")
        await self.assertRefused(self.pub + "/broken-gzip")
        tracemalloc.start()
        try:
            await self.assertRefused(self.pub + "/bomb")
            await verify.check_resume_link(self.pub + "/bomb")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 4 * config.MAX_FILE_BYTES)

    async def test_malformed_links_get_an_answer_not_an_exception(self):
        for url in ("http://example.com:99999x/", "http://example.com:99999/", "http://[::1", "http://" + "a" * 70 + ".com/", "http:///x"):
            with self.subTest(url=url):
                await self.assertRefused(url)
                self.assertEqual(
                    await verify.check_resume_link(url),
                    (False, "This is not a valid web address. Check the link and try again."),
                )
        await self.assertRefused(self.pub + "/to-bad")


if __name__ == "__main__":
    unittest.main()
