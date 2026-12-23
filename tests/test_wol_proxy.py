import json
import os
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import wol_proxy  # noqa: E402

MAC = "aa:bb:cc:dd:ee:ff"


def recv_all(sock):
    chunks = []
    while True:
        d = sock.recv(4096)
        if not d:
            return b"".join(chunks)
        chunks.append(d)


class EchoUpper:
    """Local target: reads until client half-closes, then replies with uppercase and closes."""

    def __init__(self, sock=None):
        self.sock = sock or socket.socket()
        if sock is None:
            self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]

    def listen(self):
        self.sock.listen(5)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    @staticmethod
    def _handle(c):
        with c:
            data = recv_all(c)
            c.sendall(data.upper())

    def close(self):
        self.sock.close()


class ProxyCase(unittest.TestCase):
    def make_proxy(self, target_port, sender=None, **kw):
        calls = []

        def default_sender(mac, bcast, port):
            calls.append((mac, bcast, port))

        kw.setdefault("alive_check", lambda host, err: False)
        kw.setdefault("wake_timeout", 1.0)
        kw.setdefault("retry_interval", 0.1)
        kw.setdefault("connect_timeout", 0.2)
        p = wol_proxy.Proxy("127.0.0.1", 0, "127.0.0.1", target_port, MAC,
                            wol_sender=sender or default_sender, **kw)
        _, port = p.start()
        threading.Thread(target=p.serve_forever, daemon=True).start()
        self.addCleanup(p.stop)
        return p, port, calls

    @staticmethod
    def roundtrip(port, payload):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
            c.sendall(payload)
            c.shutdown(socket.SHUT_WR)
            return recv_all(c)

    def test_online_target_no_wol(self):
        t = EchoUpper()
        t.listen()
        self.addCleanup(t.close)
        _, port, calls = self.make_proxy(t.port)
        self.assertEqual(self.roundtrip(port, b"hello"), b"HELLO")
        self.assertEqual(calls, [])

    def test_wakes_target_then_forwards(self):
        placeholder = socket.socket()
        placeholder.bind(("127.0.0.1", 0))  # bound, not listening: connections refused
        t = EchoUpper(placeholder)
        self.addCleanup(t.close)
        calls = []

        def sender(mac, bcast, wport):
            calls.append((mac, bcast, wport))
            threading.Timer(0.3, t.listen).start()

        _, port, _ = self.make_proxy(t.port, sender=sender)
        self.assertEqual(self.roundtrip(port, b"wake me"), b"WAKE ME")
        self.assertEqual(calls[0], (MAC, "255.255.255.255", 9))

    def test_host_up_but_port_closed_sends_no_wol_and_connects_when_ready(self):
        placeholder = socket.socket()
        placeholder.bind(("127.0.0.1", 0))
        t = EchoUpper(placeholder)
        self.addCleanup(t.close)
        threading.Timer(0.4, t.listen).start()
        _, port, calls = self.make_proxy(t.port, alive_check=lambda host, err: True)
        self.assertEqual(self.roundtrip(port, b"booting"), b"BOOTING")
        self.assertEqual(calls, [])

    def test_refused_connection_counts_as_host_up(self):
        p = wol_proxy.Proxy("127.0.0.1", 0, "127.0.0.1", 1, MAC)
        self.assertTrue(p.alive_check("127.0.0.1", ConnectionRefusedError()))

    def test_ping_result_is_shared_between_clients(self):
        pings = []
        orig = wol_proxy.ping_host
        wol_proxy.ping_host = lambda host, timeout=1: pings.append(host) or True
        self.addCleanup(setattr, wol_proxy, "ping_host", orig)
        p = wol_proxy.Proxy("127.0.0.1", 0, "127.0.0.1", 1, MAC, retry_interval=5)
        self.assertTrue(p.alive_check("127.0.0.1", TimeoutError()))
        self.assertTrue(p.alive_check("127.0.0.1", TimeoutError()))
        self.assertEqual(len(pings), 1)

    def http(self, port, path="/", accept="text/html"):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
            c.sendall(("GET %s HTTP/1.1\r\nHost: x\r\nAccept: %s\r\n\r\n" % (path, accept)).encode())
            return recv_all(c)

    def test_browser_gets_loading_page_and_status_while_target_wakes(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.addCleanup(s.close)
        _, port, calls = self.make_proxy(s.getsockname()[1], wake_timeout=5, name="Jelly<fin>")
        start = time.monotonic()
        page = self.http(port)
        self.assertLess(time.monotonic() - start, 2, "page must not wait for the wake")
        self.assertTrue(page.startswith(b"HTTP/1.1 503 "))
        self.assertIn(b"X-WOL-Proxy: 1", page)
        self.assertIn(b"Jelly&lt;fin&gt;", page)
        self.assertNotIn(b"%%", page)
        time.sleep(0.3)
        body = self.http(port, wol_proxy.STATUS_PATH, "*/*").split(b"\r\n\r\n", 1)[1]
        status = json.loads(body)
        self.assertEqual((status["phase"], status["name"]), ("waking", "Jelly<fin>"))
        self.assertGreaterEqual(status["wol_sent"], 1)
        self.assertTrue(calls, "background wake must send WOL")

    def test_non_browser_http_still_waits_and_is_forwarded(self):
        placeholder = socket.socket()
        placeholder.bind(("127.0.0.1", 0))
        t = EchoUpper(placeholder)
        self.addCleanup(t.close)

        listening = threading.Event()

        def sender(*a):
            if not listening.is_set():
                listening.set()
                threading.Timer(0.3, t.listen).start()

        for kw in ({}, {"loading_page": False}):
            with self.subTest(**kw):
                _, port, _ = self.make_proxy(t.port, sender=sender, **kw)
                accept = "text/html" if kw else "application/json"
                req = "GET / HTTP/1.1\r\nAccept: %s\r\n\r\n" % accept
                self.assertEqual(self.roundtrip(port, req.encode()), req.upper().encode())

    def test_timeout_closes_client(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port_closed = s.getsockname()[1]
        self.addCleanup(s.close)
        _, port, calls = self.make_proxy(port_closed, wake_timeout=0.5)
        start = time.monotonic()
        try:  # closing with unread client data may surface as a reset instead of EOF
            self.assertEqual(self.roundtrip(port, b"x"), b"")
        except ConnectionResetError:
            pass
        self.assertLess(time.monotonic() - start, 3)
        self.assertGreaterEqual(len(calls), 1)

    def test_bidirectional_half_close(self):
        # Server sends data first, then waits for client EOF before answering.
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self.addCleanup(srv.close)
        got = {}

        def serve():
            c, _ = srv.accept()
            with c:
                c.sendall(b"banner\n")
                got["data"] = recv_all(c)  # returns only after client half-close
                c.sendall(b"bye")

        th = threading.Thread(target=serve, daemon=True)
        th.start()
        _, port, calls = self.make_proxy(srv.getsockname()[1])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
            self.assertEqual(c.recv(64), b"banner\n")
            c.sendall(b"a" * 300000)
            c.shutdown(socket.SHUT_WR)
            self.assertEqual(recv_all(c), b"bye")
        th.join(5)
        self.assertEqual(got["data"], b"a" * 300000)
        self.assertEqual(calls, [])

    def test_concurrent_clients(self):
        t = EchoUpper()
        t.listen()
        self.addCleanup(t.close)
        _, port, _ = self.make_proxy(t.port)
        results = {}

        def run(i):
            results[i] = self.roundtrip(port, b"msg%d" % i)

        ths = [threading.Thread(target=run, args=(i,)) for i in range(10)]
        [x.start() for x in ths]
        [x.join(5) for x in ths]
        self.assertEqual(results, {i: b"MSG%d" % i for i in range(10)})


class MagicPacketTests(unittest.TestCase):
    def test_packet_layout(self):
        pkt = wol_proxy.build_magic_packet(MAC)
        mac = bytes.fromhex("aabbccddeeff")
        self.assertEqual(pkt, b"\xff" * 6 + mac * 16)
        self.assertEqual(len(pkt), 102)
        self.assertEqual(wol_proxy.build_magic_packet("AA-BB-CC-DD-EE-FF"), pkt)
        self.assertEqual(wol_proxy.build_magic_packet("aabbccddeeff"), pkt)

    def test_send_wol_over_udp(self):
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("127.0.0.1", 0))
        rx.settimeout(3)
        self.addCleanup(rx.close)
        wol_proxy.send_wol(MAC, "127.0.0.1", rx.getsockname()[1])
        data, _ = rx.recvfrom(1024)
        self.assertEqual(data, wol_proxy.build_magic_packet(MAC))


class ValidationTests(unittest.TestCase):
    base = ["--target-host", "192.168.1.10", "--target-port", "32400", "--mac", MAC]

    def parse(self, *extra):
        return wol_proxy.build_parser().parse_args(self.base + list(extra))

    def test_defaults_are_loopback(self):
        a = self.parse()
        self.assertEqual(a.listen_host, "127.0.0.1")
        self.assertEqual(a.wake_timeout, 90.0)

    def test_rejects_bad_input(self):
        bad = [["--mac", "zz:zz"], ["--mac", "aa:bb:cc:dd:ee"],
               ["--target-host", "not-an-ip"], ["--target-port", "0"],
               ["--target-port", "70000"], ["--listen-port", "-1"],
               ["--broadcast-ip", "1.2.3"], ["--wake-timeout", "0"],
               ["--wake-timeout", "abc"], ["--retry-interval", "-2"]]
        for extra in bad:
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                with open(os.devnull, "w") as dn:
                    old, sys.stderr = sys.stderr, dn
                    try:
                        self.parse(*extra)
                    finally:
                        sys.stderr = old

    def test_proxy_rejects_bad_mac(self):
        with self.assertRaises(ValueError):
            wol_proxy.Proxy("127.0.0.1", 0, "127.0.0.1", 1, "nope")


if __name__ == "__main__":
    unittest.main()
