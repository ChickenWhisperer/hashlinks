"""Files listed in a published checksum file (SHA256SUMS and the like), linked to where it lists them.

Linux distributions, firmware makers and many projects publish one next to their downloads. Each line
gives a file's hash and its name, and the file sits in the same folder as the list."""

import re
import urllib.error
import urllib.parse
import urllib.request

from hashlinks import USER_AGENT, ImportPlugin, link_problem

MAX_LIST = 5 << 20  # a checksum list is small; refuse anything bigger

# "hex  name" or "hex *name" (sha256sum, sha1sum), and "SHA256 (name) = hex" (BSD, Fedora, FreeBSD)
GNU = re.compile(r"^([0-9a-fA-F]{64}|[0-9a-fA-F]{40}) [ *]?(.+?)\s*$")
BSD = re.compile(r"^SHA(256|1) ?\((.+)\) ?= ?([0-9a-fA-F]+)\s*$")
KINDS = {64: "sha256", 40: "sha1"}


def parse_checksums(text):
    """Yield (kind, hex, name) for each line that gives a SHA-256 or SHA-1. Signature lines are ignored."""
    for line in text.splitlines():
        line = line.strip()
        m = GNU.match(line)
        if m:
            hx, name = m.group(1), m.group(2)
        else:
            m = BSD.match(line)
            if not m:
                continue
            name, hx = m.group(2), m.group(3)
        kind = KINDS.get(len(hx))
        if kind and (m.re is GNU or kind == {"256": "sha256", "1": "sha1"}[m.group(1)]):
            yield kind, hx.lower(), name


def safe_name(name):
    """A name from the list as a path under the list's folder, or None if it would leave it."""
    name = name.strip().replace("\\", "/")
    while name.startswith("./"):
        name = name[2:]
    parts = name.split("/")
    if not name or name.startswith("/") or any(p in ("", ".", "..") for p in parts) or ":" in parts[0]:
        return None
    return name


def fetch_text(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(MAX_LIST + 1)
    if len(data) > MAX_LIST:
        raise ValueError("that's too big to be a checksum list")
    return data.decode("utf-8", errors="replace")


def head_size(url, timeout=20):
    """(size or None, gone). gone is True when the server says the file isn't there any more."""
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            n = resp.headers.get("Content-Length")
            enc = (resp.headers.get("Content-Encoding") or "identity").lower()
            return (int(n) if n and n.isdigit() and enc == "identity" else None), False
    except urllib.error.HTTPError as e:
        return None, e.code in (404, 410)
    except Exception:
        return None, False


# disk images are what projects publish torrents for, next to the file as NAME.torrent
TORRENT_NEXT_TO = (".iso", ".img", ".wsl", ".qcow2", ".img.xz", ".img.gz", ".raw.xz")


def fetch_torrent_next_to(url, timeout=30):
    """The torrent published as URL.torrent, read, or None if there isn't one."""
    from hashlinks import torrent as tt

    req = urllib.request.Request(url + ".torrent", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(tt.MAX_TORRENT + 1)
        return tt.parse_torrent(data) if len(data) <= tt.MAX_TORRENT else None
    except Exception:
        return None


def torrent_records_for(label, url, size, name, get_torrent):
    """Records for the torrent published next to a file, if it holds just that file."""
    from hashlinks import torrent as tt

    if not label.startswith("sha256:") or not name.lower().endswith(TORRENT_NEXT_TO):
        return []
    t = get_torrent(url)
    if not t or not t["single"] or (size is not None and t["total"] != size):
        return []
    if size is None and t["name"] != name.rsplit("/", 1)[-1]:
        return []
    recs = [(label, {"url": tt.magnet_for(t), "size": t["total"], "via": "checksums"})]
    recs += [
        (f"btpiece:{key}", {"url": url + ".torrent", "size": t["total"], "via": "checksums"})
        for _f, key in tt.torrent_keys(t)
    ]
    return recs


def checksum_records(list_url, limit=1000, fetch=fetch_text, head=head_size, get_torrent=fetch_torrent_next_to):
    """Yield ("sha256:hex" or "sha1:hex", link) for the files a checksum list names, skipping ones
    the server says are gone (lists often keep naming older releases that moved elsewhere). A disk
    image with a torrent published next to it also gets the torrent's magnet link."""
    if link_problem(list_url):
        raise ValueError(f"can't use {list_url}")
    base = list_url.rsplit("/", 1)[0] + "/"
    seen = set()
    for kind, hx, name in parse_checksums(fetch(list_url)):
        if len(seen) >= limit:
            return
        name = safe_name(name)
        if not name:
            continue
        url = urllib.parse.urljoin(base, urllib.parse.quote(name))
        if (kind, hx, url) in seen or link_problem(url):
            continue
        seen.add((kind, hx, url))
        size, gone = head(url)
        if gone:
            continue
        yield f"{kind}:{hx}", {"url": url, "size": size, "via": "checksums"}
        yield from torrent_records_for(f"{kind}:{hx}", url, size, name, get_torrent)


class Checksums(ImportPlugin):
    name = "checksums"
    description = "the files a published checksum list names (SHA256SUMS, sha256sums.txt, Fedora's CHECKSUM)"
    what = "the address of a checksum list"

    def records(self, what, limit):
        return checksum_records(what, limit=limit)


PLUGINS = [Checksums]
