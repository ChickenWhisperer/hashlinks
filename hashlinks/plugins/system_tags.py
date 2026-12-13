"""The download address the operating system saved on the file itself."""

import os
import plistlib
import subprocess
import sys

from hashlinks import ScanPlugin


def origin_urls(path):
    urls = []
    if hasattr(os, "getxattr"):  # Linux: Chrome-based browsers, wget --xattr and curl --xattr set this
        try:
            urls.append(os.getxattr(path, "user.xdg.origin.url").decode("utf-8", "replace"))
        except OSError:
            pass
    if sys.platform == "darwin":  # macOS "Where from"
        try:
            out = subprocess.run(
                ["xattr", "-px", "com.apple.metadata:kMDItemWhereFroms", path],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if out.returncode == 0:
                data = plistlib.loads(bytes.fromhex("".join(out.stdout.split())))
                urls.extend(u for u in data if isinstance(u, str))
        except Exception:
            pass
    if os.name == "nt":  # Windows "Mark of the Web"
        try:
            with open(path + ":Zone.Identifier", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("HostUrl="):
                        urls.append(line.split("=", 1)[1].strip())
        except OSError:
            pass
    return [u for u in dict.fromkeys(urls) if u and u != "about:internet"]


class SystemTags(ScanPlugin):
    name = "system-tags"
    description = (
        "the address saved on the file itself (set on Linux by Chrome-based browsers and wget/curl --xattr, "
        'macOS "Where from", Windows Mark of the Web)'
    )

    def urls_for(self, path):
        return origin_urls(path)


PLUGINS = [SystemTags]
