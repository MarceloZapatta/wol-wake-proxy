#!/usr/bin/env python3
"""Build the single-file Termux installer from its parts.

    python3 build_installer.py          # write wol-wake-proxy-termux-installer.sh
    python3 build_installer.py --check  # exit 1 if the committed file is stale
"""

import os
import stat
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
OUTPUT = os.path.join(ROOT, "wol-wake-proxy-termux-installer.sh")
PARTS = {
    "@@PROXY_PY@@": ("wol_proxy.py", "WOL_PROXY_PY_EOF"),
    "@@CTL_SH@@": (os.path.join("installer", "wol-proxy-ctl.sh"), "WOL_CTL_SH_EOF"),
}


def build():
    with open(os.path.join(ROOT, "installer", "template.sh"), encoding="utf-8") as f:
        text = f.read()
    for placeholder, (path, delimiter) in PARTS.items():
        with open(os.path.join(ROOT, path), encoding="utf-8") as f:
            body = f.read()
        if not body.endswith("\n"):
            body += "\n"
        if delimiter in body:
            raise SystemExit("%s contains the heredoc delimiter %s" % (path, delimiter))
        if text.count(placeholder + "\n") != 1:
            raise SystemExit("template must contain %s exactly once" % placeholder)
        text = text.replace(placeholder + "\n", body)
    return text


def main():
    text = build()
    if "--check" in sys.argv[1:]:
        try:
            with open(OUTPUT, encoding="utf-8") as f:
                current = f.read()
        except OSError:
            current = None
        if current != text:
            print("%s is stale; run python3 build_installer.py" % OUTPUT, file=sys.stderr)
            return 1
        return 0
    with open(OUTPUT, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(OUTPUT, os.stat(OUTPUT).st_mode | stat.S_IXUSR)
    print("wrote", OUTPUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
