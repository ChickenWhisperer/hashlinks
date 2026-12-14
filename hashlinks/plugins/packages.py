"""Debian and Ubuntu packages, from a repository's Packages index.

Every Debian-style repository publishes a Packages file (usually Packages.xz) for each release, part and
architecture. It names every .deb with its size and SHA-256, so importing one puts tens of thousands of
packages on the network without downloading any of them. The same files sit in /var/cache/apt/archives
on most Debian and Ubuntu computers."""

import gzip
import io
import lzma
import urllib.request

from hashlinks import USER_AGENT, ImportPlugin, link_problem

MAX_INDEX = 200 << 20  # the biggest Packages files are about 20 MB compressed and 100 MB unpacked


class _Capped(io.RawIOBase):
    """Reads at most `cap` bytes from a stream, then fails, so a huge reply can't fill the memory."""

    def __init__(self, raw, cap):
        self.raw, self.left = raw, cap

    def readable(self):
        return True

    def readinto(self, b):
        n = self.raw.readinto(b)
        self.left -= n or 0
        if self.left < 0:
            raise ValueError("that's too big to be a Packages index")
        return n


def open_index(url, timeout=60):
    """The index's lines, unpacked as they arrive."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    resp = urllib.request.urlopen(req, timeout=timeout)
    stream = io.BufferedReader(_Capped(resp, MAX_INDEX))
    path = url.split("?", 1)[0]
    if path.endswith(".xz"):
        stream = lzma.LZMAFile(stream)
    elif path.endswith(".gz"):
        stream = gzip.GzipFile(fileobj=stream)
    return io.TextIOWrapper(io.BufferedReader(_Capped(stream, MAX_INDEX * 5)), "utf-8", errors="replace")


def parse_packages(lines):
    """Yield (filename, size, sha256) for each stanza that has all three."""
    fields = {}
    for line in [*lines, ""]:
        line = line.rstrip("\n")
        if not line.strip():
            if fields.get("filename") and fields.get("sha256"):
                size = fields.get("size", "")
                yield fields["filename"], int(size) if size.isdigit() else None, fields["sha256"].lower()
            fields = {}
            continue
        if line[0] in " \t" or ":" not in line:
            continue  # a continuation line, like the rest of a description
        name, value = line.split(":", 1)
        name = name.strip().lower()
        if name in ("filename", "size", "sha256"):
            fields[name] = value.strip()


def repo_base(index_url):
    """The repository's top folder: the part of the index's address before /dists/."""
    if "/dists/" not in index_url:
        raise ValueError("give the address of a Packages file inside a repository's dists/ folder")
    return index_url.split("/dists/", 1)[0] + "/"


def package_records(index_url, limit=100_000, opener=open_index):
    if link_problem(index_url):
        raise ValueError(f"can't use {index_url}")
    base = repo_base(index_url)
    n = 0
    for filename, size, hx in parse_packages(opener(index_url)):
        if n >= limit:
            return
        parts = filename.split("/")
        if len(hx) != 64 or any(c not in "0123456789abcdef" for c in hx):
            continue
        if filename.startswith("/") or any(p in ("", ".", "..") for p in parts) or ":" in parts[0]:
            continue
        url = base + filename
        if link_problem(url):
            continue
        n += 1
        yield f"sha256:{hx}", {"url": url, "size": size, "via": "packages"}


class Packages(ImportPlugin):
    name = "packages"
    description = "Debian and Ubuntu packages listed in a repository's Packages index"
    what = "the address of a Packages, Packages.gz or Packages.xz file"

    def records(self, what, limit):
        return package_records(what, limit=limit)


PLUGINS = [Packages]
