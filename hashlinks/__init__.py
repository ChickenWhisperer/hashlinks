#!/usr/bin/env python3
"""hashlinks: a shared hash table of where files can be downloaded.

Every copy of hashlinks joins one network. Each record says "the file with
this hash can be downloaded at these links". Nobody runs a server and nobody
hosts a list: records live on the few nodes whose ids are closest to the
file's hash (Kademlia), and they fade 30 days after the last time someone
announced them.

The network only ever suggests links. Before hashlinks calls a file safe to
delete, your own computer downloads the copies and confirms they match.

Only small messages (hashes and links) cross the network. With --tor those
messages go through Tor; downloading a link to check it always goes direct.

Standard library only. Python 3.10+.
"""

import argparse
import asyncio
import concurrent.futures
import glob
import hashlib
import html.parser
import importlib
import importlib.metadata
import importlib.resources
import importlib.util
import ipaddress
import json
import os
import random
import re
import secrets
import shlex
import shutil
import stat
import sqlite3
import struct
import sys
import tempfile
import textwrap
import time
import types
import urllib.error
import urllib.parse
import urllib.request

VERSION = "0.5.1"

K = 20  # nodes that hold each record, and bucket size
ALPHA = 3  # parallel queries during a lookup
ID_BITS = 256
TTL = 30 * 24 * 3600  # a link fades this long after its last announce
REPUBLISH_EVERY = 24 * 3600  # how often a node re-announces its own links
IMPORTED_REFRESH = 15 * 24 * 3600  # imported links are announced again only this long after the last time
REPLICATE_EVERY = 3600  # how often a node copies what it holds to the closest nodes
DROP_AFTER_FAILS = 3  # requests to a node that fail in a row before it's dropped from the routing table
IMPORT_GIVE_UP = 10
IMPORT_RETRY_WAIT = 10  # seconds  # files in a row that no node took before an import stops and says so
REPLICATE_KEY_AFTER = 12 * 3600  # a hash stored or copied more recently than this isn't copied again
VOLUNTEER_EVERY = 600  # how often a node with a check budget checks one link
RECHECK_AFTER = 7 * 24 * 3600
MAX_LINKS_PER_HASH = 64
MAX_URL_LEN = 2048
MAX_MSG = 64 * 1024  # every message is small; nothing large crosses the network
MAX_KEYS = 20_000_000  # about 6 GB of disk at roughly 300 bytes a record
STORES_PER_MINUTE = 1000  # per sending address; each store is under 64 KB, so this is still light
RATE_WINDOW = 60  # seconds the store limit counts over
STORE_PACE = 180  # stores a minute sent to a node that hasn't said its limit (older nodes took 200)
BUSY = "too many stores, slow down"
DEFAULT_PORT = 4747
HASH_KINDS = {"sha256": 64, "sha1": 40}  # hashes of a whole file
# keys that point at places to look rather than at a file: "btpiece" maps a torrent file's first piece to
# the .torrent that lists it (see torrent.py); its links are .torrent files, not the file itself
INDEX_KINDS = {"btpiece": 64}
LINK_SCHEMES = {"http", "https", "magnet", "ipfs", "ed2k"}
SECRET_PARAMS = {
    "token",
    "access_token",
    "auth",
    "key",
    "sig",
    "signature",
    "expires",
    "x-amz-signature",
    "x-amz-credential",
    "x-goog-signature",
    "se",
    "sp",
    "sv",
    "session",
    "sid",
    "code",
}
ARCHIVE_SITES = {"archive.org", "wikimedia.org", "softwareheritage.org"}
# Suffixes under which each name belongs to someone different, so "site" means one more label.
# A short list of common ones; not the full Public Suffix List.
SHARED_SUFFIXES = {
    "co.uk",
    "org.uk",
    "ac.uk",
    "gov.uk",
    "com.au",
    "net.au",
    "org.au",
    "edu.au",
    "co.nz",
    "co.jp",
    "ne.jp",
    "or.jp",
    "com.br",
    "co.in",
    "com.cn",
    "com.mx",
    "co.za",
    "com.tr",
    "com.tw",
    "co.kr",
    "github.io",
    "gitlab.io",
    "pages.dev",
    "netlify.app",
    "vercel.app",
    "blogspot.com",
    "s3.amazonaws.com",
    "neocities.org",
}
# Some sites, Wikimedia's among them, slow down or refuse clients that don't say where they're from.
USER_AGENT = f"hashlinks/{VERSION} (+https://github.com/ChickenWhisperer/hashlinks)"


# ---------------------------------------------------------------- hashes and keys


def file_hashes(path, bufsize=1 << 20):
    """SHA-256 and SHA-1 of a file in one pass, plus its size."""
    a, b, n = hashlib.sha256(), hashlib.sha1(), 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(bufsize)
            if not chunk:
                break
            a.update(chunk)
            b.update(chunk)
            n += len(chunk)
    return {"sha256": a.hexdigest(), "sha1": b.hexdigest()}, n


def is_hex(s, n):
    return isinstance(s, str) and len(s) == n and all(c in "0123456789abcdef" for c in s)


def is_key(s):
    return is_hex(s, 64)


def parse_hash(s):
    """'sha1:ab..' / 'sha256:cd..' / bare hex -> (kind, hex), or None."""
    if not isinstance(s, str):
        return None
    s = s.strip().lower()
    if ":" in s:
        kind, _, hx = s.partition(":")
    else:
        hx = s
        kind = {64: "sha256", 40: "sha1"}.get(len(s))
    kinds = HASH_KINDS | INDEX_KINDS
    if kind in kinds and is_hex(hx, kinds[kind]):
        return kind, hx
    return None


def dht_key(kind, hx):
    """Where a hash lives in the table. SHA-256 is used as is; other kinds are mapped into the same space."""
    if kind == "sha256":
        return hx
    return hashlib.sha256(f"{kind}:{hx}".encode()).hexdigest()


def distance(a_hex, b_hex):
    return int(a_hex, 16) ^ int(b_hex, 16)


def bucket_index(own, other):
    d = distance(own, other)
    return d.bit_length() - 1 if d else -1


# ---------------------------------------------------------------- links


def _host_is_private(host):
    if not host:
        return True
    h = host.strip("[]").lower()
    if h == "localhost" or h.endswith(".localhost") or h.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast


def link_problem(url, allow_private=False):
    """Return why a link can't go in the shared table, or None if it can."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LEN:
        return "too long or empty"
    if any(ord(c) < 33 for c in url):
        return "contains spaces or control characters"
    p = urllib.parse.urlsplit(url)
    scheme = p.scheme.lower()
    if scheme not in LINK_SCHEMES:
        return "unsupported kind of link"
    if scheme in ("http", "https"):
        if p.username or p.password:
            return "contains a user name or password"
        if not allow_private and _host_is_private(p.hostname):
            return "points at a private address"
        for name, _ in urllib.parse.parse_qsl(p.query, keep_blank_values=True):
            n = name.lower()
            if n in SECRET_PARAMS or n.startswith("x-amz-") or n.startswith("x-goog-"):
                return "looks like a private link (it carries an access code)"
    return None


def is_onion(url):
    return (urllib.parse.urlsplit(url).hostname or "").endswith(".onion")


def downloadable(url):
    return urllib.parse.urlsplit(url).scheme.lower() in ("http", "https") and not is_onion(url)


def site_of(url):
    p = urllib.parse.urlsplit(url)
    if p.scheme in ("http", "https"):
        host = (p.hostname or "").lower()
        try:
            ipaddress.ip_address(host)
            return host  # an address is its own site
        except ValueError:
            pass
        parts = host.split(".")
        for n in (3, 2):  # longest shared suffix first
            if len(parts) > n and ".".join(parts[-n:]) in SHARED_SUFFIXES:
                return ".".join(parts[-(n + 1) :])
        return ".".join(parts[-2:]) if len(parts) >= 2 else host
    return p.scheme


def is_archive(url):
    return site_of(url) in ARCHIVE_SITES


# ---------------------------------------------------------------- checking links


class CheckResult:
    """ok: the download matches. checked: it was actually downloaded.
    gone: the link definitely no longer serves this file (wrong content, size, or 404/410)."""

    def __init__(self, ok, reason, checked=True, gone=False, nbytes=0, stamps=None):
        self.ok, self.reason, self.checked, self.gone, self.nbytes = ok, reason, checked, gone, nbytes
        self.stamps = stamps  # the server's ETag and Last-Modified for what it sent

    def __repr__(self):
        return f"CheckResult({self.ok}, {self.reason!r}, checked={self.checked}, gone={self.gone})"


def still_there(url, size, timeout=30):
    """(gone, reason): a light check that a site still serves a file of this size, without downloading it."""
    url, member = split_member(url)
    if member is not None:
        size = None  # the archive's size isn't the file's
    if urllib.parse.urlsplit(url).scheme.lower() not in ("http", "https") or is_onion(url):
        return False, "can't check this kind of link"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Range": "bytes=0-0"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            total = None
            rng = resp.headers.get("Content-Range") or ""
            if rng.startswith("bytes ") and "/" in rng and rng.rsplit("/", 1)[1].isdigit():
                total = int(rng.rsplit("/", 1)[1])
            elif resp.status == 200 and (resp.headers.get("Content-Length") or "").isdigit():
                total = int(resp.headers["Content-Length"])
            if total is not None and size is not None and total != size:
                return True, f"size differs ({total} bytes, expected {size})"
            return False, "still there"
    except urllib.error.HTTPError as e:
        return e.code in (404, 410), f"HTTP {e.code}"
    except Exception as e:
        return False, f"couldn't reach it: {e}"


WEB_PAGE = "it leads to a web page, not the file; give the address the page's download button uses"


def server_stamps(headers):
    """What a server says identifies this version of a file: its ETag and Last-Modified."""
    etag = headers.get("ETag") or ""
    if etag.startswith("W/"):
        etag = ""  # a weak ETag doesn't promise identical bytes
    return {"etag": etag, "modified": headers.get("Last-Modified") or ""}


def check_link(url, want, want_size=None, max_bytes=1 << 30, timeout=30, sink=None, local=None):
    """Download a link directly (never through Tor) and compare it with the wanted hashes.

    want is {"sha256": hex, "sha1": hex}; every hash given must match.
    Links that can't be checked by downloading (.onion, magnet, ipfs, ed2k)
    are not downloaded and come back unchecked. With `local`, the path of your
    own copy, the download stops at the first byte that differs from it.
    """
    if isinstance(want, str):
        want = {"sha256": want}
    want = {k: v for k, v in want.items() if k in HASH_KINDS and v}
    if not want:
        return CheckResult(False, "no hash to compare", checked=False)
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme not in ("http", "https"):
        return CheckResult(False, "can't check this kind of link by downloading", checked=False)
    if is_onion(url):
        return CheckResult(False, "onion links are never downloaded, so they stay unchecked", checked=False)
    base, member = split_member(url)
    if member is not None:
        return check_member(base, member, want, want_size, max_bytes, timeout, sink)
    if want_size is not None and want_size > max_bytes:
        return CheckResult(False, "file is larger than the download limit", checked=False)
    # An empty ProxyHandler keeps downloads direct even if a proxy is set in the environment.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    hs = {k: hashlib.new(k) for k in want}
    got = 0
    page = False
    mine = None
    try:
        if local is not None:
            mine = open(local, "rb")  # noqa: SIM115 (closed in finally)
        with opener.open(req, timeout=timeout) as resp:
            stamps = server_stamps(resp.headers)
            page = (resp.headers.get_content_type() or "") in ("text/html", "application/xhtml+xml")
            if page and str(local or "").lower().endswith((".html", ".htm")):
                page = False  # the file is itself a web page, so a different one just differs
            length = resp.headers.get("Content-Length")
            enc = (resp.headers.get("Content-Encoding") or "identity").lower()
            if length is not None and want_size is not None and enc == "identity":
                if int(length) != want_size and page:
                    return CheckResult(False, WEB_PAGE, gone=True)
                if int(length) != want_size:
                    return CheckResult(False, f"size differs ({length} bytes, expected {want_size})", gone=True)
            limit = min(max_bytes, want_size) if want_size is not None else max_bytes
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                got += len(chunk)
                if got > limit:
                    if want_size is not None and got > want_size:
                        return CheckResult(False, "download is bigger than the file", gone=True, nbytes=got)
                    return CheckResult(False, "file is larger than the download limit", checked=False, nbytes=got)
                if mine is not None and mine.read(len(chunk)) != chunk:
                    return CheckResult(False, WEB_PAGE if page else "content differs", gone=True, nbytes=got)
                for h in hs.values():
                    h.update(chunk)
                if sink is not None:
                    sink.write(chunk)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429):
            return CheckResult(
                False,
                f"the site wouldn't send it to hashlinks (HTTP {e.code}); some sites only let browsers download",
                checked=False,
                nbytes=got,
            )
        return CheckResult(False, f"download failed: HTTP {e.code}", gone=e.code in (404, 410), nbytes=got)
    except OSError as e:  # network errors, timeouts, an unreadable local copy
        return CheckResult(False, f"download failed: {e}", nbytes=got)
    except Exception as e:  # anything else urllib raises
        return CheckResult(False, f"download failed: {e}", nbytes=got)
    finally:
        if mine is not None:
            mine.close()
    for kind, h in hs.items():
        if h.hexdigest() != want[kind]:
            return CheckResult(False, WEB_PAGE if page else "content differs", gone=True, nbytes=got)
    return CheckResult(True, "matches", nbytes=got, stamps=stamps)


SPOT_MIN = 4 << 20  # smaller files are downloaded whole; a spot check would save little
SPOT_PIECE = 64 << 10
SPOT_PIECES = 4


def spot_check(url, local, size, stamps, timeout=30, pieces=SPOT_PIECES, piece=SPOT_PIECE):
    """Recheck a link you once downloaded in full, by comparing a few pieces with your copy.

    It asks for the first and last piece and a couple at random, and needs the
    server to say the file is the same version as when it was fully checked
    (same ETag or Last-Modified, same size). Returns a CheckResult, or None
    when a spot check can't tell and the file should be downloaded whole."""
    if not stamps or not (stamps.get("etag") or stamps.get("modified")) or size < SPOT_MIN:
        return None
    if not downloadable(url) or split_member(url)[1]:
        return None
    starts = {0, size - piece} | {secrets.randbelow(size - piece) for _ in range(max(0, pieces - 2))}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    got = 0
    try:
        with open(local, "rb") as mine:
            for start in sorted(starts):
                end = start + piece - 1
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Range": f"bytes={start}-{end}"})
                with opener.open(req, timeout=timeout) as resp:
                    rng = resp.headers.get("Content-Range") or ""
                    if resp.status != 206 or rng != f"bytes {start}-{end}/{size}":
                        return None  # no ranges, or a different size: download it whole
                    now = server_stamps(resp.headers)
                    if any(stamps.get(k) and now[k] != stamps[k] for k in ("etag", "modified")):
                        return None  # a new version, or a different server behind the name
                    data = resp.read(piece + 1)
                    got += len(data)
                    mine.seek(start)
                    if data != mine.read(piece):
                        return CheckResult(False, "content differs", gone=True, nbytes=got)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return CheckResult(False, f"download failed: HTTP {e.code}", gone=True, nbytes=got)
        return None
    except Exception:
        return None
    return CheckResult(True, "matches (spot-checked)", nbytes=got, stamps=stamps)


# ---------------------------------------------------------------- files inside archives
#
# A file that came out of a .zip or .tar can be found again inside that archive. Its link is the
# archive's own address with the file's place in it after "#inside=", which servers never see:
# downloading the link gets the archive, and the file is read out of it.

INSIDE = "inside="
PACKED_ENDINGS = (".zip", ".tar", ".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tbz2")
MAX_MEMBERS = 5000  # files read out of one archive
MAX_UNPACKED = 4 << 30  # bytes read out of one archive, so a small archive can't make us read forever


def split_member(url):
    """(the archive's address, the file's place in it), or (url, None) for an ordinary link."""
    base, sep, frag = url.partition("#")
    if sep and frag.startswith(INSIDE) and downloadable(base):
        return base, urllib.parse.unquote(frag[len(INSIDE) :])
    return url, None


def member_url(url, name):
    return f"{url.partition('#')[0]}#{INSIDE}{urllib.parse.quote(name, safe='/')}"


def show_link(url):
    base, member = split_member(url)
    return f"{member} inside {base}" if member else url


def is_packed(path):
    return path.lower().endswith(PACKED_ENDINGS)


def archive_members(f):
    """(name, size, open) for each file in a zip or tar archive read from the open file f.

    Made for archives anyone could have made to cause trouble: a zip that lists more than
    MAX_MEMBERS files is refused before its list is read, and a tar is read no further than
    MAX_MEMBERS entries or MAX_UNPACKED bytes, since passing over a file in a .tar.gz means
    unpacking it. Whoever reads a file stops at its listed size (see hash_members, check_member)."""
    import tarfile
    import zipfile

    f.seek(0)
    if zipfile.is_zipfile(f):
        end = zipfile._EndRecData(f)  # the archive's own count of its files, read before the list
        if end and end[zipfile._ECD_ENTRIES_TOTAL] > MAX_MEMBERS:
            raise ValueError(f"it lists more than {MAX_MEMBERS} files")
        f.seek(0)
        z = zipfile.ZipFile(f)
        for info in z.infolist():
            if not info.is_dir():
                yield info.filename, info.file_size, lambda i=info: z.open(i)
        return
    f.seek(0)
    try:
        t = tarfile.open(fileobj=f)
    except tarfile.TarError:
        return
    seen = passed = 0
    while seen < MAX_MEMBERS and passed <= MAX_UNPACKED:
        m = t.next()
        if m is None:
            return
        seen += 1
        passed += m.size
        if m.isfile() and passed <= MAX_UNPACKED:
            yield m.name, m.size, lambda m=m: t.extractfile(m)


def hash_members(path):
    """{name: (hashes, size)} for the files in the archive at path."""
    out, total = {}, 0
    with open(path, "rb") as f:
        for name, size, opener in archive_members(f):
            if total + size > MAX_UNPACKED:
                break
            if not size:
                continue
            a, b, n = hashlib.sha256(), hashlib.sha1(), 0
            try:
                with opener() as src:
                    while n <= size:
                        chunk = src.read(1 << 20)
                        if not chunk:
                            break
                        a.update(chunk)
                        b.update(chunk)
                        n += len(chunk)
            except Exception:  # a damaged file in the archive: leave it out
                continue
            total += n
            if n == size:
                out[name] = ({"sha256": a.hexdigest(), "sha1": b.hexdigest()}, size)
    return out


def check_member(url, member, want, want_size, max_bytes, timeout, sink):
    """check_link for a file inside an archive: download the archive, then compare the file in it."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    got = 0
    with tempfile.TemporaryFile() as tmp:
        try:
            with opener.open(req, timeout=timeout) as resp:
                stamps = server_stamps(resp.headers)
                while True:
                    chunk = resp.read(1 << 16)
                    if not chunk:
                        break
                    got += len(chunk)
                    if got > max_bytes:
                        return CheckResult(
                            False, "the archive is larger than the download limit", checked=False, nbytes=got
                        )
                    tmp.write(chunk)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 429):
                return CheckResult(
                    False, f"the site wouldn't send it to hashlinks (HTTP {e.code})", checked=False, nbytes=got
                )
            return CheckResult(False, f"download failed: HTTP {e.code}", gone=e.code in (404, 410), nbytes=got)
        except Exception as e:
            return CheckResult(False, f"download failed: {e}", nbytes=got)
        hs = {k: hashlib.new(k) for k in want}
        try:
            entry = next((m for m in archive_members(tmp) if m[0] == member), None)
            if entry is None:
                return CheckResult(False, "the archive no longer has that file", gone=True, nbytes=got)
            if want_size is not None and entry[1] != want_size:
                return CheckResult(False, "the file in the archive has a different size", gone=True, nbytes=got)
            n, limit = 0, entry[1] if want_size is None else want_size
            with entry[2]() as src:
                while True:
                    chunk = src.read(1 << 16)
                    if not chunk:
                        break
                    n += len(chunk)
                    if n > limit:
                        return CheckResult(False, "content differs", gone=True, nbytes=got)
                    for h in hs.values():
                        h.update(chunk)
                    if sink is not None:
                        sink.write(chunk)
        except Exception as e:
            return CheckResult(False, f"couldn't read the archive: {e}", nbytes=got)
    for kind, h in hs.items():
        if h.hexdigest() != want[kind]:
            return CheckResult(False, "content differs", gone=True, nbytes=got)
    return CheckResult(True, "matches", nbytes=got, stamps=stamps)


async def index_archive(node, path, links, inside=None, db=None, archive_hash=None):
    """Share where each file inside a found archive can be had: inside that archive.
    Hashes the files in your own copy; nothing is downloaded. Returns how many were shared.
    With db, an archive whose files were shared at the same addresses lately isn't shared again,
    since a big one (thousands of files) takes a while."""
    if not path or not is_packed(path):
        return 0
    outer = [
        lk
        for lk in links
        if downloadable(lk["url"]) and not split_member(lk["url"])[1] and (lk.get("checked") or not lk.get("note"))
    ]
    if not outer:
        return 0
    loop = asyncio.get_running_loop()
    try:
        members = await loop.run_in_executor(None, hash_members, path)
    except Exception as e:
        print(f"  couldn't read the files inside it ({e})")
        return 0
    urls = [lk["url"] for lk in outer]
    before = db.archive_shared(archive_hash, urls) if db and archive_hash else None
    if before and time.time() - before[0] < IMPORTED_REFRESH:
        if inside is not None:
            for name, (hashes, size) in members.items():
                inside.setdefault(hashes["sha256"], []).extend(
                    {"url": member_url(u, name), "checked": None, "size": size, "via": "inside"} for u in urls
                )
        day = time.strftime("%Y-%m-%d", time.localtime(before[0]))
        print(f"  the {before[1]} file(s) inside it were shared on {day}")
        return 0
    shared = 0
    for name, (hashes, size) in members.items():
        recs = [
            {"url": member_url(lk["url"], name), "checked": lk.get("checked"), "size": size, "via": "inside"}
            for lk in outer
        ]
        if inside is not None:
            inside.setdefault(hashes["sha256"], []).extend(recs)
        try:
            if await node.announce("sha256:" + hashes["sha256"], recs):
                shared += 1
        except (OSError, ValueError):
            pass
    if shared:
        print(f"  shared where to find the {shared} file(s) inside it")
        if db and archive_hash:
            db.set_archive_shared(archive_hash, urls, time.time(), shared)
    return shared


# ---------------------------------------------------------------- plugins
#
# Plugins find links. Every link a plugin returns goes through the same checks
# as links typed by hand: addresses carrying passwords, access codes or private
# hosts are refused, and nothing counts as a copy until it's been downloaded
# and its hash matches.


class Plugin:
    """Base class for every plugin. Give each one a short unique name and a one-line description."""

    kind = ""
    name = ""
    description = ""
    default = True  # runs unless someone passes --skip NAME

    def summary(self):
        """One optional line printed after the command finishes, like "read 120 downloads"."""
        return None


class ScanPlugin(Plugin):
    """Finds where a file on this computer was downloaded from. Used by `scan`.

    It runs on this computer. Whatever it returns is only a guess until `scan --announce`
    downloads it and finds the same hash."""

    kind = "scan"

    def urls_for(self, path):
        """Addresses this file may have come from."""
        return []


class LookupPlugin(Plugin):
    """Asks an outside service whether it has a file, by hash. Used by `lookup` and `safe`.

    Off unless someone passes --use NAME, because it tells that service the hashes of their files."""

    kind = "lookup"
    default = False

    def urls_for_hashes(self, hashes, size):
        """Addresses for the file with these hashes ({"sha256": hex, "sha1": hex}; either may be missing).

        size is in bytes, or None when only a hash is known."""
        return []


class NamePlugin(Plugin):
    """Searches for a file by its name, for files no one has shared a hash for. Used by `lookup --by-name`.

    Off unless someone passes --use NAME, and even then nothing is sent until they type y,
    because the file's name goes to that service. Whatever it returns is only a guess: each
    address is downloaded and compared with the file before anything is shared."""

    kind = "name"
    default = False

    def sites(self):
        """The separate sites this plugin asks. Each one is asked at most once every SITE_GAP seconds."""
        return [self.name]

    def recipients(self):
        """Who receives the names, one line each, for the warning before anything is sent."""
        return list(self.sites())

    def note(self, site):
        """Why the last search on this site found nothing, when the site said (refused, blocked)."""
        return None

    def unrelated(self, site):
        """Results of the last search on this site that were about something else, so weren't opened."""
        return []

    def gap(self, site):
        """Seconds to wait between two searches on this site, when it wants more than SITE_GAP."""
        return None

    def query_urls(self, site):
        """Lines naming the address the last search on this site used, for --verbose. Never a key."""
        return []

    # A search that costs something (an API with a monthly allowance) sets last_resort, so it's
    # only asked once the free sites have found nothing, and pages, so every result it gives is read.
    last_resort = False
    pages = None

    def search(self, site, name, size, hashes):
        """Addresses that may serve this file: the file itself, or pages that may link to it.

        hashes are for checking on this computer; never send them along with the name."""
        return []


class ImportPlugin(Plugin):
    """Lists files from a public index that publishes their hashes. Used by `import NAME WHAT`."""

    kind = "import"
    what = "what to import"  # help text for the WHAT argument

    def records(self, what, limit):
        """Yield ("sha256:hex" or "sha1:hex", {"url": ..., "size": bytes or None}) for up to limit files."""
        yield from ()


def read_sqlite_copy(path, query):
    """Run a query on a copy of an SQLite file, so a program that has it open and locked doesn't matter."""
    with tempfile.TemporaryDirectory() as tmp:
        dst = os.path.join(tmp, "db")
        shutil.copyfile(path, dst)
        if os.path.exists(path + "-wal"):
            shutil.copyfile(path + "-wal", dst + "-wal")
        con = sqlite3.connect(dst)
        try:
            return con.execute(query).fetchall()
        finally:
            con.close()


def file_uri_to_path(uri):
    p = urllib.parse.urlsplit(uri)
    if p.scheme != "file":
        return None
    return urllib.request.url2pathname(p.path)


class DownloadIndex:
    """Find a file's download address by its current path, or by name and size if it was moved."""

    def __init__(self, entries):
        self.by_path, self.by_name_size = {}, {}
        for e in entries:
            self.by_path.setdefault(os.path.realpath(e["path"]), []).append(e["url"])
            if e.get("size") is not None:
                key = (os.path.basename(e["path"]), e["size"])
                self.by_name_size.setdefault(key, []).append(e["url"])

    def urls_for(self, path):
        urls = self.by_path.get(os.path.realpath(path))
        if urls:
            return urls
        try:
            return self.by_name_size.get((os.path.basename(path), os.path.getsize(path)), [])
        except OSError:
            return []


class DownloadHistoryPlugin(ScanPlugin):
    """A ScanPlugin for a program that keeps a list of its downloads, like a browser.

    Subclasses give history_files() and read(file), which yields {"path", "size", "url"}
    for each download. The files are read once, on first use."""

    def __init__(self, home=None):
        self.home = home or os.path.expanduser("~")
        self.index, self.files, self.count = None, 0, 0

    def history_files(self):
        return []

    def read(self, history_file):
        return []

    def _load(self):
        entries = []
        for f in self.history_files():
            try:
                got = list(self.read(f))
            except (OSError, ValueError, sqlite3.Error):
                continue  # one we can't read is skipped
            self.files += 1
            entries += got
        self.count = len(entries)
        self.index = DownloadIndex(entries)

    def urls_for(self, path):
        if self.index is None:
            self._load()
        return self.index.urls_for(path)

    def summary(self):
        if self.files:
            return f"{self.name}: read {self.count} download(s) from {self.files} history file(s)"
        return None


BUILTIN_PLUGINS = [
    "names",
    "system_tags",
    "firefox",
    "chromium",
    "git",
    "software_heritage",
    "wayback",
    "commons",
    "checksums",
    "packages",
    "pypi",
    "torrents",
    "github",
    "apps",
]
ENTRY_POINT_GROUP = "hashlinks.plugins"


def plugin_dir():
    """The folder where .py plugin files are picked up."""
    if os.environ.get("HASHLINKS_PLUGIN_DIR"):
        return os.environ["HASHLINKS_PLUGIN_DIR"]
    if os.environ.get("HASHLINKS_HOME"):
        return os.path.join(os.environ["HASHLINKS_HOME"], "plugins")
    base = os.environ.get("XDG_CONFIG_HOME") or (os.name == "nt" and os.environ.get("APPDATA"))
    return os.path.join(base or os.path.expanduser("~/.config"), "hashlinks", "plugins")


def _warn(msg):
    print(msg, file=sys.stderr)


def load_plugins(warn=_warn):
    """Every plugin by name -> (class, where it came from).

    Built-in ones first, then installed packages that list a module or class under the
    "hashlinks.plugins" entry point group, then .py files in plugin_dir(). A module lists
    its plugin classes in PLUGINS."""
    found = []
    for mod_name in BUILTIN_PLUGINS:
        mod = importlib.import_module(f"hashlinks.plugins.{mod_name}")
        found += [(c, "built-in") for c in mod.PLUGINS]
    try:
        eps = list(importlib.metadata.entry_points(group=ENTRY_POINT_GROUP))
    except Exception:
        eps = []
    for ep in eps:
        try:
            obj = ep.load()
            classes = obj.PLUGINS if isinstance(obj, types.ModuleType) else [obj]
            found += [(c, f"package {ep.value}") for c in classes]
        except Exception as e:
            warn(f"Skipped plugin {ep.value}: {e}")
    folder = plugin_dir()
    for path in sorted(glob.glob(os.path.join(glob.escape(folder), "*.py"))):
        stem = os.path.splitext(os.path.basename(path))[0]
        try:
            spec = importlib.util.spec_from_file_location(f"hashlinks_user_plugins.{stem}", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            found += [(c, path) for c in mod.PLUGINS]
        except Exception as e:
            warn(f"Skipped plugin file {path}: {e}")
    plugins = {}
    for cls, origin in found:
        ok = isinstance(cls, type) and issubclass(cls, (ScanPlugin, LookupPlugin, NamePlugin, ImportPlugin))
        if not ok or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", getattr(cls, "name", "") or ""):
            warn(
                f"Skipped a plugin from {origin}: "
                "it needs to subclass ScanPlugin, LookupPlugin, NamePlugin or ImportPlugin"
            )
            warn("  and have a name of lower-case letters, digits and dashes")
            continue
        if cls.name in plugins:
            warn(f"Two plugins are named {cls.name}; using the one from {plugins[cls.name][1]}, not {origin}")
            continue
        plugins[cls.name] = (cls, origin)
    return plugins


def chosen_plugins(plugins, kind, use=(), skip=(), warn=_warn):
    """Start the plugins of one kind that are on by default or named with --use, minus --skip."""
    unknown = [n for n in [*use, *skip] if n not in plugins]
    if unknown:
        sys.exit(f"No plugin named {', '.join(unknown)}. `hashlinks plugins` lists them.")
    out = []
    for name, (cls, _origin) in plugins.items():
        if cls.kind != kind or name in skip or not (cls.default or name in use):
            continue
        try:
            out.append(cls())
        except Exception as e:
            warn(f"Plugin {name} didn't start: {e}")
    return out


def call_plugin(plugin, method, *args, warn=_warn):
    """Run a plugin method; a plugin that breaks is reported once and then left out."""
    if getattr(plugin, "_broken", False):
        return None
    try:
        return getattr(plugin, method)(*args)
    except Exception as e:
        plugin._broken = True
        warn(f"Plugin {plugin.name} stopped working: {type(e).__name__}: {e}")
        return None


def plugin_urls(plugin, method, *args):
    got = call_plugin(plugin, method, *args) or []
    return [u for u in got if isinstance(u, str) and u]


STUB = ".hashlinks"  # the note `free` leaves where a file was
SKIP_DIRS = {"__pycache__"}


def walk_files(folder, min_size=0, stubs=False):
    """Files under folder, leaving out hidden files and folders (names starting with a dot),
    __pycache__ folders and links. With stubs=True, only the notes `free` left behind."""
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS)
        for name in sorted(files):
            if name.startswith(".") or name.endswith(STUB) != stubs:
                continue
            p = os.path.join(root, name)
            try:
                if os.path.islink(p) or not os.path.isfile(p) or os.path.getsize(p) < min_size:
                    continue
            except OSError:
                continue
            yield p


# ---------------------------------------------------------------- local database


def data_dir():
    base = os.environ.get("HASHLINKS_HOME") or os.path.join(
        os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "hashlinks"
    )
    os.makedirs(base, exist_ok=True)
    return base


class LocalDB:
    """What stays on your computer: links you announce, your own checks, and nodes you've reached."""

    def __init__(self, path=None):
        self.path = path or os.path.join(data_dir(), "hashlinks.db")
        self.db = sqlite3.connect(self.path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS mine (
                hash TEXT, url TEXT, size INTEGER, checked_at REAL, status TEXT,
                PRIMARY KEY (hash, url));
            CREATE TABLE IF NOT EXISTS checks (
                hash TEXT, url TEXT, checked_at REAL, ok INTEGER, reason TEXT,
                PRIMARY KEY (hash, url));
            CREATE TABLE IF NOT EXISTS stamps (
                hash TEXT, url TEXT, etag TEXT, modified TEXT, PRIMARY KEY (hash, url));
            CREATE TABLE IF NOT EXISTS peers (
                host TEXT, port INTEGER, last_ok REAL, PRIMARY KEY (host, port));
            CREATE TABLE IF NOT EXISTS archives (
                hash TEXT, urls TEXT, shared_at REAL, files INTEGER, PRIMARY KEY (hash, urls));
        """)

    def archive_shared(self, h, urls):
        """(when, how many files) the files inside this archive were last shared at these addresses."""
        return self.db.execute(
            "SELECT shared_at, files FROM archives WHERE hash = ? AND urls = ?", (h, "\n".join(sorted(urls)))
        ).fetchone()

    def set_archive_shared(self, h, urls, when, files):
        self.db.execute("INSERT OR REPLACE INTO archives VALUES (?,?,?,?)", (h, "\n".join(sorted(urls)), when, files))
        self.db.commit()

    # hash is stored as "kind:hex"
    def add_mine(self, h, url, size, checked_at, status):
        self.db.execute("INSERT OR REPLACE INTO mine VALUES (?,?,?,?,?)", (h, url, size, checked_at, status))
        self.db.commit()

    def add_mine_many(self, rows):
        """add_mine for many (hash, url, size, checked_at, status) rows in one write."""
        self.db.executemany("INSERT OR REPLACE INTO mine VALUES (?,?,?,?,?)", rows)
        self.db.commit()

    def mark_announced(self, rows, when):
        """Record when imported (hash, url) rows were last announced; old rows may keep a bare hex hash."""
        self.db.executemany(
            "UPDATE mine SET checked_at = ? WHERE hash IN (?, ?) AND url = ?",
            [(when, h, h.split(":", 1)[-1], u) for h, u in rows],
        )
        self.db.commit()

    def announced_since(self, rows, since):
        """Of these (hash, url) rows, the ones imported here and announced at or after `since`."""
        fresh = set()
        for h, u in rows:
            got = self.db.execute(
                "SELECT 1 FROM mine WHERE hash IN (?, ?) AND url = ? AND status = 'imported' AND checked_at >= ?",
                (h, h.split(":", 1)[-1], u, since),
            ).fetchone()
            if got:
                fresh.add((h, u))
        return fresh

    def mine(self):
        return list(self.mine_by_hash())

    def mine_by_hash(self, batch=5000):
        """Every row of mine, in hash order, read a batch at a time so millions of imported rows
        never sit in memory at once."""
        last = ("", "")
        while True:
            rows = self.db.execute(
                "SELECT hash, url, size, checked_at, status FROM mine WHERE (hash, url) > (?, ?)"
                " ORDER BY hash, url LIMIT ?",
                (*last, batch),
            ).fetchall()
            if not rows:
                return
            for h, u, s, c, st in rows:
                yield h if ":" in h else "sha256:" + h, u, s, c, st
            last = (rows[-1][0], rows[-1][1])

    def add_check(self, h, url, ok, reason):
        self.db.execute("INSERT OR REPLACE INTO checks VALUES (?,?,?,?,?)", (h, url, time.time(), int(ok), reason))
        self.db.commit()

    def set_stamps(self, h, url, stamps):
        if stamps and (stamps.get("etag") or stamps.get("modified")):
            self.db.execute(
                "INSERT OR REPLACE INTO stamps VALUES (?,?,?,?)", (h, url, stamps["etag"], stamps["modified"])
            )
        else:
            self.db.execute("DELETE FROM stamps WHERE hash=? AND url=?", (h, url))
        self.db.commit()

    def stamps(self, h, url):
        row = self.db.execute("SELECT etag, modified FROM stamps WHERE hash=? AND url=?", (h, url)).fetchone()
        return {"etag": row[0], "modified": row[1]} if row else None

    def last_check(self, h, url):
        row = self.db.execute("SELECT checked_at, ok, reason FROM checks WHERE hash=? AND url=?", (h, url)).fetchone()
        return row

    def add_peer(self, host, port):
        self.db.execute("INSERT OR REPLACE INTO peers VALUES (?,?,?)", (host, int(port), time.time()))
        self.db.commit()

    def peers(self, limit=50):
        return [
            (h, p) for h, p in self.db.execute("SELECT host, port FROM peers ORDER BY last_ok DESC LIMIT ?", (limit,))
        ]


# ---------------------------------------------------------------- network


class Contact:
    __slots__ = ("id", "host", "port", "seen")

    def __init__(self, id, host, port):
        self.id, self.host, self.port, self.seen = id, host, int(port), time.time()

    def triple(self):
        return [self.id, self.host, self.port]

    def __eq__(self, other):
        return isinstance(other, Contact) and self.id == other.id

    def __hash__(self):
        return hash(self.id)

    def __repr__(self):
        return f"Contact({self.id[:8]}, {self.host}:{self.port})"


class HeldStore:
    """What a node holds: hash key -> {url: {"seen", "checked", "size", "via"}}, kept in SQLite.

    A serving node keeps it in a file, so it can hold millions of records without holding them in
    memory, and nothing is lost when it stops. Other nodes keep it in memory. It works like a dict
    for reading and writing whole records; a record changed in place must be written back.
    `kinds` and `touched` are views of the hash label and the time each key last arrived or was copied.
    """

    def __init__(self, path=":memory:"):
        self.path = path
        self.con = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        if path != ":memory:":
            self.con.execute("PRAGMA journal_mode=WAL")
            self.con.execute("PRAGMA synchronous=NORMAL")
        self.con.execute(
            "CREATE TABLE IF NOT EXISTS held (key TEXT PRIMARY KEY, kind TEXT, touched REAL, links TEXT NOT NULL)"
            " WITHOUT ROWID"
        )
        self._n = self.con.execute("SELECT count(*) FROM held").fetchone()[0]
        self.kinds = _HeldColumn(self, "kind")
        self.touched = _HeldColumn(self, "touched")

    def close(self):
        self.con.close()

    def __len__(self):
        return self._n

    def __contains__(self, key):
        return self.con.execute("SELECT 1 FROM held WHERE key = ?", (key,)).fetchone() is not None

    def get(self, key, default=None):
        row = self.con.execute("SELECT links FROM held WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def __getitem__(self, key):
        rec = self.get(key)
        if rec is None:
            raise KeyError(key)
        return rec

    def __setitem__(self, key, rec):
        links = json.dumps(rec, separators=(",", ":"))
        if self.con.execute("UPDATE held SET links = ? WHERE key = ?", (links, key)).rowcount == 0:
            self.con.execute("INSERT INTO held (key, links) VALUES (?, ?)", (key, links))
            self._n += 1

    def pop(self, key, default=None):
        rec = self.get(key)
        if rec is None:
            return default
        self.con.execute("DELETE FROM held WHERE key = ?", (key,))
        self._n -= 1
        return rec

    def __delitem__(self, key):
        if self.pop(key) is None:
            raise KeyError(key)

    def items(self, batch=1000):
        """Every record, read a batch at a time so the whole table is never in memory."""
        last = ""
        while True:
            rows = self.con.execute(
                "SELECT key, links FROM held WHERE key > ? ORDER BY key LIMIT ?", (last, batch)
            ).fetchall()
            if not rows:
                return
            for key, links in rows:
                yield key, json.loads(links)
            last = rows[-1][0]

    def keys(self):
        return (k for k, _ in self.items())

    __iter__ = keys

    def sample(self, n=50):
        """About n records starting at a random key, for picking one at random."""
        start = secrets.token_hex(32)
        rows = self.con.execute("SELECT key, links FROM held WHERE key >= ? LIMIT ?", (start, n)).fetchall()
        if len(rows) < n:
            rows += self.con.execute("SELECT key, links FROM held LIMIT ?", (n - len(rows),)).fetchall()
        return [(k, json.loads(v)) for k, v in rows]

    def __eq__(self, other):
        return dict(self.items()) == other if isinstance(other, dict) else NotImplemented


class _HeldColumn:
    """One column of a HeldStore, used like a dict keyed by hash key."""

    def __init__(self, held, column):
        self.held, self.column = held, column

    def get(self, key, default=None):
        row = self.held.con.execute(f"SELECT {self.column} FROM held WHERE key = ?", (key,)).fetchone()
        return row[0] if row and row[0] is not None else default

    def __getitem__(self, key):
        value = self.get(key)
        if value is None:
            raise KeyError(key)
        return value

    def __setitem__(self, key, value):
        self.held.con.execute(f"UPDATE held SET {self.column} = ? WHERE key = ?", (value, key))

    def pop(self, key, default=None):
        value = self.get(key, default)
        self.held.con.execute(f"UPDATE held SET {self.column} = NULL WHERE key = ?", (key,))
        return value


class RoutingTable:
    def __init__(self, own_id):
        self.own = own_id
        self.buckets = [[] for _ in range(ID_BITS)]

    def add(self, c):
        i = bucket_index(self.own, c.id)
        if i < 0:
            return
        b = self.buckets[i]
        for j, old in enumerate(b):
            if old.id == c.id:
                old.host, old.port, old.seen = c.host, c.port, time.time()
                b.append(b.pop(j))
                return
        if len(b) < K:
            b.append(c)
        # A full bucket keeps its long-lived nodes (Kademlia prefers them);
        # dead ones are removed when a request to them fails.

    def remove(self, node_id):
        i = bucket_index(self.own, node_id)
        if i >= 0:
            self.buckets[i] = [c for c in self.buckets[i] if c.id != node_id]

    def all(self):
        return [c for b in self.buckets for c in b]

    def closest(self, target, n=K, exclude=None):
        cs = [c for c in self.all() if c.id != exclude]
        cs.sort(key=lambda c: distance(c.id, target))
        return cs[:n]

    def __len__(self):
        return sum(len(b) for b in self.buckets)


async def socks5_open(proxy_host, proxy_port, host, port, timeout):
    """Open a TCP stream through a SOCKS5 proxy such as Tor (127.0.0.1:9050)."""
    r, w = await asyncio.wait_for(asyncio.open_connection(proxy_host, proxy_port), timeout)
    w.write(b"\x05\x01\x00")
    await w.drain()
    if await asyncio.wait_for(r.readexactly(2), timeout) != b"\x05\x00":
        w.close()
        raise ConnectionError("proxy refused")
    hb = host.encode("idna")
    w.write(b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + struct.pack(">H", port))
    await w.drain()
    head = await asyncio.wait_for(r.readexactly(4), timeout)
    if head[1] != 0:
        w.close()
        raise ConnectionError(f"proxy could not connect (code {head[1]})")
    atyp = head[3]
    if atyp == 1:
        await r.readexactly(4 + 2)
    elif atyp == 3:
        n = (await r.readexactly(1))[0]
        await r.readexactly(n + 2)
    elif atyp == 4:
        await r.readexactly(16 + 2)
    return r, w


def _clean_via(v):
    return v if isinstance(v, str) and re.fullmatch(r"[a-z0-9-]{1,20}", v) else None


def _clean_page(v):
    """The web page a link was found on, if it's one that could be shared."""
    if not isinstance(v, str) or urllib.parse.urlsplit(v).scheme.lower() not in ("http", "https"):
        return None
    return None if link_problem(v) else v


class Node:
    """One member of the shared table.

    A node started with a port serves others. A node with port=None (always
    the case with Tor) only asks: it never stores records for others and
    others never add it to their tables. A node whose port others can't
    reach also only asks.
    """

    def __init__(
        self,
        host="0.0.0.0",
        port=None,
        node_id=None,
        socks=None,
        allow_private=False,
        timeout=None,
        db=None,
        ttl=TTL,
        check_budget=0,
        held_path=None,
    ):
        self.id = node_id or secrets.token_hex(32)
        self.host = host
        self.port = port
        self.socks = socks  # (host, port) of Tor's SOCKS proxy, or None
        self.allow_private = allow_private
        self.timeout = timeout or (60 if socks else 10)
        self.table = RoutingTable(self.id)
        # key -> {url: {"seen", "checked", "size", "via"}}, on disk for a serving node (see HeldStore)
        self.store = HeldStore(held_path or ":memory:")
        self.kinds = self.store.kinds  # key -> "sha1:hex" / "sha256:hex"
        self.db = db
        self.ttl = ttl
        self.reachable = True
        self.check_budget = check_budget  # bytes per day this node may download to check links
        self._spent = []  # (time, bytes)
        self.server = None
        self._rate = {}
        self._sent, self._pace_locks, self._limits = {}, {}, {}
        self._touched = self.store.touched  # key -> when it was last stored here or copied to other nodes
        self._fails = {}  # node id -> requests to it that failed in a row
        self.joined_through = []  # the addresses this node joined through, to join again if it loses touch
        self._tasks = []
        self.held_path = held_path  # where a serving node keeps what it holds between restarts

    # ---- serving

    @property
    def serving(self):
        return bool(self.server) and not self.socks and self.reachable

    async def start(self):
        if self.port is not None:
            if self.socks:
                raise ValueError("a node that uses Tor only asks; it doesn't serve")
            self.server = await asyncio.start_server(self._serve, self.host, self.port)
            self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def run_background(self):
        self._tasks = [
            asyncio.ensure_future(self._loop(self.expire, 600)),
            asyncio.ensure_future(self._loop(self.replicate, REPLICATE_EVERY)),
            asyncio.ensure_future(self._loop(self.republish_mine, REPUBLISH_EVERY, first=0)),
        ]
        if self.check_budget > 0:
            self._tasks.append(asyncio.ensure_future(self._loop(self.volunteer_check, VOLUNTEER_EVERY)))

    async def _loop(self, fn, every, first=None):
        await asyncio.sleep(every if first is None else first)
        while True:
            try:
                await fn()
            except Exception as e:
                print(f"background job failed: {e}", file=sys.stderr)
            await asyncio.sleep(every)

    def load_held(self, path):
        """Take in what an older version of this node saved as JSON before it stopped, minus what has
        expired since; the file is renamed afterwards so it's read only once."""
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return 0
        n = 0
        for r in data.get("records", []) if isinstance(data, dict) else []:
            parsed = parse_hash(r.get("hash")) if isinstance(r, dict) else None
            if parsed:
                ok, _ = self.accept(dht_key(*parsed), r.get("links"), f"{parsed[0]}:{parsed[1]}")
                n += bool(ok)
        os.replace(path, path + ".imported")
        return n

    async def stop(self):
        for t in self._tasks:
            t.cancel()
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        self.store.close()

    async def _serve(self, reader, writer):
        try:
            line = await asyncio.wait_for(reader.readline(), self.timeout)
            if not line or len(line) > MAX_MSG:
                return
            msg = json.loads(line)
            peer = writer.get_extra_info("peername")
            addr = peer[0] if peer else None
            if isinstance(msg, dict) and msg.get("type") == "reach_me":
                reply = await self._reach_back(msg, addr)
            else:
                reply = self.handle(msg, addr)
            data = json.dumps(reply, separators=(",", ":")).encode() + b"\n"
            if len(data) <= MAX_MSG:
                writer.write(data)
                await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    async def _reach_back(self, msg, addr):
        """Tell a node whether its port can be reached. Only ever connects back to the asker's own address."""
        frm = msg.get("from") or {}
        port = msg.get("port")
        if not addr or not isinstance(port, int) or not 0 < port < 65536 or not is_key(frm.get("id")):
            return {"id": self.id, "reachable": False}
        if self._allow_store(addr) is not None:
            return {"error": "too many requests, slow down"}
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(addr, port), 5)
            try:
                w.write(json.dumps({"type": "ping", "from": {"id": self.id, "port": None}}).encode() + b"\n")
                await w.drain()
                line = await asyncio.wait_for(r.readline(), 5)
            finally:
                w.close()
            ok = json.loads(line).get("id") == frm.get("id")
        except Exception:
            ok = False
        return {"id": self.id, "reachable": ok}

    def _note_sender(self, msg, addr):
        frm = msg.get("from") or {}
        sid, sport = frm.get("id"), frm.get("port")
        if is_key(sid) and isinstance(sport, int) and 0 < sport < 65536 and addr:
            if self.allow_private or not _host_is_private(addr):
                self.table.add(Contact(sid, addr, sport))

    def _allow_store(self, addr):
        """None if a store from addr is allowed now, else the seconds until it would be."""
        now = time.time()
        stamps = [t for t in self._rate.get(addr, []) if now - t < RATE_WINDOW]
        if len(stamps) >= STORES_PER_MINUTE:
            self._rate[addr] = stamps
            return max(0.1, RATE_WINDOW - (now - stamps[0]))
        stamps.append(now)
        self._rate[addr] = stamps
        return None

    def handle(self, msg, addr):
        if not isinstance(msg, dict):
            return {"error": "bad message"}
        self._note_sender(msg, addr)
        kind = msg.get("type")
        if kind == "ping":
            return {"id": self.id}
        if kind == "find_node":
            target = msg.get("target")
            if not is_key(target):
                return {"error": "bad target"}
            return {"id": self.id, "nodes": [c.triple() for c in self.table.closest(target)]}
        if kind == "find_links":
            key = msg.get("key")
            if not is_key(key):
                return {"error": "bad key"}
            return {
                "id": self.id,
                "hash": self.kinds.get(key),
                "links": self.links_for(key),
                "nodes": [c.triple() for c in self.table.closest(key)],
            }
        if kind == "store":
            wait = self._allow_store(addr)
            if wait is not None:
                return {"id": self.id, "error": BUSY, "retry_after": round(wait, 1), "limit": STORES_PER_MINUTE}
            ok, why = self.accept(msg.get("key"), msg.get("links"), msg.get("hash"))
            return {"id": self.id, "ok": ok, "why": why, "limit": STORES_PER_MINUTE}
        return {"error": "unknown message"}

    def accept(self, key, links, hash_label=None):
        if not is_key(key):
            return False, "bad key"
        if hash_label is None:
            hash_label = "sha256:" + key
        parsed = parse_hash(hash_label)
        if not parsed or dht_key(*parsed) != key:
            return False, "hash doesn't match key"
        if not isinstance(links, list) or not links or len(links) > MAX_LINKS_PER_HASH:
            return False, "bad links"
        if key not in self.store and len(self.store) >= MAX_KEYS:
            return False, "full"
        now = time.time()
        rec = self.store.get(key) or {}
        taken = 0
        for link in links:
            if not isinstance(link, dict):
                continue
            url = link.get("url")
            if link_problem(url, self.allow_private):
                continue
            seen = link.get("seen")
            seen = min(float(seen), now) if isinstance(seen, (int, float)) else now
            if now - seen > self.ttl:
                continue
            checked = link.get("checked")
            checked = min(float(checked), now) if isinstance(checked, (int, float)) else None
            size = link.get("size") if isinstance(link.get("size"), int) and link["size"] >= 0 else None
            via = _clean_via(link.get("via"))
            page = _clean_page(link.get("page"))
            old = rec.get(url)
            if old:
                old["seen"] = max(old["seen"], seen)
                if checked and (not old["checked"] or checked > old["checked"]):
                    old["checked"] = checked
                old["size"] = old["size"] if old["size"] is not None else size
                old["via"] = old["via"] or via
                if page and not old.get("page"):
                    old["page"] = page
            else:
                rec[url] = {"seen": seen, "checked": checked, "size": size, "via": via}
                if page:
                    rec[url]["page"] = page
            taken += 1
        if len(rec) > MAX_LINKS_PER_HASH:  # keep the most recently confirmed links
            rec = dict(sorted(rec.items(), key=lambda kv: kv[1]["seen"], reverse=True)[:MAX_LINKS_PER_HASH])
        if rec:
            self.store[key] = rec
            self.kinds[key] = f"{parsed[0]}:{parsed[1]}"
            self._touched[key] = now
        else:
            self.store.pop(key, None)
        return taken > 0, None if taken else "no usable links"

    def links_for(self, key):
        now = time.time()
        rec = self.store.get(key) or {}
        return [{"url": u, **v} for u, v in rec.items() if now - v["seen"] <= self.ttl]

    def drop_link(self, key, url):
        rec = self.store.get(key)
        if rec and url in rec:
            del rec[url]
            if rec:
                self.store[key] = rec
            else:
                self.store.pop(key, None)

    async def expire(self):
        now = time.time()
        for n, (key, old) in enumerate(self.store.items()):
            rec = {u: v for u, v in old.items() if now - v["seen"] <= self.ttl}
            if not rec:
                self.store.pop(key, None)
            elif len(rec) < len(old):
                self.store[key] = rec
            if n % 1000 == 999:
                await asyncio.sleep(0)  # let requests in while a big store is gone through

    # ---- asking

    async def _open(self, host, port):
        if self.socks:
            return await socks5_open(self.socks[0], self.socks[1], host, port, self.timeout)
        return await asyncio.wait_for(asyncio.open_connection(host, port), self.timeout)

    async def rpc(self, contact_or_addr, msg):
        if isinstance(contact_or_addr, Contact):
            host, port, cid = contact_or_addr.host, contact_or_addr.port, contact_or_addr.id
        else:
            (host, port), cid = contact_or_addr, None
        msg = dict(msg, **{"from": {"id": self.id, "port": self.port if self.serving else None}})
        try:
            r, w = await self._open(host, port)
            try:
                w.write(json.dumps(msg, separators=(",", ":")).encode() + b"\n")
                await w.drain()
                line = await asyncio.wait_for(r.readline(), self.timeout)
            finally:
                w.close()
            if not line or len(line) > MAX_MSG:
                raise ConnectionError("empty reply")
            reply = json.loads(line)
            if not isinstance(reply, dict):
                raise ValueError("bad reply")
        except Exception:
            if cid:
                # one slow answer (a busy node, a dropped packet) shouldn't cost a node its place
                self._fails[cid] = self._fails.get(cid, 0) + 1
                if self._fails[cid] >= DROP_AFTER_FAILS:
                    self.table.remove(cid)
                    self._fails.pop(cid, None)
            return None
        if cid:
            self._fails.pop(cid, None)
        rid = reply.get("id")
        if rid == self.id:
            return None  # that address is this node itself
        if is_key(rid):
            self.table.add(Contact(rid, host, port))
            if self.db:
                self.db.add_peer(host, port)
        return reply

    def _contacts_from(self, reply):
        out = []
        for t in (reply or {}).get("nodes") or []:
            try:
                nid, host, port = t
                if is_key(nid) and nid != self.id and isinstance(host, str) and 0 < int(port) < 65536:
                    if self.allow_private or not _host_is_private(host):
                        out.append(Contact(nid, host, int(port)))
            except (TypeError, ValueError):
                continue
        return out

    async def bootstrap(self, addrs):
        if self.server and not self.socks:
            self.reachable = False  # don't advertise the port until another node has reached it
        replies = await asyncio.gather(*(self.rpc(tuple(a), {"type": "ping"}) for a in addrs))
        if not any(replies):
            self.reachable = True
            return False
        if self.server and not self.socks:
            await self.check_reachable()
        await self.lookup_nodes(self.id)
        return True

    async def check_reachable(self):
        """Ask up to three other nodes to connect back. If none can, only ask, don't serve."""
        others = self.table.all()[:3]
        if not others:
            self.reachable = True
            return True
        self.reachable = False  # don't advertise the port while asking
        replies = await asyncio.gather(*(self.rpc(c, {"type": "reach_me", "port": self.port}) for c in others))
        answers = [r.get("reachable") for r in replies if r and "reachable" in r]
        self.reachable = any(answers) if answers else True
        return self.reachable

    async def _iterate(self, target, want_links=False):
        shortlist = {c.id: c for c in self.table.closest(target)}
        asked, links = set(), {}
        while True:
            closest_k = sorted(shortlist.values(), key=lambda c: distance(c.id, target))[:K]
            pending = [c for c in closest_k if c.id not in asked][:ALPHA]
            if not pending:
                break
            msg = {"type": "find_links", "key": target} if want_links else {"type": "find_node", "target": target}
            replies = await asyncio.gather(*(self.rpc(c, msg) for c in pending))
            for c, rep in zip(pending, replies, strict=True):
                asked.add(c.id)
                if rep is None:
                    shortlist.pop(c.id, None)
                    continue
                for nc in self._contacts_from(rep):
                    shortlist.setdefault(nc.id, nc)
                if want_links:
                    for link in rep.get("links") or []:
                        url = link.get("url") if isinstance(link, dict) else None
                        if link_problem(url, self.allow_private):
                            continue
                        old = links.get(url)
                        if not old:
                            links[url] = {
                                "url": url,
                                "seen": None,
                                "checked": None,
                                "size": None,
                                "via": None,
                                "page": None,
                                "holders": 0,
                            }
                            old = links[url]
                        old["holders"] += 1
                        for f in ("seen", "checked"):
                            v = link.get(f)
                            if isinstance(v, (int, float)) and (old[f] is None or v > old[f]):
                                old[f] = v
                        if old["size"] is None and isinstance(link.get("size"), int):
                            old["size"] = link["size"]
                        old["via"] = old["via"] or _clean_via(link.get("via"))
                        old["page"] = old["page"] or _clean_page(link.get("page"))
        alive = sorted(shortlist.values(), key=lambda c: distance(c.id, target))[:K]
        return alive, list(links.values())

    async def lookup_nodes(self, target):
        nodes, _ = await self._iterate(target)
        return nodes

    async def lookup(self, key):
        """Links the network holds for a table key. Also includes this node's own copy."""
        _, links = await self._iterate(key, want_links=True)
        by_url = {lk["url"]: lk for lk in links}
        for lk in self.links_for(key):
            if lk["url"] not in by_url:
                by_url[lk["url"]] = dict(lk, holders=1)
        return sorted(by_url.values(), key=lambda lk: (lk["checked"] is None, -(lk["checked"] or 0)))

    async def lookup_file(self, hashes):
        """Links for a file, by every hash we know for it. hashes is {"sha256": hex, "sha1": hex}."""
        out = {}
        for kind, hx in hashes.items():
            if kind not in HASH_KINDS or not hx:
                continue
            for lk in await self.lookup(dht_key(kind, hx)):
                lk["hash"] = f"{kind}:{hx}"
                prev = out.get(lk["url"])
                if not prev or (lk["checked"] or 0) > (prev["checked"] or 0):
                    out[lk["url"]] = lk
        return sorted(out.values(), key=lambda lk: (lk["checked"] is None, -(lk["checked"] or 0)))

    async def announce(self, hash_label, links):
        """Store links on the nodes closest to the hash. Returns how many nodes took them."""
        parsed = parse_hash(hash_label)
        if not parsed:
            raise ValueError(f"not a hash: {hash_label}")
        label = f"{parsed[0]}:{parsed[1]}"
        key = dht_key(*parsed)
        links = [lk for lk in links if not link_problem(lk["url"], self.allow_private)]
        if not links:
            return 0
        nodes = await self.lookup_nodes(key)
        if not nodes and self.joined_through:
            # lost touch with every node; join again through the addresses it joined through
            await self.bootstrap(self.joined_through)
            nodes = await self.lookup_nodes(key)
        msg = {"type": "store", "key": key, "hash": label, "links": links}
        replies = await asyncio.gather(*(self.send_store(c, msg) for c in nodes))
        took = sum(1 for r in replies if r and r.get("ok"))
        if self.serving:
            ok, _ = self.accept(key, links, label)
            took += 1 if ok else 0
        return took

    async def replicate(self):
        """Copy what this node holds to the nodes now closest to each hash. A hash that arrived or was
        copied in the last REPLICATE_KEY_AFTER is skipped: whoever sent it is copying it too."""
        for key in self.store.keys():
            if time.time() - self._touched.get(key, 0) < REPLICATE_KEY_AFTER:
                await asyncio.sleep(0)
                continue
            links = self.links_for(key)
            if not links:
                continue
            self._touched[key] = time.time()
            nodes = self.table.closest(key)
            msg = {"type": "store", "key": key, "hash": self.kinds.get(key), "links": links}
            await asyncio.gather(*(self.send_store(c, msg) for c in nodes))

    async def _pace(self, host):
        """Wait until another store to this host stays under the pace it takes."""
        lock = self._pace_locks.setdefault(host, asyncio.Lock())
        async with lock:
            limit = self._limits.get(host)
            pace = max(1, limit * 9 // 10) if limit else STORE_PACE
            now = time.monotonic()
            sent = [t for t in self._sent.get(host, []) if now - t < RATE_WINDOW]
            if len(sent) >= pace:
                await asyncio.sleep(RATE_WINDOW - (now - sent[0]) + 0.05)
                now = time.monotonic()
                sent = [t for t in sent if now - t < RATE_WINDOW]
            sent.append(now)
            self._sent[host] = sent

    async def send_store(self, contact, msg, tries=4):
        """Send a store without going over the node's per-sender limit; if it's busy anyway
        (another program on this computer is storing too), wait as long as it asks and retry."""
        reply = None
        for _ in range(tries):
            await self._pace(contact.host)
            reply = await self.rpc(contact, msg)
            limit = reply.get("limit") if reply else None
            if isinstance(limit, int) and 0 < limit <= 100_000:
                self._limits[contact.host] = limit
            if not reply or reply.get("error") != BUSY:
                return reply
            wait = reply.get("retry_after")
            wait = float(wait) if isinstance(wait, (int, float)) and 0 < wait <= RATE_WINDOW else RATE_WINDOW
            await asyncio.sleep(wait)
        return reply

    async def republish_mine(self):
        """Re-announce the links this computer added, rechecking old ones first."""
        if not self.db:
            return
        now = time.time()
        group_label, group, refreshed = None, [], []

        async def flush():
            if group:
                await self.announce(group_label, group)

        for label, url, size, checked_at, status in self.db.mine_by_hash():
            if label != group_label:
                await flush()
                group_label, group = label, []
            if status == "failed":
                continue
            if status == "imported":
                # From a list with published hashes (`import`). The seed timer imports its lists again
                # every two weeks, so these are announced only when that hasn't happened for a while;
                # announcing millions of them every day would take longer than a day.
                if checked_at and now - checked_at < IMPORTED_REFRESH:
                    continue
                refreshed.append((label, url))
                if len(refreshed) >= 5000:
                    self.db.mark_announced(refreshed, now)
                    refreshed = []
                group.append({"url": url, "checked": None, "size": size})
                continue
            if status == "freed":
                # a file you freed: re-downloading it every week would be a lot, so only check the
                # site still has it at the same size; the full check happened before it was deleted
                last = self.db.last_check(label, url)
                if not last or now - last[0] > RECHECK_AFTER:
                    gone, why = await asyncio.get_running_loop().run_in_executor(None, still_there, url, size)
                    self.db.add_check(label, url, not gone, why)
                    if gone:
                        self.db.add_mine(label, url, size, checked_at, "failed")
                        print(f"A link to a file you freed stopped working: {url} ({why})", file=sys.stderr)
                        continue
                group.append({"url": url, "checked": checked_at, "size": size})
                continue
            if status == "matches" and (checked_at is None or now - checked_at > RECHECK_AFTER):
                kind, hx = parse_hash(label)
                res = await asyncio.get_running_loop().run_in_executor(None, check_link, url, {kind: hx}, size)
                if res.gone:
                    self.db.add_mine(label, url, size, now, "failed")
                    continue
                if res.ok:
                    checked_at = now
                    self.db.add_mine(label, url, size, now, "matches")
            group.append({"url": url, "checked": checked_at if status == "matches" else None, "size": size})
        await flush()
        if refreshed:
            self.db.mark_announced(refreshed, now)

    def _budget_left(self):
        now = time.time()
        self._spent = [(t, n) for t, n in self._spent if now - t < 86400]
        return self.check_budget - sum(n for _, n in self._spent)

    async def volunteer_check(self):
        """Download one link this node holds and confirm it, within the daily budget.
        A link that clearly no longer serves the file is dropped from this node."""
        left = self._budget_left()
        if left <= 0:
            return None
        now = time.time()
        candidates = []
        for key, rec in self.store.sample(200):
            label = self.kinds.get(key)
            if not label:
                continue
            for url, v in rec.items():
                if not downloadable(url) or v.get("size") is None or v["size"] > left:
                    continue
                if v.get("checked") and now - v["checked"] < RECHECK_AFTER:
                    continue
                candidates.append((key, label, url, v["size"]))
        if not candidates:
            return None
        key, label, url, size = random.choice(candidates)
        kind, hx = parse_hash(label)
        res = await asyncio.get_running_loop().run_in_executor(
            None, lambda: check_link(url, {kind: hx}, size, max_bytes=left)
        )
        self._spent.append((time.time(), max(res.nbytes, 0)))
        rec = self.store.get(key)
        if res.ok and rec and url in rec:
            rec[url]["checked"] = time.time()
            self.store[key] = rec
        elif res.gone:
            self.drop_link(key, url)
        return url, res


# ---------------------------------------------------------------- importing from public archives


def get_json(url, timeout=60):
    """Fetch and parse JSON with hashlinks' user agent. For plugins too."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------- robots.txt

ROBOTS_MAX = 500 << 10  # bytes of a robots.txt that are read (RFC 9309 asks for at least 500 KiB)


def robots_rules(text, agent="hashlinks"):
    """The (allow, path pattern) rules that a robots.txt gives this program: those of a group that
    names it, otherwise those of the group for *."""
    groups, agents, rules, in_rules = [], [], [], False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if in_rules:
                groups.append((agents, rules))
                agents, rules, in_rules = [], [], False
            agents.append(value.lower())
        elif key in ("allow", "disallow") and agents:
            in_rules = True
            if value:  # an empty Disallow allows everything
                rules.append((key == "allow", value))
    if agents:
        groups.append((agents, rules))
    mine = [r for a, rs in groups if agent.lower() in a for r in rs]
    if mine or any(agent.lower() in a for a, _ in groups):
        return mine
    return [r for a, rs in groups if "*" in a for r in rs]


def _robots_match(pattern, path):
    """Does this robots.txt path pattern (with * and a closing $) match the start of this path?"""
    end = pattern.endswith("$")
    regex = ".*".join(re.escape(part) for part in pattern.rstrip("$").split("*"))
    return re.match(regex + ("$" if end else ""), path) is not None


def robots_allow(rules, url):
    """May a program fetch this address, by these rules? The longest matching rule wins, and Allow
    wins a tie, as RFC 9309 says."""
    parts = urllib.parse.urlsplit(url)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    best = None
    for allow, pattern in rules:
        if _robots_match(pattern, path):
            if best is None or len(pattern) > len(best[1]) or (len(pattern) == len(best[1]) and allow):
                best = (allow, pattern)
    return True if best is None else best[0]


def robots_allows(url, timeout=20):
    """Does the site's robots.txt let programs fetch this address? A robots.txt that isn't there
    (4xx) allows everything; one that can't be read for any other reason allows nothing."""
    parts = urllib.parse.urlsplit(url)
    where = f"{parts.scheme}://{parts.netloc}/robots.txt"
    req = urllib.request.Request(where, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read(ROBOTS_MAX).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return 400 <= e.code < 500
    except Exception:
        return False
    return robots_allow(robots_rules(text), url)


# ---------------------------------------------------------------- command line


def parse_addr(s):
    host, _, port = s.rpartition(":")
    if not host:
        host, port = s, DEFAULT_PORT
    return host.strip("[]"), int(port)


def fmt_time(t):
    return time.strftime("%Y-%m-%d", time.localtime(t)) if t else "never"


def fmt_size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def parse_size(s):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgt]?i?b?)?\s*", str(s).lower())
    if not m:
        raise argparse.ArgumentTypeError(f"not a size: {s}")
    mult = {"": 1, "b": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}
    unit = (m.group(2) or "").replace("i", "").replace("b", "") or ""
    return int(float(m.group(1)) * mult[unit])


def safety_summary(links):
    """How many links have been checked, and on how many separate sites."""
    checked = [lk for lk in links if lk.get("checked")]
    return len(checked), len({site_of(lk["url"]) for lk in checked})


NODES_URL = "https://raw.githubusercontent.com/ChickenWhisperer/hashlinks/main/hashlinks/nodes.txt"


def parse_node_list(text, limit=50):
    """Addresses from a nodes.txt: one HOST:PORT a line, # for comments."""
    out = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            host, port = parse_addr(line)
        except ValueError:
            continue
        if host and 0 < port < 65536 and (host, port) not in out:
            out.append((host, port))
    return out[:limit]


def default_nodes(tor=False):
    """Nodes to join when none are known: the list that came with hashlinks, then the newest one on GitHub.

    The newest list isn't fetched with --tor, because fetching it would go around Tor.
    HASHLINKS_NODES_FILE replaces the list that came with hashlinks, for a private network or tests."""
    try:
        path = os.environ.get("HASHLINKS_NODES_FILE")
        if path:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        else:  # read through importlib so it also works from hashlinks.pyz
            text = importlib.resources.files("hashlinks").joinpath("nodes.txt").read_text(encoding="utf-8")
        addrs = parse_node_list(text)
    except OSError:
        addrs = []
    if not tor:
        url = os.environ.get("HASHLINKS_NODES_URL", NODES_URL)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=15) as resp:
                text = resp.read(MAX_MSG).decode("utf-8", "replace")
            addrs += [a for a in parse_node_list(text) if a not in addrs]
        except (OSError, ValueError):
            pass
    return addrs


async def join(node, addrs, tor=False):
    """Join through the given or remembered nodes, falling back to the published list."""
    if addrs and await node.bootstrap(addrs):
        node.joined_through = list(addrs)
        return True
    fallback = [a for a in default_nodes(tor) if a not in addrs]
    if fallback and await node.bootstrap(fallback):
        node.joined_through = fallback
        return True
    return False


JOIN_TRIES = 10  # import, which runs with nobody watching, tries this many times
JOIN_RETRY_WAIT = 30  # seconds between tries, so a node that's restarting has time to come back


async def client_node(args, db, patient=False):
    """A node that only asks, joined to the network. patient keeps trying for a few minutes,
    for runs nobody watches, like the daily seed starting while a node restarts."""
    socks = parse_addr(args.tor) if args.tor else None
    node = Node(socks=socks, db=db, allow_private=args.allow_private)
    addrs = [parse_addr(b) for b in (args.bootstrap or [])] + db.peers()
    for attempt in range(JOIN_TRIES if patient and addrs else 1):
        if attempt:
            print(f"No node answered; trying again in {JOIN_RETRY_WAIT} seconds.", flush=True)
            await asyncio.sleep(JOIN_RETRY_WAIT)
        if await join(node, addrs, bool(args.tor)):
            break
    else:
        if not addrs:
            sys.exit("No nodes to join yet. Give one with --bootstrap HOST:PORT; it's remembered after that.")
        sys.exit("Couldn't reach any node to join the network.")
    return node


def target_problem(s):
    """Why s can't be looked up, or None if it's a file or a hash."""
    if os.path.isfile(s) or parse_hash(s):
        return None
    if os.path.isdir(s):
        return "a folder; give the files in it, or use scan or safe for a folder"
    return "neither a file nor a SHA-256 or SHA-1 hash"


def resolve_target(s):
    """A file or a hash -> (hashes, size, path)."""
    if os.path.isfile(s):
        hashes, size = file_hashes(s)
        return hashes, size, s
    parsed = parse_hash(s)
    if parsed:
        return {parsed[0]: parsed[1]}, None, None
    sys.exit(f"{s} is {target_problem(s)}")


def gather_links(hashes, size, urls, allow_private, max_bytes, db=None, path=None):
    out = []
    for url in urls:
        why = link_problem(url, allow_private)
        if why:
            print(f"  skipped {url}: {why}")
            continue
        res = check_link(url, hashes, size, max_bytes=max_bytes, local=path)
        if db and res.checked:
            db.add_check("sha256:" + hashes["sha256"], url, res.ok, res.reason)
            if res.ok:
                db.set_stamps("sha256:" + hashes["sha256"], url, res.stamps)
        if res.ok:
            print(f"  checked {url}: matches")
            out.append((url, "matches"))
        elif not res.checked:
            print(f"  kept {url} unchecked: {res.reason}")
            out.append((url, "unchecked"))
        else:
            print(f"  left out {url}: {res.reason}")
    return out


async def cmd_add(args):
    db = LocalDB()
    if os.path.isdir(args.file):
        sys.exit(
            "add takes one file and its download links. To share where the files in a folder came from:\n"
            f"  hashlinks scan {shell_arg(args.file)} --announce"
        )
    if not args.url:
        sys.exit(f"Give the file's download link too: hashlinks add {shell_arg(args.file)} URL")
    hashes, size, path = resolve_target(args.file)
    if size is None:
        sys.exit("add needs the file itself, so its links can be checked")
    print(f"{path}  sha256:{hashes['sha256']}")
    urls = []
    for url in args.url:
        # A link starts with a scheme ("https:", "magnet:"); "C:" is a Windows drive.
        if not re.match(r"[A-Za-z][A-Za-z0-9+.-]+:", url) and os.path.exists(url):
            print(f"  skipped {url}: that's a file or folder here, not a link")
        else:
            urls.append(url)
    good = gather_links(hashes, size, urls, args.allow_private, args.max_check, db, path)
    if not good:
        if len(urls) < len(args.url):
            sys.exit("No usable links to add. add takes one file, then its download links: hashlinks add FILE URL...")
        sys.exit("No usable links to add.")
    now = time.time()
    label = "sha256:" + hashes["sha256"]
    for url, status in good:
        db.add_mine(label, url, size, now if status == "matches" else None, status)
    node = await client_node(args, db)
    links = [{"url": u, "checked": now if s == "matches" else None, "size": size} for u, s in good]
    took = await node.announce(label, links)
    print(f"Announced {len(links)} link(s); {took} node(s) stored them.")
    print("Links fade after 30 days unless a running node announces them again (hashlinks node).")


async def lookup_plugin_links(lookups, hashes, size, known=(), allow_private=False):
    """Links from lookup plugins that aren't already among known, in the same form the network gives."""
    seen = {lk["url"] for lk in known}
    out = []
    loop = asyncio.get_running_loop()
    for lp in lookups:
        urls = await loop.run_in_executor(None, plugin_urls, lp, "urls_for_hashes", hashes, size)
        for u in urls:
            if u not in seen and not link_problem(u, allow_private):
                seen.add(u)
                out.append({"url": u, "checked": None, "holders": 0, "via": lp.name, "size": size})
    return out


async def share_plugin_finds(node, hashes, size, found):
    """Announce links that lookup plugins found, so the next lookup gets them from the network
    without asking those sites again. Links that --check found don't match are left out.
    Returns how many links a node took."""
    kind = next((k for k in ("sha256", "sha1") if hashes.get(k)), None)
    if not kind:
        return 0
    links = [
        {"url": lk["url"], "checked": lk["checked"], "size": size, "via": lk["via"]}
        for lk in found
        if not lk.get("note") or lk.get("checked")
    ]
    if not links:
        return 0
    try:
        took = await node.announce(f"{kind}:{hashes[kind]}", links)
    except (OSError, ValueError):
        return 0
    return len(links) if took else 0


async def count_seeders(links):
    """Ask BitTorrent's network how many peers each magnet link's torrent has now."""
    from . import btdht
    from . import torrent as tt

    for lk in links:
        ih = tt.magnet_infohash(lk["url"])
        if not ih:
            continue
        try:
            said = btdht.describe(await btdht.swarm(ih))
        except OSError as e:
            said = f"couldn't ask BitTorrent's network ({e})"
        lk["note"] = f"{lk['note']}; {said}" if lk.get("note") else said


def seeders_need_no_tor(args):
    if getattr(args, "seeders", False) and getattr(args, "tor", None):
        sys.exit("--seeders asks BitTorrent's network directly over UDP, which Tor can't carry. Leave out one of them.")
    if getattr(args, "by_name", False) and getattr(args, "tor", None):
        sys.exit(
            "--by-name can't send its searches through Tor yet, so it would show search sites "
            "this computer's address. Leave out one of them."
        )


def mark_standard_torrents(links, path, size):
    """Note which magnet links are the standard torrent of this very file (see TORRENTS.md)."""
    from . import torrent as tt

    mags = [lk for lk in links if tt.magnet_infohash(lk["url"]) and not lk.get("note")]
    if not mags or not path or not size:
        return
    try:
        ih = tt.infohash(tt.standard_info(path, size)[0])
    except (OSError, ValueError):
        return
    for lk in mags:
        lk["note"] = "the standard torrent of this file" if tt.magnet_infohash(lk["url"]) == ih else "a torrent"


def fetch_torrent(url, timeout=30):
    """Download and read a small .torrent file, directly (never through Tor)."""
    from . import torrent as tt

    if link_problem(url) or not downloadable(url):
        raise tt.TorrentError("not a web address")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read(tt.MAX_TORRENT + 1)
    if len(data) > tt.MAX_TORRENT:
        raise tt.TorrentError("too big to be a .torrent file")
    return tt.parse_torrent(data)


async def torrent_copies(node, path, size, hashes, fetch=fetch_torrent):
    """Torrents that hold this very file, found by its first piece and confirmed against every piece
    of your copy, so nothing is downloaded but the .torrent files. Returns (magnet links found,
    .torrent addresses that couldn't be read)."""
    from . import torrent as tt

    loop = asyncio.get_running_loop()
    keys = await loop.run_in_executor(None, tt.local_keys, path, size, hashes.get("sha1"))
    out, seen = [], set()
    for key in sorted(keys):
        for lk in await node.lookup(dht_key("btpiece", key)):
            if lk["url"] in seen:
                continue
            seen.add(lk["url"])
            try:
                t = await loop.run_in_executor(None, fetch, lk["url"])
            except Exception as e:
                out.append({"url": lk["url"], "checked": None, "note": f"couldn't read that torrent ({e})"})
                continue
            for f, k in tt.torrent_keys(t):
                if k != key:
                    continue
                ok, rest = await loop.run_in_executor(None, tt.verify_file, t, f, path)
                if not ok:
                    continue
                note = "its pieces match your file" + (f", except the last {rest} bytes" if rest else "")
                out.append({"url": tt.magnet_for(t, f), "checked": None, "via": "torrent", "note": note})
    return [lk for lk in out if lk["url"].startswith("magnet:")], [
        lk for lk in out if not lk["url"].startswith("magnet:")
    ]


async def cmd_lookup(args):
    seeders_need_no_tor(args)
    db = LocalDB()
    lookups = chosen_plugins(args.plugins, "lookup", args.use, args.skip)
    targets, from_folders = [], set()
    for target in args.target:
        if os.path.isdir(target):
            found = list(walk_files(target))
            targets += found
            from_folders.update(found)
            continue
        why = target_problem(target)
        if why:
            print(f"skipped {target}: {why}")
        else:
            targets.append(target)
    if not targets:
        sys.exit("Nothing to look up.")
    unknown = looked = with_links = shared = 0
    nameless = []  # files nothing was found for, for --by-name
    inside = {}  # sha256 -> links into archives found in this run
    node = await client_node(args, db)
    out = JsonLines(getattr(args, "json", None))
    for i, target in enumerate(targets, 1):
        if len(targets) > 1:
            progress(i, len(targets), "looking up file", keep=False)
        try:
            hashes, size, path = resolve_target(target)
        except OSError as e:
            clear_progress()
            print(f"skipped {target}: can't read it ({e})")
            continue
        links = await node.lookup_file(hashes)
        from_plugins = await lookup_plugin_links(lookups, hashes, size, links, args.allow_private)
        links += from_plugins
        if args.torrents and path:
            found, broken = await torrent_copies(node, path, size, hashes)
            known = {lk["url"] for lk in links}
            links += [lk for lk in found if lk["url"] not in known]
        else:
            broken = []
        looked += 1
        with_links += bool(links)
        if (not links or getattr(args, "search_known", False)) and path and size is not None:
            nameless.append((path, hashes, size))
        if not links and target in from_folders:
            unknown += 1
            out.write(path or target, hashes, size, [], "hash")
            continue
        clear_progress()
        print(f"{path or target}")
        for lk in broken:
            print(f"  skipped {lk['url']}: {lk['note']}")
        if args.check and size is not None:
            for lk in links:
                res = check_link(lk["url"], hashes, size, max_bytes=args.max_check, local=path)
                if res.checked:
                    db.add_check("sha256:" + hashes["sha256"], lk["url"], res.ok, res.reason)
                    if res.ok:
                        db.set_stamps("sha256:" + hashes["sha256"], lk["url"], res.stamps)
                    lk["checked"] = time.time() if res.ok else None
                    lk["note"] = "matches now" if res.ok else res.reason
        if from_plugins and not args.no_share:
            shared += await share_plugin_finds(node, hashes, size, from_plugins)
        if links and not args.no_share:
            await index_archive(node, path, links, inside, db=db, archive_hash=hashes.get("sha256"))
        if not links:
            print("  no known links")
            out.write(path or target, hashes, size, [], "hash")
            continue
        mark_standard_torrents(links, path, size)
        if args.seeders:
            await count_seeders(links)
        for lk in links:
            state = f"checked {fmt_time(lk['checked'])}" if lk.get("checked") else "unchecked"
            extra = [state] + ([f"held by {lk['holders']} node(s)"] if lk.get("holders") else [])
            if lk.get("via"):
                extra.append(f"from {lk['via']}")
            note = f" ({lk['note']})" if lk.get("note") else ""
            print(f"  {show_link(lk['url'])}  [{', '.join(extra)}]{note}")
            if lk.get("page"):
                print(f"      found on {show_link(lk['page'])}")
        n, sites = safety_summary(links)
        print(f"  {n} checked link(s) on {sites} site(s)")
        out.write(path or target, hashes, size, links, "hash")
    clear_progress()
    if looked > 1 or from_folders:
        hidden = f" (the {unknown} from folders without any aren't listed)" if unknown else ""
        print(f"{with_links} of {looked} file(s) have known links{hidden}.")
    for lp in lookups:
        line = call_plugin(lp, "summary")
        if line:
            print(line)
    if shared:
        print(f"Shared {shared} link(s) the plugins found, so the next lookup finds them on the network.")
    for path, hashes, size in nameless:
        if hashes["sha256"] in inside:
            out.write(path, hashes, size, inside[hashes["sha256"]], "inside")
    nameless = found_inside(nameless, inside)
    if args.by_name and nameless:
        namers = chosen_plugins(args.plugins, "name", args.use, args.skip)
        if not namers:
            print("\n--by-name needs a name search plugin; add --use searxng or --use archive-search.")
            out.close()
            return
        report = {}
        try:
            await find_by_name(node, db, namers, nameless, args, inside=inside, report=report)
        finally:
            for path, hashes, size in nameless:
                if path in report:
                    out.write(path, hashes, size, report[path], "name")
    out.close()
    if out.path:
        print(f"Wrote what was found to {out.path}.")


class JsonLines:
    """lookup --json: one JSON object per line, written as each file is done, so a run that's
    stopped part way still leaves what it found. A file can get a second line later in the run
    (found by name, or inside an archive); the last line for a path is the one to go by."""

    LINK_FIELDS = ("url", "checked", "seen", "size", "via", "page", "holders", "note", "hash")

    def __init__(self, path):
        self.path = path
        self.f = open(path, "w", encoding="utf-8") if path else None

    def write(self, path, hashes, size, links, how):
        if not self.f:
            return
        rec = {
            "path": os.path.abspath(path) if os.path.exists(path) else path,
            "sha256": hashes.get("sha256"),
            "sha1": hashes.get("sha1"),
            "size": size,
            "found_by": how if links else None,
            "links": [{k: lk.get(k) for k in self.LINK_FIELDS if lk.get(k) is not None} for lk in links],
        }
        self.f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.f.flush()

    def close(self):
        if self.f:
            self.f.close()
            self.f = None


def found_inside(files, inside):
    """Report the files that turned up inside an archive found later in the same run,
    and return the rest."""
    rest, hits = [], []
    for path, hashes, size in files:
        (hits if hashes["sha256"] in inside else rest).append((path, hashes, size))
    if hits:
        print(f"\nFound {len(hits)} more file(s) inside archives this lookup found:")
        for path, hashes, _size in hits:
            print(f"  {path}")
            print(f"    {show_link(inside[hashes['sha256']][0]['url'])}")
    return rest


SITE_GAP = 10  # seconds between two name searches on the same site
NAME_PAGES = 5  # result pages read for links to the file, per search
PAGE_SITES = 4  # result pages read at once, each from a different site
MAX_PAGE = 2 << 20

_PERSONAL = re.compile(
    r"secret|token|passw|credential|private|statement|invoice|receipt|payslip|paystub|salary|"
    r"\btax|bank|passport|licen[cs]e|resume|\bcv\b|medical|@",
    re.IGNORECASE,
)


def name_problem(name):
    """Why a file's name shouldn't be searched for, or None. Leaves out names that look personal
    or carry account, order or ID numbers, and names too plain to find anything."""
    stem, ext = os.path.splitext(name)
    if not ext or len(stem) < 4:
        return "too plain to search for"
    if re.search(r"[0-9a-fA-F]{16,}", name):
        return "has a long code in it"
    if re.search(r"\d{6,}", name):
        return "has a long number in it, like an account or order number"
    if _PERSONAL.search(name):
        return "looks personal"
    return None


def same_name(url, name):
    """Does this address end in a file with this name (ignoring case)?"""
    path = urllib.parse.urlsplit(url).path
    return urllib.parse.unquote(path.rsplit("/", 1)[-1]).lower() == name.lower()


def names_in_query(url, name):
    """Does this address name the file in its query, like download.php?file=NAME?"""
    for _, v in urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query):
        if v.replace("\\", "/").rsplit("/", 1)[-1].lower() == name.lower():
            return True
    return False


class _Hrefs(html.parser.HTMLParser):
    """The links on a page, with the text each one shows, and the parts GitHub loads in later."""

    def __init__(self):
        super().__init__()
        self.hrefs = []  # (href, text shown, download= name)
        self.fragments = []
        self._open = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a":
            if self._open:
                self.hrefs.append(self._done())
            self._open = [a.get("href") or "", [], a.get("download") or ""] if a.get("href") else None
        elif tag == "include-fragment" and a.get("src"):
            self.fragments.append(a["src"])

    def handle_data(self, data):
        if self._open:
            self._open[1].append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._open:
            self.hrefs.append(self._done())

    def _done(self):
        href, text, download = self._open
        self._open = None
        return href, " ".join("".join(text).split()), download

    def close(self):
        super().close()
        if self._open:
            self.hrefs.append(self._done())


def _read_page(url, timeout):
    """(html, final address) of a web page, or None if it can't be read."""
    if not downloadable(url) or link_problem(url):
        return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with opener.open(req, timeout=timeout) as resp:
            if "html" not in (resp.headers.get("Content-Type") or "").lower():
                return None
            body = resp.read(MAX_PAGE).decode("utf-8", "replace")
            return body, resp.geturl()
    except Exception:  # a page that breaks off midway (http.client.IncompleteRead), or any other failure
        return None


def _links_to(body, base, name):
    """Links in this html that lead to a file with this name, and GitHub's later-loaded parts."""
    parser = _Hrefs()
    try:
        parser.feed(body)
        parser.close()
    except Exception:
        return [], []
    want = name.lower()
    out = []
    for h, text, download in parser.hrefs:
        u = urllib.parse.urljoin(base, h)
        # the address ends in the name, names it in its query, or the link shows the name
        if (same_name(u, name) or names_in_query(u, name) or text.lower() == want or download.lower() == want) and (
            not link_problem(u) and u not in out
        ):
            out.append(u)
    frags = [urllib.parse.urljoin(base, f) for f in parser.fragments]
    return out, frags


GITHUB_FRAGMENTS = 5  # release lists GitHub loads after the page, read per result page


def links_on_page(url, name, timeout=20):
    """Links on a web page that lead to a file with this name, or None if the page can't be read.
    GitHub's release pages load their files' list afterwards, so that list is read too."""
    page = _read_page(url, timeout)
    if page is None:
        return None
    body, base = page
    out, frags = _links_to(body, base, name)
    if urllib.parse.urlsplit(base).hostname in ("github.com", "www.github.com"):
        assets = [
            f for f in frags if urllib.parse.urlsplit(f).hostname == "github.com" and "/releases/expanded_assets/" in f
        ]
        for f in assets[:GITHUB_FRAGMENTS]:
            more = _read_page(f, timeout)
            if more:
                out += [u for u in _links_to(*more, name)[0] if u not in out]
    return out


def github_archives(url, name):
    """GitHub names the zips and tarballs it makes of a repository REPO-REF.zip, like
    Flash-CHIP-master.zip, and no page links to that name. From a result on that repository,
    the addresses that download it."""
    parts = urllib.parse.urlsplit(url)
    if parts.hostname not in ("github.com", "www.github.com"):
        return []
    bits = [b for b in parts.path.split("/") if b]
    if len(bits) < 2:
        return []
    owner, repo = bits[0], bits[1]
    low = name.lower()
    for ext in (".zip", ".tar.gz"):
        if low.startswith(repo.lower() + "-") and low.endswith(ext) and len(low) > len(repo) + 1 + len(ext):
            ref = name[len(repo) + 1 : -len(ext)]
            if not re.fullmatch(r"[A-Za-z0-9._-]+", ref):
                return []
            q = urllib.parse.quote
            top = f"https://github.com/{q(owner)}/{q(repo)}/archive/refs"
            return [f"{top}/heads/{ref}{ext}", f"{top}/tags/{ref}{ext}", f"{top}/tags/v{ref}{ext}"]
    return []


def raw_address(url):
    """A code host's page that shows one file (github.com/OWNER/REPO/blob/REF/PATH) as the
    address that downloads that file; any other address as it is."""
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    bits = parts.path.split("/")
    if host in ("github.com", "www.github.com") and len(bits) > 5 and bits[3] == "blob":
        return "https://raw.githubusercontent.com/" + "/".join(bits[1:3] + bits[4:])
    if host in ("gitlab.com", "codeberg.org"):
        for page, raw in (("/-/blob/", "/-/raw/"), ("/src/branch/", "/raw/branch/"), ("/src/tag/", "/raw/tag/")):
            if page in parts.path:
                return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path.replace(page, raw, 1), "", ""))
    return url


def name_candidates(results, name, read_page=links_on_page, log=None, pages=None, origin=None):
    """From a search's results, the addresses to try: results that are the file itself, then links
    to the file on the first few result pages. log, if given, gets (page, links found or None)
    for each page read. origin, if given, gets the page each address was found on, for the
    addresses that came from a page rather than being a result themselves."""
    origin = {} if origin is None else origin
    direct = [u for u in results if same_name(u, name)]
    out = []
    for u in direct:
        raw = raw_address(u)
        if raw not in out:
            out.append(raw)
            if raw != u:
                origin.setdefault(raw, u)  # the code host's page that shows the file
    for u in results:
        for c in github_archives(u, name):
            if c not in out:
                out.append(c)
                origin.setdefault(c, u)
    to_read = [u for u in results if u not in direct][: pages or NAME_PAGES]
    for u, got in read_pages(to_read, name, read_page):
        if log is not None:
            log.append((u, got))
        for c in got or []:
            raw = raw_address(c)
            if raw not in out:
                out.append(raw)
                origin.setdefault(raw, u)
    return out


def read_pages(urls, name, read_page=links_on_page):
    """Each page's links to the file, in the order given. Pages on different sites are read at the
    same time, up to PAGE_SITES at once; pages on one site are read one after another, so no site
    gets more than one request from hashlinks at a time. A page that can't be read gives None."""
    by_site = {}
    for u in urls:
        by_site.setdefault(site_of(u), []).append(u)

    def read_site(site_urls):
        got = {}
        for u in site_urls:
            try:
                got[u] = read_page(u, name)
            except Exception:
                got[u] = None
        return got

    got = {}
    if len(by_site) <= 1:
        for site_urls in by_site.values():
            got.update(read_site(site_urls))
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(PAGE_SITES, len(by_site))) as pool:
            for done in pool.map(read_site, by_site.values()):
                got.update(done)
    return [(u, got[u]) for u in urls]


class SiteClock:
    """When each site may next be asked, so no site gets more than one search every SITE_GAP seconds."""

    def __init__(self, gap=None):
        self.gap = SITE_GAP if gap is None else gap
        self.next = {}

    def wait(self, site):
        return max(0.0, self.next.get(site, 0.0) - time.monotonic())

    def used(self, site, at_least=None):
        self.next[site] = time.monotonic() + max(self.gap, at_least or 0)


def own_work(path):
    from hashlinks.own import probably_own

    return probably_own(path)


def confirm_names(to_send, skipped, recipients, ask=input, own=()):
    """Show exactly what would be sent and where, and go on only if the person types y."""
    print()
    print("WARNING: --by-name sends file names to outside search services.")
    print("Those services see each name, and the address of this computer. Names can be personal,")
    print("so read the list. Only names are sent: never a file, never a hash. Matches are downloaded")
    print("and compared with your copy before anything is shared.")
    print("\nThe names go to:")
    for line in recipients:
        print(f"  - {line}")
    print("Result pages are opened to look for the file, and matches are downloaded,")
    print("so those sites see this computer's address too.")
    print(f"\nWould send up to {len(to_send)} name(s):")
    for n in to_send[:50]:
        print(f"  {n}")
    if len(to_send) > 50:
        print(f"  ...and {len(to_send) - 50} more")
    if skipped:
        print(f"Left out {len(skipped)} name(s):")
        for n, why in skipped[:20]:
            print(f"  {n}  ({why})")
        if len(skipped) > 20:
            print(f"  ...and {len(skipped) - 20} more")
    if own:
        print(f"Not searching for {len(own)} file(s) that look like your own work (--search-all searches them too):")
        for n, why in own[:20]:
            print(f"  {n}  ({why})")
        if len(own) > 20:
            print(f"  ...and {len(own) - 20} more")
    try:
        answer = ask("Type y to send these names, anything else to stop: ")
    except EOFError:
        answer = ""
    return answer.strip().lower() == "y"


async def find_by_name(node, db, plugins, files, args, clock=None, ask=input, inside=None, report=None):
    """Search for files by name, check every hit against the file, and share the ones that match.
    files is [(path, hashes, size)]. Returns {path: [matching urls]}."""
    clock = clock or SiteClock()
    sites = [(p, s) for p in plugins for s in (call_plugin(p, "sites") or [])]
    if not sites:
        print("No name search plugin could start, so nothing was searched.")
        return {}
    to_send, skipped, todo, own = [], [], [], []
    search_all = getattr(args, "search_all", False)
    include = {n.lower() for n in (getattr(args, "include", None) or [])}
    for path, hashes, size in files:
        name = os.path.basename(path)
        why = None if name.lower() in include else name_problem(name)
        mine = None if why or search_all or name.lower() in include else own_work(path)
        if why:
            skipped.append((name, why))
        elif mine:
            own.append((name, mine))
        else:
            todo.append((path, hashes, size))
            if name not in to_send:
                to_send.append(name)
    if not todo:
        print("Every name was left out, so nothing was searched:")
        for n, why in (skipped + own)[:20]:
            print(f"  {n}  ({why})")
        if own:
            print("--search-all searches for the ones that look like your own work too.")
        return {}
    recipients = [line for p in plugins for line in (call_plugin(p, "recipients") or [])]
    if not confirm_names(to_send, skipped, recipients, ask=ask, own=own):
        print("Nothing was sent.")
        return {}
    loop = asyncio.get_running_loop()
    found, searches, unsearched = {}, 0, 0
    verbose = getattr(args, "verbose", False)
    sha, copies = {path: hashes["sha256"] for path, hashes, _ in todo}, 0
    inside = {} if inside is None else inside
    # archives first: finding one can find the files that came out of it without searching for them
    todo.sort(key=lambda t: not is_packed(t[0]))
    for i, (path, hashes, size) in enumerate(todo, 1):
        name = os.path.basename(path)
        tried = set()
        # sites can drop out along the way, when they keep refusing
        sites = [(p, s) for p in plugins for s in (call_plugin(p, "sites") or [])]
        if not sites:
            print("Every search site stopped answering, so the rest weren't searched.")
            break
        print(f"{name}  ({i}/{len(todo)})")
        if hashes["sha256"] in inside:
            found[path] = [lk["url"] for lk in inside[hashes["sha256"]]]
            unsearched += 1
            print(f"  found {show_link(found[path][0])}, so it wasn't searched for")
            continue
        twin = next((q for q in found if sha.get(q) == hashes["sha256"]), None)
        if twin:
            # the same file under another name, like an .apk renamed to .zip
            found[path] = found[twin]
            copies += 1
            print(f"  it's the same file as {os.path.basename(twin)}, which was found, so it wasn't searched for")
            continue
        while len(tried) < len(sites):
            # the site that's free soonest; a site that was just asked waits SITE_GAP seconds
            # sites that cost something go last, so they're only asked when the free ones found nothing
            free = [ps for ps in sites if ps not in tried and not getattr(ps[0], "last_resort", False)]
            left = free or [ps for ps in sites if ps not in tried]
            # the site free soonest; of sites free now, the one asked longest ago
            p, site = min(left, key=lambda ps: (clock.wait(ps[1]), clock.next.get(ps[1], 0.0)))
            tried.add((p, site))
            await asyncio.sleep(clock.wait(site))
            clock.used(site, call_plugin(p, "gap", site))
            searches += 1
            results = await loop.run_in_executor(None, plugin_urls, p, "search", site, name, size, hashes)
            results = [u for u in results if downloadable(u) and not link_problem(u, args.allow_private)]
            pages = []
            origin = {}
            try:
                if getattr(p, "results_are_files", False):
                    # the plugin already matched these to the file by hash, whatever they're called there
                    cands = list(dict.fromkeys(results))
                else:
                    from hashlinks.plugins.names import items_holding

                    held = await loop.run_in_executor(None, items_holding, results, name, hashes)
                    cands = await loop.run_in_executor(
                        None, name_candidates, results, name, links_on_page, pages, getattr(p, "pages", None), origin
                    )
                    cands = held + [u for u in cands if u not in held]
            except Exception as e:  # one bad page shouldn't end the whole search
                print(f"  couldn't read the result pages from {site}: {e}")
                cands = [u for u in results if same_name(u, name)]
            good, checks = [], []
            for u in cands:
                res = await loop.run_in_executor(
                    None,
                    lambda u=u, h=hashes, n=size, p=path: check_link(u, h, n, max_bytes=args.max_check, local=p),
                )
                checks.append((u, res))
                if res.checked:
                    db.add_check("sha256:" + hashes["sha256"], u, res.ok, res.reason)
                if res.ok:
                    good.append(u)
            via = getattr(p, "used", {}).get(site, site)
            shown = site if via == site else f"{site} (through {via})"
            why = call_plugin(p, "note", site)
            unread = sum(1 for _, got in pages if got is None)
            unrelated = call_plugin(p, "unrelated", site) or []
            if why and not results:
                print(f"  {shown}: {why}" if unrelated else f"  {shown}: no results; {why}")
            else:
                opened = f", {len(pages) - unread} of {len(pages)} page(s) opened" if pages else ""
                skipped = f" ({len(unrelated)} more about something else)" if unrelated else ""
                print(
                    f"  {shown}: {len(results)} result(s){skipped}{opened}, "
                    f"{len(cands)} link(s) to the file, {len(good)} match"
                )
            if verbose:
                for line in call_plugin(p, "query_urls", site) or []:
                    print(f"      asked {line}")
                read = dict(pages)
                for u in results:
                    if same_name(u, name):
                        note = "the file itself"
                    elif u not in read:
                        note = "not opened"
                    elif read[u] is None:
                        note = "couldn't be opened"
                    else:
                        note = f"{len(read[u])} link(s) to the file"
                    print(f"      {u}  ({note})")
                for u in unrelated:
                    print(f"      {u}  (about something else, not opened)")
                for u, res in checks:
                    print(f"      tried {u}: {'matches' if res.ok else res.reason or 'no match'}")
            if good:
                now = time.time()
                found[path] = good
                from hashlinks.plugins.names import item_page

                links = [
                    {"url": u, "checked": now, "size": size, "via": p.name, "page": origin.get(u) or item_page(u)}
                    for u in good
                ]
                if report is not None:
                    report[path] = links
                await node.announce("sha256:" + hashes["sha256"], links)
                for u in good:
                    print(f"  found {u}")
                await index_archive(node, path, links, inside, db=db, archive_hash=hashes["sha256"])
                break
    for path, hashes, _ in todo:
        twin = next((q for q in found if q != path and sha.get(q) == hashes["sha256"]), None)
        if twin and path not in found:
            # searched for before its copy was found under another name
            found[path] = found[twin]
            print(f"{os.path.basename(path)} is the same file as {os.path.basename(twin)}, which was found")
    print(f"\nFound {len(found)} of {len(todo)} file(s) by name, in {searches} search(es).")
    if found:
        print("The matches were checked against your copies and shared, so the next lookup finds them by hash.")
    if unsearched:
        print(f"{unsearched} of them were in archives it found, so their names were never sent.")
    if copies:
        print(f"{copies} of them were copies of files it found under another name, so their names were never sent.")
    for p in plugins:
        line = call_plugin(p, "summary")
        if line:
            print(line)
    return found


def progress(i, n, what, keep=True):
    """A one-line counter that rewrites itself, only when someone is watching."""
    if sys.stdout.isatty():
        print(f"\r  {what} {i}/{n}", end="" if i < n or not keep else "\n", flush=True)


def clear_progress():
    """Wipe a counter line before printing something else in its place."""
    if sys.stdout.isatty():
        print("\r\033[K", end="", flush=True)


async def cmd_scan(args):
    db = LocalDB()
    sources = chosen_plugins(args.plugins, "scan", args.use, args.skip)
    found, scanned, by_plugin = [], 0, {}
    for p in walk_files(args.folder):
        scanned += 1
        urls = []
        for src in sources:
            # links that could never be shared (private addresses, passwords in them) are left out here
            got = [u for u in plugin_urls(src, "urls_for", p) if not link_problem(u, args.allow_private)]
            if got:
                by_plugin[src.name] = by_plugin.get(src.name, 0) + 1
                urls += got
        urls = list(dict.fromkeys(urls))
        if urls:
            found.append((p, urls))
    print(f"{len(found)} of {scanned} file(s) remember where they were downloaded from.")
    if by_plugin:
        print("Found by: " + ", ".join(f"{name} ({n})" for name, n in by_plugin.items()))
    for src in sources:
        line = call_plugin(src, "summary")
        if line:
            print(line)
    if not found:
        print("Looked with these plugins:")
        for src in sources:
            print(f"  {src.name}: {src.description}")
        print("`hashlinks plugins` lists them all. You can still add links yourself: hashlinks add FILE URL")
        return
    if not args.announce:
        shown = found if args.all or len(found) <= 12 else found[:10]
        for p, urls in shown:
            print(f"{p}\n  " + "\n  ".join(urls))
        if len(shown) < len(found):
            print(f"...and {len(found) - len(shown)} more (add --all to list every file)")
        print(
            "Nothing was shared. To check these addresses and share the ones that still match:\n"
            f"  hashlinks scan {shell_arg(args.folder)} --announce"
        )
        return
    node = await client_node(args, db)
    loop = asyncio.get_running_loop()
    jobs = []
    for p, urls in found:
        try:
            hashes, size = await loop.run_in_executor(None, file_hashes, p)
        except OSError as e:
            print(f"skipped {p}: can't read it ({e})")
            continue
        jobs += [(p, hashes, size, u) for u in urls]
    # a few downloads at a time; each one is small next to what a browser does
    sem = asyncio.Semaphore(4)
    done = 0

    async def check(job):
        nonlocal done
        p, hashes, size, url = job
        async with sem:
            res = await loop.run_in_executor(
                None, lambda: check_link(url, hashes, size, max_bytes=args.max_check, local=p)
            )
        if res.checked:
            db.add_check("sha256:" + hashes["sha256"], url, res.ok, res.reason)
            if res.ok:
                db.set_stamps("sha256:" + hashes["sha256"], url, res.stamps)
        done += 1
        progress(done, len(jobs), "checking link")
        return job, res

    results = await asyncio.gather(*(check(j) for j in jobs))
    matched, failed = {}, []
    for (p, hashes, size, url), res in results:
        if res.ok:
            matched.setdefault(p, (hashes, size, []))[2].append(url)
        else:
            failed.append((p, url, res.reason))
    now = time.time()
    stored, lost = 0, 0
    for i, (hashes, size, urls) in enumerate(matched.values(), 1):
        label = "sha256:" + hashes["sha256"]
        for url in urls:
            db.add_mine(label, url, size, now, "matches")
        took = await node.announce(label, [{"url": u, "checked": now, "size": size} for u in urls])
        stored += len(urls) if took else 0
        lost += 0 if took else 1
        progress(i, len(matched), "sharing file")
    print(f"Checked {len(jobs)} link(s): {sum(len(v[2]) for v in matched.values())} still match.")
    if failed:
        print(f"Left out {len(failed)} that didn't:")
        for p, _url, why in failed[:5]:
            print(f"  {p}: {why}")
        if len(failed) > 5:
            print(f"  ...and {len(failed) - 5} more")
    print(f"Announced {stored} checked link(s).")
    if lost:
        print(f"No node took the links for {lost} file(s), so they weren't shared. Run the same command again later.")


def shell_arg(s):
    """s as it would be typed in a terminal: unquoted when that's safe."""
    if re.fullmatch(r"[\w@%+=:,./\\~-]+", s):
        return s
    return f'"{s}"' if os.name == "nt" else shlex.quote(s)


async def safe_report(
    node,
    db,
    files,
    min_sites=2,
    recheck_days=30,
    budget=5 << 30,
    trust_others=False,
    max_check=1 << 30,
    out=print,
    lookups=(),
    allow_private=False,
    scans=(),
    show_all=False,
    folder=None,
    freeing=False,
    full_checks=False,
):
    """Sort files by how safely they could be deleted. Nothing is ever deleted.

    Scan plugins add the places this computer remembers files coming from. Those are
    checked like any other link, but never announced: sharing them is up to you."""
    groups = {"safe": [], "some": [], "none": [], "skipped": []}
    local_found, local_matched = 0, 0
    fresh = recheck_days * 86400
    spent = 0
    for path in files:
        try:
            hashes, size = file_hashes(path)
        except OSError as e:
            groups["skipped"].append((path, f"can't read: {e}"))
            continue
        label = "sha256:" + hashes["sha256"]
        links = await node.lookup_file(hashes)
        links += await lookup_plugin_links(lookups, hashes, size, links, allow_private)
        seen = {lk["url"] for lk in links}
        local = []
        for src in scans:
            for u in plugin_urls(src, "urls_for", path):
                if u not in seen and not link_problem(u, allow_private):
                    seen.add(u)
                    local.append(u)
                    links.append({"url": u, "checked": None, "via": src.name, "size": size})
        local_found += bool(local)
        confirmed, others, unchecked, budget_hit, local_ok = set(), set(), 0, False, False
        good_urls = {}
        # archives first, then links someone checked recently
        links.sort(key=lambda lk: (not is_archive(lk["url"]), -(lk["checked"] or 0)))
        for lk in links:
            url, site = lk["url"], site_of(lk["url"])
            if not downloadable(url):
                unchecked += 1
                continue
            if site in confirmed:
                continue
            if len(confirmed) >= min_sites:
                break
            prev = db.last_check(label, url)
            if prev and time.time() - prev[0] < fresh:
                if prev[1]:
                    confirmed.add(site)
                    good_urls.setdefault(site, url)
                    local_ok = local_ok or url in local
                continue
            if spent + size > budget:
                budget_hit = True
                if trust_others and lk.get("checked") and time.time() - lk["checked"] < fresh:
                    others.add(site)
                continue
            loop = asyncio.get_running_loop()
            res = None
            if prev and prev[1] and not full_checks:
                stamps = db.stamps(label, url)
                res = await loop.run_in_executor(None, lambda u=url, p=path, n=size, st=stamps: spot_check(u, p, n, st))
            if res is None:
                res = await loop.run_in_executor(
                    None, lambda u=url, h=hashes, n=size, p=path: check_link(u, h, n, max_bytes=max_check, local=p)
                )
                if res.ok:
                    db.set_stamps(label, url, res.stamps)
            spent += res.nbytes
            if res.checked:
                db.add_check(label, url, res.ok, res.reason)
            if res.ok:
                confirmed.add(site)
                good_urls.setdefault(site, url)
                local_ok = local_ok or url in local
            elif not res.checked and trust_others and lk.get("checked") and time.time() - lk["checked"] < fresh:
                others.add(site)
        local_matched += local_ok
        sites = confirmed | (others if trust_others else set())
        entry = (
            path,
            size,
            sorted(confirmed),
            sorted(others - confirmed),
            unchecked,
            budget_hit,
            [good_urls[s] for s in sorted(good_urls)],
            hashes,
        )
        if len(sites) >= min_sites:
            groups["safe"].append(entry)
        elif sites or unchecked:
            groups["some"].append(entry)
        elif budget_hit:
            groups["skipped"].append((path, "download limit reached before any copy was confirmed"))
        else:
            groups["none"].append(entry)

    def show(title, entries, limit=None):
        if not entries:
            return
        total = sum(e[1] for e in entries)
        out(f"\n{title}: {len(entries)} file(s), {fmt_size(total)}")
        shown = entries if limit is None or show_all or len(entries) <= limit + 2 else entries[:limit]
        for path, _size, conf, oth, unch, *_ in shown:
            bits = []
            if conf:
                bits.append("confirmed on " + ", ".join(conf))
            if oth:
                bits.append("others say " + ", ".join(oth))
            if unch:
                bits.append(f"{unch} unchecked link(s)")
            out(f"  {path}" + (f"  ({'; '.join(bits)})" if bits else ""))
        if len(shown) < len(entries):
            out(f"  ...and {len(entries) - len(shown)} more (add --all to list every file)")

    n = {k: len(v) for k, v in groups.items()}
    out(
        f"{n['safe']} safe to delete, {n['some']} with some copies, {n['none']} with no known copy"
        + (f", {n['skipped']} not sorted" if n["skipped"] else "")
    )
    show(f"Safe to delete (exact copies on {min_sites}+ sites)", groups["safe"])
    show(
        f"On fewer than {min_sites} sites (keep these)" if min_sites > 1 else "Unconfirmed copies only (keep these)",
        groups["some"],
    )
    show("No known copy anywhere (keep these)", groups["none"], limit=10)
    if groups["skipped"]:
        out(f"\nNot sorted: {len(groups['skipped'])} file(s)")
        for path, why in groups["skipped"]:
            out(f"  {path}: {why}")
    for lp in lookups:
        line = call_plugin(lp, "summary")
        if line:
            out(line)
    out(f"\nDownloaded {fmt_size(spent)} to confirm copies." + ("" if freeing else " Nothing was deleted."))
    where = shell_arg(folder) if folder else "FOLDER"
    if freeing:
        return groups
    if n["safe"]:
        out(
            f"\nTo delete the {n['safe']} file(s) that are safe to delete, leaving a small note in place of each "
            f"so you can bring it back later:\n  hashlinks free {where}"
        )
    if local_matched:
        out(
            f"\nThis computer remembers where {local_found} of these files came from (browser history, git), "
            f"and {local_matched} are still there. Nothing was shared. To share those links so others can find them:\n"
            f"  hashlinks scan {where} --announce"
        )
    elif n["none"] and not n["safe"] and not n["some"]:
        out(
            "\nThe network is new, so most files have no known copy yet. "
            "If you know where one came from, share it:\n  hashlinks add FILE URL"
        )
    return groups


async def cmd_safe(args):
    db = LocalDB()
    lookups = chosen_plugins(args.plugins, "lookup", args.use, args.skip)
    node = await client_node(args, db)
    scans = chosen_plugins(args.plugins, "scan", args.use, args.skip)
    files = list(walk_files(args.folder, min_size=args.min_size))
    print(f"Checking {len(files)} file(s) in {args.folder}")
    await safe_report(
        node,
        db,
        files,
        min_sites=args.min_sites,
        recheck_days=args.recheck_days,
        budget=args.max_download,
        trust_others=args.trust_others,
        max_check=args.max_check,
        lookups=lookups,
        allow_private=args.allow_private,
        scans=scans,
        show_all=args.all,
        folder=args.folder,
        full_checks=args.full_check,
    )


def write_stub(path, rec):
    """Leave PATH.hashlinks: a small note that says what the file was and where to get it again."""
    stub = path + STUB
    tmp = stub + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rec, f, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, stub)
    return stub


def read_stub(stub):
    """The record in a note left by `free`, or None if it isn't one."""
    try:
        with open(stub, encoding="utf-8") as f:
            rec = json.load(f)
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(rec, dict) or rec.get("hashlinks") != 1:
        return None
    if not is_hex(rec.get("sha256"), 64) or not isinstance(rec.get("size"), int) or rec["size"] < 0:
        return None
    links = rec.get("links")
    rec["links"] = [u for u in links if isinstance(u, str)] if isinstance(links, list) else []
    return rec


async def cmd_free(args):
    db = LocalDB()
    lookups = chosen_plugins(args.plugins, "lookup", args.use, args.skip)
    scans = chosen_plugins(args.plugins, "scan", args.use, args.skip)
    node = await client_node(args, db)
    files = list(walk_files(args.folder, min_size=args.min_size))
    print(f"Checking {len(files)} file(s) in {args.folder}")
    groups = await safe_report(
        node,
        db,
        files,
        min_sites=args.min_sites,
        recheck_days=args.recheck_days,
        budget=args.max_download,
        max_check=args.max_check,
        lookups=lookups,
        allow_private=args.allow_private,
        scans=scans,
        show_all=args.all,
        folder=args.folder,
        full_checks=args.full_check,
        freeing=True,
    )
    # only files this computer downloaded and matched itself, on enough separate sites
    chosen = [e for e in groups["safe"] if len(e[2]) >= args.min_sites]
    if not chosen:
        print(f"\nNothing to free: no file has exact copies on {args.min_sites} separate sites yet.")
        return
    total = sum(e[1] for e in chosen)
    print(
        f"\n{len(chosen)} file(s), {fmt_size(total)}, can be freed. Each is deleted and a small "
        f"NAME{STUB} note is left in its place; `hashlinks restore` downloads it again."
    )
    if args.dry_run:
        print("Dry run: nothing was deleted.")
        return
    if not args.yes:
        if not sys.stdin.isatty():
            sys.exit("Nothing was deleted. Add --yes to delete without being asked.")
        if input(f"Delete these {len(chosen)} file(s)? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing was deleted.")
            return
    freed, done = 0, 0
    for path, size, _conf, _oth, _unch, _hit, urls, hashes in chosen:
        try:
            st = os.stat(path)
            again, _ = file_hashes(path)  # it must still be the file that was checked
        except OSError as e:
            print(f"  kept {path}: can't read it now ({e})")
            continue
        if again != hashes:
            print(f"  kept {path}: it changed while it was being checked")
            continue
        rec = {
            "hashlinks": 1,
            "note": "hashlinks deleted this file to free space. To get it back: hashlinks restore "
            + shell_arg(path + STUB),
            "name": os.path.basename(path),
            "size": size,
            "sha256": hashes["sha256"],
            "sha1": hashes["sha1"],
            "modified": st.st_mtime,
            "mode": stat.S_IMODE(st.st_mode),
            "links": urls,
            "freed": time.time(),
        }
        try:
            write_stub(path, rec)
            os.remove(path)
        except OSError as e:
            print(f"  kept {path}: {e}")
            continue
        for url in urls:
            db.add_mine("sha256:" + hashes["sha256"], url, size, time.time(), "freed")
        freed += size
        done += 1
    print(f"Freed {fmt_size(freed)}: deleted {done} file(s), each with a note left in its place.")
    print(f"To bring them back: hashlinks restore {shell_arg(args.folder)}")
    print(
        "A running `hashlinks node` keeps their links shared, and warns you if a site stops serving one, "
        "while there's still another copy."
    )


def find_stubs(targets):
    """Notes named by targets: a note, the file it stands for, or every note under a folder."""
    stubs, missing = [], []
    for t in targets:
        if os.path.isdir(t):
            stubs += list(walk_files(t, stubs=True))
        elif t.endswith(STUB) and os.path.isfile(t):
            stubs.append(t)
        elif os.path.isfile(t + STUB):
            stubs.append(t + STUB)
        else:
            missing.append(t)
    return list(dict.fromkeys(stubs)), missing


async def cmd_restore(args):
    stubs, missing = find_stubs(args.target)
    for t in missing:
        print(f"skipped {t}: no {STUB} note there")
    records = []
    for stub in stubs:
        rec = read_stub(stub)
        if rec is None:
            print(f"skipped {stub}: not a note hashlinks can read")
        else:
            records.append((stub, rec))
    if not records:
        sys.exit("Nothing to restore." if not args.list else "No freed files there.")
    total = sum(r["size"] for _, r in records)
    if args.list:
        failed = {(h, u) for h, u, _s, _c, st in LocalDB().mine() if st == "failed"}
        for stub, rec in records:
            freed = time.strftime("%Y-%m-%d", time.localtime(rec.get("freed") or 0))
            dead = sum(("sha256:" + rec["sha256"], u) in failed for u in rec["links"])
            note = f", {dead} of them stopped working" if dead else ""
            print(f"  {stub[: -len(STUB)]}  {fmt_size(rec['size'])}, freed {freed}, {len(rec['links'])} link(s){note}")
        print(
            f"{len(records)} freed file(s), {fmt_size(total)}. "
            "`hashlinks restore` with the same paths brings them back."
        )
        return
    db = LocalDB()
    node = None
    joined = False
    done, got = 0, 0
    for i, (stub, rec) in enumerate(records, 1):
        dest = stub[: -len(STUB)]
        hashes = {"sha256": rec["sha256"]}
        if is_hex(rec.get("sha1"), 40):
            hashes["sha1"] = rec["sha1"]
        print(f"[{i}/{len(records)}] {dest}")
        if os.path.exists(dest):
            try:
                same = file_hashes(dest)[0]["sha256"] == rec["sha256"]
            except OSError:
                same = False
            if same:
                os.remove(stub)
                print("  already there; removed the note")
                done += 1
            else:
                print("  skipped: a different file is there now")
            continue
        folder = os.path.dirname(dest) or "."
        if shutil.disk_usage(folder).free < rec["size"]:
            print(f"  skipped: not enough free space ({fmt_size(rec['size'])} needed)")
            continue
        tried = set()
        ok = False
        for attempt in range(2):
            urls = [u for u in rec["links"] if u not in tried]
            if attempt == 1:
                # the saved links failed; ask the network for newer ones
                if not joined:
                    joined = True
                    try:
                        node = await client_node(args, db)
                    except SystemExit as e:
                        print(f"  {e}")
                        node = None
                if node is None:
                    break
                urls = [lk["url"] for lk in await node.lookup_file(hashes) if lk["url"] not in tried]
            for url in urls:
                tried.add(url)
                if link_problem(url, args.allow_private) or not downloadable(url):
                    continue
                tmp = os.path.join(folder, f".{os.path.basename(dest)}.hashlinks-part")
                try:
                    with open(tmp, "wb") as f:
                        res = await asyncio.get_running_loop().run_in_executor(
                            None,
                            lambda u=url, f=f, h=hashes, n=rec["size"]: check_link(
                                # a file inside an archive needs the whole archive downloaded
                                u,
                                h,
                                n,
                                max_bytes=max(n, 1 << 30) if split_member(u)[1] else n,
                                sink=f,
                            ),
                        )
                    if res.ok:
                        os.replace(tmp, dest)
                        try:
                            os.chmod(dest, rec.get("mode") or 0o644)
                            m = rec.get("modified")
                            if isinstance(m, (int, float)):
                                os.utime(dest, (m, m))
                        except OSError:
                            pass
                        os.remove(stub)
                        print(f"  restored from {url}")
                        ok = True
                        got += rec["size"]
                        break
                    print(f"  {url}: {res.reason}")
                finally:
                    if os.path.exists(tmp):
                        os.remove(tmp)
            if ok:
                break
        if ok:
            done += 1
        else:
            print("  no working link right now; the note stays so you can try again later")
            for url in sorted(u for u in tried if u.lower().startswith("magnet:")):
                print(f"  it may be on BitTorrent: {url}")
    print(f"Restored {done} of {len(records)} file(s), {fmt_size(got)} downloaded.")
    if done < len(records):
        sys.exit(1)


async def cmd_torrent(args):
    from . import torrent as tt

    seeders_need_no_tor(args)
    files = []
    for t in args.target:
        if os.path.isdir(t):
            files += list(walk_files(t))
        elif os.path.isfile(t):
            files.append(t)
        else:
            print(f"skipped {t}: not a file or folder here")
    if not files:
        sys.exit("No files to make torrents of.")
    out = args.out or "."
    os.makedirs(out, exist_ok=True)
    if args.seed_dir:
        os.makedirs(args.seed_dir, exist_ok=True)
    db = LocalDB()
    web = {}  # links you confirmed yourself become web seeds
    for h, u, _s, _c, st in db.mine():
        if st in ("matches", "freed") and downloadable(u):
            web.setdefault(h, []).append(u)
    trackers = args.tracker or []
    loop = asyncio.get_running_loop()
    made = []
    for i, path in enumerate(files, 1):
        progress(i, len(files), "file(s) read")
        try:
            size = os.path.getsize(path)
            if size == 0:
                print(f"skipped {path}: it's empty")
                continue
            info, hx = await loop.run_in_executor(None, tt.standard_info, path, size)
        except (OSError, ValueError) as e:
            print(f"skipped {path}: {e}")
            continue
        label = "sha256:" + hx
        link = tt.magnet(tt.infohash(info), hx, size, trackers)
        tfile = os.path.join(out, os.path.basename(path) + ".torrent")
        with open(tfile, "wb") as f:
            f.write(tt.torrent_bytes(info, trackers, web.get(label, [])))
        print(path)
        print(f"  torrent: {tfile}")
        print(f"  magnet:  {link}")
        if args.seeders:
            found = [{"url": link}]
            await count_seeders(found)
            print(f"  {found[0]['note']}")
        if args.seed_dir:
            dest = os.path.join(args.seed_dir, hx)
            if not os.path.lexists(dest):
                try:
                    os.symlink(os.path.abspath(path), dest)
                except OSError as e:
                    print(f"  couldn't link it into {args.seed_dir} ({e}); rename the file in your client instead")
        made.append((label, link, size))
    if not made:
        sys.exit("No torrents made.")
    print(
        f"Made {len(made)} torrent(s). Each one is named after the file's SHA-256, so to seed one, "
        + (
            f"add it to your torrent client with {args.seed_dir} as the download folder."
            if args.seed_dir
            else "add it to your torrent client and rename its file to the real name, or use --seed-dir."
        )
    )
    if not args.announce:
        print("`--announce` shares the magnet links, so others can find the torrents by each file's hash.")
        return
    node = await client_node(args, db)
    missed = 0
    for label, link, size in made:
        db.add_mine(label, link, size, None, "unchecked")
        if not await node.announce(label, [{"url": link, "checked": None, "size": size}]):
            missed += 1
    print(f"Announced {len(made) - missed} magnet link(s).")
    if missed:
        print(f"No node took the links for {missed} file(s); a running `hashlinks node` will try again daily.")


async def cmd_import(args):
    db = LocalDB()
    plugin = args.plugins[args.source][0]()
    loop = asyncio.get_running_loop()
    try:
        raw = await loop.run_in_executor(None, lambda: list(plugin.records(args.what, args.limit))[: args.limit])
    except Exception as e:  # the archive or list couldn't be read
        sys.exit(f"Couldn't read {args.what}: {e}")
    records = []
    for label, link in raw:
        parsed = parse_hash(label) if isinstance(label, str) and ":" in label else None
        url = link.get("url") if isinstance(link, dict) else None
        if not parsed or not isinstance(url, str) or link_problem(url):
            continue
        size = link.get("size")
        records.append(
            (
                f"{parsed[0]}:{parsed[1]}",
                {"url": url, "size": size if isinstance(size, int) else None, "via": plugin.name},
            )
        )
    print(f"Found {len(records)} file(s) with a published hash.")
    if records and not args.dry_run and not getattr(args, "again", False):
        # files this computer shared lately are already on the nodes, and a running node shares them
        # again when they're due, so a seed that runs every day only spends its time on what's new
        fresh = db.announced_since([(label, lk["url"]) for label, lk in records], time.time() - IMPORTED_REFRESH)
        if fresh:
            records = [(label, lk) for label, lk in records if (label, lk["url"]) not in fresh]
            print(
                f"Skipped {len(fresh)} of them, shared from this computer in the last "
                f"{IMPORTED_REFRESH // 86400} days (--again shares them anyway)."
            )
    if not records or args.dry_run:
        for label, link in records[:20]:
            print(f"  {label}  {link['url']}")
        return
    node = await client_node(args, db, patient=True)
    grouped = {}
    for label, link in records:
        grouped.setdefault(label, []).append(link)
    done = missed = 0
    if len(grouped) > STORE_PACE:
        mins = -(-len(grouped) // STORE_PACE)
        print(f"Nodes take a few hundred files a minute from one computer, so this can take up to {mins} minutes.")
    # for imported rows, checked_at holds when they were last announced (see republish_mine);
    # 0 until a node takes them, so a running node tries the ones no node took again soon
    db.add_mine_many([(label, lk["url"], lk.get("size"), 0, "imported") for label, lk in records])
    in_a_row = 0
    taken = []
    for label, links in grouped.items():
        took = await node.announce(label, links)
        if not took:
            await asyncio.sleep(IMPORT_RETRY_WAIT)  # a node may be busy for a moment; try once more
            took = await node.announce(label, links)
        done += 1
        if took:
            taken += [(label, lk["url"]) for lk in links]
            if len(taken) >= 500:
                db.mark_announced(taken, time.time())
                taken = []
            in_a_row = 0
        else:
            missed += 1
            in_a_row += 1
            if in_a_row >= IMPORT_GIVE_UP:
                break
        if done % 100 == 0:
            print(f"  announced {done} of {len(grouped)}")
    db.mark_announced(taken, time.time())
    print(f"Announced links for {done - missed} of {len(grouped)} file(s).")
    if done < len(grouped):
        print(
            f"Stopped after {done}: no node took the last {in_a_row} files, even after joining again. "
            "Run the same import again later; sharing a file twice does no harm."
        )
    if missed:
        print(f"No node took the links for {missed} file(s); a running `hashlinks node` will try again daily.")
    print("They count as unchecked until someone downloads and confirms them.")


def held_db_path():
    return os.path.join(data_dir(), "held.sqlite")


async def cmd_held(args):
    path = held_db_path()
    if not os.path.exists(path):
        sys.exit(f"No node data at {path}. Run this on a computer that runs `hashlinks node`.")
    held = HeldStore(path)  # SQLite lets this read while the node keeps writing
    now = time.time()
    files, links, checked = 0, 0, 0
    sites, sources = {}, {}
    for key, rec in held.items():
        live = [(u, v) for u, v in rec.items() if now - (v.get("seen") or 0) < TTL]
        if not live:
            continue
        files += 1
        for url, v in live:
            links += 1
            checked += bool(v.get("checked"))
            site = site_of(url)
            sites[site] = sites.get(site, 0) + 1
            via = v.get("via") or "not named"
            sources[via] = sources.get(via, 0) + 1
            if args.list:
                print(f"{held.kinds.get(key)}\t{url}")
    held.close()
    if args.list:
        return
    print(f"This node holds {files} file(s) and {links} link(s); {checked} of the links were checked by someone.")
    if sites:
        top = sorted(sites.items(), key=lambda kv: -kv[1])[:10]
        print("Most links point at: " + ", ".join(f"{site} ({n})" for site, n in top))
        print(
            "Where they came from: "
            + ", ".join(f"{v} ({n})" for v, n in sorted(sources.items(), key=lambda kv: -kv[1]))
        )
    print(
        "Each record is kept on the 20 nodes closest to its hash, so while the network has 20 nodes or fewer, "
        "every node holds all of it."
    )


async def cmd_plugins(args):
    by_kind = {"scan": "scan", "lookup": "lookup and safe", "name": "lookup --by-name", "import": "import"}
    for kind, used_by in by_kind.items():
        names = [(n, c, o) for n, (c, o) in args.plugins.items() if c.kind == kind]
        if not names:
            continue
        print(f"\nUsed by {used_by}:")
        for name, cls, origin in names:
            state = "" if kind == "import" else (" (on)" if cls.default else " (off until --use)")
            where = "" if origin == "built-in" else f" [{origin}]"
            print(f"  {name}{state}{where}\n      {cls.description}")
    print(f"\nPlugin files are read from {plugin_dir()}")


async def cmd_node(args):
    db = LocalDB()
    node = Node(
        host=args.host,
        port=args.port,
        db=db,
        allow_private=args.allow_private,
        check_budget=args.check_budget,
        held_path=held_db_path(),
    )
    await node.start()
    print(f"hashlinks {VERSION} node {node.id[:16]} listening on {args.host}:{node.port}")
    old = os.path.join(data_dir(), "held.json")
    if os.path.exists(old):
        print("Moving what this node held into its database; this takes a minute...")
        print(f"Moved {node.load_held(old)} hash(es); the old file is now {old}.imported, which can be deleted.")
    if len(node.store):
        print(f"Holding {len(node.store)} hash(es) from before it last stopped.")
    addrs = [parse_addr(b) for b in (args.bootstrap or [])] + db.peers()
    ok = await join(node, addrs)
    if ok or addrs:
        print(
            f"Joined the network with {len(node.table)} known node(s)."
            if ok
            else "Couldn't reach any known node; waiting for others to find this one."
        )
        if ok and not node.reachable:
            print(
                f"Other nodes can't reach port {node.port}, so this node will only ask, not serve. "
                f"Forward TCP {node.port} on your router to serve others."
            )
    else:
        print("No other nodes known; this node is the first. Give others its address to join.")
    if args.check_budget:
        print(f"Checking links in the background, up to {fmt_size(args.check_budget)} a day.")
    await node.run_background()
    try:
        while True:
            await asyncio.sleep(3600)
            print(f"{time.strftime('%H:%M')} {len(node.table)} nodes known, {len(node.store)} hashes held")
    finally:
        await node.stop()


def main(argv=None):
    plugins = load_plugins()
    ap = argparse.ArgumentParser(
        prog="hashlinks",
        description=textwrap.fill(
            "hashlinks finds out which of your files can be downloaded again from elsewhere, so you know what's "
            "safe to delete. It shares only hashes (fingerprints) and links, never your files.",
            78,
        ),
        epilog=(
            "Start here:\n"
            "  hashlinks safe ~/Downloads     see what has exact copies online (deletes nothing)\n"
            "  hashlinks free ~/Downloads     delete those, leaving a note to restore each\n"
            "  hashlinks restore ~/Downloads  download freed files back\n"
            "  hashlinks scan ~/Downloads --announce\n"
            "                                 share where your files came from\n\n"
            "`hashlinks COMMAND --help` explains each command."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd")

    def net(p):
        p.add_argument(
            "--bootstrap", action="append", metavar="HOST:PORT", help="a node to join through (remembered afterwards)"
        )
        p.add_argument(
            "--tor",
            nargs="?",
            const="127.0.0.1:9050",
            metavar="HOST:PORT",
            help="send lookups and announcements through Tor (downloads never use Tor)",
        )
        p.add_argument(
            "--max-check",
            type=parse_size,
            default=1 << 30,
            metavar="SIZE",
            help="largest file to download when checking a link (default 1G)",
        )
        p.add_argument("--allow-private", action="store_true", help=argparse.SUPPRESS)

    def choose(p, kind):
        p.add_argument("--use", action="append", default=[], metavar="PLUGIN", help=f"turn on a {kind} plugin")
        p.add_argument("--skip", action="append", default=[], metavar="PLUGIN", help=f"turn off a {kind} plugin")

    def sorting(p, recheck=30):
        p.add_argument("--min-sites", type=int, default=2, help="separate sites needed to call a file safe (default 2)")
        p.add_argument(
            "--recheck-days", type=int, default=recheck, help=f"trust your own checks this long (default {recheck})"
        )
        p.add_argument(
            "--max-download",
            type=parse_size,
            default=5 << 30,
            metavar="SIZE",
            help="most to download in total while confirming copies (default 5G)",
        )
        p.add_argument("--min-size", type=parse_size, default=0, metavar="SIZE", help="skip smaller files")
        p.add_argument("--all", action="store_true", help="list every file, not just the first few of a long group")
        p.add_argument(
            "--full-check",
            action="store_true",
            help="download whole files when rechecking, instead of comparing a few pieces with your copy",
        )
        choose(p, "lookup or scan")
        net(p)

    p = sub.add_parser(
        "safe",
        help="see which files in a folder have exact copies online (deletes nothing)",
        description="Sort a folder by which files have exact copies elsewhere. Nothing is deleted.",
    )
    p.add_argument("folder")
    p.add_argument(
        "--trust-others",
        action="store_true",
        help="also count links other people checked, when you can't download them yourself",
    )
    sorting(p)
    p = sub.add_parser(
        "free",
        help="delete files with exact copies on 2+ sites, leaving a note to restore each",
        description=(
            "Delete the files that safe says are safe to delete, after asking. Each one is replaced by a small "
            f"NAME{STUB} note that `hashlinks restore` uses to download it again and check it's identical."
        ),
    )
    p.add_argument("folder")
    p.add_argument("--yes", action="store_true", help="delete without asking first")
    p.add_argument("--dry-run", action="store_true", help="show what would be freed, delete nothing")
    sorting(p, recheck=7)  # before deleting, links must have been confirmed within the week
    p = sub.add_parser(
        "restore",
        help="download freed files back to where they were",
        description=f"Bring back files that `free` deleted, from the links in their {STUB} notes.",
    )
    p.add_argument("target", nargs="+", help=f"folders, {STUB} notes, or the paths of freed files")
    p.add_argument("--list", action="store_true", help="only list the freed files")
    net(p)
    p = sub.add_parser("lookup", help="find where files can be downloaded")
    p.add_argument("target", nargs="+", help="files, folders, or hashes (sha256:..., sha1:... or bare hex)")
    p.add_argument("--check", action="store_true", help="download each link now and confirm it")
    p.add_argument(
        "--seeders",
        action="store_true",
        help="ask BitTorrent's network how many peers each torrent has (it sees your address and the torrent)",
    )
    p.add_argument(
        "--torrents",
        action="store_true",
        help="also find torrents that hold the file, by its first piece, and confirm them against your copy",
    )
    p.add_argument(
        "--by-name",
        action="store_true",
        help="search for files nothing was found for by their names, with a name search plugin "
        "(sends the names, after asking you)",
    )
    p.add_argument(
        "--search-known",
        action="store_true",
        help="with --by-name, search for files that already have links too; for testing the search "
        "sites with files you know they hold",
    )
    p.add_argument(
        "--include",
        action="append",
        metavar="NAME",
        help="with --by-name, search for this file name even if it would be left out (a long number, "
        "looks personal, too plain, or looks like your own work); give it once for each name",
    )
    p.add_argument(
        "--search-all",
        action="store_true",
        help="with --by-name, also search for files that look like your own work (sliced print jobs, "
        "CAD exports, names like BASE.stl), which are skipped by default",
    )
    p.add_argument(
        "--json",
        metavar="FILE",
        help="also write what was found to FILE as JSON lines, one per file, for other programs "
        "(see 'Using the results in other programs' in the README)",
    )
    p.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="with --by-name, list each search's results, which pages opened, and why each link didn't match",
    )
    p.add_argument(
        "--no-share",
        action="store_true",
        help="don't share the links lookup plugins find (by default they're shared, so the next lookup is quicker)",
    )
    choose(p, "lookup")
    net(p)
    p = sub.add_parser("add", help="share where one file can be downloaded")
    p.add_argument("file")
    p.add_argument("url", nargs="*", help="addresses that serve the file itself")
    net(p)
    p = sub.add_parser("scan", help="find where files came from (browser history, git), and share it")
    p.add_argument("folder")
    p.add_argument("--announce", action="store_true", help="check those addresses and share the ones that match")
    p.add_argument("--all", action="store_true", help="list every file, not just the first few")
    choose(p, "scan")
    net(p)
    p = sub.add_parser("import", help="announce files from a public archive's own index")
    importers = {n: c for n, (c, _o) in plugins.items() if c.kind == "import"}
    p.add_argument("source", choices=list(importers), metavar="PLUGIN", help=", ".join(importers))
    p.add_argument("what", help="; ".join(f"{n}: {c.what}" for n, c in importers.items()))
    p.add_argument("--limit", type=int, default=1000)
    p.add_argument("--dry-run", action="store_true", help="show what would be announced")
    p.add_argument(
        "--again",
        action="store_true",
        help="announce every file, even ones this computer shared in the last 15 days",
    )
    net(p)
    p = sub.add_parser(
        "torrent",
        help="make the standard torrent of each file, so everyone seeding it shares one swarm",
        description=(
            "Make each file's standard torrent: one file, named after its SHA-256, with a piece size that "
            "depends only on its size. Anyone with the same file makes the same torrent, so their clients "
            "find each other. TORRENTS.md has the rules."
        ),
    )
    p.add_argument("target", nargs="+", help="files or folders")
    p.add_argument("--out", metavar="FOLDER", help="where to write the .torrent files (default here)")
    p.add_argument(
        "--seed-dir",
        metavar="FOLDER",
        help="also put a link to each file there under the torrent's name, to seed from that folder",
    )
    p.add_argument("--tracker", action="append", metavar="URL", help="add a tracker (the torrent works without)")
    p.add_argument("--announce", action="store_true", help="share the magnet links on the network")
    p.add_argument(
        "--seeders",
        action="store_true",
        help="ask BitTorrent's network how many peers each torrent has (it sees your address and the torrent)",
    )
    net(p)
    p = sub.add_parser("node", help="run a node that serves others and keeps your links alive")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--bootstrap", action="append", metavar="HOST:PORT")
    p.add_argument(
        "--check-budget",
        type=parse_size,
        default=0,
        metavar="SIZE",
        help="download up to this much a day to check links others added (default off)",
    )
    p.add_argument("--allow-private", action="store_true", help=argparse.SUPPRESS)

    p = sub.add_parser("held", help="on a node: count the files and links it holds")
    p.add_argument("--list", action="store_true", help="print every hash and link instead, one per line")
    p = sub.add_parser("plugins", help="list the plugins that find links")

    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return
    args.plugins = plugins
    fn = {
        "add": cmd_add,
        "lookup": cmd_lookup,
        "scan": cmd_scan,
        "safe": cmd_safe,
        "free": cmd_free,
        "restore": cmd_restore,
        "import": cmd_import,
        "torrent": cmd_torrent,
        "node": cmd_node,
        "held": cmd_held,
        "plugins": cmd_plugins,
    }[args.cmd]
    try:
        asyncio.run(fn(args))
    except KeyboardInterrupt:
        # Pages still being read in other threads would hold up the exit (and a second Ctrl-C would
        # print a traceback), so tidy up (a SearXNG started for the run is stopped) and leave now.
        # What was already found is saved as it's found.
        print("\nStopped.", flush=True)
        import atexit

        atexit._run_exitfuncs()
        sys.stderr.flush()
        os._exit(130)


if __name__ == "__main__":
    main()
