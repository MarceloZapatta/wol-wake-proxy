import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import wol_proxy  # noqa: E402

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "wol_proxy.py")
GOOD = """# comment
WOL_TARGET_HOST=192.168.15.16
WOL_TARGET_PORT=8096
WOL_MAC=00:f1:f3:f9:1c:2e
WOL_BROADCAST_IP=192.168.15.255
WOL_LISTEN_HOST=192.168.15.11
WOL_LISTEN_PORT=8097
"""


class ConfigTests(unittest.TestCase):
    def write(self, text):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = os.path.join(d.name, "c.env")
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_loads_values_as_data(self):
        cfg = wol_proxy.load_config(self.write(GOOD + "WOL_WAKE_TIMEOUT=30\n"))
        self.assertEqual(cfg["target_host"], "192.168.15.16")
        self.assertEqual(cfg["wake_timeout"], "30")
        args = wol_proxy.build_parser(cfg).parse_args([])
        self.assertEqual((args.target_port, args.listen_port, args.wake_timeout), (8096, 8097, 30.0))
        self.assertEqual(args.broadcast_ip, "192.168.15.255")

    def test_cli_overrides_config(self):
        cfg = wol_proxy.load_config(self.write(GOOD))
        args = wol_proxy.build_parser(cfg).parse_args(["--listen-port", "9000"])
        self.assertEqual(args.listen_port, 9000)

    def test_shell_syntax_is_not_interpreted(self):
        for bad in ("WOL_TARGET_HOST=$(touch /tmp/x)", "WOL_MAC=`id`", "export WOL_MAC=aa:bb:cc:dd:ee:ff",
                    "WOL_TARGET_HOST=1.2.3.4; id"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wol_proxy.load_config(self.write(bad + "\n"))

    def test_rejects_bad_files(self):
        cases = ["WOL_TARGET_PORT=99999\n", "WOL_UNKNOWN=1\n", "garbage\n",
                 "WOL_TARGET_PORT=1\nWOL_TARGET_PORT=2\n", "WOL_WAKE_TIMEOUT=0\n"]
        for text in cases:
            with self.subTest(text=text), self.assertRaises(ValueError):
                wol_proxy.load_config(self.write(text))
        with self.assertRaises(ValueError):
            wol_proxy.load_config("/nonexistent/wol.env")

    def test_extends_inherits_and_overrides(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        os.mkdir(os.path.join(d.name, "proxies"))
        with open(os.path.join(d.name, "default.conf"), "w") as f:
            f.write("WOL_BROADCAST_IP=10.0.0.255\nWOL_WAKE_TIMEOUT=60\nWOL_LISTEN_PORT=1111\n")
        child = os.path.join(d.name, "proxies", "a.conf")
        with open(child, "w") as f:
            f.write("WOL_EXTENDS=../default.conf\nWOL_LISTEN_PORT=2222\nWOL_TARGET_HOST=10.0.0.5\n")
        cfg = wol_proxy.load_config(child)
        self.assertEqual((cfg["broadcast_ip"], cfg["wake_timeout"], cfg["listen_port"], cfg["target_host"]),
                         ("10.0.0.255", "60", "2222", "10.0.0.5"))

    def test_extends_errors(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        a, b = os.path.join(d.name, "a.conf"), os.path.join(d.name, "b.conf")
        for path, other in ((a, "b.conf"), (b, "a.conf")):
            with open(path, "w") as f:
                f.write("WOL_EXTENDS=%s\n" % other)
        with self.assertRaisesRegex(ValueError, "cycle"):
            wol_proxy.load_config(a)
        with self.assertRaises(ValueError):
            wol_proxy.load_config(self.write("WOL_EXTENDS=missing.conf\n"))
        with self.assertRaises(ValueError):
            wol_proxy.load_config(self.write("WOL_EXTENDS=\n"))

    def run_cli(self, *args):
        return subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True)

    def test_cli_requires_target_without_config_and_not_with_it(self):
        self.assertNotEqual(self.run_cli("--check").returncode, 0)
        path = self.write(GOOD.replace("192.168.15.11", "127.0.0.1"))
        r = self.run_cli("--config", path, "--check")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "configuration ok"))

    def test_check_reports_invalid_config_and_busy_port(self):
        r = self.run_cli("--config", self.write("WOL_MAC=zz\n"), "--check")
        self.assertEqual(r.returncode, 2)
        self.assertIn("WOL_MAC", r.stderr)
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            r = self.run_cli("--target-host", "127.0.0.1", "--target-port", "1", "--mac",
                             "aa:bb:cc:dd:ee:ff", "--listen-port", str(s.getsockname()[1]), "--check")
        self.assertEqual(r.returncode, 3)
        self.assertIn("cannot listen", r.stderr)

    def test_check_value(self):
        self.assertEqual(self.run_cli("--check-value", "WOL_LISTEN_PORT=8096").returncode, 0)
        self.assertEqual(self.run_cli("--check-value", "WOL_LISTEN_PORT=x").returncode, 2)
        self.assertEqual(self.run_cli("--check-value", "NOPE=1").returncode, 2)


class DetectNetworkTests(unittest.TestCase):
    def detect(self, target, ifaces, src):
        return wol_proxy.detect_network(target, interfaces=ifaces, source_ip=src)

    def test_known_android_network(self):
        r = self.detect("192.168.15.16", [("wlan0", "192.168.15.11", "255.255.255.0")], "192.168.15.11")
        self.assertEqual((r["listen_host"], r["broadcast_ip"], r["iface"]), ("192.168.15.11", "192.168.15.255", "wlan0"))

    def test_broadcast_uses_real_mask_not_slash_24(self):
        r = self.detect("10.1.0.9", [("wlan0", "10.1.2.3", "255.255.252.0")], "10.1.2.3")
        self.assertEqual(r["broadcast_ip"], "10.1.3.255")
        r = self.detect("10.20.5.6", [("wlan0", "10.20.1.2", "255.255.0.0")], "10.20.1.2")
        self.assertEqual(r["broadcast_ip"], "10.20.255.255")
        r = self.detect("192.168.1.70", [("wlan0", "192.168.1.66", "255.255.255.192")], "192.168.1.66")
        self.assertEqual(r["broadcast_ip"], "192.168.1.127")

    def test_ambiguous_or_missing_info_gives_no_broadcast(self):
        two = [("wlan0", "192.168.15.11", "255.255.255.0"), ("wlan1", "192.168.15.11", "255.255.255.0")]
        r = self.detect("192.168.15.16", two, "192.168.15.11")
        self.assertNotIn("broadcast_ip", r)
        self.assertIn("several", r["note"])
        r = self.detect("192.168.15.16", [("eth0", "10.0.0.2", "255.255.255.0")], "192.168.15.11")
        self.assertNotIn("broadcast_ip", r)
        self.assertEqual(r["listen_host"], "192.168.15.11")
        r = self.detect("192.168.15.16", [("wlan0", "192.168.15.11", "255.0.255.0")], "192.168.15.11")
        self.assertNotIn("broadcast_ip", r)

    def test_target_outside_interface_network_gets_no_broadcast(self):
        r = self.detect("8.8.8.8", [("wlan0", "192.168.15.11", "255.255.255.0")], "192.168.15.11")
        self.assertNotIn("broadcast_ip", r)
        self.assertIn("not in", r["note"])

    def test_point_to_point_has_no_broadcast(self):
        r = self.detect("10.0.0.1", [("tun0", "10.0.0.2", "255.255.255.254")], "10.0.0.2")
        self.assertNotIn("broadcast_ip", r)

    def test_parsers(self):
        self.assertEqual(wol_proxy.parse_ip_addr("3: wlan0    inet 10.1.2.3/22 brd 10.1.3.255 scope global"),
                         [("wlan0", "10.1.2.3", "255.255.252.0")])
        self.assertEqual(wol_proxy.parse_ifconfig(
            "wlan0: flags=4163<UP>  mtu 1500\n        inet 192.168.15.11  netmask 255.255.255.0  broadcast 192.168.15.255\n"),
            [("wlan0", "192.168.15.11", "255.255.255.0")])


if __name__ == "__main__":
    unittest.main()
