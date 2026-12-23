#!/usr/bin/env python3
"""TCP proxy that sends a Wake-on-LAN packet when the target is unreachable."""

import argparse
import html
import ipaddress
import json
import subprocess
import logging
import os
import re
import socket
import sys
import threading
import time

log = logging.getLogger("wol-proxy")

BUFSIZE = 65536


def parse_mac(value):
    """Return the 6 MAC bytes for 'aa:bb:cc:dd:ee:ff' (or '-' separated / bare hex)."""
    cleaned = value.strip()
    if re.fullmatch(r"(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}", cleaned):
        cleaned = re.sub(r"[:-]", "", cleaned)
    if not re.fullmatch(r"[0-9A-Fa-f]{12}", cleaned):
        raise ValueError("invalid MAC address: %r" % value)
    return bytes.fromhex(cleaned)


def build_magic_packet(mac):
    """6 x 0xFF followed by the MAC repeated 16 times (102 bytes)."""
    return b"\xff" * 6 + parse_mac(mac) * 16


def send_wol(mac, broadcast_ip, port):
    packet = build_magic_packet(mac)
    family = socket.AF_INET6 if ":" in broadcast_ip else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.sendto(packet, (broadcast_ip, port))


def ping_host(host, timeout=1):
    """True if one ICMP echo to host is answered; False if not or if no ping tool exists."""
    cmd = ["ping", "-c", "1", "-W", str(timeout)]
    if ":" in host:
        cmd.append("-6")
    try:
        r = subprocess.run(cmd + [host], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=timeout + 2)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def _ip(value):
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        raise argparse.ArgumentTypeError("invalid IP address: %r" % value)


def _port(allow_zero):
    def conv(value):
        try:
            n = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError("invalid port: %r" % value)
        if not (0 if allow_zero else 1) <= n <= 65535:
            raise argparse.ArgumentTypeError("port out of range: %s" % value)
        return n
    return conv


def _positive(value):
    try:
        n = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("invalid number: %r" % value)
    if not n > 0 or n == float("inf"):
        raise argparse.ArgumentTypeError("must be a positive number: %r" % value)
    return n


def _onoff(value):
    v = value.strip().lower()
    if v in ("on", "1", "yes", "true"):
        return True
    if v in ("off", "0", "no", "false"):
        return False
    raise argparse.ArgumentTypeError("expected on or off: %r" % value)


def _name(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,39}", value):
        raise argparse.ArgumentTypeError(
            "name must be 1-40 letters, digits, spaces or _ . - : %r" % value)
    return value


def _mac(value):
    try:
        parse_mac(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e))
    return value


# Keys of the KEY=VALUE config files -> (argparse dest, converter).
CONFIG_KEYS = {
    "WOL_LISTEN_HOST": ("listen_host", _ip),
    "WOL_LISTEN_PORT": ("listen_port", _port(True)),
    "WOL_TARGET_HOST": ("target_host", _ip),
    "WOL_TARGET_PORT": ("target_port", _port(False)),
    "WOL_MAC": ("mac", _mac),
    "WOL_BROADCAST_IP": ("broadcast_ip", _ip),
    "WOL_PORT": ("wol_port", _port(False)),
    "WOL_WAKE_TIMEOUT": ("wake_timeout", _positive),
    "WOL_RETRY_INTERVAL": ("retry_interval", _positive),
    "WOL_CONNECT_TIMEOUT": ("connect_timeout", _positive),
    "WOL_NAME": ("name", _name),
    "WOL_LOADING_PAGE": ("loading_page", _onoff),
}
_CONFIG_LINE = re.compile(r"([A-Z][A-Z0-9_]*)=(.*)")
MAX_CONFIG_BYTES = 16384
EXTENDS_KEY = "WOL_EXTENDS"
MAX_EXTENDS_DEPTH = 8


def check_setting(key, value):
    """Validate one config value; raise ValueError with a readable message."""
    if key not in CONFIG_KEYS:
        raise ValueError("unknown setting %r" % key)
    try:
        CONFIG_KEYS[key][1](value)
    except argparse.ArgumentTypeError as e:
        raise ValueError("%s: %s" % (key, e))


def load_config(path, _chain=()):
    """Parse a KEY=VALUE file into {argparse dest: raw string}.

    The file is data only: it is never executed or expanded. Blank lines and
    lines starting with '#' are ignored; values are taken literally.
    WOL_EXTENDS=<file> (relative to this file's directory) names a base config
    whose settings are inherited; settings in this file override it.
    """
    real = os.path.realpath(path)
    if real in _chain:
        raise ValueError("config %s extends itself (cycle)" % path)
    if len(_chain) >= MAX_EXTENDS_DEPTH:
        raise ValueError("config %s: WOL_EXTENDS chain is too deep" % path)
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_CONFIG_BYTES + 1)
    except OSError as e:
        raise ValueError("cannot read config %s: %s" % (path, e.strerror or e))
    if len(raw) > MAX_CONFIG_BYTES:
        raise ValueError("config %s is too large" % path)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("config %s is not valid UTF-8" % path)
    result = {}
    extends = None
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _CONFIG_LINE.fullmatch(line)
        if not m:
            raise ValueError("%s:%d: expected KEY=VALUE" % (path, n))
        key, value = m.group(1), m.group(2).strip()
        if key == EXTENDS_KEY:
            if extends is not None:
                raise ValueError("%s:%d: duplicate setting %s" % (path, n, key))
            if not value:
                raise ValueError("%s:%d: %s needs a file name" % (path, n, key))
            extends = value
            continue
        if key not in CONFIG_KEYS:
            raise ValueError("%s:%d: unknown setting %s" % (path, n, key))
        dest = CONFIG_KEYS[key][0]
        if dest in result:
            raise ValueError("%s:%d: duplicate setting %s" % (path, n, key))
        try:
            CONFIG_KEYS[key][1](value)
        except argparse.ArgumentTypeError as e:
            raise ValueError("%s:%d: %s: %s" % (path, n, key, e))
        result[dest] = value
    if extends is not None:
        base = load_config(os.path.join(os.path.dirname(path), extends), _chain + (real,))
        base.update(result)
        result = base
    return result


def build_parser(config=None):
    config = config or {}
    need = lambda dest: dest not in config  # noqa: E731
    p = argparse.ArgumentParser(
        description="TCP proxy that wakes a sleeping server with Wake-on-LAN.")
    p.add_argument("--config", metavar="FILE",
                   help="read settings from a KEY=VALUE file (WOL_TARGET_HOST, ...), which may "
                        "inherit from a default file via WOL_EXTENDS; command-line options override it")
    p.add_argument("--check", action="store_true",
                   help="validate the settings, test that the listen address can be bound, and exit")
    p.add_argument("--check-value", metavar="KEY=VALUE", help=argparse.SUPPRESS)
    p.add_argument("--detect-network", metavar="TARGET_IP", help=argparse.SUPPRESS)
    p.add_argument("--listen-host", type=_ip, default="127.0.0.1",
                   help="address to listen on (default 127.0.0.1, loopback only; "
                        "use a LAN address or 0.0.0.0 explicitly to serve other devices)")
    p.add_argument("--listen-port", type=_port(True), default=0,
                   help="port to listen on (default 0 = pick a free port and print it)")
    p.add_argument("--target-host", type=_ip, required=need("target_host"),
                   help="target server IP")
    p.add_argument("--target-port", type=_port(False), required=need("target_port"),
                   help="target TCP port")
    p.add_argument("--mac", type=_mac, required=need("mac"), help="target MAC address")
    p.add_argument("--broadcast-ip", type=_ip, default="255.255.255.255",
                   help="WOL broadcast address (default 255.255.255.255)")
    p.add_argument("--wol-port", type=_port(False), default=9, help="WOL UDP port (default 9)")
    p.add_argument("--wake-timeout", type=_positive, default=90.0,
                   help="seconds to wait for the target after waking (default 90)")
    p.add_argument("--retry-interval", type=_positive, default=2.0,
                   help="seconds between connection retries and WOL resends (default 2)")
    p.add_argument("--connect-timeout", type=_positive, default=2.0,
                   help="timeout of a single connection attempt (default 2)")
    p.add_argument("--name", type=_name, default=None,
                   help="display name shown on the loading page (default: the target address)")
    p.add_argument("--loading-page", type=_onoff, default="on", metavar="on|off",
                   help="while the target wakes, answer browser page requests with an animated "
                        "loading page that reloads when it is up (default on)")
    p.add_argument("--verbose", action="store_true", help="debug logging")
    p.set_defaults(**config)
    return p


STATUS_PATH = "/__wol_proxy__/status"
_HTTP_METHODS = (b"GET ", b"HEAD ")
_REQUEST_LINE = re.compile(r"(GET|HEAD) (\S+) HTTP/1\.[01]")


def peek_http_request(sock, timeout=1.0, limit=8192):
    """Peek (without consuming) at an HTTP GET/HEAD request head from the client.

    Returns (method, path, {lower-case header: value}, head size in bytes), or None if
    the client sends something else, nothing within timeout, or an oversized head.
    """
    deadline = time.monotonic() + timeout
    data = b""
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sock.settimeout(remaining)
            data = sock.recv(limit, socket.MSG_PEEK)
            if not data:
                return None
            if not any(m.startswith(data[:len(m)]) for m in _HTTP_METHODS):
                return None
            if b"\r\n\r\n" in data:
                break
            if len(data) >= limit:
                return None
            time.sleep(0.02)
    except OSError:
        return None
    finally:
        try:
            sock.settimeout(None)
        except OSError:
            pass
    head = data.split(b"\r\n\r\n", 1)[0]
    lines = head.decode("latin-1").split("\r\n")
    m = _REQUEST_LINE.fullmatch(lines[0])
    if not m:
        return None
    headers = {}
    for line in lines[1:]:
        k, sep, v = line.partition(":")
        if sep:
            headers[k.strip().lower()] = v.strip()
    return m.group(1), m.group(2), headers, len(head) + 4


def _recv_exactly(sock, n):
    sock.settimeout(2)
    while n > 0:
        chunk = sock.recv(min(n, BUFSIZE))
        if not chunk:
            return
        n -= len(chunk)


def render_loading_page(status):
    data = json.dumps(status).replace("</", "<\\/")
    return (LOADING_PAGE.replace("%%NAME%%", html.escape(status["name"]))
            .replace("%%STATUS%%", data)
            .replace("%%STATUS_PATH%%", STATUS_PATH)).encode("utf-8")


class Proxy:
    def __init__(self, listen_host, listen_port, target_host, target_port, mac,
                 broadcast_ip="255.255.255.255", wol_port=9, wake_timeout=90.0,
                 retry_interval=2.0, connect_timeout=2.0, wol_sender=send_wol,
                 alive_check=None, name=None, loading_page=True):
        parse_mac(mac)
        self.listen_addr = (listen_host, listen_port)
        self.target = (target_host, target_port)
        self.mac = mac
        self.broadcast_ip = broadcast_ip
        self.wol_port = wol_port
        self.wake_timeout = wake_timeout
        self.retry_interval = retry_interval
        self.connect_timeout = connect_timeout
        self.wol_sender = wol_sender
        # alive_check(host, error) -> True if the host is up even though the connection failed.
        self.alive_check = alive_check or self._host_is_up
        self._ping_lock = threading.Lock()
        self._ping_at = None
        self._ping_ok = False
        self._wol_lock = threading.Lock()
        self._last_wol = None
        self.name = name or "%s:%d" % (target_host, target_port)
        self.loading_page = loading_page
        # State of the background wake shown on the loading page.
        self._state_lock = threading.Lock()
        self._waker = None
        self._phase = None  # waking | booting | up | failed
        self._wake_started = None
        self._wol_count = 0
        self._sock = None
        self._stop = threading.Event()

    # -- wake logic -------------------------------------------------------
    def _send_wol_throttled(self):
        """Send WOL unless one went out within the last retry interval (shared by clients)."""
        with self._wol_lock:
            now = time.monotonic()
            if self._last_wol is not None and now - self._last_wol < self.retry_interval:
                return
            self._last_wol = now
        try:
            self.wol_sender(self.mac, self.broadcast_ip, self.wol_port)
            self._wol_count += 1
            log.info("target unreachable; sent Wake-on-LAN packet")
        except OSError as e:
            log.error("failed to send Wake-on-LAN packet: %s", e)

    def _host_is_up(self, host, error):
        """A refused connection means the host answered (RST); otherwise try a ping.

        Ping results are shared between clients for one retry interval.
        """
        if isinstance(error, ConnectionRefusedError):
            return True
        with self._ping_lock:
            now = time.monotonic()
            if self._ping_at is None or now - self._ping_at >= self.retry_interval:
                self._ping_ok = ping_host(host)
                self._ping_at = time.monotonic()
            return self._ping_ok

    def _wake_if_down(self, error):
        """Send WOL only if the host does not look up; return True if it looks up."""
        if self.alive_check(self.target[0], error):
            self._set_phase("booting")
            return True
        self._send_wol_throttled()
        self._set_phase("waking")
        return False

    def _set_phase(self, phase):
        with self._state_lock:
            if self._phase in ("waking", "booting"):
                self._phase = phase

    def connect_target(self, first_error=None):
        """Return a connected socket to the target, waking it if needed, or None on timeout.

        The first attempt is the real connection, so no extra probe is made (pass its
        error as first_error if the caller already tried). If the connection fails but
        the host still answers (refused connection or ping), it is already on and
        booting services, so no Wake-on-LAN is sent.
        """
        err = first_error
        if err is None:
            try:
                return socket.create_connection(self.target, self.connect_timeout)
            except OSError as e:
                err = e
        log.info("target not reachable (%s)", err.__class__.__name__)
        up_logged = False
        deadline = time.monotonic() + self.wake_timeout
        while not self._stop.is_set():
            if self._wake_if_down(err) and not up_logged:
                log.info("target is up but port %d is not open yet (services starting?); "
                         "waiting without sending Wake-on-LAN", self.target[1])
                up_logged = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._stop.wait(min(self.retry_interval, remaining))
            if time.monotonic() >= deadline:
                break
            try:
                return socket.create_connection(
                    self.target, max(0.05, min(self.connect_timeout, deadline - time.monotonic())))
            except OSError as e:
                err = e
                continue
        return None

    # -- loading page -----------------------------------------------------
    def _ensure_waking(self, retry_failed):
        """Start one shared background wake unless one is running (or it failed and no retry)."""
        with self._state_lock:
            if self._waker is not None and self._waker.is_alive():
                return
            if self._phase == "failed" and not retry_failed:
                return
            self._phase = "waking"
            self._wake_started = time.monotonic()
            self._wol_count = 0
            self._waker = threading.Thread(target=self._background_wake, daemon=True)
            self._waker.start()

    def _background_wake(self):
        upstream = self.connect_target()
        with self._state_lock:
            self._phase = "up" if upstream is not None else "failed"
        if upstream is not None:
            upstream.close()

    def status(self):
        with self._state_lock:
            started = self._wake_started
            return {
                "phase": self._phase or "waking",
                "elapsed": round(time.monotonic() - started, 1) if started else 0,
                "timeout": self.wake_timeout,
                "wol_sent": self._wol_count,
                "name": self.name,
            }

    def _serve_loading_page(self, client, peer):
        """If the client sent a browser page request or a status poll, answer it and return True."""
        req = peek_http_request(client)
        if req is None:
            return False
        method, path, headers, size = req
        if path.split("?", 1)[0] == STATUS_PATH:
            self._ensure_waking(retry_failed=False)
            body = json.dumps(self.status()).encode()
            ctype, code = "application/json", "200 OK"
        elif method == "GET" and "text/html" in headers.get("accept", ""):
            self._ensure_waking(retry_failed=True)
            body = render_loading_page(self.status())
            ctype, code = "text/html; charset=utf-8", "503 Service Unavailable"
            log.info("served loading page to %s while the target wakes", peer[0])
        else:
            return False
        _recv_exactly(client, size)
        head = ("HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n"
                "Cache-Control: no-store\r\nRetry-After: 3\r\nX-WOL-Proxy: 1\r\n"
                "Connection: close\r\n\r\n" % (code, ctype, len(body)))
        client.settimeout(5)
        client.sendall(head.encode() + body)
        try:
            client.shutdown(socket.SHUT_WR)
            client.recv(BUFSIZE)  # let the client close first so our reply is not reset
        except OSError:
            pass
        return True

    # -- forwarding -------------------------------------------------------
    @staticmethod
    def _pipe(src, dst):
        try:
            while True:
                data = src.recv(BUFSIZE)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            # Peer reset or closed: tear down the opposite direction too.
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            return
        try:
            dst.shutdown(socket.SHUT_WR)  # propagate half-close
        except OSError:
            pass

    def handle(self, client, peer):
        upstream = None
        try:
            try:
                upstream = socket.create_connection(self.target, self.connect_timeout)
            except OSError as e:
                if self.loading_page and self._serve_loading_page(client, peer):
                    return
                upstream = self.connect_target(first_error=e)
            if upstream is None:
                log.error("target did not come up within %.0fs; closing client %s",
                          self.wake_timeout, peer[0])
                return
            upstream.settimeout(None)
            client.settimeout(None)
            log.debug("forwarding %s", peer[0])
            t = threading.Thread(target=self._pipe, args=(upstream, client), daemon=True)
            t.start()
            self._pipe(client, upstream)
            t.join()
        except Exception as e:
            log.error("connection error: %s", e.__class__.__name__)
        finally:
            for s in (client, upstream):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass

    # -- server -----------------------------------------------------------
    def start(self):
        host, port = self.listen_addr
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(128)
        self._sock = sock
        return sock.getsockname()[:2]

    def serve_forever(self):
        while not self._stop.is_set():
            try:
                client, peer = self._sock.accept()
            except OSError:
                if self._stop.is_set():
                    break
                log.error("accept failed")
                time.sleep(0.1)
                continue
            threading.Thread(target=self.handle, args=(client, peer), daemon=True).start()

    def stop(self):
        self._stop.set()
        if self._sock:
            self._sock.close()


# -- local network detection (used by the Termux installer) ---------------

def _source_ip_for(target):
    """Local IPv4 the OS would use to reach target (a UDP connect sends no packet)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((target, 9))
        return s.getsockname()[0]


def _interfaces_ioctl():
    import fcntl
    import struct
    found = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for _, name in socket.if_nameindex():
            req = struct.pack("256s", name.encode()[:15])
            try:
                addr = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, req)[20:24])  # SIOCGIFADDR
                mask = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x891B, req)[20:24])  # SIOCGIFNETMASK
            except OSError:
                continue
            found.append((name, addr, mask))
    return found


def _run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def parse_ip_addr(text):
    """Parse `ip -4 -o addr show` output into (iface, ip, mask)."""
    found = []
    for m in re.finditer(r"^\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)/(\d+)", text, re.M):
        try:
            mask = str(ipaddress.ip_network("0.0.0.0/" + m.group(3)).netmask)
        except ValueError:
            continue
        found.append((m.group(1).rstrip(":"), m.group(2), mask))
    return found


def parse_ifconfig(text):
    """Parse net-tools `ifconfig` output into (iface, ip, mask)."""
    found, iface = [], None
    for line in text.splitlines():
        m = re.match(r"^(\S+?):?\s", line)
        if m and not line.startswith(" "):
            iface = m.group(1)
        m = re.search(r"inet\s+(?:addr:)?(\d+\.\d+\.\d+\.\d+)\s+(?:netmask|Mask:)\s*(\d+\.\d+\.\d+\.\d+)", line)
        if m and iface:
            found.append((iface, m.group(1), m.group(2)))
    return found


def list_interfaces():
    for fn in (_interfaces_ioctl,
               lambda: parse_ip_addr(_run(["ip", "-4", "-o", "addr", "show"])),
               lambda: parse_ifconfig(_run(["ifconfig"]))):
        try:
            found = fn()
        except Exception:
            found = []
        if found:
            return found
    return []


def detect_network(target, interfaces=None, source_ip=None):
    """Return {'listen_host', 'broadcast_ip', 'prefix', 'iface', 'note'}; keys are
    omitted when they cannot be determined unambiguously. The broadcast address is
    computed from the interface's real netmask."""
    out = {}
    try:
        src = source_ip or _source_ip_for(target)
    except OSError as e:
        out["note"] = "no route to the target (%s)" % (e.strerror or e)
        return out
    out["listen_host"] = src
    matches = [i for i in (interfaces if interfaces is not None else list_interfaces())
               if i[1] == src]
    if not matches:
        out["note"] = "could not read the netmask of the interface holding %s" % src
        return out
    if len(matches) > 1:
        out["note"] = "several interfaces hold %s: %s" % (src, ", ".join(m[0] for m in matches))
        return out
    name, _, mask = matches[0]
    out["iface"] = name
    try:
        net = ipaddress.ip_interface("%s/%s" % (src, mask)).network
    except ValueError:
        out["note"] = "unusable netmask %s on %s" % (mask, name)
        return out
    out["prefix"] = str(net.prefixlen)
    out["network"] = str(net)
    if net.prefixlen >= 31:
        out["note"] = "network %s has no broadcast address" % net
    elif ipaddress.ip_address(target) not in net:
        out["note"] = ("the target is not in %s (%s): a WOL broadcast on this network will not "
                       "reach it, enter the broadcast address manually" % (net, name))
    else:
        out["broadcast_ip"] = str(net.broadcast_address)
    return out


def check_listen(host, port):
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))


LOADING_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark">
<title>Waking up %%NAME%%</title>
<style>
:root{--a:#a78bfa;--b:#f472b6;--p:0}
body[data-phase=booting]{--a:#22d3ee;--b:#818cf8}
body[data-phase=up]{--a:#34d399;--b:#a3e635}
body[data-phase=failed]{--a:#fb7185;--b:#f97316}
*{box-sizing:border-box;margin:0}
html,body{height:100%}
body{background:radial-gradient(ellipse at 50% 115%,#1b1140 0%,#08081c 48%,#020309 100%);color:#e8e9f6;
  font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;overflow:hidden;display:grid;place-items:center}
canvas{position:fixed;inset:0;width:100%;height:100%}
.aurora{position:fixed;left:50%;top:50%;width:160vmax;height:160vmax;margin:-80vmax 0 0 -80vmax;pointer-events:none;
  filter:blur(90px);opacity:.55;animation:spin 40s linear infinite;
  background:conic-gradient(from 0deg,transparent 0 10%,var(--a) 18%,transparent 30% 55%,var(--b) 65%,transparent 78%);
  mask:radial-gradient(closest-side,#000 15%,transparent 70%);-webkit-mask:radial-gradient(closest-side,#000 15%,transparent 70%)}
main{position:relative;text-align:center;padding:24px;width:100%;max-width:640px;transition:opacity .7s,transform .7s,filter .7s}
body.leaving main{opacity:0;transform:scale(1.25);filter:blur(10px)}
.orb{--s:min(240px,58vw);position:relative;width:var(--s);height:var(--s);margin:0 auto 34px}
.ring{position:absolute;inset:0;border-radius:50%;
  background:conic-gradient(from 0deg,var(--b),var(--a) calc(var(--p)*1turn),rgba(255,255,255,.07) 0);
  mask:radial-gradient(farthest-side,transparent calc(100% - 5px),#000 calc(100% - 4px));
  -webkit-mask:radial-gradient(farthest-side,transparent calc(100% - 5px),#000 calc(100% - 4px));
  filter:drop-shadow(0 0 8px var(--a))}
.dash{position:absolute;inset:14px;border-radius:50%;border:1px dashed rgba(255,255,255,.18);animation:spin 14s linear infinite}
.dash::after{content:"";position:absolute;top:-4px;left:50%;width:8px;height:8px;margin-left:-4px;border-radius:50%;
  background:#fff;box-shadow:0 0 14px 4px var(--a)}
.wave{position:absolute;inset:30%;border-radius:50%;border:2px solid var(--a);opacity:0;animation:wave 3s cubic-bezier(.2,.6,.3,1) infinite}
.wave:nth-child(4){animation-delay:1s}.wave:nth-child(5){animation-delay:2s}
body[data-phase=failed] .wave,body[data-phase=up] .wave{animation:none}
.core{position:absolute;inset:30%;border-radius:50%;display:grid;place-items:center;animation:breathe 2.6s ease-in-out infinite;
  background:radial-gradient(circle at 34% 28%,#fff 0,var(--a) 34%,var(--b) 78%,#000 130%);
  box-shadow:0 0 50px var(--a),0 0 120px var(--b),inset 0 -10px 30px rgba(0,0,0,.35);transition:background 1s,box-shadow 1s}
.core svg{width:44%;fill:none;stroke:#fff;stroke-width:2.2;stroke-linecap:round;filter:drop-shadow(0 0 6px rgba(255,255,255,.9))}
body[data-phase=up] .core{animation:pop .7s cubic-bezier(.3,1.6,.5,1) forwards}
.burst{position:absolute;inset:30%;border-radius:50%;opacity:0}
body[data-phase=up] .burst{animation:burst 1s ease-out forwards;box-shadow:0 0 0 2px var(--a),0 0 60px 10px var(--a)}
h1{font-size:clamp(1.6rem,5vw,2.5rem);font-weight:750;letter-spacing:-.025em;line-height:1.15}
.grad{background:linear-gradient(90deg,var(--a),var(--b),var(--a));background-size:200% 100%;-webkit-background-clip:text;
  background-clip:text;color:transparent;animation:shimmer 3s linear infinite}
.name{color:#fff;word-break:break-word}
#msg{margin-top:12px;color:#aeb1cf;min-height:3em}
body:not([data-phase=failed]):not([data-phase=up]) #msg::after{content:"";display:inline-block;width:1.2em;text-align:left;animation:dots 1.6s steps(4) infinite}
.steps{list-style:none;padding:0;display:flex;margin:26px auto 22px;max-width:540px}
.steps li{flex:1;position:relative;padding-top:30px;font-size:.78rem;color:#6d7094;transition:color .5s}
.steps li::before{content:"";position:absolute;z-index:1;top:5px;left:50%;width:16px;height:16px;margin-left:-8px;border-radius:50%;
  background:#11122a;border:2px solid #34365c;transition:background .3s,border-color .3s}
.steps li+li::after{content:"";position:absolute;top:12px;left:calc(-50% + 10px);right:calc(50% + 10px);height:2px;
  background:#2a2c4c;transition:background .5s}
.steps li.done,.steps li.active{color:#e8e9f6}
.steps li.done::before{background:var(--a);border-color:var(--a);box-shadow:0 0 14px var(--a)}
.steps li.done::after,.steps li.active::after{background:linear-gradient(90deg,var(--b),var(--a))}
.steps li.active::before{border-color:var(--a);animation:ping 1.3s ease-out infinite}
.steps li.fail::before{background:var(--a);border-color:var(--a);animation:none}
.meta{font-size:.85rem;color:#80839f}
.meta b{font:600 1rem ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:#e8e9f6;letter-spacing:.04em}
button{margin-top:22px;font:inherit;font-weight:650;color:#fff;border:0;border-radius:999px;padding:12px 28px;cursor:pointer;
  background:linear-gradient(90deg,var(--b),var(--a));box-shadow:0 8px 30px -8px var(--a);transition:transform .2s}
button:hover{transform:translateY(-2px)}
button[hidden]{display:none}
body[data-phase=failed] footer{visibility:hidden}
footer{position:fixed;bottom:14px;left:0;right:0;text-align:center;font-size:.72rem;color:#4d5072;letter-spacing:.06em}
@keyframes spin{to{transform:rotate(1turn)}}
@keyframes wave{0%{transform:scale(1);opacity:.7}100%{transform:scale(2.5);opacity:0}}
@keyframes breathe{50%{transform:scale(1.06);filter:brightness(1.15)}}
@keyframes pop{0%{transform:scale(1)}40%{transform:scale(1.25)}100%{transform:scale(1.1);filter:brightness(1.3)}}
@keyframes burst{0%{transform:scale(1);opacity:1}100%{transform:scale(4);opacity:0}}
@keyframes shimmer{to{background-position:-200% 0}}
@keyframes ping{0%{box-shadow:0 0 0 0 var(--a)}100%{box-shadow:0 0 0 12px transparent}}
@keyframes dots{0%{content:""}25%{content:"."}50%{content:".."}75%{content:"..."}}
@property --p{syntax:"<number>";inherits:true;initial-value:0}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
</style>
</head>
<body data-phase="waking">
<canvas id="sky"></canvas>
<div class="aurora"></div>
<main>
  <div class="orb" id="orb">
    <div class="ring"></div>
    <div class="dash"></div>
    <div class="wave"></div>
    <div class="wave"></div>
    <div class="wave"></div>
    <div class="burst"></div>
    <div class="core"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5v8"/><path d="M6.6 6.8a7.6 7.6 0 1 0 10.8 0"/></svg></div>
  </div>
  <h1><span class="grad" id="verb">Waking up</span> <span class="name">%%NAME%%</span></h1>
  <p id="msg" role="status" aria-live="polite">Checking whether it is awake</p>
  <ol class="steps" id="steps">
    <li>Wake signal</li><li>Powering on</li><li>Starting services</li><li>Ready</li>
  </ol>
  <p class="meta"><b id="el">0:00</b> &nbsp;elapsed &middot; waits up to <span id="to">1:30</span></p>
  <button id="retry" hidden>Try again</button>
</main>
<footer>WOL-WAKE-PROXY &middot; keep this tab open, it continues by itself</footer>
<script type="application/json" id="st">%%STATUS%%</script>
<script>
(function(){
  var PATH = "%%STATUS_PATH%%";
  var st = JSON.parse(document.getElementById("st").textContent);
  var t0 = performance.now() - st.elapsed * 1000, done = false, last = 0;
  var reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
  var $ = function(id){ return document.getElementById(id); };
  var steps = $("steps").children, orb = $("orb");
  function fmt(s){ s = Math.max(0, Math.floor(s)); return Math.floor(s / 60) + ":" + ("0" + s % 60).slice(-2); }
  $("to").textContent = fmt(st.timeout);

  function apply(){
    var ph = st.phase, n = st.wol_sent, active, msg, verb;
    if (ph === "waking"){ active = n ? 1 : 0; verb = "Waking up";
      msg = n ? "Magic packet sent" + (n > 1 ? " (" + n + "x)" : "") + ", waiting for it to power on"
              : "Checking whether it is awake"; }
    else if (ph === "booting"){ active = 2; verb = "Starting up";
      msg = n ? "It's awake! Waiting for its services to start"
              : "Already powered on, waiting for its services to start"; }
    else if (ph === "up"){ active = 4; verb = "Ready:"; msg = "All systems go. Taking you in"; }
    else { active = last; verb = "Couldn't wake";
      msg = "No answer after " + fmt(st.timeout) + ". It may still be booting, or Wake-on-LAN may be off."; }
    if (ph !== "failed") last = active;
    document.body.dataset.phase = ph;
    $("verb").textContent = verb;
    $("msg").textContent = msg;
    steps[0].textContent = (ph === "booting" || ph === "up") && !n ? "Already on" : "Wake signal";
    for (var i = 0; i < steps.length; i++){
      steps[i].className = i < active ? "done" : i === active ? (ph === "failed" ? "fail" : "active") : "";
    }
    $("retry").hidden = ph !== "failed";
    document.title = verb + " " + st.name;
    sky.target = {waking: .06, booting: .16, up: 2.2, failed: .015}[ph];
    sky.tint();
  }

  function ready(){
    if (done) return; done = true;
    st.phase = "up"; apply();
    setTimeout(function(){ document.body.classList.add("leaving"); }, 700);
    setTimeout(function(){ location.reload(); }, 1400);
  }

  function poll(){
    if (done) return;
    fetch(PATH + "?t=" + Date.now(), {cache: "no-store"}).then(function(r){
      if (!r.headers.get("X-WOL-Proxy")) return ready();  // answered by the real server
      return r.json().then(function(s){
        st = s; t0 = performance.now() - s.elapsed * 1000; apply();
        if (s.phase === "up") return ready();
        if (s.phase !== "failed") setTimeout(poll, 1500);
      });
    }).catch(function(){ setTimeout(poll, 1500); });
  }

  $("retry").onclick = function(){ location.reload(); };

  /* warp starfield */
  var sky = (function(){
    var c = $("sky"), x = c.getContext("2d"), w, h, cx, cy, stars = [], speed = .06, rgb = "167,139,250";
    function size(){
      var d = Math.min(devicePixelRatio || 1, 2);
      w = c.width = innerWidth * d; h = c.height = innerHeight * d; cx = w / 2; cy = h / 2;
      var n = Math.min(500, Math.floor(innerWidth * innerHeight / 3000));
      while (stars.length < n) stars.push(star(Math.random()));
      stars.length = n;
    }
    function star(z){ return {x: (Math.random() * 2 - 1) * 1.2, y: (Math.random() * 2 - 1) * 1.2, z: z || 1, pz: z || 1}; }
    function tint(){
      var v = getComputedStyle(document.body).getPropertyValue("--a").trim();
      if (/^#[0-9a-f]{6}$/i.test(v)) rgb = [1, 3, 5].map(function(i){ return parseInt(v.substr(i, 2), 16); }).join(",");
    }
    function frame(){
      speed += (api.target - speed) * .04;
      x.fillStyle = "rgba(2,3,9," + (speed > .5 ? .25 : .55) + ")";
      x.fillRect(0, 0, w, h);
      var f = Math.min(w, h) * .6;
      for (var i = 0; i < stars.length; i++){
        var s = stars[i];
        s.pz = s.z; s.z -= speed * .016;
        if (s.z <= .02){ stars[i] = star(1); continue; }
        var sx = cx + s.x / s.z * f, sy = cy + s.y / s.z * f;
        var px = cx + s.x / s.pz * f, py = cy + s.y / s.pz * f;
        if (sx < 0 || sx > w || sy < 0 || sy > h){ stars[i] = star(1); continue; }
        var a = Math.min(1, (1 - s.z) * 1.3), r = (1 - s.z) * 2.2;
        x.strokeStyle = (i % 5 ? "rgba(255,255,255," : "rgba(" + rgb + ",") + a + ")";
        x.lineWidth = Math.max(.5, r);
        x.beginPath(); x.moveTo(px, py); x.lineTo(sx, sy); x.stroke();
      }
      if (!reduce) requestAnimationFrame(frame);
    }
    var api = {target: .06, tint: tint};
    addEventListener("resize", size); size(); tint(); frame();
    return api;
  })();

  (function tick(){
    var e = (performance.now() - t0) / 1000;
    if (st.phase === "failed") e = Math.min(e, st.timeout);
    if (st.phase !== "up") $("el").textContent = fmt(e);
    orb.style.setProperty("--p", st.phase === "up" ? 1 : Math.min(e / st.timeout, .97));
    if (!done || st.phase !== "up") requestAnimationFrame(tick);
  })();

  apply();
  setTimeout(poll, 1000);
})();
</script>
</body>
</html>
"""


def main(argv=None):
    pre = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    pre.add_argument("--config")
    pre.add_argument("--check-value")
    pre.add_argument("--detect-network")
    known, _ = pre.parse_known_args(argv)
    if known.detect_network is not None:
        try:
            check_setting("WOL_TARGET_HOST", known.detect_network)
            if ":" in known.detect_network:
                raise ValueError("only IPv4 targets are supported for detection")
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
        for k, v in detect_network(known.detect_network).items():
            print("%s=%s" % (k.upper(), v))
        return 0
    if known.check_value is not None:
        key, sep, value = known.check_value.partition("=")
        try:
            if not sep:
                raise ValueError("expected KEY=VALUE")
            check_setting(key, value)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
        return 0
    config = {}
    if known.config:
        try:
            config = load_config(known.config)
        except ValueError as e:
            print("wol_proxy.py: error: %s" % e, file=sys.stderr)
            return 2
    args = build_parser(config).parse_args(argv)
    if args.check:
        try:
            check_listen(args.listen_host, args.listen_port)
        except OSError as e:
            print("cannot listen on %s:%s: %s" % (args.listen_host, args.listen_port, e.strerror or e),
                  file=sys.stderr)
            return 3
        print("configuration ok")
        return 0
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    proxy = Proxy(args.listen_host, args.listen_port, args.target_host, args.target_port,
                  args.mac, args.broadcast_ip, args.wol_port, args.wake_timeout,
                  args.retry_interval, args.connect_timeout, name=args.name,
                  loading_page=args.loading_page)
    try:
        host, port = proxy.start()
    except OSError as e:
        print("cannot listen on %s:%s: %s" % (args.listen_host, args.listen_port, e),
              file=sys.stderr)
        return 1
    log.info("listening on %s:%d -> %s:%d", host, port, *proxy.target)
    if args.listen_host not in ("127.0.0.1", "::1"):
        log.warning("listening beyond loopback: any reachable device can use this proxy")
    try:
        proxy.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        proxy.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
