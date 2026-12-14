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
import os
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


# ---- reading other people's torrents
#
# A torrent never gives a file's SHA-256, only the SHA-1 of each piece. But a
# file that starts at the beginning of a piece can still be found from your own
# copy: hash its first piece and look that up. These keys ("btpiece:" hashes)
# are what `import torrents` shares and `lookup --torrents` asks for, and the
# rest of the pieces then confirm the match without downloading anything.

MAX_TORRENT = 10 << 20
PIECE_CANDIDATES = [1 << n for n in range(14, 27)]  # 16 KiB to 64 MiB, the sizes torrent makers use


class TorrentError(ValueError):
    pass


def _decode(data, i, depth=0):
    if depth > 64:
        raise TorrentError("nested too deeply")
    c = data[i : i + 1]
    if c == b"i":
        j = data.index(b"e", i)
        return int(data[i + 1 : j]), j + 1
    if c == b"l":
        out, i = [], i + 1
        while data[i : i + 1] != b"e":
            v, i = _decode(data, i, depth + 1)
            out.append(v)
        return out, i + 1
    if c == b"d":
        out, i = {}, i + 1
        while data[i : i + 1] != b"e":
            k, i = _decode(data, i, depth + 1)
            v, i = _decode(data, i, depth + 1)
            out[k] = v
        return out, i + 1
    if c.isdigit():
        j = data.index(b":", i)
        n, s = int(data[i:j]), j + 1
        if s + n > len(data):
            raise TorrentError("truncated")
        return data[s : s + n], s + n
    raise TorrentError("not a torrent")


def _text(b):
    return b.decode("utf-8", "replace") if isinstance(b, bytes) else ""


def parse_torrent(data):
    """A .torrent file's infohash, files (with where each starts), pieces and trackers."""
    if not isinstance(data, bytes) or data[:1] != b"d":
        raise TorrentError("not a torrent")
    try:
        top, info_raw, i = {}, None, 1
        while data[i : i + 1] != b"e":
            k, i = _decode(data, i)
            start = i
            v, i = _decode(data, i)
            top[k] = v
            if k == b"info":
                info_raw = data[start:i]
    except (ValueError, IndexError) as e:
        raise TorrentError("not a torrent") from e
    info = top.get(b"info")
    if not isinstance(info, dict) or info_raw is None:
        raise TorrentError("no info in it")
    plen, pieces = info.get(b"piece length"), info.get(b"pieces")
    if not isinstance(pieces, bytes) or not isinstance(plen, int) or plen <= 0 or len(pieces) % 20:
        raise TorrentError("no v1 piece hashes in it (v2-only torrents aren't supported yet)")
    name = _text(info.get(b"name"))
    files, offset = [], 0
    if isinstance(info.get(b"files"), list):
        for f in info[b"files"]:
            length = f.get(b"length") if isinstance(f, dict) else None
            if not isinstance(length, int) or length < 0:
                raise TorrentError("a file without a length")
            path = "/".join(_text(p) for p in f.get(b"path") or [] if isinstance(p, bytes))
            pad = b"p" in (f.get(b"attr") or b"") or path.startswith(".pad/") or "/.pad/" in path
            files.append({"path": path, "length": length, "offset": offset, "pad": pad, "index": len(files)})
            offset += length
        single = False
    elif isinstance(info.get(b"length"), int) and info[b"length"] >= 0:
        files.append({"path": name, "length": info[b"length"], "offset": 0, "pad": False, "index": 0})
        offset = info[b"length"]
        single = True
    else:
        raise TorrentError("no files in it")
    if len(pieces) // 20 != -(-offset // plen):
        raise TorrentError("the piece count doesn't fit the files")
    trackers = []
    for t in [top.get(b"announce")] + [t for tier in top.get(b"announce-list") or [] for t in (tier or [])]:
        t = _text(t)
        if t.startswith(("http://", "https://", "udp://")) and t not in trackers:
            trackers.append(t)
    return {
        "infohash": hashlib.sha1(info_raw).hexdigest(),
        "name": name,
        "piece_length": plen,
        "pieces": pieces,
        "files": files,
        "total": offset,
        "single": single,
        "trackers": trackers[:10],
    }


def _only_padding(t, start, end):
    """True if every byte in [start, end) of the torrent is padding or past its end."""
    end = min(end, t["total"])
    for f in t["files"]:
        a, b = f["offset"], f["offset"] + f["length"]
        if a < end and b > start and not f["pad"]:
            return False
    return True


def piece_key(plen, length, first_sha1):
    """The btpiece key for a file of this length whose first piece hashes to first_sha1.
    plen is 0 when the whole file is one piece."""
    return hashlib.sha256(b"btpiece:%d:%d:" % (plen, length) + first_sha1).hexdigest()


def torrent_keys(t):
    """(file entry, btpiece key) for each file a local copy can be matched against: one that starts
    at the start of a piece, and whose first piece holds nothing else (or only padding)."""
    plen, out = t["piece_length"], []
    for f in t["files"]:
        if f["pad"] or f["length"] <= 0 or f["offset"] % plen:
            continue
        first = f["offset"] // plen
        h = t["pieces"][first * 20 : first * 20 + 20]
        if f["length"] >= plen:
            out.append((f, piece_key(plen, f["length"], h)))
        elif f["offset"] + f["length"] == t["total"]:  # the whole file is the torrent's last piece
            out.append((f, piece_key(0, f["length"], h)))
    return out


def local_keys(path, size, sha1_hex):
    """The btpiece keys a torrent holding this file could have been shared under."""
    keys = {piece_key(0, size, bytes.fromhex(sha1_hex))} if sha1_hex else set()
    want = [p for p in PIECE_CANDIDATES if p <= size]
    if not want:
        return keys
    h, got = hashlib.sha1(), 0
    with open(path, "rb") as f:
        for p in want:
            chunk = f.read(p - got)
            h.update(chunk)
            got += len(chunk)
            if got < p:
                break
            keys.add(piece_key(p, size, h.digest()))
    return keys


def verify_file(t, f, path):
    """Compare a local file with a torrent's pieces for file entry f. Returns (matches, unchecked_bytes):
    unchecked_bytes is the tail that shares its last piece with another file, if any."""
    plen, start = t["piece_length"], f["offset"]
    if start % plen or os.path.getsize(path) != f["length"]:
        return False, 0
    first = start // plen
    with open(path, "rb") as fh:
        i = 0
        while True:
            chunk = fh.read(plen)
            if not chunk:
                break
            want = t["pieces"][(first + i) * 20 : (first + i) * 20 + 20]
            if len(chunk) < plen:  # the file's last piece goes on into what follows it
                end = start + i * plen + plen
                if not _only_padding(t, start + f["length"], end):
                    return True, len(chunk)
                pad = min(end, t["total"]) - (start + f["length"])
                chunk += b"\0" * pad
            if hashlib.sha1(chunk).digest() != want:
                return False, 0
            i += 1
    return True, 0


def magnet_for(t, f=None):
    """A magnet link for a torrent; for one file in a bigger torrent, it selects just that file."""
    parts = [f"xt=urn:btih:{t['infohash']}", "dn=" + urllib.parse.quote(t["name"] or t["infohash"])]
    if t["single"]:
        parts.append(f"xl={t['total']}")
    elif f is not None:
        parts.append(f"so={f['index']}")
    parts += ["tr=" + urllib.parse.quote(x, safe="") for x in t["trackers"]]
    return "magnet:?" + "&".join(parts)
