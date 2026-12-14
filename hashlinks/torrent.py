"""Standard torrents: one predictable .torrent per file.

A torrent's infohash is a hash of its description: file names, piece size and
the hashes of the pieces. Two people who make a torrent of the same file
usually pick different names or piece sizes, so they get different infohashes
and never find each other. If everyone follows the same rules, the same file
always gives the same torrent, so:

- everyone seeding a file joins one swarm, and
- a magnet link announced for a file's SHA-256 can be checked against your
  own copy without downloading anything.

The rules (TORRENTS.md has them in full):

- one file per torrent (single-file mode from BEP 3)
- name: the file's SHA-256 as 64 lowercase hex digits
- piece length: the smallest power of two from 16 KiB to 16 MiB that keeps
  the file within 2048 pieces; 16 MiB for files too big for that
- the info dictionary holds exactly length, name, piece length and pieces
"""

import base64
import hashlib
import re
import urllib.parse

MIN_PIECE = 1 << 14
MAX_PIECE = 1 << 24
TARGET_PIECES = 2048


def piece_length(size):
    p = MIN_PIECE
    while p < MAX_PIECE and -(-size // p) > TARGET_PIECES:
        p *= 2
    return p


def bencode(x):
    if isinstance(x, bool):
        raise TypeError("bencode has no booleans")
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, str):
        x = x.encode()
    if isinstance(x, (bytes, bytearray)):
        return b"%d:%s" % (len(x), bytes(x))
    if isinstance(x, (list, tuple)):
        return b"l" + b"".join(bencode(v) for v in x) + b"e"
    if isinstance(x, dict):
        items = sorted(((k.encode() if isinstance(k, str) else k), v) for k, v in x.items())
        return b"d" + b"".join(bencode(k) + bencode(v) for k, v in items) + b"e"
    raise TypeError(f"can't bencode {type(x).__name__}")


def standard_info(path, size):
    """The info dictionary of a file's standard torrent, and the file's SHA-256, in one read."""
    if size <= 0:
        raise ValueError("an empty file has no torrent")
    plen = piece_length(size)
    whole = hashlib.sha256()
    pieces = bytearray()
    n = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(plen)
            if not chunk:
                break
            whole.update(chunk)
            pieces += hashlib.sha1(chunk).digest()
            n += len(chunk)
    if n != size:
        raise ValueError("the file changed size while it was read")
    hx = whole.hexdigest()
    return {"length": size, "name": hx, "piece length": plen, "pieces": bytes(pieces)}, hx


def infohash(info):
    return hashlib.sha1(bencode(info)).hexdigest()


def magnet(ih, name, size, trackers=()):
    parts = [f"xt=urn:btih:{ih}", f"dn={name}", f"xl={size}"]
    parts += ["tr=" + urllib.parse.quote(t, safe="") for t in trackers]
    return "magnet:?" + "&".join(parts)


def torrent_bytes(info, trackers=(), web_seeds=()):
    """A whole .torrent file. Only `info` decides the infohash; trackers and
    web seeds can differ between copies without splitting the swarm."""
    d = {"info": info, "created by": "hashlinks"}
    if trackers:
        d["announce"] = trackers[0]
        d["announce-list"] = [[t] for t in trackers]
    if web_seeds:
        d["url-list"] = list(web_seeds)
    return bencode(d)


def magnet_infohash(url):
    """The infohash in a magnet link, as 40 lowercase hex digits, or None."""
    p = urllib.parse.urlsplit(url)
    if p.scheme.lower() != "magnet":
        return None
    for name, value in urllib.parse.parse_qsl(p.query):
        if name.lower() != "xt" or not value.lower().startswith("urn:btih:"):
            continue
        v = value[9:]
        if re.fullmatch(r"[0-9a-fA-F]{40}", v):
            return v.lower()
        if re.fullmatch(r"[A-Za-z2-7]{32}", v):
            return base64.b32decode(v.upper()).hex()
    return None
