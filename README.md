# wol-wake-proxy

A TCP proxy in Python (standard library only) that **wakes a sleeping server**.
When a client connects, the proxy tries to reach the server; if it does not
answer, it sends a Wake-on-LAN (WOL) packet, retries for a limited time
(default 90 s) and then forwards bytes in both directions. It works with any TCP
protocol (HTTP, SSH...), does not alter the data and never logs payloads or
domain names. Requires Python 3.8+.

You can run **several proxies** side by side (one per server/port). Each proxy
has its own config file that **extends a shared default config file**.

> **Security:** the proxy **does not authenticate clients**. Use it only on a
> trusted local network and never forward router ports to it (internet).

## Configuration layout

```
~/.wol-wake-proxy/
  default.conf          # shared defaults (broadcast, listen IP, WOL port, timeouts)
  proxies/
    jellyfin.conf       # one file per proxy; extends ../default.conf
    ssh-box.conf
```

Files are plain `KEY=VALUE` text (mode 600). They are **never executed as
shell**: only the known keys below are read, and invalid lines, `$(...)`,
unknown keys and duplicates are rejected. Comments go on their own lines
starting with `#`.

`default.conf`:

```
WOL_BROADCAST_IP=192.168.15.255    # broadcast address of your network
WOL_LISTEN_HOST=192.168.15.11      # this device's IP, where proxies listen
WOL_PORT=9                         # WOL UDP port
WOL_WAKE_TIMEOUT=90                # seconds to wait for the server to wake
# optional: WOL_RETRY_INTERVAL=2  WOL_CONNECT_TIMEOUT=2
```

`proxies/jellyfin.conf`:

```
WOL_EXTENDS=../default.conf        # base file, relative to this file
WOL_NAME=jellyfin                  # name shown on the loading page (optional)
WOL_TARGET_HOST=192.168.15.16      # server IP
WOL_TARGET_PORT=8096               # server TCP port
WOL_MAC=00:f1:f3:f9:1c:2e          # server MAC
WOL_LISTEN_PORT=8096               # listen port (fixed, not 0); must differ per proxy
# any key from default.conf may be repeated here to override it, e.g.:
# WOL_WAKE_TIMEOUT=120
```

(The trailing `# ...` notes above are for reading only; in a real file put
comments on their own lines.)

Rules: a proxy file takes every setting from its `WOL_EXTENDS` base and
overrides the ones it sets itself. Bases may chain (up to 8 levels); cycles and
missing files are errors. Each proxy needs its own `WOL_LISTEN_PORT` on a given
`WOL_LISTEN_HOST`.

## Install directly on the phone (Termux)

No PC or Git clone is needed. The installer contains the program and control
script; it configures and installs them on the device.

The GitHub repository is **private**, so downloading it requires a GitHub
personal access token with read-only **Contents** access to
`MarceloZapatta/wol-wake-proxy`. Create a fine-grained token in
[GitHub settings](https://github.com/settings/personal-access-tokens), selecting
this repository and granting **Contents: Read-only**. Keep the token secret.

In Termux, install curl if needed, then download and run the installer:

```bash
pkg install curl
read -rs -p "GitHub token: " GITHUB_TOKEN; echo
if printf 'header = "Authorization: Bearer %s"\n' "$GITHUB_TOKEN" |
  curl --fail --silent --show-error --location --config - \
    -H "Accept: application/vnd.github.raw+json" \
    -o wol-wake-proxy-termux-installer.sh \
    "https://api.github.com/repos/MarceloZapatta/wol-wake-proxy/contents/wol-wake-proxy-termux-installer.sh?ref=master"; then
  unset GITHUB_TOKEN
  echo "Download complete."
else
  unset GITHUB_TOKEN
  echo "Download failed; check the token and repository access." >&2
fi
```

The token is entered without echo and is not saved in shell history. After a
successful download, optionally inspect the saved file, then run:

```sh
sh wol-wake-proxy-termux-installer.sh
```

Saving the file lets the installer read your answers interactively. Run the
download again to obtain the latest installer from `master`.

The installer:

1. installs Python with `pkg install python` if missing (errors are shown);
2. asks for the configuration and validates each answer (invalid = asked again);
3. writes everything under `~/.wol-wake-proxy/` (private permissions) and
   **touches nothing outside it** (except the opt-in boot script);
4. asks (default **no**) whether to start at boot and whether to start now.

Questions, in order: proxy name, server IP, server port, server MAC; then it
shows what it **detected** and asks for broadcast, listen IP and listen port.
On a first install it creates `default.conf` plus `proxies/<name>.conf`.

### Adding more proxies

Run the installer again and choose **[a]dd**. It asks only for the
new proxy's name, target and listen port, keeps `default.conf` untouched, and
writes `proxies/<name>.conf` extending it. Broadcast and listen IP are written
into the proxy file only if they differ from the defaults. You can also just
copy a file in `proxies/` by hand and edit it.

Other choices when a config exists: **[k]eep** (only refresh the
program), **[r]econfigure** (replace everything; the old `default.conf` and
`proxies/` are backed up to `config.bak.DATE/`), **[c]ancel**. If
`~/.wol-wake-proxy` exists with files that are not from this installer, it
aborts without changing anything (use `WOL_PROXY_HOME=/other/path sh ...`).

### Detected values (listen IP and broadcast)

- **Listen IP**: the IPv4 address the phone uses to reach the server (its own
  Wi-Fi IP, e.g. `192.168.15.11`). Never `127.0.0.1` or `0.0.0.0` by default.
- **Broadcast**: computed from the interface's **real netmask** (`/24`, `/22`...,
  never assumed `/24`).
- Values appear as `[detected: ...]`; Enter accepts, or type another one.
- If detection fails or is ambiguous (several interfaces with the same IP,
  unreadable mask, server outside your network), the installer **warns and
  leaves it blank**: you type the value.
- Listening on `0.0.0.0` (all interfaces) requires explicit confirmation.
- The listen port is tested: if it is already in use on the phone the installer
  refuses and asks for another (`ss -ltn` or `netstat -ltn` lists busy ports).

## Usage

```sh
~/.wol-wake-proxy/wol-proxy start [name]     # background; no name = all proxies
~/.wol-wake-proxy/wol-proxy status [name]
~/.wol-wake-proxy/wol-proxy stop [name]
~/.wol-wake-proxy/wol-proxy restart [name]   # after editing a config
~/.wol-wake-proxy/wol-proxy logs [name] [lines]   # last 50 lines by default
~/.wol-wake-proxy/wol-proxy run [name]       # foreground (Ctrl+C to stop)
~/.wol-wake-proxy/wol-proxy list             # configured proxies
~/.wol-wake-proxy/wol-proxy config [name]    # path of a proxy's config file
```

`logs`, `run` and `config` need a name when more than one proxy exists. PID
files live in `run/<name>.pid` and logs in `logs/<name>.log`.

Point the client at `PHONE_IP:LISTEN_PORT` (e.g. `192.168.15.11:8096`). Startup
errors (busy port, IP not on this device, invalid config) are printed and
written to the proxy's log. When starting all proxies, one failing does not stop
the others; the exit code is non-zero if any failed.

### If the process dies or the phone reboots

- There is no supervisor: a process that exits does **not** come back (run `start`).
- Without the boot script, after a reboot (or Android killing Termux) the
  proxies stay down until you start them again.
- Android may kill Termux in the background; `termux-wake-lock` helps but costs battery.

### Optional autostart (Termux:Boot)

Answer **y** (yes) to the installer question. It creates **only**
`~/.termux/boot/wol-wake-proxy-boot` (never overwriting `start-sshd` or any
other script; if a file with that name exists and is not its own, it warns and
leaves it alone). It requires the Termux:Boot app installed and opened once. The
boot script runs `wol-proxy start` (all proxies), uses `termux-wake-lock` if
available and logs to `~/.wol-wake-proxy/wol-proxy-boot.log`. **Real reboot
behavior was not tested here** (only script generation, with a simulated
Termux). To remove: `rm ~/.termux/boot/wol-wake-proxy-boot`.

### If an IP changes

- **Phone IP** (DHCP): proxies stop starting (`cannot listen ...`). Re-run the
  installer and reconfigure (the detected IP is offered) or edit
  `WOL_LISTEN_HOST` in `default.conf` (all proxies follow). Best: reserve the
  phone's and server's IPs in the router.
- **Server IP or different network**: update `WOL_TARGET_HOST` in that proxy's
  file and `WOL_BROADCAST_IP` in `default.conf`. The installer does not change
  the router or the server.
- Clients using the old proxy IP must be updated.

## Direct use in Python (PC)

```sh
python3 wol_proxy.py \
  --target-host 192.168.15.16 --target-port 8096 \
  --mac 00:f1:f3:f9:1c:2e --broadcast-ip 192.168.15.255 \
  --listen-host 192.168.15.14 --listen-port 8096
# or: python3 wol_proxy.py --config proxies/jellyfin.conf   (command-line options win)
# validate without starting: add --check
```

| Option | Default | Meaning |
|---|---|---|
| `--listen-host` | `127.0.0.1` | Listen address (loopback; the **installer** uses the detected IP) |
| `--listen-port` | `0` | Listen port; `0` picks a free one and prints it |
| `--target-host` / `--target-port` | required | Target server |
| `--mac` | required | Target MAC (`aa:bb:cc:dd:ee:ff`, `-` separated or bare) |
| `--broadcast-ip` | `255.255.255.255` | WOL broadcast (the subnet's is usually more reliable) |
| `--wol-port` | `9` | WOL UDP port |
| `--wake-timeout` | `90` | Seconds to wait for the target to wake |
| `--retry-interval` | `2` | Seconds between retries and WOL resends |
| `--connect-timeout` | `2` | Timeout of each connection attempt |
| `--name NAME` | `host:port` | Name shown on the loading page (`WOL_NAME`) |
| `--loading-page on\|off` | `on` | Browser loading page while waking (`WOL_LOADING_PAGE`) |
| `--config FILE` / `--check` | — | Read a config file (following `WOL_EXTENDS`) / only validate and test the listen port |

The first attempt is the client's real connection (no extra probe). Invalid
input is rejected at startup.

**Avoiding needless WOL packets:** if that connection fails, the proxy checks
whether the host is already on before sending WOL. A *refused* connection or an
answered `ping` (one ICMP echo, shared by all clients for one retry interval)
means the server is up and its service is still booting, so the proxy just keeps
retrying the connection (up to `--wake-timeout`) without sending WOL. WOL is
only sent while the host neither refuses connections nor answers ping. This uses
the system `ping` command; if it is missing, or the server blocks ICMP, only the
refused-connection check applies and a silent (timed-out) host is treated as off.

**Loading page:** when the target is down and a **browser** asks for a page
(an HTTP `GET` whose `Accept` header contains `text/html`), the proxy answers
right away with an animated page and wakes the server in the background, instead
of making the tab hang. The page shows the progress (wake signal, powering on,
starting services, ready), polls `/__wol_proxy__/status` (JSON: `phase`,
`elapsed`, `timeout`, `wol_sent`, `name`), and reloads into the real site as
soon as the server answers. If the wake times out it shows a "Try again" button.
Anything else (apps, APIs, `curl` without `text/html`, TLS/HTTPS, non-HTTP
protocols) is not affected and still waits and gets forwarded as before. Those
clients may wait up to 1 s more while the proxy checks the request. The page is
plain HTTP. It cannot appear for HTTPS targets because the proxy does not
terminate TLS. Disable it with `WOL_LOADING_PAGE=off`.

## Tests (nothing touches the local network)

```sh
python3 -m unittest discover -s tests -v
```

They use only localhost/ephemeral ports; WOL is simulated or sent to a local UDP
socket. The installer tests run `sh wol-wake-proxy-termux-installer.sh` in a
temporary directory with a fake `pkg` and a local target server. A test fails if
the installer is out of date relative to `wol_proxy.py`: after changing code,
run `python3 build_installer.py`.

Layout: `wol_proxy.py` (proxy), `installer/template.sh` and
`installer/wol-proxy-ctl.sh` (installer parts), `build_installer.py` (assembles
the single file), `wol-wake-proxy-termux-installer.sh` (generated).

## Caveats

- WOL must be enabled and supported on the server (BIOS/OS/NIC); the broadcast
  only reaches the same L2 network. The proxy cannot tell whether the packet worked.
- A failed TCP connection does not prove the server is off (wrong port, firewall,
  stopped service); a WOL sent to a running server is harmless.
- Booting may take longer than the client/app timeout: the first request may
  fail and the next one succeed. After the wait time, the connection is closed.
- Plex/Jellyfin clients do **not necessarily** honor a custom address; automatic
  discovery (GDM, plex.tv, advertised addresses) may bypass the proxy. Set the
  proxy address manually in the client.
- The installer has not been run on a real Termux: it was tested with `sh`
  (dash) in a simulated environment. On the first run on the phone, read the messages.
- Nothing persists across reboots without the optional boot script; no service is installed.
