import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALLER = os.path.join(ROOT, "wol-wake-proxy-termux-installer.sh")
TOOLS = ["sh", "mktemp", "rm", "cat", "sed", "head", "ls", "date", "mkdir", "chmod", "cp", "mv",
         "grep", "tr", "tail", "sleep", "dirname", "nohup", "kill", "id", "touch", "readlink", "ln"]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Target:
    """Local TCP target that echoes upper-cased data after the client half-closes."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(c,), daemon=True).start()

    @staticmethod
    def _one(c):
        with c:
            data = b""
            while True:
                d = c.recv(4096)
                if not d:
                    break
                data += d
            c.sendall(data.upper())

    def close(self):
        self.sock.close()


class InstallerTestCase(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = d.name
        self.home = os.path.join(self.tmp, "home")
        self.inst = os.path.join(self.home, ".wol-wake-proxy")
        self.boot = os.path.join(self.home, ".termux", "boot")
        self.bin = os.path.join(self.tmp, "bin")
        self.pkg_log = os.path.join(self.tmp, "pkg.log")
        for p in (self.home, self.bin, os.path.join(self.tmp, "tmp")):
            os.makedirs(p)
        self.install_fake_pkg()
        self.addCleanup(self.stop_proxy)

    def install_fake_pkg(self, fail=False):
        path = os.path.join(self.bin, "pkg")
        body = '#!/bin/sh\necho "$@" >> "%s"\n' % self.pkg_log
        if fail:
            body += 'echo "pkg: simulated failure" >&2\nexit 1\n'
        else:
            body += 'ln -sf "%s" "%s/python3"\n' % (sys.executable, self.bin)
        with open(path, "w") as f:
            f.write(body)
        os.chmod(path, 0o755)

    def env(self, path=None):
        return {
            "HOME": self.home, "WOL_PROXY_HOME": self.inst, "WOL_BOOT_DIR": self.boot,
            "TMPDIR": os.path.join(self.tmp, "tmp"),
            "PREFIX": "/data/data/com.termux/files/usr",
            "PATH": path or (self.bin + os.pathsep + os.environ["PATH"]),
        }

    def run_installer(self, *answers, path=None):
        return subprocess.run(["sh", INSTALLER], input="".join(a + "\n" for a in answers),
                              capture_output=True, text=True, env=self.env(path), timeout=60)

    def full_answers(self, target_port, listen_port, boot="n", start="n", listen_host="127.0.0.1"):
        return ["p1", "127.0.0.1", str(target_port), "aa:bb:cc:dd:ee:ff", "127.255.255.255",
                listen_host, str(listen_port), boot, start]

    def ctl(self, *args):
        return subprocess.run([os.path.join(self.inst, "wol-proxy"), *args], capture_output=True,
                              text=True, env=self.env(), timeout=30)

    def stop_proxy(self):
        if os.path.exists(os.path.join(self.inst, "wol-proxy")):
            self.ctl("stop")

    def read_env(self, name="p1"):
        """Effective settings of a proxy: default.conf overridden by proxies/<name>.conf."""
        out = {}
        for path in (os.path.join(self.inst, "default.conf"), os.path.join(self.inst, "proxies", name + ".conf")):
            with open(path) as f:
                out.update(dict(l.strip().split("=", 1) for l in f if "=" in l and not l.startswith("#")))
        return out

    def snapshot(self, root):
        out = {}
        for d, _, files in os.walk(root):
            for n in files:
                p = os.path.join(d, n)
                with open(p, "rb") as f:
                    out[p] = f.read()
        return out


class FreshInstallTests(InstallerTestCase):
    def test_fresh_install_writes_private_files_and_uses_given_values(self):
        lp = free_port()
        r = self.run_installer(*self.full_answers(8096, lp))
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg = self.read_env()
        self.assertEqual(cfg["WOL_TARGET_HOST"], "127.0.0.1")
        self.assertEqual(cfg["WOL_LISTEN_PORT"], str(lp))
        self.assertEqual(cfg["WOL_BROADCAST_IP"], "127.255.255.255")
        mode = lambda p: stat.S_IMODE(os.stat(p).st_mode)  # noqa: E731
        self.assertEqual(mode(os.path.join(self.inst, "default.conf")), 0o600)
        self.assertEqual(mode(os.path.join(self.inst, "proxies", "p1.conf")), 0o600)
        self.assertEqual(mode(self.inst), 0o700)
        with open(os.path.join(ROOT, "wol_proxy.py"), "rb") as a, \
                open(os.path.join(self.inst, "wol_proxy.py"), "rb") as b:
            self.assertEqual(a.read(), b.read())
        self.assertFalse(os.path.exists(self.pkg_log), "python exists: pkg must not run")
        self.assertFalse(os.path.exists(self.boot), "boot script is opt-in")
        self.assertIn("NOT authenticate", r.stdout)

    def test_detected_defaults_are_shown_and_accepted_with_enter(self):
        lp = free_port()
        r = self.run_installer("p1", "127.0.0.1", "8096", "aa:bb:cc:dd:ee:ff", "", "", str(lp), "n", "n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[detected: 127.255.255.255]", r.stdout)
        self.assertIn("[detected: 127.0.0.1]", r.stdout)
        cfg = self.read_env()
        self.assertEqual((cfg["WOL_LISTEN_HOST"], cfg["WOL_BROADCAST_IP"]), ("127.0.0.1", "127.255.255.255"))

    def test_undetectable_network_requires_explicit_values(self):
        # Documentation-range target: no on-link network, so broadcast must be typed.
        lp = free_port()
        r = self.run_installer("p1", "198.51.100.7", "8096", "aa:bb:cc:dd:ee:ff",
                               "", "192.168.15.255", "127.0.0.1", str(lp), "n", "n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Enter a value", r.stdout)
        self.assertEqual(self.read_env()["WOL_BROADCAST_IP"], "192.168.15.255")
        self.assertNotIn("detected: 192.168.15.255", r.stdout)

    def test_invalid_input_is_reprompted_and_never_saved(self):
        lp = free_port()
        r = self.run_installer("bad name", "p1", "not-an-ip", "127.0.0.1", "99999", "8096", "zz:zz", "aa:bb:cc:dd:ee:ff",
                               "127.255.255.255", "127.0.0.1", str(lp), "n", "n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.count("Invalid"), 3)
        self.assertIn("Use only letters", r.stdout)
        self.assertEqual(self.read_env()["WOL_TARGET_PORT"], "8096")

    def test_busy_listen_port_is_refused_then_free_port_used(self):
        t = Target()
        self.addCleanup(t.close)
        lp = free_port()
        r = self.run_installer("p1", "127.0.0.1", str(t.port), "aa:bb:cc:dd:ee:ff", "127.255.255.255",
                               "127.0.0.1", str(t.port), "n",  # busy: don't save anyway
                               "127.0.0.1", str(lp), "n", "n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("cannot listen", r.stderr)
        self.assertEqual(self.read_env()["WOL_LISTEN_PORT"], str(lp))

    def test_wildcard_listen_needs_confirmation(self):
        lp = free_port()
        r = self.run_installer("p1", "127.0.0.1", "8096", "aa:bb:cc:dd:ee:ff", "127.255.255.255",
                               "0.0.0.0", "n", "127.0.0.1", str(lp), "n", "n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ALL interfaces", r.stderr)
        self.assertEqual(self.read_env()["WOL_LISTEN_HOST"], "127.0.0.1")

    def test_input_ending_early_aborts_without_installing(self):
        r = self.run_installer("127.0.0.1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("input ended", r.stderr)
        self.assertFalse(os.path.exists(self.inst))


class PythonInstallTests(InstallerTestCase):
    def restricted_path(self):
        d = os.path.join(self.tmp, "restricted")
        os.makedirs(d)
        for t in TOOLS:
            src = shutil.which(t)
            if src:
                os.symlink(src, os.path.join(d, t))
        shutil.copy(os.path.join(self.bin, "pkg"), os.path.join(d, "pkg"))
        # fake pkg links python3 into $self.bin; point it at the restricted dir instead
        with open(os.path.join(d, "pkg"), "w") as f:
            f.write('#!/bin/sh\necho "$@" >> "%s"\n' % self.pkg_log)
            f.write('ln -sf "%s" "%s/python3"\n' % (sys.executable, d))
        os.chmod(os.path.join(d, "pkg"), 0o755)
        return d

    def test_missing_python_is_installed_with_pkg(self):
        d = self.restricted_path()
        r = self.run_installer(*self.full_answers(8096, free_port()), path=d)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(self.pkg_log) as f:
            self.assertEqual(f.read().strip(), "install -y python")
        self.assertTrue(os.path.exists(os.path.join(self.inst, "default.conf")))

    def test_pkg_failure_is_visible_and_installs_nothing(self):
        d = self.restricted_path()
        with open(os.path.join(d, "pkg"), "w") as f:
            f.write('#!/bin/sh\necho "pkg: simulated failure" >&2\nexit 1\n')
        r = self.run_installer(path=d)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("simulated failure", r.stderr)
        self.assertIn("pkg install -y python", r.stderr)
        self.assertFalse(os.path.exists(self.inst))

    def test_no_python_and_no_pkg_reports_clear_error(self):
        d = self.restricted_path()
        os.remove(os.path.join(d, "pkg"))
        r = self.run_installer(path=d)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("'pkg' command not found", r.stderr)


class ExistingFilesTests(InstallerTestCase):
    def test_foreign_directory_is_a_conflict_and_untouched(self):
        os.makedirs(self.inst)
        with open(os.path.join(self.inst, "precious.txt"), "w") as f:
            f.write("mine")
        before = self.snapshot(self.inst)
        r = self.run_installer(*self.full_answers(8096, free_port()))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not from this installer", r.stderr)
        self.assertEqual(self.snapshot(self.inst), before)

    def test_reinstall_keep_preserves_config_and_refreshes_program(self):
        self.assertEqual(self.run_installer(*self.full_answers(8096, free_port())).returncode, 0)
        cfg = os.path.join(self.inst, "proxies", "p1.conf")
        with open(cfg) as f:
            old = f.read()
        with open(os.path.join(self.inst, "wol_proxy.py"), "w") as f:
            f.write("# tampered\n")
        r = self.run_installer("", "n", "n")  # default choice is keep
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(cfg) as f:
            self.assertEqual(f.read(), old)
        with open(os.path.join(self.inst, "wol_proxy.py")) as f:
            self.assertNotIn("tampered", f.read())
        self.assertNotIn("Enter the configuration", r.stdout)

    def test_reconfigure_backs_up_old_config(self):
        self.assertEqual(self.run_installer(*self.full_answers(8096, free_port())).returncode, 0)
        cfg = os.path.join(self.inst, "proxies", "p1.conf")
        with open(cfg) as f:
            old = f.read()
        lp = free_port()
        # saved values are offered as defaults; Enter keeps them, the listen port changes
        r = self.run_installer("r", "p1", "", "", "", "", "", str(lp), "n", "n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[saved: ", r.stdout)
        backups = [n for n in os.listdir(self.inst) if n.startswith("config.bak.")]
        self.assertEqual(len(backups), 1)
        with open(os.path.join(self.inst, backups[0], "proxies", "p1.conf")) as f:
            self.assertEqual(f.read(), old)
        self.assertEqual(self.read_env()["WOL_LISTEN_PORT"], str(lp))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.inst, "proxies", "p1.conf")).st_mode), 0o600)

    def test_cancel_changes_nothing(self):
        self.assertEqual(self.run_installer(*self.full_answers(8096, free_port())).returncode, 0)
        before = self.snapshot(self.inst)
        r = self.run_installer("c")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.snapshot(self.inst), before)


class BootScriptTests(InstallerTestCase):
    def test_opt_in_boot_script_is_distinct_and_leaves_others_alone(self):
        os.makedirs(self.boot)
        sshd = os.path.join(self.boot, "start-sshd")
        with open(sshd, "w") as f:
            f.write("sshd\n")
        r = self.run_installer(*self.full_answers(8096, free_port(), boot="y"))
        self.assertEqual(r.returncode, 0, r.stderr)
        script = os.path.join(self.boot, "wol-wake-proxy-boot")
        with open(script) as f:
            text = f.read()
        self.assertTrue(text.startswith("#!/data/data/com.termux/files/usr/bin/sh\n"))
        self.assertIn('"%s/wol-proxy" start' % self.inst, text)
        self.assertIn("wol-proxy-boot.log", text)
        self.assertTrue(os.stat(script).st_mode & stat.S_IXUSR)
        with open(sshd) as f:
            self.assertEqual(f.read(), "sshd\n")
        self.assertEqual(sorted(os.listdir(self.boot)), ["start-sshd", "wol-wake-proxy-boot"])
        self.assertIn("Reboot was not tested", r.stdout)

    def test_foreign_boot_script_with_same_name_is_not_overwritten(self):
        os.makedirs(self.boot)
        script = os.path.join(self.boot, "wol-wake-proxy-boot")
        with open(script, "w") as f:
            f.write("#!/bin/sh\necho other\n")
        r = self.run_installer(*self.full_answers(8096, free_port(), boot="y"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("left unchanged", r.stderr)
        with open(script) as f:
            self.assertEqual(f.read(), "#!/bin/sh\necho other\n")

    def test_own_boot_script_is_updated_on_reinstall(self):
        self.assertEqual(self.run_installer(*self.full_answers(8096, free_port(), boot="y")).returncode, 0)
        script = os.path.join(self.boot, "wol-wake-proxy-boot")
        with open(script, "a") as f:
            f.write("# stale\n")
        self.assertEqual(self.run_installer("", "y", "n").returncode, 0)
        with open(script) as f:
            self.assertNotIn("stale", f.read())


class InstalledProxyTests(InstallerTestCase):
    def test_installed_proxy_forwards_and_stops(self):
        t = Target()
        self.addCleanup(t.close)
        lp = free_port()
        r = self.run_installer(*self.full_answers(t.port, lp, start="y"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("p1: started (pid", r.stdout)
        self.assertEqual(self.ctl("status").returncode, 0)
        self.assertIn("already running", self.ctl("start").stdout)
        with socket.create_connection(("127.0.0.1", lp), timeout=5) as c:
            c.sendall(b"hello via termux proxy")
            c.shutdown(socket.SHUT_WR)
            data = b""
            while True:
                d = c.recv(4096)
                if not d:
                    break
                data += d
        self.assertEqual(data, b"HELLO VIA TERMUX PROXY")
        self.assertIn("listening on 127.0.0.1:%d" % lp, self.ctl("logs").stdout)
        self.assertEqual(self.ctl("stop").stdout.strip(), "p1: stopped")
        self.assertEqual(self.ctl("status").returncode, 3)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", lp), timeout=1)

    def test_start_refuses_when_port_taken_and_reports_why(self):
        lp = free_port()
        self.assertEqual(self.run_installer(*self.full_answers(8096, lp)).returncode, 0)
        with socket.socket() as s:
            s.bind(("127.0.0.1", lp))
            s.listen(1)
            r = self.ctl("start")
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot listen", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.inst, "run", "p1.pid")))

    def test_start_refuses_corrupted_config(self):
        self.assertEqual(self.run_installer(*self.full_answers(8096, free_port())).returncode, 0)
        with open(os.path.join(self.inst, "proxies", "p1.conf"), "a") as f:
            f.write("WOL_MAC=$(touch pwned)\n")
        r = self.ctl("start")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not starting", r.stderr)
        self.assertFalse(os.path.exists("pwned"))


class MultiProxyTests(InstallerTestCase):
    def echo(self, port, data=b"multi"):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
            c.sendall(data)
            c.shutdown(socket.SHUT_WR)
            out = b""
            while True:
                d = c.recv(4096)
                if not d:
                    return out
                out += d

    def test_add_second_proxy_inherits_default_and_runs_alongside(self):
        t1, t2 = Target(), Target()
        self.addCleanup(t1.close)
        self.addCleanup(t2.close)
        l1, l2 = free_port(), free_port()
        self.assertEqual(self.run_installer(*self.full_answers(t1.port, l1)).returncode, 0)
        default_before = self.snapshot(self.inst)[os.path.join(self.inst, "default.conf")]
        # add: name, target host/port/mac, broadcast (detected), listen host (detected), listen port
        r = self.run_installer("a", "p2", "127.0.0.1", str(t2.port), "aa:bb:cc:dd:ee:01", "", "", str(l2), "n", "y")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.inst, "default.conf"), "rb") as f:
            self.assertEqual(f.read(), default_before)
        with open(os.path.join(self.inst, "proxies", "p2.conf")) as f:
            text = f.read()
        self.assertIn("WOL_EXTENDS=../default.conf", text)
        self.assertIn("WOL_NAME=p2", text)
        self.assertNotIn("WOL_BROADCAST_IP", text)
        self.assertEqual(self.read_env("p2")["WOL_BROADCAST_IP"], "127.255.255.255")
        self.assertEqual(self.ctl("list").stdout.split(), ["p1", "p2"])
        self.assertEqual(self.ctl("start").returncode, 0)
        self.assertEqual(self.echo(l1), b"MULTI")
        self.assertEqual(self.echo(l2), b"MULTI")
        self.assertEqual(self.ctl("stop", "p1").stdout.strip(), "p1: stopped")
        self.assertEqual(self.ctl("status", "p2").returncode, 0)
        self.assertEqual(self.ctl("status").returncode, 3)
        self.assertEqual(self.ctl("logs").returncode, 1)  # name required with several proxies
        self.assertIn("listening", self.ctl("logs", "p2").stdout)
        self.assertEqual(self.ctl("stop").returncode, 0)

    def test_remove_deletes_only_the_named_proxy(self):
        l1, l2 = free_port(), free_port()
        t1 = Target()
        self.addCleanup(t1.close)
        if True:
            self.assertEqual(self.run_installer(*self.full_answers(t1.port, l1)).returncode, 0)
            r = self.run_installer("a", "p2", "127.0.0.1", str(t1.port), "aa:bb:cc:dd:ee:01", "", "", str(l2), "n", "n")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(self.ctl("start").returncode, 0)
            self.assertEqual(self.ctl("remove", "p1").stdout.split("\n")[-1].strip(), "p1: removed")
            self.assertEqual(self.ctl("list").stdout.split(), ["p2"])
            self.assertFalse(os.path.exists(os.path.join(self.inst, "run", "p1.pid")))
            self.assertTrue(os.path.exists(os.path.join(self.inst, "default.conf")))
            self.assertEqual(self.ctl("status", "p2").returncode, 0)
            self.assertEqual(self.ctl("remove", "p1").returncode, 1)
            self.assertEqual(self.ctl("remove").returncode, 2)
            self.assertEqual(self.ctl("remove", "../default").returncode, 1)
            self.assertTrue(os.path.exists(os.path.join(self.inst, "default.conf")))

    def test_add_refuses_existing_name(self):
        self.assertEqual(self.run_installer(*self.full_answers(8096, free_port())).returncode, 0)
        r = self.run_installer("a", "p1", "p2", "127.0.0.1", "8096", "aa:bb:cc:dd:ee:01", "", "",
                               str(free_port()), "n", "n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already exists", r.stdout)

    def test_unknown_proxy_name_is_rejected(self):
        self.assertEqual(self.run_installer(*self.full_answers(8096, free_port())).returncode, 0)
        r = self.ctl("start", "nope")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no such proxy", r.stderr)
        self.assertEqual(self.ctl("start", "../x").returncode, 1)


class BuildTests(unittest.TestCase):
    def test_installer_is_up_to_date_and_self_contained(self):
        r = subprocess.run([sys.executable, os.path.join(ROOT, "build_installer.py"), "--check"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(INSTALLER) as f:
            text = f.read()
        self.assertNotIn("@@", text)
        self.assertNotIn("http://", text.replace("http://127", ""))
        self.assertNotRegex(text, r"curl|wget")


if __name__ == "__main__":
    unittest.main()
