"""Ask BitTorrent's own DHT how many peers a torrent has right now.

This is a small read-only client for the mainline DHT (BEP 5). It asks the
nodes closest to an infohash for peers (get_peers), and asks for a scrape
(BEP 33), which returns Bloom filters of seeders and downloaders so the
number of seeds can be estimated without connecting to anyone. It never
announces itself as a peer and says it's read-only (BEP 43), so other nodes
don't add it to their tables.

Only the infohash leaves your computer, over UDP, so it can't go through
Tor.
"""

import asyncio
import math
import os
import secrets
import socket

BOOTSTRAP = (
    ("router.bittorrent.com", 6881),
    ("dht.transmissionbt.com", 6881),
    ("router.utorrent.com", 6881),
    ("dht.libtorrent.org", 25401),
)
BLOOM_BITS = 2048
MAX_PACKET = 1500


# ---------------------------------------------------------------- bencode


class BencodeError(ValueError):
    pass


def bdecode(data):
    def item(i):
        if i >= len(data):
            raise BencodeError("truncated")
        c = data[i : i + 1]
        if c == b"i":
            end = data.index(b"e", i)
            return int(data[i + 1 : end]), end + 1
        if c == b"l":
            out, i = [], i + 1
            while data[i : i + 1] != b"e":
                v, i = item(i)
                out.append(v)
            return out, i + 1
        if c == b"d":
            out, i = {}, i + 1
            while data[i : i + 1] != b"e":
                k, i = item(i)
                if not isinstance(k, bytes):
                    raise BencodeError("key isn't a string")
                out[k], i = item(i)
            return out, i + 1
        if c.isdigit():
            colon = data.index(b":", i)
            n = int(data[i:colon])
            start = colon + 1
            if n < 0 or start + n > len(data):
                raise BencodeError("truncated string")
            return data[start : start + n], start + n
        raise BencodeError("unexpected byte")

    try:
        value, end = item(0)
    except (ValueError, IndexError) as e:
        raise BencodeError(str(e)) from None
    if end != len(data):
        raise BencodeError("trailing data")
    return value


def bencode(x):
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, str):
        x = x.encode()
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, list):
        return b"l" + b"".join(bencode(v) for v in x) + b"e"
    if isinstance(x, dict):
        items = sorted(((k.encode() if isinstance(k, str) else k), v) for k, v in x.items())
        return b"d" + b"".join(bencode(k) + bencode(v) for k, v in items) + b"e"
    raise TypeError(type(x).__name__)


# ---------------------------------------------------------------- helpers


def compact_nodes(blob):
    """Compact node info (BEP 5): 20-byte id, 4-byte IPv4, 2-byte port."""
    out = []
    if not isinstance(blob, bytes):
        return out
    for i in range(0, len(blob) - len(blob) % 26, 26):
        nid, ip, port = blob[i : i + 20], blob[i + 20 : i + 24], int.from_bytes(blob[i + 24 : i + 26], "big")
        if port and ip != b"\0\0\0\0":
            out.append((nid, (socket.inet_ntoa(ip), port)))
    return out


def compact_peers(values):
    out = set()
    if not isinstance(values, list):
        return out
    for v in values:
        if isinstance(v, bytes) and len(v) == 6:
            port = int.from_bytes(v[4:], "big")
            if port:
                out.add((socket.inet_ntoa(v[:4]), port))
    return out


def bloom_add(bf, ip):
    """Add an address to a BEP 33 Bloom filter (used by tests and fake nodes)."""
    import hashlib

    h = hashlib.sha1(socket.inet_aton(ip)).digest()
    for a, b in ((0, 1), (2, 3)):
        idx = (h[a] | (h[b] << 8)) % BLOOM_BITS
        bf[idx // 8] |= 1 << (idx % 8)


def bloom_estimate(bf):
    """BEP 33: estimate how many addresses went into a 2048-bit, 2-hash filter."""
    zeros = BLOOM_BITS - sum(bin(b).count("1") for b in bf)
    if zeros <= 0:
        zeros = 1  # full: the estimate is only a lower bound
    if zeros == BLOOM_BITS:
        return 0
    return round(math.log(zeros / BLOOM_BITS) / (2 * math.log(1 - 1 / BLOOM_BITS)))


def bootstrap_addrs():
    env = os.environ.get("HASHLINKS_BT_BOOTSTRAP")
    if env is None:
        return list(BOOTSTRAP)
    out = []
    for part in env.split(","):
        host, _, port = part.strip().rpartition(":")
        if host and port.isdigit():
            out.append((host, int(port)))
    return out


# ---------------------------------------------------------------- client


class _Proto(asyncio.DatagramProtocol):
    def __init__(self):
        self.waiting = {}

    def datagram_received(self, data, addr):
        try:
            msg = bdecode(data)
        except BencodeError:
            return
        if not isinstance(msg, dict):
            return
        fut = self.waiting.pop(msg.get(b"t"), None)
        if fut and not fut.done():
            fut.set_result(msg)

    def error_received(self, exc):
        pass


async def swarm(infohash_hex, timeout=15.0, alpha=8, k=8, per_query=3.0):
    """Ask the DHT about a torrent. Returns a dict:
    peers (addresses seen now), seeds and downloaders (BEP 33 estimates, or
    None when no node answered a scrape), and nodes (how many answered)."""
    target = bytes.fromhex(infohash_hex)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    proto = _Proto()
    transport, _ = await loop.create_datagram_endpoint(lambda: proto, local_addr=("0.0.0.0", 0))
    own_id = secrets.token_bytes(20)
    peers, seeds_bf, down_bf = set(), bytearray(BLOOM_BITS // 8), bytearray(BLOOM_BITS // 8)
    scraped = False
    known = {}  # addr -> node id (None for bootstrap hosts)
    asked, answered = set(), {}

    target_int = int.from_bytes(target, "big")

    def dist(nid):
        return int.from_bytes(nid, "big") ^ target_int

    for host, port in bootstrap_addrs():
        try:
            infos = await asyncio.wait_for(loop.getaddrinfo(host, port, family=socket.AF_INET), 5)
        except (OSError, asyncio.TimeoutError):
            continue
        for info in infos[:2]:
            known.setdefault(info[4][:2], None)

    async def ask(addr):
        tid = secrets.token_bytes(2)
        fut = loop.create_future()
        proto.waiting[tid] = fut
        q = {"t": tid, "y": "q", "q": "get_peers", "ro": 1, "a": {"id": own_id, "info_hash": target, "scrape": 1}}
        try:
            transport.sendto(bencode(q), addr)
            return addr, await asyncio.wait_for(fut, min(per_query, max(0.1, deadline - loop.time())))
        except (OSError, asyncio.TimeoutError):
            return addr, None
        finally:
            proto.waiting.pop(tid, None)

    try:
        while loop.time() < deadline:
            fresh = [a for a in known if a not in asked]
            fresh.sort(key=lambda a: -1 if known[a] is None else dist(known[a]))
            # stop once the k closest nodes that answered are closer than anything left to ask
            if len(answered) >= k:
                kth = sorted(dist(n) for n in answered.values())[k - 1]
                fresh = [a for a in fresh if known[a] is None or dist(known[a]) < kth]
            batch = fresh[:alpha]
            if not batch:
                break
            asked.update(batch)
            for addr, msg in await asyncio.gather(*(ask(a) for a in batch)):
                r = msg.get(b"r") if msg else None
                if not isinstance(r, dict):
                    continue
                nid = r.get(b"id")
                if isinstance(nid, bytes) and len(nid) == 20:
                    answered[addr] = nid
                for other_id, other in compact_nodes(r.get(b"nodes")):
                    known.setdefault(other, other_id)
                peers |= compact_peers(r.get(b"values"))
                for key, bf in ((b"BFsd", seeds_bf), (b"BFpe", down_bf)):
                    got = r.get(key)
                    if isinstance(got, bytes) and len(got) == BLOOM_BITS // 8:
                        scraped = True
                        for i, b in enumerate(got):
                            bf[i] |= b
    finally:
        transport.close()
    return {
        "peers": len(peers),
        "seeds": bloom_estimate(seeds_bf) if scraped else None,
        "downloaders": bloom_estimate(down_bf) if scraped else None,
        "nodes": len(answered),
    }


def describe(result):
    if not result["nodes"]:
        return "BitTorrent's network didn't answer"
    seeds = result["seeds"]
    if seeds is None:
        return f"{result['peers']} peer(s) on BitTorrent now"
    return f"{result['peers']} peer(s) on BitTorrent now, about {seeds} seeding"
