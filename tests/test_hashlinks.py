import argparse
import asyncio
import datetime
import importlib.util
import base64
import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import struct
import sys
import threading
import time
import urllib.parse

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import hashlinks as hl
from hashlinks.plugins import chromium, commons, firefox, names, software_heritage, system_tags, wayback
from hashlinks.plugins import git as gitplugin


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def no_published_nodes(monkeypatch):
    monkeypatch.setenv("HASHLINKS_NODES_URL", "http://127.0.0.1:9/nodes.txt")  # nothing listens there
    monkeypatch.setenv("HASHLINKS_NODES_FILE", os.devnull)  # never join the real network in tests


@pytest.fixture(autouse=True)
def robots_allow_searches(monkeypatch):
    # tests never read real sites' robots.txt; the ones that check it set their own answers
    monkeypatch.setattr(names, "robots_allows", lambda url: True)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HASHLINKS_HOME", str(tmp_path / "home"))
    for var in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):  # no real browser history in tests
        monkeypatch.setenv(var, str(tmp_path / "userhome"))
    return tmp_path


@pytest.fixture
def web(tmp_path):
    root = tmp_path / "www"
    root.mkdir()
    (root / "file.bin").write_bytes(b"hello world " * 1000)
    (root / "other.bin").write_bytes(b"something else")

    class H(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(root), **kw)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", root
    srv.shutdown()


async def make_net(n, **kw):
    nodes = []
    for _ in range(n):
        node = await hl.Node(host="127.0.0.1", port=0, allow_private=True, **kw).start()
        nodes.append(node)
    for node in nodes[1:]:
        await node.bootstrap([("127.0.0.1", nodes[0].port)])
    for node in nodes:  # let early nodes learn about later ones
        await node.lookup_nodes(node.id)
    return nodes


async def stop_all(nodes):
    for n in nodes:
        await n.stop()


H = hashlib.sha256(b"x").hexdigest()


def test_distance_and_buckets():
    a = "0" * 64
    b = "0" * 63 + "1"
    assert hl.distance(a, b) == 1
    assert hl.bucket_index(a, b) == 0
    assert hl.bucket_index(a, "8" + "0" * 63) == 255
    assert hl.bucket_index(a, a) == -1


def test_link_rules():
    ok = hl.link_problem
    assert ok("https://example.com/file.txt") is None
    assert ok("magnet:?xt=urn:btih:abc") is None
    assert ok("http://abcdefghijklmnop.onion/file") is None
    assert ok("ftp://example.com/x") == "unsupported kind of link"
    assert "user name" in ok("https://bob:pw@example.com/x")
    assert "private" in ok("http://192.168.1.5/x")
    assert "private" in ok("http://localhost/x")
    assert ok("http://127.0.0.1/x", allow_private=True) is None
    assert "access code" in ok("https://bucket.s3.amazonaws.com/f?X-Amz-Signature=abc")
    assert "access code" in ok("https://example.com/dl?token=abc")
    assert ok("https://example.com/dl?page=2") is None
    assert ok("https://example.com/" + "a" * 3000) is not None
    assert ok("https://example.com/a b") is not None


def test_check_link(web):
    base, root = web
    data = (root / "file.bin").read_bytes()
    h = hashlib.sha256(data).hexdigest()
    assert hl.check_link(base + "/file.bin", h, len(data)).ok
    r = hl.check_link(base + "/other.bin", h, len(data))
    assert not r.ok and r.checked and "size differs" in r.reason
    r = hl.check_link(base + "/other.bin", h)
    assert not r.ok and r.reason == "content differs"
    r = hl.check_link(base + "/missing", h, len(data))
    assert not r.ok and "failed" in r.reason
    # never downloaded
    for url in ("http://abcdefghijklmnop.onion/file.bin", "magnet:?xt=urn:btih:abc", "ipfs://Qm"):
        r = hl.check_link(url, h, len(data))
        assert not r.checked and not r.ok


def test_check_link_ignores_env_proxy(web, monkeypatch):
    base, root = web
    data = (root / "file.bin").read_bytes()
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")  # nothing listens here
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    assert hl.check_link(base + "/file.bin", hashlib.sha256(data).hexdigest(), len(data)).ok


def test_announce_and_lookup_across_network():
    async def go():
        nodes = await make_net(30)
        try:
            key = hashlib.sha256(b"some file").hexdigest()
            took = await nodes[3].announce(
                key,
                [{"url": "https://a.example/f", "checked": time.time(), "size": 9}, {"url": "magnet:?xt=urn:btih:abc"}],
            )
            assert took >= 10
            links = await nodes[27].lookup(key)
            urls = {lk["url"] for lk in links}
            assert urls == {"https://a.example/f", "magnet:?xt=urn:btih:abc"}
            checked = [lk for lk in links if lk["url"].startswith("https")][0]
            assert checked["checked"] and checked["holders"] >= 3
            assert await nodes[27].lookup(hashlib.sha256(b"nothing").hexdigest()) == []
        finally:
            await stop_all(nodes)

    run(go())


def test_survives_nodes_leaving():
    async def go():
        nodes = await make_net(30)
        try:
            key = hashlib.sha256(b"durable").hexdigest()
            await nodes[0].announce(key, [{"url": "https://a.example/d"}])
            holders = [n for n in nodes if key in n.store]
            for n in holders[: len(holders) // 2]:
                await n.stop()
            alive = [n for n in nodes if n not in holders[: len(holders) // 2] and n is not nodes[0]]
            links = await alive[-1].lookup(key)
            assert [lk["url"] for lk in links] == ["https://a.example/d"]
        finally:
            await stop_all(nodes)

    run(go())


def test_client_only_node_is_not_added_and_stores_nothing():
    async def go():
        nodes = await make_net(8)
        try:
            client = hl.Node(allow_private=True)
            assert await client.bootstrap([("127.0.0.1", nodes[0].port)])
            key = hashlib.sha256(b"c").hexdigest()
            await client.announce(key, [{"url": "https://a.example/c"}])
            assert client.store == {}
            assert all(client.id not in {c.id for c in n.table.all()} for n in nodes)
            assert [lk["url"] for lk in await client.lookup(key)] == ["https://a.example/c"]
        finally:
            await stop_all(nodes)

    run(go())


def test_expiry():
    async def go():
        node = await hl.Node(host="127.0.0.1", port=0, allow_private=True, ttl=1).start()
        try:
            key = hashlib.sha256(b"e").hexdigest()
            assert node.accept(key, [{"url": "https://a.example/e"}])[0]
            assert node.links_for(key)
            await asyncio.sleep(1.2)
            assert node.links_for(key) == []
            await node.expire()
            assert key not in node.store
            # an old "seen" time is refused, a future one is clamped to now
            assert not node.accept(key, [{"url": "https://a.example/e", "seen": time.time() - 100}])[0]
            node.accept(key, [{"url": "https://a.example/e", "seen": time.time() + 10_000}])
            assert node.store[key]["https://a.example/e"]["seen"] <= time.time()
        finally:
            await node.stop()

    run(go())


def test_store_validation_and_limits():
    node = hl.Node(allow_private=False)
    assert node.accept("nothex", [{"url": "https://a.example/x"}]) == (False, "bad key")
    assert not node.accept(H, [])[0]
    assert not node.accept(H, [{"url": "http://10.0.0.1/x"}])[0]
    assert not node.accept(H, [{"url": "https://a.example/x?token=1"}])[0]
    for i in range(3):
        node.accept(H, [{"url": f"https://a.example/{j}"} for j in range(i * 40, i * 40 + 40)])
    assert len(node.store[H]) == hl.MAX_LINKS_PER_HASH
    assert node.handle({"type": "store", "key": H, "links": "x"}, "8.8.8.8")["ok"] is False
    for _ in range(hl.STORES_PER_MINUTE):
        node.handle({"type": "store", "key": H, "links": [{"url": "https://a.example/y"}]}, "9.9.9.9")
    assert (
        "slow down"
        in node.handle({"type": "store", "key": H, "links": [{"url": "https://b.example/"}]}, "9.9.9.9")["error"]
    )
    assert node.handle({"type": "nope"}, "1.1.1.1") == {"error": "unknown message"}
    assert node.handle("junk", "1.1.1.1") == {"error": "bad message"}


def test_bulk_announce_stays_under_store_limit(monkeypatch):
    # a node takes only so many stores a minute from one sender; a bulk import must
    # slow down to that pace (and retry when told it's busy) rather than lose links
    monkeypatch.setattr(hl, "RATE_WINDOW", 1.0)
    monkeypatch.setattr(hl, "STORES_PER_MINUTE", 5)

    async def go():
        server = await hl.Node(host="127.0.0.1", port=0, allow_private=True).start()
        try:
            for pace in (100, 4):  # first too fast (so it's told to wait), then paced
                monkeypatch.setattr(hl, "STORE_PACE", pace)
                client = hl.Node(allow_private=True)
                await client.bootstrap([("127.0.0.1", server.port)])
                keys = [hashlib.sha256(f"{pace}-{i}".encode()).hexdigest() for i in range(12)]
                took = [await client.announce(k, [{"url": f"https://a.example/{k}"}]) for k in keys]
                assert all(took), took
                assert all(k in server.store for k in keys)
                assert client._limits == {"127.0.0.1": 5}  # the node said its limit, so the client keeps to it
        finally:
            await server.stop()

    run(go())


def test_private_addresses_not_added_to_table():
    node = hl.Node(allow_private=False)
    node.handle({"type": "ping", "from": {"id": H, "port": 4747}}, "192.168.1.9")
    assert len(node.table) == 0
    node.handle({"type": "ping", "from": {"id": H, "port": 4747}}, "8.8.8.8")
    assert len(node.table) == 1


class FakeSocks:
    """A tiny SOCKS5 proxy that counts connections, standing in for Tor."""

    def __init__(self):
        self.count = 0
        self.bytes = 0

    async def start(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def handle(self, r, w):
        self.count += 1
        await r.readexactly(3)
        w.write(b"\x05\x00")
        await r.readexactly(4)
        n = (await r.readexactly(1))[0]
        host = (await r.readexactly(n)).decode()
        port = struct.unpack(">H", await r.readexactly(2))[0]
        ur, uw = await asyncio.open_connection(host, port)
        w.write(b"\x05\x00\x00\x01" + bytes(4) + b"\x00\x00")

        async def pipe(a, b):
            try:
                while True:
                    d = await a.read(65536)
                    if not d:
                        break
                    self.bytes += len(d)
                    b.write(d)
                    await b.drain()
            except Exception:
                pass
            finally:
                b.close()

        await asyncio.gather(pipe(r, uw), pipe(ur, w))


def test_tor_carries_only_small_messages(web):
    base, root = web
    data = (root / "file.bin").read_bytes()
    h = hashlib.sha256(data).hexdigest()

    async def go():
        nodes = await make_net(10)
        proxy = await FakeSocks().start()
        try:
            client = hl.Node(socks=("127.0.0.1", proxy.port), allow_private=True, timeout=10)
            assert client.port is None
            assert await client.bootstrap([("127.0.0.1", nodes[0].port)])
            assert proxy.count > 0
            await client.announce(h, [{"url": base + "/file.bin"}])
            links = await client.lookup(h)
            assert [lk["url"] for lk in links] == [base + "/file.bin"]
            before_conn, before_bytes = proxy.count, proxy.bytes
            res = await asyncio.get_running_loop().run_in_executor(
                None, hl.check_link, base + "/file.bin", h, len(data)
            )
            assert res.ok
            assert proxy.count == before_conn and proxy.bytes == before_bytes  # download went direct
            assert proxy.bytes < 200_000
            with pytest.raises(ValueError):
                await hl.Node(socks=("127.0.0.1", 1), port=0).start()
        finally:
            proxy.server.close()
            await stop_all(nodes)

    run(go())


def test_origin_urls_linux(tmp_path):
    p = tmp_path / "f.txt"
    p.write_text("x")
    try:
        os.setxattr(p, "user.xdg.origin.url", b"https://example.com/f.txt")
    except (OSError, AttributeError):
        pytest.skip("no user xattrs here")
    assert system_tags.origin_urls(str(p)) == ["https://example.com/f.txt"]


def test_safety_summary():
    links = [
        {"url": "https://a.example.com/x", "checked": 1},
        {"url": "https://b.example.com/x", "checked": 1},
        {"url": "https://other.org/x", "checked": 1},
        {"url": "magnet:?xt=1", "checked": None},
    ]
    assert hl.safety_summary(links) == (3, 2)
    assert hl.site_of("http://127.0.0.1:8000/x") == "127.0.0.1"
    assert hl.site_of("https://upload.wikimedia.org/x") == "wikimedia.org"
    assert hl.site_of("https://a.example.co.uk/x") != hl.site_of("https://b.other.co.uk/x")
    assert hl.site_of("https://www.example.co.uk/x") == "example.co.uk"
    assert hl.site_of("https://alice.github.io/x") != hl.site_of("https://bob.github.io/x")
    assert hl.site_of("https://bucket.s3.amazonaws.com/x") == "bucket.s3.amazonaws.com"
    assert hl.is_archive("https://web.archive.org/web/1id_/x")


def test_cli_end_to_end(home, web, capsys):
    base, root = web
    f = root / "file.bin"

    async def go():
        nodes = await make_net(6)
        try:
            boot = f"127.0.0.1:{nodes[0].port}"
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None,
                hl.main,
                [
                    "add",
                    str(f),
                    base + "/file.bin",
                    base + "/other.bin",
                    "http://abcdefghijklmnop.onion/f",
                    "https://x.example/?token=1",
                    "--bootstrap",
                    boot,
                    "--allow-private",
                ],
            )
            out = capsys.readouterr().out
            assert "checked " + base + "/file.bin: matches" in out
            assert "left out " + base + "/other.bin" in out
            assert "kept http://abcdefghijklmnop.onion/f unchecked" in out
            assert "access code" in out
            # the bootstrap is remembered
            await loop.run_in_executor(None, hl.main, ["lookup", str(f), "--allow-private"])
            out = capsys.readouterr().out
            assert base + "/file.bin" in out and "onion" in out and "other.bin" not in out
            assert "1 checked link(s) on 1 site(s)" in out
            if hasattr(os, "setxattr"):  # Linux only
                os.setxattr(f, "user.xdg.origin.url", (base + "/file.bin").encode())
                await loop.run_in_executor(None, hl.main, ["scan", str(root), "--announce", "--allow-private"])
                out = capsys.readouterr().out
                assert "file(s) remember where" in out and "Announced 1 checked link(s)" in out
            db = hl.LocalDB()
            assert {r[1] for r in db.mine()} == {base + "/file.bin", "http://abcdefghijklmnop.onion/f"}
        finally:
            await stop_all(nodes)

    run(go())


def test_republish_drops_links_that_stopped_matching(home, web):
    base, root = web
    data = (root / "file.bin").read_bytes()
    h = hashlib.sha256(data).hexdigest()

    async def go():
        nodes = await make_net(5)
        try:
            db = hl.LocalDB()
            old = time.time() - hl.RECHECK_AFTER - 10
            db.add_mine(h, base + "/file.bin", len(data), old, "matches")
            db.add_mine(h, base + "/other.bin", len(data), old, "matches")
            n = hl.Node(allow_private=True, db=db)
            await n.bootstrap([("127.0.0.1", nodes[0].port)])
            await n.republish_mine()
            status = {r[1]: r[4] for r in db.mine()}
            assert status[base + "/file.bin"] == "matches" and status[base + "/other.bin"] == "failed"
            assert [lk["url"] for lk in await n.lookup(h)] == [base + "/file.bin"]
        finally:
            await stop_all(nodes)

    run(go())


def test_imported_links_are_announced_again_only_after_a_while(home):
    async def go():
        nodes = await make_net(3)
        try:
            db = hl.LocalDB()
            fresh, stale = "sha256:" + "a" * 64, "sha256:" + "b" * 64
            db.add_mine_many(
                [
                    (fresh, "https://example.com/a", 1, time.time(), "imported"),
                    (stale, "https://example.com/b", 2, time.time() - hl.IMPORTED_REFRESH - 10, "imported"),
                    ("c" * 64, "https://example.com/c", 3, None, "imported"),
                ]
            )
            n = hl.Node(allow_private=True, db=db)
            await n.bootstrap([("127.0.0.1", nodes[0].port)])
            await n.republish_mine()
            assert await n.lookup("a" * 64) == []
            assert [lk["url"] for lk in await n.lookup("b" * 64)] == ["https://example.com/b"]
            assert [lk["url"] for lk in await n.lookup("c" * 64)] == ["https://example.com/c"]
            when = {r[1]: r[3] for r in db.mine()}
            assert all(time.time() - when[u] < 60 for u in when)
            assert len(db.mine()) == 3
        finally:
            await stop_all(nodes)

    run(go())


# ---------------------------------------------------------------- 0.2


def test_hash_parsing_and_keys():
    s1 = hashlib.sha1(b"").hexdigest()
    s256 = hashlib.sha256(b"").hexdigest()
    assert hl.parse_hash(s1) == ("sha1", s1)
    assert hl.parse_hash("SHA256:" + s256.upper()) == ("sha256", s256)
    assert hl.parse_hash("md5:abc") is None and hl.parse_hash("zz") is None
    assert hl.dht_key("sha256", s256) == s256
    k = hl.dht_key("sha1", s1)
    assert hl.is_key(k) and k != s1
    b32 = base64.b32encode(bytes.fromhex(s1)).decode()
    assert wayback.wayback_digest_to_hex(b32) == s1
    assert wayback.wayback_digest_to_hex("notbase32!") is None
    assert hl.parse_size("5G") == 5 << 30 and hl.parse_size("100MB") == 100 << 20 and hl.parse_size("12") == 12


def test_file_hashes(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(b"abc" * 100000)
    h, n = hl.file_hashes(str(p))
    assert n == 300000
    assert h["sha1"] == hashlib.sha1(b"abc" * 100000).hexdigest()
    assert h["sha256"] == hashlib.sha256(b"abc" * 100000).hexdigest()


def test_check_link_sha1_and_both(web):
    base, root = web
    data = (root / "file.bin").read_bytes()
    s1, s256 = hashlib.sha1(data).hexdigest(), hashlib.sha256(data).hexdigest()
    assert hl.check_link(base + "/file.bin", {"sha1": s1}, len(data)).ok
    assert hl.check_link(base + "/file.bin", {"sha1": s1, "sha256": s256}).ok
    r = hl.check_link(base + "/file.bin", {"sha1": s1, "sha256": "0" * 64})
    assert not r.ok and r.gone
    r = hl.check_link(base + "/nope", {"sha1": s1})
    assert r.gone and "404" in r.reason


def test_sha1_records_found_by_file_lookup():
    async def go():
        nodes = await make_net(12)
        try:
            data = b"archived thing"
            s1, s256 = hashlib.sha1(data).hexdigest(), hashlib.sha256(data).hexdigest()
            await nodes[1].announce("sha1:" + s1, [{"url": "https://web.archive.org/web/1id_/x", "via": "wayback"}])
            await nodes[2].announce("sha256:" + s256, [{"url": "https://b.example/x"}])
            links = await nodes[9].lookup_file({"sha256": s256, "sha1": s1})
            by = {lk["url"]: lk for lk in links}
            assert set(by) == {"https://web.archive.org/web/1id_/x", "https://b.example/x"}
            assert by["https://web.archive.org/web/1id_/x"]["via"] == "wayback"
            assert by["https://web.archive.org/web/1id_/x"]["hash"] == "sha1:" + s1
            # a store whose hash label doesn't produce its key is refused
            assert nodes[0].accept(hl.dht_key("sha1", s1), [{"url": "https://c.example/"}], "sha256:" + s256) == (
                False,
                "hash doesn't match key",
            )
        finally:
            await stop_all(nodes)

    run(go())


@pytest.fixture
def web2(web):
    """The same server under two names, so it counts as two separate sites."""
    base, root = web
    port = base.rsplit(":", 1)[1]
    return base, f"http://localhost:{port}", root


def test_safe_report(home, web2):
    base, alt, root = web2
    (root / "a.bin").write_bytes(b"A" * 5000)
    (root / "b.bin").write_bytes(b"B" * 5000)
    (root / "d.bin").write_bytes(b"not d")
    mine = root.parent / "mine"
    mine.mkdir()
    for name, data in [
        ("a.bin", b"A" * 5000),
        ("b.bin", b"B" * 5000),
        ("c.bin", b"C" * 5000),
        ("d.bin", b"D" * 5000),
        ("e.bin", b"E" * 5000),
    ]:
        (mine / name).write_bytes(data)

    def label(name):
        return "sha256:" + hashlib.sha256((mine / name).read_bytes()).hexdigest()

    async def go():
        nodes = await make_net(8)
        try:
            n0 = nodes[0]
            await n0.announce(label("a.bin"), [{"url": base + "/a.bin"}, {"url": alt + "/a.bin"}])
            await n0.announce(label("b.bin"), [{"url": base + "/b.bin"}])
            await n0.announce(label("d.bin"), [{"url": base + "/d.bin"}])
            await n0.announce(label("e.bin"), [{"url": "magnet:?xt=urn:btih:eee"}])
            db = hl.LocalDB()
            client = hl.Node(allow_private=True, db=db)
            await client.bootstrap([("127.0.0.1", n0.port)])
            files = sorted(str(p) for p in mine.iterdir())
            lines = []
            g = await hl.safe_report(client, db, files, min_sites=2, out=lines.append)

            def names(grp):
                return sorted(os.path.basename(e[0]) for e in g[grp])

            assert names("safe") == ["a.bin"]
            assert names("some") == ["b.bin", "e.bin"]
            assert names("none") == ["c.bin", "d.bin"]
            text = "\n".join(lines)
            assert "Nothing was deleted" in text and "1 unchecked link(s)" in text
            assert all(os.path.exists(f) for f in files)
            # a second run trusts the recent checks and downloads nothing
            lines.clear()
            g = await hl.safe_report(client, db, files, min_sites=2, out=lines.append)
            assert names("safe") == ["a.bin"] and any("Downloaded 0 B" in ln for ln in lines)
            # with no download allowance and no earlier checks, nothing can be confirmed
            db2 = hl.LocalDB(str(root.parent / "other.db"))
            g = await hl.safe_report(client, db2, files, budget=0, out=lambda *_: None)
            assert g["safe"] == [] and len(g["skipped"]) == 3
            # unless you choose to count other people's checks
            await n0.announce(
                label("b.bin"),
                [{"url": alt + "/b.bin", "checked": time.time()}, {"url": base + "/b.bin", "checked": time.time()}],
            )
            g = await hl.safe_report(client, db2, files, budget=0, trust_others=True, out=lambda *_: None)
            assert sorted(os.path.basename(e[0]) for e in g["safe"]) == ["b.bin"]
        finally:
            await stop_all(nodes)

    run(go())


class JSONServer:
    def __init__(self, responses):
        self.responses, self.requests = responses, []

    def __enter__(self):
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append(self.path)
                body = json.dumps(outer.responses(self.path)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/api"
        return self

    def __exit__(self, *a):
        self.srv.shutdown()


def test_wayback_records(monkeypatch):
    data = b"a pdf"
    d = base64.b32encode(hashlib.sha1(data).digest()).decode()
    rows = [
        ["timestamp", "original", "digest", "mimetype"],
        ["20200101000000", "http://example.com/a.pdf", d, "application/pdf"],
        ["20200101000000", "http://example.com/", "AAAA", "text/html"],
        ["20200101000000", "http://example.com/page", d, "text/html"],
    ]
    with JSONServer(lambda path: rows) as s:
        monkeypatch.setenv("HASHLINKS_WAYBACK_CDX", s.url)
        recs = list(wayback.wayback_records("example.com/", limit=10))
        assert "matchType=prefix" in s.requests[0] and "collapse=digest" in s.requests[0]
    assert recs == [
        (
            "sha1:" + hashlib.sha1(data).hexdigest(),
            {"url": "https://web.archive.org/web/20200101000000id_/http://example.com/a.pdf", "via": "wayback"},
        )
    ]


def test_commons_records_follow_continue(monkeypatch):
    def page(i):
        return {
            "imageinfo": [
                {
                    "sha1": hashlib.sha1(str(i).encode()).hexdigest(),
                    "url": f"https://upload.wikimedia.org/x/{i}.jpg",
                    "size": i,
                }
            ]
        }

    def respond(path):
        if "gcmcontinue" in path:
            return {"query": {"pages": {"3": page(3)}}}
        return {
            "query": {"pages": {"1": page(1), "2": page(2)}},
            "continue": {"gcmcontinue": "next", "continue": "-||"},
        }

    monkeypatch.setattr(hl.time, "sleep", lambda s: None)
    with JSONServer(respond) as s:
        monkeypatch.setenv("HASHLINKS_COMMONS_API", s.url)
        recs = list(commons.commons_records("Some files", limit=10))
        assert "Category%3ASome+files" in s.requests[0]
    assert [r[1]["url"] for r in recs] == [f"https://upload.wikimedia.org/x/{i}.jpg" for i in (1, 2, 3)]
    assert all(r[1]["via"] == "commons" and r[0].startswith("sha1:") for r in recs)
    with JSONServer(respond) as s:
        monkeypatch.setenv("HASHLINKS_COMMONS_API", s.url)
        assert len(list(commons.commons_records("Some files", limit=2))) == 2


def test_cli_import_then_lookup(home, monkeypatch, tmp_path, capsys):
    data = b"a pdf that the archive holds"
    f = tmp_path / "local.pdf"
    f.write_bytes(data)
    d = base64.b32encode(hashlib.sha1(data).digest()).decode()
    rows = [
        ["timestamp", "original", "digest", "mimetype"],
        ["20210101000000", "http://example.com/local.pdf", d, "application/pdf"],
    ]

    async def go():
        nodes = await make_net(6)
        try:
            boot = f"127.0.0.1:{nodes[0].port}"
            loop = asyncio.get_running_loop()
            with JSONServer(lambda p: rows) as s:
                monkeypatch.setenv("HASHLINKS_WAYBACK_CDX", s.url)
                await loop.run_in_executor(
                    None, hl.main, ["import", "wayback", "example.com/", "--bootstrap", boot, "--allow-private"]
                )
            out = capsys.readouterr().out
            assert "Announced links for 1 of 1 file(s)" in out
            await loop.run_in_executor(None, hl.main, ["lookup", str(f), "--allow-private"])
            out = capsys.readouterr().out
            assert "web.archive.org/web/20210101000000id_/http://example.com/local.pdf" in out
            assert "from wayback" in out
        finally:
            await stop_all(nodes)

    run(go())


def test_import_skips_what_it_shared_lately(home, monkeypatch, tmp_path, capsys):
    rows = [
        ["timestamp", "original", "digest", "mimetype"],
        ["20210101000000", "http://example.com/a.pdf", base64.b32encode(b"a" * 20).decode(), "application/pdf"],
    ]

    async def go():
        nodes = await make_net(3)
        try:
            boot = f"127.0.0.1:{nodes[0].port}"
            loop = asyncio.get_running_loop()
            cmd = ["import", "wayback", "example.com/", "--bootstrap", boot, "--allow-private"]
            with JSONServer(lambda p: rows) as s:
                monkeypatch.setenv("HASHLINKS_WAYBACK_CDX", s.url)
                await loop.run_in_executor(None, hl.main, cmd)
                assert "Announced links for 1 of 1 file(s)" in capsys.readouterr().out
                assert all(time.time() - r[3] < 60 for r in hl.LocalDB().mine())
                await loop.run_in_executor(None, hl.main, cmd)
                out = capsys.readouterr().out
                assert "Skipped 1 of them" in out and "Announced" not in out
                await loop.run_in_executor(None, hl.main, cmd + ["--again"])
                assert "Announced links for 1 of 1 file(s)" in capsys.readouterr().out
        finally:
            await stop_all(nodes)

    run(go())


def test_volunteer_check(web):
    base, root = web
    data = (root / "file.bin").read_bytes()
    s256 = hashlib.sha256(data).hexdigest()

    async def go():
        node = hl.Node(allow_private=True, check_budget=10 << 20)
        node.accept(s256, [{"url": base + "/file.bin", "size": len(data)}])
        url, res = await node.volunteer_check()
        assert res.ok and node.store[s256][url]["checked"]
        assert await node.volunteer_check() is None  # nothing left that needs a check
        node.accept(s256, [{"url": base + "/other.bin", "size": len(data)}])
        url, res = await node.volunteer_check()
        assert url.endswith("other.bin") and res.gone and url not in node.store[s256]
        # out of budget: nothing is downloaded
        poor = hl.Node(allow_private=True, check_budget=10)
        poor.accept(s256, [{"url": base + "/file.bin", "size": len(data)}])
        assert await poor.volunteer_check() is None
        # links with no known size, or that can't be downloaded, are never picked
        n2 = hl.Node(allow_private=True, check_budget=10 << 20)
        n2.accept(s256, [{"url": base + "/file.bin"}, {"url": "http://abcdefghijklmnop.onion/x", "size": 5}])
        assert await n2.volunteer_check() is None

    run(go())


def test_unreachable_node_only_asks():
    async def go():
        a = await hl.Node(host="127.0.0.1", port=0, allow_private=True).start()
        b = await hl.Node(host="127.0.0.1", port=0, allow_private=True).start()
        c = await hl.Node(host="127.0.0.1", port=0, allow_private=True).start()
        try:
            await b.bootstrap([("127.0.0.1", a.port)])
            assert b.reachable and b.serving
            assert b.id in {x.id for x in a.table.all()}
            # c's port stops answering, as if a router blocked it
            c.server.close()
            await c.server.wait_closed()
            assert await c.bootstrap([("127.0.0.1", a.port)])
            assert not c.reachable and not c.serving
            await c.lookup_nodes(c.id)
            assert c.id not in {x.id for x in a.table.all()}
            assert c.id not in {x.id for x in b.table.all()}
            # a node that reaches no one stays as it was
            d = await hl.Node(host="127.0.0.1", port=0, allow_private=True).start()
            assert not await d.bootstrap([("127.0.0.1", 1)])
            assert d.reachable
            await d.stop()
        finally:
            for n in (a, b):
                await n.stop()

    run(go())


def test_cli_safe(home, web2, capsys, tmp_path):
    base, alt, root = web2
    mine = tmp_path / "keep"
    mine.mkdir()
    (mine / "file.bin").write_bytes((root / "file.bin").read_bytes())
    (mine / "tiny").write_bytes(b"x")

    async def go():
        nodes = await make_net(5)
        try:
            boot = f"127.0.0.1:{nodes[0].port}"
            label = "sha256:" + hashlib.sha256((root / "file.bin").read_bytes()).hexdigest()
            await nodes[0].announce(label, [{"url": base + "/file.bin"}, {"url": alt + "/file.bin"}])
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, hl.main, ["safe", str(mine), "--min-size", "1K", "--bootstrap", boot, "--allow-private"]
            )
            out = capsys.readouterr().out
            assert "Checking 1 file(s)" in out
            assert "Safe to delete (exact copies on 2+ sites): 1 file(s)" in out
            assert (mine / "file.bin").exists()
        finally:
            await stop_all(nodes)

    run(go())


# ---------------------------------------------------------------- browser download history


def make_firefox(home, downloads):
    prof = home / ".mozilla" / "firefox" / "abc.default-release"
    prof.mkdir(parents=True)
    import sqlite3

    con = sqlite3.connect(prof / "places.sqlite")
    con.executescript("""
        CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url TEXT);
        CREATE TABLE moz_anno_attributes (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE moz_annos (id INTEGER PRIMARY KEY, place_id INTEGER, anno_attribute_id INTEGER, content TEXT);
        INSERT INTO moz_anno_attributes VALUES (1, 'downloads/destinationFileURI'), (2, 'downloads/metaData');
    """)
    for i, (url, path, size) in enumerate(downloads, 1):
        con.execute("INSERT INTO moz_places VALUES (?, ?)", (i, url))
        con.execute("INSERT INTO moz_annos VALUES (NULL, ?, 1, ?)", (i, path.as_uri()))
        con.execute("INSERT INTO moz_annos VALUES (NULL, ?, 2, ?)", (i, json.dumps({"state": 1, "fileSize": size})))
    con.commit()
    con.close()


def make_chrome(home, downloads):
    prof = home / ".config" / "google-chrome" / "Default"
    prof.mkdir(parents=True)
    import sqlite3

    con = sqlite3.connect(prof / "History")
    con.executescript("""
        CREATE TABLE downloads (id INTEGER PRIMARY KEY, target_path TEXT, total_bytes INTEGER);
        CREATE TABLE downloads_url_chains (id INTEGER, chain_index INTEGER, url TEXT);
    """)
    for i, (urls, path, size) in enumerate(downloads, 1):
        con.execute("INSERT INTO downloads VALUES (?, ?, ?)", (i, str(path), size))
        for j, u in enumerate(urls):
            con.execute("INSERT INTO downloads_url_chains VALUES (?, ?, ?)", (i, j, u))
    con.commit()
    con.close()


def test_download_history_firefox_and_chrome(tmp_path):
    home = tmp_path / "h"
    dl = tmp_path / "Down loads"
    dl.mkdir()
    (dl / "a.pdf").write_bytes(b"aaaa")
    (dl / "b.iso").write_bytes(b"bbbbbb")
    make_firefox(home, [("https://example.com/a.pdf", dl / "a.pdf", 4)])
    make_chrome(home, [(["https://example.org/get?id=1", "https://cdn.example.org/b.iso"], dl / "b.iso", 6)])
    ff, ch = firefox.Firefox(str(home)), chromium.Chromium(str(home))
    entries = list(ff.read(next(ff.history_files()))) + list(ch.read(next(ch.history_files())))
    by = {os.path.basename(e["path"]): e for e in entries}
    assert by["a.pdf"]["url"] == "https://example.com/a.pdf" and by["a.pdf"]["size"] == 4
    assert by["a.pdf"]["path"] == str(dl / "a.pdf")
    assert by["b.iso"]["url"] == "https://cdn.example.org/b.iso"  # the last address in the redirect chain
    assert ff.urls_for(str(dl / "a.pdf")) == ["https://example.com/a.pdf"]
    assert ff.summary() == "firefox: read 1 download(s) from 1 history file(s)"

    idx = hl.DownloadIndex(entries)
    assert idx.urls_for(str(dl / "a.pdf")) == ["https://example.com/a.pdf"]
    moved = tmp_path / "elsewhere"
    moved.mkdir()
    (moved / "b.iso").write_bytes(b"bbbbbb")
    assert idx.urls_for(str(moved / "b.iso")) == ["https://cdn.example.org/b.iso"]  # same name and size
    (moved / "a.pdf").write_bytes(b"different size")
    assert idx.urls_for(str(moved / "a.pdf")) == []


def test_download_history_skips_unreadable(tmp_path):
    home = tmp_path / "h"
    prof = home / ".mozilla" / "firefox" / "x"
    prof.mkdir(parents=True)
    (prof / "places.sqlite").write_bytes(b"not a database")
    ff = firefox.Firefox(str(home))
    assert ff.urls_for(str(tmp_path / "x")) == [] and ff.summary() is None


def test_cli_scan_uses_history_and_explains_nothing(home, web, capsys, tmp_path):
    base, root = web
    userhome = tmp_path / "userhome"
    folder = tmp_path / "dl"
    folder.mkdir()
    f = folder / "file.bin"
    f.write_bytes((root / "file.bin").read_bytes())

    hl.main(["scan", str(folder)])
    out = capsys.readouterr().out
    assert "0 of 1 file(s) remember" in out and "hashlinks add FILE URL" in out

    make_firefox(userhome, [(base + "/file.bin", f, f.stat().st_size)])

    async def go():
        nodes = await make_net(4)
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, hl.main, ["scan", str(folder), "--allow-private"])
            out = capsys.readouterr().out
            assert "firefox: read 1 download(s)" in out and "Found by: firefox (1)" in out
            assert "1 of 1 file(s) remember" in out and base + "/file.bin" in out and "--announce" in out
            boot = f"127.0.0.1:{nodes[0].port}"
            args = ["scan", str(folder), "--announce", "--bootstrap", boot, "--allow-private"]
            await loop.run_in_executor(None, hl.main, args)
            out = capsys.readouterr().out
            assert "Announced 1 checked link(s)" in out
            await loop.run_in_executor(None, hl.main, ["scan", str(folder), "--skip", "firefox"])
            assert "0 of 1" in capsys.readouterr().out
        finally:
            await stop_all(nodes)

    run(go())


# ---------------------------------------------------------------- git checkouts


def test_parse_remote():
    assert gitplugin.parse_remote("https://github.com/o/r.git") == ("github.com", "o/r")
    assert gitplugin.parse_remote("git@github.com:o/r.git\n") == ("github.com", "o/r")
    assert gitplugin.parse_remote("ssh://git@GitLab.com/group/sub/r") == ("gitlab.com", "group/sub/r")
    assert gitplugin.parse_remote("https://example.com/o/r.git") is None
    assert gitplugin.parse_remote("https://github.com/o") is None
    assert gitplugin.parse_remote("https://github.com/o/../r") is None
    assert gitplugin.parse_remote("C:\\repos\\r") is None
    assert gitplugin.parse_remote("/srv/git/r.git") is None


@pytest.mark.skipif(not shutil.which("git"), reason="git not installed")
def test_git_index(tmp_path):

    repo = tmp_path / "repo"
    (repo / "sub dir").mkdir(parents=True)
    (repo / "same.txt").write_text("same")
    (repo / "sub dir" / "a b.bin").write_bytes(b"x")
    (repo / "edited.txt").write_text("v1")

    def git(*a):
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
        return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, env=env).stdout

    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "one")
    commit = git("rev-parse", "HEAD").decode().strip()
    git("remote", "add", "origin", "git@github.com:someone/thing.git")
    git("update-ref", "refs/remotes/origin/HEAD", commit)
    (repo / "edited.txt").write_text("v2")
    (repo / "new.txt").write_text("not committed")

    idx = gitplugin.Git()
    base = f"https://raw.githubusercontent.com/someone/thing/{commit}/"
    assert idx.urls_for(str(repo / "same.txt")) == [base + "same.txt"]
    assert idx.urls_for(str(repo / "sub dir" / "a b.bin")) == [base + "sub%20dir/a%20b.bin"]
    assert idx.urls_for(str(repo / "edited.txt")) == []
    assert idx.urls_for(str(repo / "new.txt")) == []
    outside = tmp_path / "loose.txt"
    outside.write_text("x")
    assert idx.urls_for(str(outside)) == []

    git("commit", "-qam", "two")  # unpushed: origin still points at the first commit
    idx = gitplugin.Git()
    assert idx.urls_for(str(repo / "edited.txt")) == []
    assert idx.urls_for(str(repo / "same.txt")) == [base + "same.txt"]


# ---------------------------------------------------------------- plugins


def test_builtin_plugins_load():
    plugins = hl.load_plugins()
    kinds = {n: c.kind for n, (c, _o) in plugins.items()}
    assert kinds == {
        "system-tags": "scan",
        "firefox": "scan",
        "chromium": "scan",
        "git": "scan",
        "software-heritage": "lookup",
        "wayback": "import",
        "commons": "import",
        "wikimedia": "lookup",
        "searxng": "name",
        "brave-api": "name",
        "archive-search": "name",
        "checksums": "import",
        "packages": "import",
        "pypi": "import",
        "torrents": "import",
        "github": "import",
        "winget": "import",
        "scoop": "import",
        "homebrew-cask": "import",
        "fdroid": "import",
        "arduino": "import",
    }
    scans = [p.name for p in hl.chosen_plugins(plugins, "scan")]
    assert scans == ["system-tags", "firefox", "chromium", "git"]
    assert hl.chosen_plugins(plugins, "lookup") == []  # lookups ask outside services, so they're off by default
    assert [p.name for p in hl.chosen_plugins(plugins, "lookup", use=["software-heritage"])] == ["software-heritage"]
    assert [p.name for p in hl.chosen_plugins(plugins, "scan", skip=["git", "firefox"])] == ["system-tags", "chromium"]
    with pytest.raises(SystemExit):
        hl.chosen_plugins(plugins, "scan", use=["nope"])


USER_PLUGIN = """
from hashlinks import ScanPlugin, LookupPlugin, ImportPlugin

class Notes(ScanPlugin):
    name = "notes"
    description = "addresses written next to each file in FILE.url"
    def urls_for(self, path):
        try:
            with open(path + ".url") as f:
                return [f.read().strip()]
        except OSError:
            return []

class Mirror(LookupPlugin):
    name = "mirror"
    description = "a made-up mirror"
    def urls_for_hashes(self, hashes, size):
        return [BASE + "/file.bin", "https://user:pw@example.com/x", BASE + "/file.bin"]

class Broken(ScanPlugin):
    name = "broken"
    description = "always fails"
    def urls_for(self, path):
        raise RuntimeError("oops")

class List(ImportPlugin):
    name = "list"
    description = "a fixed list"
    what = "anything"
    def records(self, what, limit):
        yield "sha256:" + "ab" * 32, {"url": "https://example.com/a", "size": 3}
        yield "nonsense", {"url": "https://example.com/b"}
        yield "sha1:" + "cd" * 20, {"url": "https://example.com/c?token=secret"}

PLUGINS = [Notes, Mirror, Broken, List]
"""


def test_user_plugins(home, web, capsys, tmp_path, monkeypatch):
    base, root = web
    pdir = tmp_path / "home" / "plugins"
    pdir.mkdir(parents=True)
    (pdir / "mine.py").write_text(USER_PLUGIN.replace("BASE", repr(base)))
    (pdir / "bad.py").write_text("raise ImportError('nope')")
    (pdir / "clash.py").write_text(
        "from hashlinks import ScanPlugin\n"
        "class G(ScanPlugin):\n    name = 'git'\n    description = 'x'\nPLUGINS = [G]\n"
    )
    folder = tmp_path / "files"
    folder.mkdir()
    (folder / "file.bin").write_bytes((root / "file.bin").read_bytes())
    (folder / "file.bin.url").write_text(base + "/file.bin")

    hl.main(["plugins"])
    cap = capsys.readouterr()
    assert "notes (on) [" in cap.out and "mirror (off until --use)" in cap.out and "list\n" in cap.out
    assert "Skipped plugin file" in cap.err and "bad.py" in cap.err
    assert "Two plugins are named git" in cap.err

    hl.main(["scan", str(folder), "--skip", "git", "--allow-private"])
    cap = capsys.readouterr()
    assert "Found by: notes (1)" in cap.out and base + "/file.bin" in cap.out
    assert cap.err.count("Plugin broken stopped working") == 1  # reported once, then left out

    async def go():
        nodes = await make_net(3)
        try:
            boot = f"127.0.0.1:{nodes[0].port}"
            loop = asyncio.get_running_loop()
            args = ["lookup", str(folder / "file.bin"), "--use", "mirror", "--bootstrap", boot, "--allow-private"]
            await loop.run_in_executor(None, hl.main, args + ["--no-share"])
            out = capsys.readouterr().out
            assert out.count(base + "/file.bin") == 1 and "from mirror" in out and "user:pw" not in out
            assert "Shared" not in out
            await loop.run_in_executor(None, hl.main, args)
            assert "Shared 1 link(s) the plugins found" in capsys.readouterr().out
            # the next lookup gets it from the network, without asking the plugin
            await loop.run_in_executor(None, hl.main, args[:2] + args[4:])
            out = capsys.readouterr().out
            assert base + "/file.bin" in out and "held by" in out and "from mirror" in out
            args = ["safe", str(folder), "--use", "mirror", "--min-sites", "1", "--bootstrap", boot, "--allow-private"]
            await loop.run_in_executor(None, hl.main, args)
            out = capsys.readouterr().out
            assert "Safe to delete" in out and "file.bin  (confirmed on" in out
            args = ["import", "list", "x", "--dry-run", "--bootstrap", boot]
            await loop.run_in_executor(None, hl.main, args)
            out = capsys.readouterr().out
            assert "Found 1 file(s)" in out and "https://example.com/a" in out and "token" not in out
        finally:
            await stop_all(nodes)

    run(go())


class SWHHandler(http.server.BaseHTTPRequestHandler):
    known = "ab" * 32

    def do_GET(self):
        if self.path == f"/api/1/content/sha256:{self.known}/":
            body = json.dumps({"data_url": "https://archive.softwareheritage.org/api/1/content/sha1:x/raw/"})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body.encode())
        elif "limit" in self.path or self.path.endswith(("cd" * 32) + "/"):
            self.send_response(429)
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


def test_software_heritage(monkeypatch):
    srv = http.server.HTTPServer(("127.0.0.1", 0), SWHHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("HASHLINKS_SWH_API", f"http://127.0.0.1:{srv.server_port}/api/1")
        swh = software_heritage.SoftwareHeritage()
        got = swh.urls_for_hashes({"sha256": "ab" * 32, "sha1": "00" * 20}, 3)
        assert got == ["https://archive.softwareheritage.org/api/1/content/sha1:x/raw/"]
        assert swh.urls_for_hashes({"sha256": "ef" * 32}, 3) == []
        assert swh.summary() == "software-heritage: has 1 of 2 file(s) asked about"
        assert swh.urls_for_hashes({"sha256": "cd" * 32}, 3) == []
        assert swh.urls_for_hashes({"sha256": "ab" * 32}, 3) == []  # stopped asking after the limit
        assert "limit" in swh.summary()
    finally:
        srv.shutdown()


class CommonsHandler(http.server.BaseHTTPRequestHandler):
    slowed = False

    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        sha1 = q.get("aisha1", [""])[0]
        if sha1 == "ee" * 20 or (sha1 == "dd" * 20 and not CommonsHandler.slowed):
            CommonsHandler.slowed = True
            self.send_response(429)
            self.send_header("Retry-After", "0")
            self.end_headers()
            return
        images = []
        if sha1 == "ab" * 20:
            images = [
                {"url": "https://upload.wikimedia.org/a/A.jpg?utm_source=x&utm_content=y", "size": 3, "sha1": sha1},
                {"name": "B.jpg", "url": "https://upload.wikimedia.org/b/B.jpg", "size": 9, "sha1": sha1},
                {"name": "C.jpg", "url": "https://upload.wikimedia.org/c/C.jpg", "size": 3, "sha1": "00" * 20},
            ]
        body = json.dumps({"query": {"allimages": images}}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def test_wikimedia_lookup(monkeypatch):
    srv = http.server.HTTPServer(("127.0.0.1", 0), CommonsHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("HASHLINKS_COMMONS_API", f"http://127.0.0.1:{srv.server_port}/w/api.php")
        wm = commons.Wikimedia()
        wm.gap = 0
        assert wm.urls_for_hashes({"sha1": "dd" * 20}, 3) == []  # waited once when asked to, then went on
        assert not wm.stopped
        wm.gap, wm.asked = 0, 0
        # only the file with the same SHA-1 and size
        assert wm.urls_for_hashes({"sha256": "cd" * 32, "sha1": "ab" * 20}, 3) == [
            "https://upload.wikimedia.org/a/A.jpg"
        ]
        assert wm.urls_for_hashes({"sha256": "cd" * 32}, 3) == []  # no SHA-1, nothing asked
        assert wm.urls_for_hashes({"sha1": "12" * 20}, 3) == []
        assert wm.summary() == "wikimedia: has 1 of 2 file(s) asked about"
        assert wm.urls_for_hashes({"sha1": "ee" * 20}, 3) == []
        assert wm.urls_for_hashes({"sha1": "ab" * 20}, 3) == []  # stopped asking
        assert "kept asking us to slow down" in wm.summary()
    finally:
        srv.shutdown()


# ---------------------------------------------------------------- the published node list


def test_parse_node_list():
    text = "# comment\n1.2.3.4:4747\n\nexample.org:5000  # a note\nnot a port:x\n[2001:db8::1]:4747\n1.2.3.4:4747\n"
    assert hl.parse_node_list(text) == [("1.2.3.4", 4747), ("example.org", 5000), ("2001:db8::1", 4747)]


def test_joins_through_published_list(home, capsys, monkeypatch):
    async def go():
        nodes = await make_net(3)
        listing = f"# test\n127.0.0.1:{nodes[1].port}\n"

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(listing.encode())

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        monkeypatch.setenv("HASHLINKS_NODES_URL", f"http://127.0.0.1:{srv.server_port}/nodes.txt")
        try:
            assert ("127.0.0.1", nodes[1].port) in hl.default_nodes()
            assert ("127.0.0.1", nodes[1].port) not in hl.default_nodes(tor=True)  # never fetched around Tor
            loop = asyncio.get_running_loop()
            args = ["lookup", "sha256:" + "ab" * 32, "--allow-private"]
            await loop.run_in_executor(None, hl.main, args)
            assert "no known links" in capsys.readouterr().out
        finally:
            srv.shutdown()
            await stop_all(nodes)

    run(go())


def test_no_nodes_message(home, capsys):
    with pytest.raises(SystemExit) as e:
        hl.main(["lookup", "sha256:" + "ab" * 32])
    assert "No nodes to join yet" in str(e.value)


def test_node_ignores_itself(home):
    async def go():
        n = hl.Node(host="127.0.0.1", port=0, allow_private=True)
        await n.start()
        try:
            assert await n.bootstrap([("127.0.0.1", n.port)]) is False
            assert len(n.table) == 0
        finally:
            await n.stop()

    run(go())


def test_packaged_node_list_parses():
    with open(os.path.join(os.path.dirname(hl.__file__), "nodes.txt"), encoding="utf-8") as f:
        assert hl.parse_node_list(f.read()), "nodes.txt lists no node"


def test_lookup_takes_folders(home, tmp_path, capsys):
    folder = tmp_path / "docs"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "a.txt").write_text("a")
    (folder / ".secret").write_text("never looked up")

    async def go():
        nodes = await make_net(3)
        try:
            label = "sha256:" + hashlib.sha256(b"a").hexdigest()
            await nodes[0].announce(label, [{"url": "https://example.com/a.txt"}])
            boot = f"127.0.0.1:{nodes[0].port}"
            args = ["lookup", str(folder), str(tmp_path / "missing.txt"), "--bootstrap", boot, "--allow-private"]
            await asyncio.get_running_loop().run_in_executor(None, hl.main, args)
        finally:
            await stop_all(nodes)

    run(go())
    out = capsys.readouterr().out
    assert "missing.txt: neither a file nor" in out
    assert "https://example.com/a.txt" in out and "1 of 1 file(s) have known links" in out
    assert ".secret" not in out


def test_add_explains_local_files_given_as_links(home, tmp_path, capsys):
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text("a")
    b.write_text("b")
    with pytest.raises(SystemExit) as e:
        hl.main(["add", str(a), str(b)])
    assert "add takes one file, then its download links" in str(e.value)
    assert f"skipped {b}: that's a file or folder here, not a link" in capsys.readouterr().out


def test_add_explains_folders_and_missing_links(home, tmp_path):
    with pytest.raises(SystemExit) as e:
        hl.main(["add", str(tmp_path)])
    assert "hashlinks scan" in str(e.value) and "--announce" in str(e.value)
    f = tmp_path / "a.txt"
    f.write_text("a")
    with pytest.raises(SystemExit) as e:
        hl.main(["add", str(f)])
    assert "Give the file's download link too" in str(e.value)


def test_walk_files_leaves_out_hidden_and_cache(tmp_path):
    for rel in ["a.txt", ".netrc", ".ssh/id_ed25519", "pkg/__pycache__/x.pyc", "pkg/b.py", "c.txt.hashlinks"]:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    got = sorted(os.path.relpath(p, tmp_path) for p in hl.walk_files(str(tmp_path)))
    assert got == ["a.txt", os.path.join("pkg", "b.py")]
    assert [os.path.basename(p) for p in hl.walk_files(str(tmp_path), stubs=True)] == ["c.txt.hashlinks"]


def test_no_command_shows_help_and_where_to_start(capsys):
    hl.main([])
    out = capsys.readouterr().out
    assert "usage: hashlinks" in out
    assert "hashlinks safe ~/Downloads" in out and "hashlinks free" in out and "hashlinks restore" in out


def test_pyz_runs_and_finds_its_node_list(tmp_path):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, HASHLINKS_HOME=str(tmp_path))
    subprocess.run([sys.executable, os.path.join(root, "tools", "build_pyz.py")], check=True, env=env)
    pyz = os.path.join(root, "dist", "hashlinks.pyz")
    out = subprocess.run([sys.executable, pyz, "plugins"], check=True, capture_output=True, text=True, env=env).stdout
    assert "git (on)" in out
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); import hashlinks; print(hashlinks.parse_node_list("
        "__import__('importlib.resources').resources.files('hashlinks').joinpath('nodes.txt').read_text()))"
    )
    out = subprocess.run([sys.executable, "-c", code, pyz], check=True, capture_output=True, text=True).stdout
    assert "4747" in out


# ---------------------------------------------------------------- what a newcomer runs into


def test_cli_safe_uses_what_this_computer_knows(home, web2, capsys, tmp_path):
    base, alt, root = web2
    dl = tmp_path / "Downloads"
    dl.mkdir()
    (dl / "file.bin").write_bytes((root / "file.bin").read_bytes())
    make_firefox(home / "userhome", [(base + "/file.bin", dl / "file.bin", (dl / "file.bin").stat().st_size)])

    async def go():
        nodes = await make_net(5)
        try:
            boot = f"127.0.0.1:{nodes[0].port}"
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, hl.main, ["safe", str(dl), "--bootstrap", boot, "--allow-private"])
            out = capsys.readouterr().out
            assert "0 safe to delete, 1 with some copies, 0 with no known copy" in out
            assert f"confirmed on {hl.site_of(base)}" in out
            assert "Nothing was shared" in out and f"hashlinks scan {dl} --announce" in out
            # safe only looks; the link found in the browser's history isn't announced
            label = "sha256:" + hashlib.sha256((dl / "file.bin").read_bytes()).hexdigest()
            assert not any(label in n.store for n in nodes)
        finally:
            await stop_all(nodes)

    run(go())


def test_safe_keeps_long_lists_short(home, tmp_path):
    mine = tmp_path / "many"
    mine.mkdir()
    for i in range(15):
        (mine / f"f{i:02}.bin").write_bytes(bytes([i]) * 100)

    async def go():
        nodes = await make_net(3)
        try:
            db = hl.LocalDB()
            client = hl.Node(allow_private=True, db=db)
            await client.bootstrap([("127.0.0.1", nodes[0].port)])
            files = sorted(str(p) for p in mine.iterdir())
            lines = []
            await hl.safe_report(client, db, files, out=lines.append, folder=str(mine))
            text = "\n".join(lines)
            assert "0 safe to delete, 0 with some copies, 15 with no known copy" in text
            assert "...and 5 more (add --all to list every file)" in text
            assert "f09.bin" in text and "f10.bin" not in text
            assert "hashlinks add FILE URL" in text
            lines.clear()
            await hl.safe_report(client, db, files, out=lines.append, show_all=True)
            assert "f14.bin" in "\n".join(lines)
        finally:
            await stop_all(nodes)

    run(go())


@pytest.fixture
def picky(tmp_path):
    """A site that refuses robots at /locked, and serves a web page at /page.html."""

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/locked":
                self.send_response(403)
                self.end_headers()
                return
            body = b"<html><body><a href='/real.pdf'>Download</a></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_check_link_explains_refusals_and_web_pages(picky):
    want = hashlib.sha256(b"the real file").hexdigest()
    res = hl.check_link(picky + "/locked", want, 13)
    assert not res.checked and "only let browsers download" in res.reason
    res = hl.check_link(picky + "/page.html", want, 13)
    assert res.checked and res.gone and res.reason == hl.WEB_PAGE
    res = hl.check_link(picky + "/page.html", want)  # size unknown: found from the content instead
    assert res.reason == hl.WEB_PAGE


def test_free_then_restore(home, web2, capsys, tmp_path, monkeypatch):
    base, alt, root = web2
    (root / "a.bin").write_bytes(b"A" * 5000)
    mine = tmp_path / "mine"
    (mine / "sub").mkdir(parents=True)
    a = mine / "sub" / "a.bin"
    a.write_bytes(b"A" * 5000)
    os.utime(a, (1_600_000_000, 1_600_000_000))
    (mine / "c.bin").write_bytes(b"C" * 5000)
    label = "sha256:" + hashlib.sha256(b"A" * 5000).hexdigest()

    async def go():
        nodes = await make_net(4)
        try:
            boot = f"127.0.0.1:{nodes[0].port}"
            net = ["--bootstrap", boot, "--allow-private"]
            await nodes[0].announce(label, [{"url": base + "/a.bin"}, {"url": alt + "/a.bin"}])
            loop = asyncio.get_running_loop()

            def cli(*argv):
                return loop.run_in_executor(None, hl.main, [*argv, *net])

            # a dry run, and a run nobody can confirm, delete nothing
            await cli("free", str(mine), "--dry-run")
            assert "1 file(s), 4.9 KB, can be freed" in capsys.readouterr().out and a.exists()
            monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
            with pytest.raises(SystemExit) as e:
                await cli("free", str(mine))
            assert "--yes" in str(e.value) and a.exists()

            await cli("free", str(mine), "--yes")
            out = capsys.readouterr().out
            assert "Freed 4.9 KB: deleted 1 file(s)" in out
            assert not a.exists() and (mine / "c.bin").exists()
            note = json.loads((mine / "sub" / "a.bin.hashlinks").read_text())
            assert note["sha256"] == label[7:] and len(note["links"]) == 2 and "hashlinks restore" in note["note"]
            # a running node keeps these links shared, and watches them
            assert sorted(st for h, _u, _s, _c, st in hl.LocalDB().mine() if h == label) == ["freed", "freed"]

            await cli("restore", str(mine), "--list")
            assert "1 freed file(s), 4.9 KB" in capsys.readouterr().out

            # the saved links have stopped working, so the network is asked for newer ones
            note["links"] = [base + "/gone.bin"]
            (mine / "sub" / "a.bin.hashlinks").write_text(json.dumps(note))
            await cli("restore", str(mine))
            out = capsys.readouterr().out
            assert "Restored 1 of 1 file(s)" in out
            assert a.read_bytes() == b"A" * 5000 and int(a.stat().st_mtime) == 1_600_000_000
            assert not (mine / "sub" / "a.bin.hashlinks").exists()
            assert sorted(os.listdir(mine / "sub")) == ["a.bin"]  # no partial download left behind
        finally:
            await stop_all(nodes)

    run(go())


def test_restore_keeps_the_note_when_nothing_works(home, web, capsys, tmp_path):
    base, root = web
    f = tmp_path / "x.bin"
    rec = {"hashlinks": 1, "name": "x.bin", "size": 3, "sha256": hashlib.sha256(b"xyz").hexdigest(), "links": []}
    rec["links"] = [base + "/other.bin"]  # serves something else
    hl.write_stub(str(f), rec)
    hl.LocalDB()  # no nodes known, so the network can't help either
    with pytest.raises(SystemExit):
        hl.main(["restore", str(f), "--allow-private"])
    out = capsys.readouterr().out
    assert "size differs" in out and "the note stays" in out
    assert (tmp_path / "x.bin.hashlinks").exists() and not f.exists()


def test_checksum_lists():
    from hashlinks.plugins import checksums

    a, b, c = "a" * 64, "b" * 64, "c" * 40
    text = "\n".join(
        [
            "-----BEGIN PGP SIGNED MESSAGE-----",
            "Hash: SHA256",
            f"{a} *debian-13.iso",
            f"{b}  sub/dir/tool.zip",
            f"SHA256 (Fedora-43.iso) = {'d' * 64}",
            f"SHA1 (old.img) = {c}",
            f"SHA256 (wrong-length.iso) = {c}",
            f"{'e' * 64}  ../../etc/passwd",
            f"{'f' * 64}  https://elsewhere.example/x.iso",
            f"{'1' * 64}  gone.iso",
            "not a checksum line",
        ]
    )
    sizes = {"gone.iso": (None, True), "debian-13.iso": (123, False)}

    def head(url):
        return sizes.get(url.rsplit("/", 1)[1], (None, False))

    got = list(
        checksums.checksum_records(
            "https://cdimage.example.org/release/SHA256SUMS",
            fetch=lambda u: text,
            head=head,
            get_torrent=lambda u: None,
        )
    )
    base = "https://cdimage.example.org/release/"
    assert got == [
        (f"sha256:{a}", {"url": base + "debian-13.iso", "size": 123, "via": "checksums"}),
        (f"sha256:{b}", {"url": base + "sub/dir/tool.zip", "size": None, "via": "checksums"}),
        (f"sha256:{'d' * 64}", {"url": base + "Fedora-43.iso", "size": None, "via": "checksums"}),
        (f"sha1:{c}", {"url": base + "old.img", "size": None, "via": "checksums"}),
    ]


def test_node_keeps_what_it_holds_across_restarts(home, tmp_path):
    path = str(tmp_path / "held.sqlite")

    async def go():
        a = await hl.Node(host="127.0.0.1", port=0, allow_private=True, held_path=path).start()
        label = "sha256:" + "ab" * 32
        key = hl.dht_key("sha256", "ab" * 32)
        ok, _ = a.accept(key, [{"url": "https://example.com/f.bin", "size": 5}], label)
        old = "sha1:" + "cd" * 20
        oldkey = hl.dht_key("sha1", "cd" * 20)
        a.accept(oldkey, [{"url": "https://example.com/old.bin"}], old)
        rec = a.store[oldkey]
        rec["https://example.com/old.bin"]["seen"] -= hl.TTL + 60
        a.store[oldkey] = rec
        assert ok
        await a.stop()
        b = await hl.Node(host="127.0.0.1", port=0, allow_private=True, held_path=path).start()
        assert len(b.store) == 2 and b.links_for(oldkey) == []
        await b.expire()  # the expired record goes
        assert len(b.store) == 1 and oldkey not in b.store
        assert list(b.store[key]) == ["https://example.com/f.bin"] and b.kinds[key] == label
        await b.stop()

    run(go())


def test_node_moves_an_old_held_file_into_its_database(home, tmp_path):
    old = tmp_path / "held.json"
    hx = "ab" * 32
    records = [
        {"hash": "sha256:" + hx, "links": [{"url": "https://example.com/f.bin", "seen": time.time()}]},
        {"hash": "sha1:" + "cd" * 20, "links": [{"url": "https://example.com/o.bin", "seen": 1.0}]},
    ]
    old.write_text(json.dumps({"version": 1, "records": records}))

    async def go():
        a = await hl.Node(host="127.0.0.1", port=0, allow_private=True, held_path=str(tmp_path / "h.sqlite")).start()
        assert a.load_held(str(old)) == 1  # the expired one isn't taken
        assert not old.exists() and (tmp_path / "held.json.imported").exists()
        assert a.kinds[hl.dht_key("sha256", hx)] == "sha256:" + hx
        await a.stop()

    run(go())
    assert hl.TTL == 30 * 24 * 3600


def test_still_there(web):
    base, root = web
    size = (root / "file.bin").stat().st_size
    assert hl.still_there(base + "/file.bin", size) == (False, "still there")
    gone, why = hl.still_there(base + "/file.bin", size + 1)
    assert gone and "size differs" in why
    assert hl.still_there(base + "/nope.bin", 5) == (True, "HTTP 404")


def test_standard_torrent_rules(tmp_path):
    from hashlinks import torrent as tt

    assert [tt.piece_length(n) for n in (1, 16384 * 2048, 16384 * 2048 + 1, 1 << 40)] == [
        16384,
        16384,
        32768,
        1 << 24,
    ]
    assert tt.bencode({"b": 1, "a": [b"x", "yz"]}) == b"d1:al1:x2:yze1:bi1ee"
    data = os.urandom(70000)
    f = tmp_path / "some name.iso"
    f.write_bytes(data)
    info, hx = tt.standard_info(str(f), len(data))
    assert hx == hashlib.sha256(data).hexdigest()
    assert set(info) == {"length", "name", "piece length", "pieces"} and info["name"] == hx
    pieces = b"".join(hashlib.sha1(data[i : i + 16384]).digest() for i in range(0, len(data), 16384))
    assert info["pieces"] == pieces
    # the same bytes under another name make the same torrent
    g = tmp_path / "copy.bin"
    g.write_bytes(data)
    ih = tt.infohash(info)
    assert tt.infohash(tt.standard_info(str(g), len(data))[0]) == ih
    link = tt.magnet(ih, hx, len(data), ["udp://tracker.example:1337/announce"])
    assert tt.magnet_infohash(link) == ih
    b32 = base64.b32encode(bytes.fromhex(ih)).decode()
    assert tt.magnet_infohash(f"magnet:?xt=urn:btih:{b32}&dn=x") == ih
    assert tt.magnet_infohash("https://example.com/") is None and hl.link_problem(link) is None
    with pytest.raises(ValueError):
        tt.standard_info(str(f), 0)


def test_cli_torrent_and_lookup_marks_it(home, capsys, tmp_path):
    from hashlinks import torrent as tt

    data = b"T" * 50000
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.iso").write_bytes(data)
    (src / "empty").write_bytes(b"")
    out, seeds = tmp_path / "torrents", tmp_path / "seeds"
    hx = hashlib.sha256(data).hexdigest()
    label = "sha256:" + hx
    hl.LocalDB().add_mine(label, "https://mirror.example/a.iso", len(data), time.time(), "matches")

    async def go():
        nodes = await make_net(3)
        try:
            boot = ["--bootstrap", f"127.0.0.1:{nodes[0].port}", "--allow-private"]
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None,
                hl.main,
                ["torrent", str(src), "--out", str(out), "--seed-dir", str(seeds), "--announce", *boot],
            )
            text = capsys.readouterr().out
            assert "Made 1 torrent(s)" in text and "skipped" in text and "Announced 1 magnet link(s)" in text
            meta = (out / "a.iso.torrent").read_bytes()
            info = tt.standard_info(str(src / "a.iso"), len(data))[0]
            assert tt.bencode(info) in meta and b"8:url-listl" in meta and b"https://mirror.example/a.iso" in meta
            if hasattr(os, "symlink") and (seeds / hx).is_symlink():
                assert (seeds / hx).read_bytes() == data
            os.environ["HASHLINKS_BT_BOOTSTRAP"] = ""  # no BitTorrent network in tests
            try:
                await loop.run_in_executor(None, hl.main, ["lookup", str(src / "a.iso"), "--seeders", *boot])
            finally:
                del os.environ["HASHLINKS_BT_BOOTSTRAP"]
            text = capsys.readouterr().out
            assert "the standard torrent of this file; BitTorrent's network didn't answer" in text
        finally:
            for n in nodes:
                await n.stop()

    run(go())


class FakeDHTNode(asyncio.DatagramProtocol):
    """Answers get_peers like a mainline DHT node: with closer nodes, or with peers and a scrape."""

    def __init__(self, nodes=b"", peers=(), seeds=()):
        from hashlinks import btdht

        self.id = os.urandom(20)
        self.nodes, self.peers = nodes, [socket_bytes(ip, port) for ip, port in peers]
        self.bf = bytearray(256)
        for ip in seeds:
            btdht.bloom_add(self.bf, ip)
        self.asked = []

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        from hashlinks import btdht

        q = btdht.bdecode(data)
        self.asked.append(q)
        r = {"id": self.id, "token": b"tk", "nodes": self.nodes}
        if self.peers:
            r["values"] = self.peers
            r["BFsd"] = bytes(self.bf)
            r["BFpe"] = bytes(256)
        self.transport.sendto(btdht.bencode({"t": q[b"t"], "y": "r", "r": r}), addr)


def socket_bytes(ip, port):
    import socket

    return socket.inet_aton(ip) + port.to_bytes(2, "big")


def test_btdht_counts_peers_and_seeds(monkeypatch):
    from hashlinks import btdht

    assert btdht.bdecode(b"d1:ai1e1:bl2:xyee") == {b"a": 1, b"b": [b"xy"]}
    with pytest.raises(btdht.BencodeError):
        btdht.bdecode(b"d1:ai1e")
    bf = bytearray(256)
    for i in range(200):
        btdht.bloom_add(bf, f"10.0.{i // 250}.{i % 250 + 1}")
    assert 180 <= btdht.bloom_estimate(bf) <= 220 and btdht.bloom_estimate(bytearray(256)) == 0

    async def go():
        loop = asyncio.get_running_loop()
        seeds = [f"192.0.2.{i}" for i in range(1, 6)]
        near = FakeDHTNode(peers=[("192.0.2.1", 6881), ("192.0.2.2", 6881), ("198.51.100.7", 51413)], seeds=seeds)
        t2, _ = await loop.create_datagram_endpoint(lambda: near, local_addr=("127.0.0.1", 0))
        near_addr = t2.get_extra_info("sockname")
        boot = FakeDHTNode(nodes=near.id + socket_bytes(*near_addr))
        t1, _ = await loop.create_datagram_endpoint(lambda: boot, local_addr=("127.0.0.1", 0))
        monkeypatch.setenv("HASHLINKS_BT_BOOTSTRAP", f"127.0.0.1:{t1.get_extra_info('sockname')[1]}")
        try:
            got = await btdht.swarm("ab" * 20, timeout=5)
        finally:
            t1.close()
            t2.close()
        assert got["peers"] == 3 and got["seeds"] == 5 and got["downloaders"] == 0 and got["nodes"] == 2
        q = near.asked[0]
        assert q[b"q"] == b"get_peers" and q[b"ro"] == 1 and q[b"a"][b"scrape"] == 1
        assert q[b"a"][b"info_hash"] == bytes.fromhex("ab" * 20)
        assert "about 5 seeding" in btdht.describe(got)
        monkeypatch.setenv("HASHLINKS_BT_BOOTSTRAP", "")
        assert btdht.describe(await btdht.swarm("ab" * 20, timeout=1)) == "BitTorrent's network didn't answer"

    run(go())


def test_seeders_refuse_tor(home):
    with pytest.raises(SystemExit) as e:
        hl.main(["lookup", "sha256:" + "a" * 64, "--seeders", "--tor"])
    assert "UDP" in str(e.value)


@pytest.fixture
def ranged(tmp_path):
    """A server that answers Range requests and sends ETag and Last-Modified, and counts what it sends."""
    root = tmp_path / "ranged"
    root.mkdir()
    state = {"sent": 0, "ranges": True, "etag": '"v1"'}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            f = root / self.path.lstrip("/")
            if not f.is_file():
                self.send_error(404)
                return
            data = f.read_bytes()
            rng = self.headers.get("Range")
            if rng and state["ranges"]:
                a, b = (int(x) for x in rng.split("=")[1].split("-"))
                body = data[a : b + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {a}-{a + len(body) - 1}/{len(data)}")
            else:
                body = data
                self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", state["etag"])
            self.send_header("Last-Modified", "Sun, 13 Dec 2026 00:00:00 GMT")
            self.end_headers()
            try:
                self.wfile.write(body)
                state["sent"] += len(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    yield f"http://127.0.0.1:{port}", f"http://localhost:{port}", root, state
    srv.shutdown()


def test_downloads_stop_early_and_rechecks_are_small(home, ranged, tmp_path):
    base, alt, root, state = ranged
    data = os.urandom(6 << 20)
    (root / "big.bin").write_bytes(data)
    mine = tmp_path / "mine" / "big.bin"
    mine.parent.mkdir()
    mine.write_bytes(data)
    hashes = {"sha256": hashlib.sha256(data).hexdigest()}

    # a copy that differs early stops the download early
    other = tmp_path / "other.bin"
    other.write_bytes(bytes([data[0] ^ 0xFF]) + data[1:])  # always a different first byte
    res = hl.check_link(base + "/big.bin", {"sha256": "0" * 64}, len(data), local=str(other))
    assert not res.ok and res.gone and res.nbytes < 1 << 20

    full = hl.check_link(base + "/big.bin", hashes, len(data), local=str(mine))
    assert (
        full.ok
        and full.nbytes == len(data)
        and full.stamps
        == {
            "etag": '"v1"',
            "modified": "Sun, 13 Dec 2026 00:00:00 GMT",
        }
    )
    spot = hl.spot_check(base + "/big.bin", str(mine), len(data), full.stamps)
    assert spot.ok and spot.nbytes <= hl.SPOT_PIECES * hl.SPOT_PIECE
    # a changed first piece is caught
    (root / "big.bin").write_bytes(bytes([data[0] ^ 0xFF]) + data[1:])
    bad = hl.spot_check(base + "/big.bin", str(mine), len(data), full.stamps)
    assert bad is not None and not bad.ok and bad.gone
    (root / "big.bin").write_bytes(data)
    # a new version stamp, no ranges, no stamps, or a small file: download it whole instead
    state["etag"] = '"v2"'
    assert hl.spot_check(base + "/big.bin", str(mine), len(data), full.stamps) is None
    state["etag"] = '"v1"'
    state["ranges"] = False
    assert hl.spot_check(base + "/big.bin", str(mine), len(data), full.stamps) is None
    state["ranges"] = True
    assert hl.spot_check(base + "/big.bin", str(mine), len(data), None) is None
    assert hl.spot_check(base + "/big.bin", str(mine), 1000, full.stamps) is None

    async def go():
        nodes = await make_net(4)
        try:
            label = "sha256:" + hashes["sha256"]
            await nodes[0].announce(label, [{"url": base + "/big.bin"}, {"url": alt + "/big.bin"}])
            db = hl.LocalDB()
            client = hl.Node(allow_private=True, db=db)
            await client.bootstrap([("127.0.0.1", nodes[0].port)])
            files = [str(mine)]
            g = await hl.safe_report(client, db, files, out=lambda *_: None)
            assert len(g["safe"]) == 1 and state["sent"] >= 2 * len(data)
            # checks older than --recheck-days get a spot check, not a second full download
            state["sent"] = 0
            lines = []
            g = await hl.safe_report(client, db, files, recheck_days=0, out=lines.append)
            assert len(g["safe"]) == 1 and 0 < state["sent"] <= 2 * hl.SPOT_PIECES * hl.SPOT_PIECE
            # unless you ask for full checks
            state["sent"] = 0
            g = await hl.safe_report(client, db, files, recheck_days=0, full_checks=True, out=lambda *_: None)
            assert len(g["safe"]) == 1 and state["sent"] == 2 * len(data)
        finally:
            await stop_all(nodes)

    run(go())


def test_held_counts_what_a_node_holds(home, capsys):
    path = hl.held_db_path()
    with pytest.raises(SystemExit):
        hl.main(["held"])

    async def go():
        a = await hl.Node(host="127.0.0.1", port=0, allow_private=True, held_path=path).start()
        for hx, urls in (
            ("ab" * 32, ["https://a.example.com/f", "https://b.example.org/f"]),
            ("cd" * 32, ["https://a.example.com/g"]),
        ):
            a.accept(hl.dht_key("sha256", hx), [{"url": u, "via": "checksums"} for u in urls], "sha256:" + hx)
        await a.stop()

    run(go())
    hl.main(["held"])
    out = capsys.readouterr().out
    assert "holds 2 file(s) and 3 link(s)" in out and "example.com (2)" in out and "checksums (3)" in out
    hl.main(["held", "--list"])
    assert capsys.readouterr().out.count("https://") == 3


def test_packages_index():
    from hashlinks.plugins import packages

    a, b = "a" * 64, "B" * 64
    text = f"""Package: one
Filename: pool/main/o/one/one_1.0_amd64.deb
Size: 1234
SHA256: {a}
Description: first line
 a continuation: with a colon

Package: two
Filename: pool/main/t/two/two_2.0_all.deb
SHA256: {b}

Package: sneaky
Filename: ../../etc/passwd
SHA256: {"c" * 64}

Package: nohash
Filename: pool/main/n/nohash.deb
"""
    url = "https://archive.example.org/ubuntu/dists/noble/main/binary-amd64/Packages.xz"
    recs = list(packages.package_records(url, opener=lambda u: iter(text.splitlines(True))))
    assert recs == [
        (
            f"sha256:{a}",
            {
                "url": "https://archive.example.org/ubuntu/pool/main/o/one/one_1.0_amd64.deb",
                "size": 1234,
                "via": "packages",
            },
        ),
        (
            f"sha256:{b.lower()}",
            {
                "url": "https://archive.example.org/ubuntu/pool/main/t/two/two_2.0_all.deb",
                "size": None,
                "via": "packages",
            },
        ),
    ]
    assert len(list(packages.package_records(url, limit=1, opener=lambda u: iter(text.splitlines(True))))) == 1
    with pytest.raises(ValueError):
        list(packages.package_records("https://archive.example.org/Packages.xz"))


def test_packages_index_unpacks_xz(monkeypatch):
    import io
    import lzma

    from hashlinks.plugins import packages

    body = lzma.compress(f"Filename: pool/x.deb\nSize: 5\nSHA256: {'e' * 64}\n".encode())
    monkeypatch.setattr(packages.urllib.request, "urlopen", lambda req, timeout: io.BytesIO(body))
    url = "https://archive.example.org/debian/dists/trixie/main/binary-amd64/Packages.xz"
    assert list(packages.package_records(url)) == [
        (f"sha256:{'e' * 64}", {"url": "https://archive.example.org/debian/pool/x.deb", "size": 5, "via": "packages"})
    ]


def test_pypi_records():
    from hashlinks.plugins import pypi

    def fetch(url):
        if "top-pypi" in url:
            return {"rows": [{"project": "requests"}, {"project": "bad name!"}, {"project": "numpy"}]}
        name = url.split("/pypi/")[1].split("/")[0]
        if name == "numpy":
            raise OSError("not found")
        return {
            "urls": [
                {"url": "https://files.pythonhosted.org/r.whl", "digests": {"sha256": "A" * 64}, "size": 10},
                {"url": "https://files.pythonhosted.org/old.whl", "digests": {"sha256": "b" * 64}, "yanked": True},
                {"url": "https://elsewhere.example/r.tar.gz", "digests": {"sha256": "c" * 64}},
            ]
        }

    assert pypi.package_names("top:5", fetch) == ["requests", "numpy"]
    assert pypi.package_names("requests, numpy") == ["requests", "numpy"]
    with pytest.raises(ValueError):
        pypi.package_names("top:lots")
    with pytest.raises(ValueError):
        pypi.package_names("rm -rf")
    assert list(pypi.pypi_records("top:5", fetch=fetch)) == [
        (f"sha256:{'a' * 64}", {"url": "https://files.pythonhosted.org/r.whl", "size": 10, "via": "pypi"})
    ]


def test_replicate_skips_fresh_hashes():
    async def go():
        a, b = await make_net(2)
        try:
            a.accept(H, [{"url": "https://a.example/f"}])
            await a.replicate()
            assert H not in b.store  # just arrived at a, so whoever sent it is copying it too
            a._touched[H] -= hl.REPLICATE_KEY_AFTER + 1
            await a.replicate()
            assert H in b.store
            a._touched[H] = before = time.time() - 100
            await b.replicate()  # b just got it, so it doesn't send it back
            assert a._touched[H] == before
        finally:
            await stop_all([a, b])

    run(go())


def _multi_torrent(parts, plen):
    """A multi-file .torrent for [(path, bytes, is_padding)], with real piece hashes."""
    from hashlinks import torrent as tt

    blob = b"".join(data for _p, data, _pad in parts)
    pieces = b"".join(hashlib.sha1(blob[i : i + plen]).digest() for i in range(0, len(blob), plen))
    files = []
    for path, data, pad in parts:
        f = {"length": len(data), "path": path.split("/")}
        if pad:
            f["attr"] = "p"
        files.append(f)
    info = {"name": "bundle", "piece length": plen, "pieces": pieces, "files": files}
    return tt.bencode({"announce": "udp://tracker.example:6969/announce", "info": info}), tt.infohash(info)


def test_matching_files_inside_torrents(tmp_path):
    from hashlinks import torrent as tt

    plen = 1 << 14
    a = os.urandom(plen * 2 + 500)  # followed by padding, so all of it can be checked
    b = os.urandom(plen + 100)  # runs straight into c, so its last 100 bytes can't be
    c = os.urandom(3000)  # the torrent's last piece
    pad = b"\0" * (plen - 500)
    data, ih = _multi_torrent(
        [("a.bin", a, False), (".pad/1", pad, True), ("b.bin", b, False), ("c.bin", c, False)], plen
    )
    t = tt.parse_torrent(data)
    assert t["infohash"] == ih and t["trackers"] == ["udp://tracker.example:6969/announce"]
    keyed = {f["path"]: k for f, k in tt.torrent_keys(t)}
    assert set(keyed) == {"a.bin", "b.bin"}  # c doesn't start at the start of a piece
    for name, blob in (("a.bin", a), ("b.bin", b)):
        p = tmp_path / name
        p.write_bytes(blob)
        sha1 = hashlib.sha1(blob).hexdigest()
        assert keyed[name] in tt.local_keys(str(p), len(blob), sha1)
    fa = next(f for f in t["files"] if f["path"] == "a.bin")
    fb = next(f for f in t["files"] if f["path"] == "b.bin")
    assert tt.verify_file(t, fa, str(tmp_path / "a.bin")) == (True, 0)
    assert tt.verify_file(t, fb, str(tmp_path / "b.bin")) == (True, 100)
    bad = tmp_path / "bad.bin"
    bad.write_bytes(a[:-1] + bytes([a[-1] ^ 1]))
    assert tt.verify_file(t, fa, str(bad)) == (False, 0)
    link = tt.magnet_for(t, fb)
    assert tt.magnet_infohash(link) == ih and "so=2" in link
    # a whole small file that is a single-file torrent is found by its SHA-1 alone
    small = tmp_path / "small.txt"
    small.write_bytes(b"hello torrents")
    info, _hx = tt.standard_info(str(small), small.stat().st_size)
    single = tt.parse_torrent(tt.torrent_bytes(info))
    [(f, k)] = tt.torrent_keys(single)
    assert k in tt.local_keys(str(small), small.stat().st_size, hashlib.sha1(b"hello torrents").hexdigest())
    assert tt.magnet_for(single).endswith(f"xl={len(b'hello torrents')}")
    for junk in (b"", b"not a torrent", b"d4:infod4:name1:xee", data[:-5]):
        with pytest.raises(tt.TorrentError):
            tt.parse_torrent(junk)


def test_lookup_finds_torrent_copies(tmp_path):
    from hashlinks import torrent as tt
    from hashlinks.plugins import torrents

    plen = 1 << 14
    mine = os.urandom(plen * 3)
    other = os.urandom(5000)
    data, ih = _multi_torrent([("dir/mine.mkv", mine, False), ("other.txt", other, False)], plen)
    url = "https://torrents.example/bundle.torrent"
    recs = list(torrents.torrent_records(url, fetch=lambda u: data))
    # other.txt starts a piece and ends the torrent, so it can be matched too
    assert [r[1] for r in recs] == [
        {"url": url, "size": len(mine), "via": "torrent"},
        {"url": url, "size": len(other), "via": "torrent"},
    ]
    path = tmp_path / "mine.mkv"
    path.write_bytes(mine)
    hashes = {"sha256": hashlib.sha256(mine).hexdigest(), "sha1": hashlib.sha1(mine).hexdigest()}

    async def go():
        nodes = await make_net(5)
        try:
            for label, link in recs:
                assert await nodes[1].announce(label, [link])
            found, broken = await hl.torrent_copies(
                nodes[3], str(path), len(mine), hashes, fetch=lambda u: tt.parse_torrent(data)
            )
            assert broken == []
            assert [tt.magnet_infohash(lk["url"]) for lk in found] == [ih]
            assert "so=0" in found[0]["url"] and found[0]["note"] == "its pieces match your file"
            # a changed copy isn't matched
            # flip a bit of the last byte, so the copy differs whatever that byte was
            path.write_bytes(mine[:-1] + bytes([mine[-1] ^ 1]))
            found, _ = await hl.torrent_copies(
                nodes[3], str(path), len(mine), hashes, fetch=lambda u: tt.parse_torrent(data)
            )
            assert found == []
        finally:
            await stop_all(nodes)

    run(go())


def test_checksum_list_adds_torrents_published_next_to_images(tmp_path):
    from hashlinks import torrent as tt
    from hashlinks.plugins import checksums

    iso = os.urandom(40000)
    f = tmp_path / "distro.iso"
    f.write_bytes(iso)
    info, hx = tt.standard_info(str(f), len(iso))
    info["name"] = "distro.iso"
    t = tt.parse_torrent(tt.torrent_bytes(info, ["https://tracker.example/announce"]))
    text = f"{hx}  distro.iso\n{'b' * 64}  notes.txt\n"
    asked = []

    def get_torrent(url):
        asked.append(url)
        return t

    recs = list(
        checksums.checksum_records(
            "https://dl.example/rel/SHA256SUMS",
            fetch=lambda u: text,
            head=lambda u: (len(iso) if u.endswith(".iso") else 9, False),
            get_torrent=get_torrent,
        )
    )
    assert asked == ["https://dl.example/rel/distro.iso"]  # only disk images are asked about
    urls = [link["url"] for _label, link in recs]
    assert urls[0] == "https://dl.example/rel/distro.iso"
    assert tt.magnet_infohash(urls[1]) == t["infohash"] and recs[1][0] == f"sha256:{hx}"
    assert recs[2][0].startswith("btpiece:") and urls[2] == "https://dl.example/rel/distro.iso.torrent"
    assert urls[3] == "https://dl.example/rel/notes.txt"
    # a torrent of something else (another size) is left out
    t2 = dict(t, total=1)
    assert (
        checksums.torrent_records_for(
            f"sha256:{hx}", "https://x.example/distro.iso", len(iso), "distro.iso", lambda u: t2
        )
        == []
    )


def test_github_releases():
    from hashlinks.plugins import github

    asked = []

    def fetch(url):
        asked.append(url)
        return [
            {
                "draft": False,
                "assets": [
                    {
                        "browser_download_url": "https://github.com/o/r/releases/download/v1/app.apk",
                        "size": 12,
                        "digest": "sha256:" + "A" * 64,
                    },
                    {"browser_download_url": "https://github.com/o/r/releases/download/v1/old.zip", "digest": None},
                    {"browser_download_url": "https://evil.example/x", "digest": "sha256:" + "b" * 64},
                ],
            },
            {
                "draft": True,
                "assets": [{"browser_download_url": "https://github.com/o/r/d", "digest": "sha256:" + "c" * 64}],
            },
        ]

    assert list(github.github_records("https://github.com/o/r.git", fetch=fetch)) == [
        (
            f"sha256:{'a' * 64}",
            {"url": "https://github.com/o/r/releases/download/v1/app.apk", "size": 12, "via": "github"},
        )
    ]
    assert asked == ["https://api.github.com/repos/o/r/releases?per_page=100&page=1"]
    assert github.parse_repos("a/b, c/d") == ["a/b", "c/d"]
    for bad in ("nope", "a/b/c", "../x"):
        with pytest.raises(ValueError):
            github.parse_repos(bad)


def test_one_slow_answer_doesnt_drop_a_node():
    async def go():
        nodes = await make_net(2)
        client = hl.Node(allow_private=True, timeout=0.5)
        try:
            assert await hl.join(client, [("127.0.0.1", nodes[0].port)])
            assert len(client.table) == 2
            gone = hl.Contact("ab" * 32, "127.0.0.1", 1)  # nothing listens on port 1
            client.table.add(gone)
            for _ in range(hl.DROP_AFTER_FAILS - 1):
                assert await client.rpc(gone, {"type": "ping"}) is None
            assert gone.id in {c.id for c in client.table.all()}
            assert await client.rpc(gone, {"type": "ping"}) is None
            assert gone.id not in {c.id for c in client.table.all()}
        finally:
            await stop_all(nodes)

    run(go())


def test_announce_joins_again_after_losing_every_node():
    async def go():
        nodes = await make_net(2)
        client = hl.Node(allow_private=True)
        try:
            assert await hl.join(client, [("127.0.0.1", nodes[0].port)])
            for c in client.table.all():  # as if every node had timed out
                client.table.remove(c.id)
            assert len(client.table) == 0
            took = await client.announce("sha256:" + H, [{"url": "https://example.com/x", "size": 1}])
            assert took == 2 and len(client.table) == 2
        finally:
            await stop_all(nodes)

    run(go())


def test_import_stops_when_no_node_answers(home, monkeypatch, capsys):
    rows = [{"url": f"https://example.com/{i}", "size": 1} for i in range(30)]

    class Many(hl.ImportPlugin):
        name = "many"
        description = "a list"
        what = "anything"

        def records(self, what, limit):
            for i, r in enumerate(rows):
                yield f"sha256:{i:064x}", r

    async def nothing_takes(self, label, links):
        return 0

    monkeypatch.setattr(hl, "IMPORT_RETRY_WAIT", 0)
    monkeypatch.setattr(hl.Node, "announce", nothing_takes)

    async def go():
        nodes = await make_net(1)
        try:
            args = ["import", "many", "x", "--bootstrap", f"127.0.0.1:{nodes[0].port}", "--allow-private"]
            monkeypatch.setattr(hl, "load_plugins", lambda: {"many": (Many, "test")})
            await asyncio.get_running_loop().run_in_executor(None, hl.main, args)
        finally:
            await stop_all(nodes)

    run(go())
    out = capsys.readouterr().out
    assert "Announced links for 0 of 30 file(s)" in out
    assert f"Stopped after {hl.IMPORT_GIVE_UP}" in out and "Run the same import again later" in out


# ---------------------------------------------------------------- finding files by name


def test_names_that_look_personal_are_left_out():
    keep = ["Magisk-v22.1.apk", "Framework_Laptop_13_BIOS_3.22.zip", "8205A.PDF", "Slope.html"]
    assert [n for n in keep if hl.name_problem(n)] == []
    leave = {
        "client_secret_1360.apps.googleusercontent.com.json": "looks personal",
        "1-260G6151049558.pdf": "long number",
        "dadca8ae73a3e94e11231180970f4402.pdf": "long code",
        "game": "too plain",
        "bank_statement_march.pdf": "looks personal",
        "me@example.com.txt": "looks personal",
    }
    for name, why in leave.items():
        assert why in (hl.name_problem(name) or ""), name


def test_name_candidates_reads_result_pages():
    pages = {"https://a.example/page": ["https://cdn.example/files/Tool.zip"]}
    results = ["https://b.example/dl/tool.ZIP", "https://a.example/page", "https://c.example/other"]
    got = hl.name_candidates(results, "tool.zip", read_page=lambda u, n: pages.get(u, []))
    assert got == ["https://b.example/dl/tool.ZIP", "https://cdn.example/files/Tool.zip"]
    assert hl.same_name("https://x.example/a%20b/Tool%20Kit.zip?x=1", "tool kit.zip")


class TwoEngines(hl.NamePlugin):
    name = "two"
    description = "test"
    calls = []
    answers = {}

    def sites(self):
        return ["google", "duckduckgo"]

    def search(self, site, name, size, hashes):
        TwoEngines.calls.append((site, name, time.monotonic()))
        return TwoEngines.answers.get((site, name), [])

    def query_urls(self, site):
        return [f"https://{site}.example/?q=x"]


def test_find_by_name_takes_turns_between_sites(home, web, tmp_path, capsys):
    base, root = web
    (root / "second.bin").write_bytes(b"second file " * 100)
    mine = tmp_path / "mine"
    mine.mkdir()
    for n in ("file.bin", "second.bin", "third.bin"):
        (mine / n).write_bytes((root / n).read_bytes() if (root / n).exists() else b"nobody has this")
    (mine / "bank_statement.pdf").write_bytes(b"private")
    TwoEngines.calls = []
    TwoEngines.answers = {
        ("google", "file.bin"): [base + "/file.bin"],
        ("google", "second.bin"): [base + "/other.bin", base + "/second.bin"],
    }
    files = []
    for n in ("file.bin", "second.bin", "third.bin", "bank_statement.pdf"):
        p = str(mine / n)
        hashes, size = hl.file_hashes(p)
        files.append((p, hashes, size))
    asked = []

    class Args:
        allow_private = True
        max_check = 1 << 30
        search_all = True  # "file.bin" is too common a name to be searched for otherwise

    async def go():
        nodes = await make_net(2)
        client = hl.Node(allow_private=True)
        try:
            await hl.join(client, [("127.0.0.1", nodes[0].port)])
            db = hl.LocalDB()
            found = await hl.find_by_name(
                client, db, [TwoEngines()], files, Args, clock=hl.SiteClock(0.3), ask=lambda q: asked.append(q) or "y"
            )
            links = await client.lookup_file(files[1][1])
            return found, links
        finally:
            await stop_all(nodes)

    found, links = run(go())
    out = capsys.readouterr().out
    assert asked and "bank_statement.pdf  (looks personal)" in out and "WARNING" in out
    assert "The names go to:\n  - google\n  - duckduckgo\n" in out
    sites = [(s, n) for s, n, _t in TwoEngines.calls]
    # found on google; the next file starts on duckduckgo right away, then google once it may be asked again
    assert sites == [
        ("google", "file.bin"),
        ("duckduckgo", "second.bin"),
        ("google", "second.bin"),
        ("duckduckgo", "third.bin"),
        ("google", "third.bin"),
    ]
    times = {}
    for s, _n, t in TwoEngines.calls:
        assert t - times.get(s, -9) >= 0.28  # never two searches on one site closer than the gap (less timer slack)
        times[s] = t
    assert found == {files[0][0]: [base + "/file.bin"], files[1][0]: [base + "/second.bin"]}
    assert [lk["url"] for lk in links] == [base + "/second.bin"] and links[0]["checked"]  # shared, checked
    assert "Found 2 of 3 file(s) by name" in out


def test_find_by_name_sends_nothing_without_a_yes(home, tmp_path, capsys):
    p = tmp_path / "Tool.zip"
    p.write_bytes(b"x")
    hashes, size = hl.file_hashes(str(p))
    TwoEngines.calls = []

    class Args:
        allow_private = True
        max_check = 1 << 30

    found = run(hl.find_by_name(None, None, [TwoEngines()], [(str(p), hashes, size)], Args, ask=lambda q: "yes please"))
    assert found == {} and TwoEngines.calls == [] and "Nothing was sent." in capsys.readouterr().out


def test_by_name_refuses_tor(home):
    with pytest.raises(SystemExit) as e:
        hl.main(["lookup", "sha256:" + "a" * 64, "--by-name", "--tor"])
    assert "Tor" in str(e.value)


def test_searxng_asks_one_engine_at_a_time(monkeypatch):
    def respond(path):
        return {
            "results": [
                {"url": "https://a.example/Tool.zip"},
                {"url": "https://b.example/page", "title": "Get the TOOL now", "content": "..."},
                {"url": "https://c.example/cars", "title": "Electric cars", "content": "Buy one"},
            ],
            "unresponsive_engines": [["bing", "CAPTCHA"]],
        }

    with JSONServer(respond) as s:
        monkeypatch.setenv("HASHLINKS_SEARXNG", s.url.rsplit("/api", 1)[0])
        assert names.SearXNG().engines == ["duckduckgo"]  # the one whose robots.txt lets programs search
        monkeypatch.setenv("HASHLINKS_SEARXNG_ENGINES", "google, duckduckgo")
        sx = names.SearXNG()
        assert sx.sites() == ["google", "duckduckgo"]
        assert sx.gap("duckduckgo") == 30 and sx.gap("google") is None  # DuckDuckGo blocks for hours
        got = sx.search("duckduckgo", "Tool.zip", 1, {"sha256": "ab" * 32})
        assert got == ["https://a.example/Tool.zip", "https://b.example/page", "https://c.example/cars"]
        q = urllib.parse.parse_qs(urllib.parse.urlparse(s.requests[0]).query)
        assert q["q"] == ['"Tool.zip"'] and q["engines"] == ["duckduckgo"] and q["format"] == ["json"]
        assert "ab" * 32 not in s.requests[0]  # hashes never go along with the name
        assert "bing (CAPTCHA)" in sx.summary()
    monkeypatch.delenv("HASHLINKS_SEARXNG")
    monkeypatch.setenv("HASHLINKS_SEARXNG_RUN", "no-such-searxng-here")
    with pytest.raises(RuntimeError, match="install SearXNG"):
        names.SearXNG()


FAKE_SEARXNG = """
import http.server, json, os
settings = json.load(open(os.environ["SEARXNG_SETTINGS_PATH"]))
assert settings["server"]["bind_address"] == "127.0.0.1" and "json" in settings["search"]["formats"]

class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"results": [{"url": "https://example.com/" + self.path[-8:], "title": "Tool.zip"}]}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

http.server.HTTPServer(("127.0.0.1", settings["server"]["port"]), H).serve_forever()
"""


@pytest.mark.skipif(sys.platform == "win32", reason="runs a script as a program")
def test_searxng_starts_its_own_when_none_is_given(tmp_path, monkeypatch):
    run = tmp_path / "searxng-run"
    run.write_text(f"#!{sys.executable}\n" + FAKE_SEARXNG)
    run.chmod(0o755)
    monkeypatch.delenv("HASHLINKS_SEARXNG", raising=False)
    monkeypatch.setenv("HASHLINKS_SEARXNG_RUN", str(run))
    sx = names.SearXNG()
    try:
        assert not sx.own and "runs on this computer only while hashlinks does" in sx.recipients()[0]
        got = sx.search("duckduckgo", "Tool.zip", 1, {})  # started at the first search, after the yes
        assert sx.own and sx.base.startswith("http://127.0.0.1:")
        assert len(got) == 1 and got[0].startswith("https://example.com/")
    finally:
        if sx.own:
            sx.own.terminate()
            sx.own.wait(10)
    settings = json.loads(names.own_settings(["google", "startpage"], 1234))
    assert settings["use_default_settings"]["engines"]["keep_only"] == ["google", "startpage"]
    assert settings["engines"][1] == {"name": "startpage", "disabled": False, "inactive": False}
    assert not any(v["active"] for v in settings["plugins"].values())


def test_archive_search_keeps_only_matching_sha1(monkeypatch):
    sha1 = "cd" * 20

    def respond(path):
        if path.startswith("/advancedsearch.php"):
            return {"response": {"docs": [{"identifier": "item1"}, {"identifier": "../evil"}]}}
        if path == "/metadata/item1/files":
            return {
                "result": [
                    {"name": "sub/Tool v2.zip", "sha1": sha1},
                    {"name": "Tool.zip", "sha1": "ef" * 20},
                ]
            }
        return {}

    with JSONServer(respond) as s:
        base = s.url.rsplit("/api", 1)[0]
        monkeypatch.setenv("HASHLINKS_IA_BASE", base)
        ia = names.ArchiveSearch()
        assert ia.search("archive.org", "Tool.zip", 1, {"sha1": sha1}) == [f"{base}/download/item1/sub/Tool%20v2.zip"]
        assert ia.summary() == "archive-search: found 1 of 1 file(s) searched for"


def test_archive_search_says_when_it_finds_nothing_or_is_turned_away(monkeypatch):
    answers = []

    def fake_get_json(url, timeout=60):
        what = answers.pop(0)
        if isinstance(what, Exception):
            raise what
        return what

    monkeypatch.setattr(names, "get_json", fake_get_json)
    ia = names.ArchiveSearch()
    answers.append({"responseHeader": {"status": 0}, "response": {"numFound": 0, "docs": []}})
    assert ia.search("archive.org", "Tool.zip", 1, {"sha1": "cd" * 20}) == []
    assert "no items whose title or description mentions" in ia.note("archive.org")
    urls = ia.query_urls("archive.org")
    assert "advancedsearch.php" in urls[0] and "/search?query=%22Tool.zip%22" in urls[1]
    assert names.archive_query("DS1000E(D) Firmware.zip") == '"DS1000E(D) Firmware.zip" OR (ds1000e)'
    assert names.archive_query("Flash-CHIP-master.zip") == '"Flash-CHIP-master.zip" OR (flash AND chip)'
    assert names.archive_query('my "x".zip') == '"my x.zip"'  # no telling words, and no quotes inside
    answers.append(ValueError("a web page, not JSON"))
    assert ia.search("archive.org", "Tool.zip", 1, {}) == []
    assert "blocking searches from this computer" in ia.note("archive.org") and ia.sites() == []
    ia = names.ArchiveSearch()
    answers.append(urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None))
    ia.search("archive.org", "Tool.zip", 1, {})
    assert "turning this computer's searches away for now (HTTP 429)" in ia.note("archive.org")
    assert "(HTTP 429)" in ia.summary()


def make_pack(root, name="pack.zip"):
    """An archive with two files in it, written to root; returns {name in archive: bytes}."""
    import io
    import tarfile
    import zipfile

    files = {"fw/CapsuleApp.efi": b"capsule " * 300, "README.txt": b"read me first"}
    if name.endswith(".zip"):
        with zipfile.ZipFile(root / name, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("fw/", "")
            for n, data in files.items():
                z.writestr(n, data)
    else:
        with tarfile.open(root / name, "w:gz") as t:
            for n, data in files.items():
                info = tarfile.TarInfo(n)
                info.size = len(data)
                t.addfile(info, io.BytesIO(data))
    return files


@pytest.mark.parametrize("pack", ["pack.zip", "pack.tar.gz"])
def test_links_to_files_inside_archives(web, pack, tmp_path):
    import io

    base, root = web
    files = make_pack(root, pack)
    data = files["fw/CapsuleApp.efi"]
    want = {"sha256": hashlib.sha256(data).hexdigest(), "sha1": hashlib.sha1(data).hexdigest()}
    url = hl.member_url(base + "/" + pack, "fw/CapsuleApp.efi")
    assert hl.split_member(url) == (base + "/" + pack, "fw/CapsuleApp.efi")
    assert hl.show_link(url) == f"fw/CapsuleApp.efi inside {base}/{pack}"
    assert hl.split_member(base + "/file.bin#top") == (base + "/file.bin#top", None)
    sink = io.BytesIO()
    res = hl.check_link(url, want, len(data), sink=sink)
    assert res.ok and sink.getvalue() == data
    # the wrong file in it, a file that isn't there, and an archive too big to download
    assert hl.check_link(hl.member_url(url, "README.txt"), want, len(data)).gone
    assert hl.check_link(hl.member_url(url, "gone.efi"), want, len(data)).gone
    assert not hl.check_link(url, want, len(data), max_bytes=10).checked
    assert hl.still_there(url, len(data)) == (False, "still there")
    assert hl.still_there(hl.member_url(base + "/nope.zip", "a"), 1)[0]
    # ordinary archives' contents are read; an .apk is a zip too, but nobody unpacks one
    assert hl.is_packed("x.ZIP") and hl.is_packed("a.tar.xz") and not hl.is_packed("Magisk.apk")
    got = hl.hash_members(str(root / pack))
    assert got["fw/CapsuleApp.efi"] == (want, len(data)) and set(got) == set(files)


def test_lookup_shares_and_finds_files_inside_found_archives(home, web, tmp_path, capsys):
    base, root = web
    files = make_pack(root)
    mine = tmp_path / "Downloads"
    mine.mkdir()
    # the unpacked file is looked up before the archive it came from
    (mine / "CapsuleApp.efi").write_bytes(files["fw/CapsuleApp.efi"])
    (mine / "zips").mkdir()
    shutil.copy(root / "pack.zip", mine / "zips" / "pack.zip")
    zsum = hl.file_hashes(str(root / "pack.zip"))[0]["sha256"]
    efi = hashlib.sha256(files["fw/CapsuleApp.efi"]).hexdigest()

    async def go():
        nodes = await make_net(3)
        try:
            await nodes[0].announce("sha256:" + zsum, [{"url": base + "/pack.zip", "checked": time.time()}])
            boot = f"127.0.0.1:{nodes[0].port}"
            args = ["lookup", str(mine), "--bootstrap", boot, "--allow-private"]
            await asyncio.get_running_loop().run_in_executor(None, hl.main, args)
            return await nodes[1].lookup_file({"sha256": efi})
        finally:
            await stop_all(nodes)

    links = run(go())
    out = capsys.readouterr().out
    assert "shared where to find the 2 file(s) inside it" in out
    assert "Found 1 more file(s) inside archives this lookup found:" in out
    assert f"fw/CapsuleApp.efi inside {base}/pack.zip" in out
    assert [lk["url"] for lk in links] == [hl.member_url(base + "/pack.zip", "fw/CapsuleApp.efi")]
    assert links[0]["checked"] and links[0]["via"] == "inside"


def test_find_by_name_tries_archives_first_and_skips_what_they_hold(home, web, tmp_path, capsys):
    base, root = web
    files = make_pack(root, "Tool_v1.2.zip")
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "CapsuleApp.efi").write_bytes(files["fw/CapsuleApp.efi"])
    shutil.copy(root / "Tool_v1.2.zip", mine / "Tool_v1.2.zip")
    todo = []
    for n in ("CapsuleApp.efi", "Tool_v1.2.zip"):
        p = str(mine / n)
        h, size = hl.file_hashes(p)
        todo.append((p, h, size))
    TwoEngines.calls = []
    TwoEngines.answers = {("google", "Tool_v1.2.zip"): [base + "/Tool_v1.2.zip"]}

    class Args:
        allow_private = True
        max_check = 1 << 30

    async def go():
        nodes = await make_net(2)
        client = hl.Node(allow_private=True)
        try:
            await hl.join(client, [("127.0.0.1", nodes[0].port)])
            return await hl.find_by_name(
                client, hl.LocalDB(), [TwoEngines()], todo, Args, clock=hl.SiteClock(0.1), ask=lambda q: "y"
            )
        finally:
            await stop_all(nodes)

    found = run(go())
    out = capsys.readouterr().out
    assert [n for _s, n, _t in TwoEngines.calls] == ["Tool_v1.2.zip"]  # the .efi's name was never sent
    assert found[todo[0][0]] == [hl.member_url(base + "/Tool_v1.2.zip", "fw/CapsuleApp.efi")]
    assert "Found 2 of 2 file(s) by name" in out and "1 of them were in archives it found" in out


def test_archives_made_to_cause_trouble_are_cut_short(tmp_path, monkeypatch):
    import io
    import tarfile
    import zipfile

    monkeypatch.setattr(hl, "MAX_MEMBERS", 5)
    monkeypatch.setattr(hl, "MAX_UNPACKED", 1 << 20)
    many = tmp_path / "many.zip"
    with zipfile.ZipFile(many, "w") as z:
        for i in range(6):
            z.writestr(f"f{i}.txt", "x")
    with pytest.raises(ValueError, match="more than 5 files"):
        hl.hash_members(str(many))
    # a small .tar.gz that unpacks to far more than the limit: reading stops at the limit
    big = tmp_path / "big.tar.gz"
    with tarfile.open(big, "w:gz") as t:
        for i in range(3):
            info = tarfile.TarInfo(f"zeros{i}")
            info.size = 1 << 20
            t.addfile(info, io.BytesIO(bytes(info.size)))
        info = tarfile.TarInfo("small.txt")
        info.size = 5
        t.addfile(info, io.BytesIO(b"small"))
    assert os.path.getsize(big) < 20_000
    assert list(hl.hash_members(str(big))) == ["zeros0"]
    # a zip whose file says it's small but unpacks bigger is caught by its own size check
    bomb = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("a.bin", bytes(1 << 20))
    raw = bytearray(bomb.read_bytes())
    for at in (22, raw.rfind(b"PK\x01\x02") + 24):  # the size in the file's header and in the list
        raw[at : at + 4] = (10).to_bytes(4, "little")
    bomb.write_bytes(bytes(raw))
    assert hl.hash_members(str(bomb)) == {}


def test_searxng_spreads_searches_over_engines_that_share_results(monkeypatch):
    def respond(path):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
        if q["engines"] == ["yahoo"]:
            return {"results": [], "unresponsive_engines": [["yahoo", "parsing error"]]}
        return {"results": []}

    with JSONServer(respond) as s:
        monkeypatch.setenv("HASHLINKS_SEARXNG", s.url.rsplit("/api", 1)[0])
        monkeypatch.setenv("HASHLINKS_SEARXNG_ENGINES", "google,startpage,bing,yahoo,brave,mojeek,qwant")
        sx = names.SearXNG()
        assert sx.sites() == ["google", "bing", "brave", "mojeek", "qwant"]
        assert sx.recipients() == [
            f"your SearXNG at {sx.base}, which passes each name on to "
            "Google, Startpage, Bing (Microsoft), Yahoo, Brave Search, Mojeek, Qwant"
        ]
        assert sx.groups["google"] == ["google", "startpage"] and sx.groups["bing"] == ["bing", "yahoo"]
        for _ in range(4):
            sx.search("google", "Tool.zip", 1, {})
        for _ in range(8):
            sx.search("bing", "Tool.zip", 1, {})
        asked = [urllib.parse.parse_qs(urllib.parse.urlparse(r).query)["engines"][0] for r in s.requests]
        assert asked[:4] == ["google", "startpage", "google", "startpage"]
        # yahoo is asked in turn until it has refused three times, then bing takes its turns too
        assert asked[4:] == ["bing", "yahoo", "bing", "yahoo", "bing", "yahoo", "bing", "bing"]
        assert "bing" in sx.sites()  # Bing itself still answers


def test_searxng_says_when_an_engine_refuses_and_stops_asking_it(monkeypatch):
    def respond(path):
        return {"results": [], "unresponsive_engines": [["brave", "too many requests"]]}

    with JSONServer(respond) as s:
        monkeypatch.setenv("HASHLINKS_SEARXNG", s.url.rsplit("/api", 1)[0])
        monkeypatch.setenv("HASHLINKS_SEARXNG_ENGINES", "brave,mojeek")
        sx = names.SearXNG()
        sx.search("mojeek", "Tool.zip", 1, {})
        assert sx.note("mojeek") is None  # an engine that answered with nothing just found nothing
        # SearXNG itself won't ask an engine that's limiting it again for a while, so it's left out at once
        sx.search("brave", "Tool.zip", 1, {})
        why = sx.note("brave")
        assert why.startswith("Brave Search refused: it wants fewer searches from this computer (too many requests)")
        assert why.endswith("left out for the rest of this run")
        assert sx.sites() == ["mojeek"]
        assert "prove you're human" in names.plain("parsing error")
        assert "blocking searches" in names.plain("Suspended: access denied")


def test_a_page_that_breaks_off_midway_is_skipped(monkeypatch):
    monkeypatch.setattr(hl, "link_problem", lambda url, allow_private=False: None)  # let it read 127.0.0.1

    class Cut(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"400\r\n<a href='/Tool.zip'>")  # promises 1024 bytes, then hangs up
            self.wfile.flush()
            self.close_connection = True

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Cut)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/page"
        assert hl.links_on_page(url, "Tool.zip") is None
        assert hl.name_candidates([url], "Tool.zip") == []
    finally:
        srv.shutdown()


def test_links_that_name_the_file_in_their_query_or_text_count():
    page = """<p><a href="/get.php?id=7&amp;file=Tool.zip">mirror</a>
    <a href="/attachment/123">Tool.zip</a> <a href="/d/9" download="tool.ZIP">get it</a>
    <a href="/attachment/124">Tool.zip.sig</a> <a href="/other.zip">Tool</a>"""
    got, _ = hl._links_to(page, "https://forum.example/thread/1", "Tool.zip")
    assert got == [
        "https://forum.example/get.php?id=7&file=Tool.zip",
        "https://forum.example/attachment/123",
        "https://forum.example/d/9",
    ]


def test_github_release_pages_and_repository_zips(monkeypatch):
    tag = "https://github.com/someone/Tool/releases/tag/v1.2"
    assets = "https://github.com/someone/Tool/releases/expanded_assets/v1.2"
    pages = {
        tag: ('<include-fragment loading="lazy" src="' + assets + '"></include-fragment>', tag),
        assets: ('<a href="/someone/Tool/releases/download/v1.2/Tool-v1.2.apk">Tool-v1.2.apk</a>', assets),
    }
    monkeypatch.setattr(hl, "_read_page", lambda u, timeout: pages.get(u))
    assert hl.links_on_page(tag, "Tool-v1.2.apk") == [
        "https://github.com/someone/Tool/releases/download/v1.2/Tool-v1.2.apk"
    ]
    assert hl.links_on_page("https://github.com/gone", "Tool-v1.2.apk") is None
    top = "https://github.com/someone/Flash-CHIP/archive/refs"
    assert hl.github_archives("https://github.com/someone/Flash-CHIP/issues/3", "Flash-CHIP-master.zip") == [
        f"{top}/heads/master.zip",
        f"{top}/tags/master.zip",
        f"{top}/tags/vmaster.zip",
    ]
    assert hl.github_archives("https://github.com/someone/Other", "Flash-CHIP-master.zip") == []
    assert hl.github_archives("https://gitlab.com/someone/Flash-CHIP", "Flash-CHIP-master.zip") == []
    log = []
    got = hl.name_candidates(
        ["https://github.com/someone/Flash-CHIP", "https://x.example/p"],
        "Flash-CHIP-master.zip",
        read_page=lambda u, n: None,
        log=log,
    )
    assert got[0] == f"{top}/heads/master.zip" and log == [
        ("https://github.com/someone/Flash-CHIP", None),
        ("https://x.example/p", None),
    ]


def test_find_by_name_counts_a_renamed_copy_and_shows_results_when_asked(home, web, tmp_path, capsys):
    base, root = web
    (root / "Tool.apk").write_bytes(b"the same app " * 100)
    mine = tmp_path / "mine"
    mine.mkdir()
    for n in ("Tool.zip", "Tool.apk", "Tool-copy.apk"):
        (mine / n).write_bytes(b"the same app " * 100)
    todo = []
    for n in ("Tool.zip", "Tool.apk", "Tool-copy.apk"):
        p = str(mine / n)
        h, size = hl.file_hashes(p)
        todo.append((p, h, size))
    TwoEngines.calls = []
    TwoEngines.answers = {("google", "Tool.apk"): [base + "/Tool.apk", base + "/missing.html"]}

    class Args:
        allow_private = True
        max_check = 1 << 30
        verbose = True

    async def go():
        nodes = await make_net(2)
        client = hl.Node(allow_private=True)
        try:
            await hl.join(client, [("127.0.0.1", nodes[0].port)])
            return await hl.find_by_name(
                client, hl.LocalDB(), [TwoEngines()], todo, Args, clock=hl.SiteClock(0.05), ask=lambda q: "y"
            )
        finally:
            await stop_all(nodes)

    found = run(go())
    out = capsys.readouterr().out
    assert len(found) == 3
    assert "Tool-copy.apk" not in [n for _s, n, _t in TwoEngines.calls]
    assert "same file as Tool.apk, which was found, so it wasn't searched for" in out
    assert "Tool.zip is the same file as Tool.apk, which was found" in out
    assert f"      {base}/Tool.apk  (the file itself)" in out
    assert f"      {base}/missing.html  (couldn't be opened)" in out
    assert f"      tried {base}/Tool.apk: matches" in out
    assert "      asked https://google.example/?q=x" in out


def test_name_words():
    assert names.name_words("Magisk-22.1.zip") == ["magisk"]
    assert names.name_words("hl3140cw_cupswrapper_GPL_source_1.1.4-0.tar.gz") == ["hl3140cw", "cupswrapper", "gpl"]


def test_robots_txt_rules():
    text = """User-agent: Twitterbot
Disallow:

User-agent: *
Disallow: /search
Allow: /search/about
Disallow: /*?
Allow: /?*
Disallow: /end$

User-agent: ia_archiver
Disallow: /
"""
    rules = hl.robots_rules(text)
    assert not hl.robots_allow(rules, "https://www.bing.com/search?q=name")
    assert hl.robots_allow(rules, "https://www.bing.com/search/about")  # the longer rule wins
    assert not hl.robots_allow(rules, "https://x.example/page?q=1")
    assert hl.robots_allow(rules, "https://x.example/?q=1")  # Allow wins a tie
    assert not hl.robots_allow(rules, "https://x.example/end") and hl.robots_allow(rules, "https://x.example/end/no")
    assert hl.robots_allow(hl.robots_rules(text, "twitterbot"), "https://x.example/search")
    assert not hl.robots_allow(hl.robots_rules(text, "ia_archiver"), "https://x.example/")
    assert hl.robots_allow(hl.robots_rules("User-agent: *\nAllow: /\n"), "https://html.duckduckgo.com/html/")
    assert hl.robots_allow([], "https://anything.example/")


def test_searxng_leaves_out_engines_whose_robots_txt_says_no(monkeypatch, capsys):
    monkeypatch.setenv("HASHLINKS_SEARXNG", "http://127.0.0.1:9")
    monkeypatch.setenv("HASHLINKS_SEARXNG_ENGINES", "bing,duckduckgo,newengine")
    sx = names.SearXNG()
    asked = []
    sx.check_robots(allows=lambda url: asked.append(url) or "duckduckgo" in url)
    out = capsys.readouterr().out
    assert asked == ["https://www.bing.com/search?q=name", "https://html.duckduckgo.com/html/"]
    assert "Left out Bing (Microsoft): its robots.txt asks programs not to use its search page." in out
    assert "Left out newengine: hashlinks doesn't know its search page" in out
    assert sx.sites() == ["duckduckgo"]


def test_brave_api_uses_the_key_and_never_shows_it(home, monkeypatch, capsys):
    key = "secret-brave-key-1234567890"
    seen = []

    class Brave(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("X-Subscription-Token")))
            if self.headers.get("X-Subscription-Token") != key:
                self.send_response(401)
                self.end_headers()
                return
            body = {
                "web": {
                    "results": [
                        {"url": "https://a.example/Tool.zip", "title": "Tool.zip"},
                        {"url": "https://b.example/tool", "title": "Get Tool", "description": "Tool.zip here"},
                        {"url": "https://c.example/cars", "title": "Cars"},
                    ]
                }
            }
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-RateLimit-Remaining", "1, 1999")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Brave)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("HASHLINKS_BRAVE_BASE", f"http://127.0.0.1:{srv.server_address[1]}")
        monkeypatch.delenv("HASHLINKS_BRAVE_KEY", raising=False)
        monkeypatch.delenv("HASHLINKS_BRAVE_KEY_FILE", raising=False)
        with pytest.raises(RuntimeError, match="HASHLINKS_BRAVE_KEY"):
            names.BraveAPI()
        monkeypatch.setenv("HASHLINKS_BRAVE_KEY", key)
        b = names.BraveAPI()
        assert b.search("brave-api", "Tool.zip", 1, {"sha256": "ab" * 32}) == [
            "https://a.example/Tool.zip",
            "https://b.example/tool",
            "https://c.example/cars",
        ]
        path, sent = seen[0]
        assert sent == key and key not in path and "ab" * 32 not in path
        assert urllib.parse.parse_qs(urllib.parse.urlparse(path).query)["q"] == ["Tool.zip"]
        assert all(key not in u for u in b.query_urls("brave-api"))
        assert "1 search(es); Brave says the key has 1999 left this month" in b.summary()
        # a name searched in the last 30 days isn't searched again, even in a later run
        again = names.BraveAPI()
        assert again.search("brave-api", "tool.ZIP", 1, {}) == [
            "https://a.example/Tool.zip",
            "https://b.example/tool",
            "https://c.example/cars",
        ]
        assert len(seen) == 1 and "1 name(s) answered from searches in the last 30 days" in again.summary()
        if sys.platform != "win32":  # Windows has no such permission bits
            assert oct(os.stat(again.kept).st_mode & 0o777) == "0o600"
        assert key not in open(again.kept).read()
        assert names.BraveAPI.last_resort and names.BraveAPI.pages == 20
        monkeypatch.setenv("HASHLINKS_BRAVE_KEY", "wrong-key")
        bad = names.BraveAPI()
        assert bad.search("brave-api", "Other.zip", 1, {}) == []
        why = bad.note("brave-api")
        assert "turned the key down (HTTP 401)" in why and bad.sites() == []
        shown = " ".join([repr(b), str(b.recipients()), str(b.summary()), why, capsys.readouterr().out])
        assert key not in shown and "wrong-key" not in shown
    finally:
        srv.shutdown()


def test_find_by_name_asks_a_paid_search_only_when_the_free_ones_found_nothing(home, web, tmp_path, capsys):
    base, root = web
    (root / "first-tool.bin").write_bytes(b"first file " * 100)
    mine = tmp_path / "mine"
    mine.mkdir()
    todo = []
    for n in ("first-tool.bin", "second-tool.bin"):
        (mine / n).write_bytes((root / n).read_bytes() if (root / n).exists() else b"nobody has this")
        h, size = hl.file_hashes(str(mine / n))
        todo.append((str(mine / n), h, size))
    calls = []

    class Free(hl.NamePlugin):
        name = "free"

        def sites(self):
            return ["free"]

        def search(self, site, name, size, hashes):
            calls.append(("free", name))
            return [base + "/first-tool.bin"] if name == "first-tool.bin" else []

    class Paid(hl.NamePlugin):
        name = "paid"
        last_resort = True

        def sites(self):
            return ["paid"]

        def search(self, site, name, size, hashes):
            calls.append(("paid", name))
            return []

    class Args:
        allow_private = True
        max_check = 1 << 30

    async def go():
        nodes = await make_net(2)
        client = hl.Node(allow_private=True)
        try:
            await hl.join(client, [("127.0.0.1", nodes[0].port)])
            return await hl.find_by_name(
                client, hl.LocalDB(), [Paid(), Free()], todo, Args, clock=hl.SiteClock(0.05), ask=lambda q: "y"
            )
        finally:
            await stop_all(nodes)

    run(go())
    # first-tool.bin was found free, so the paid search was never asked for it
    assert calls == [("free", "first-tool.bin"), ("free", "second-tool.bin"), ("paid", "second-tool.bin")]


def test_brave_key_file_can_be_the_json_brave_gives(home, tmp_path, monkeypatch):
    monkeypatch.delenv("HASHLINKS_BRAVE_KEY", raising=False)
    f = tmp_path / "brave-key.json"
    monkeypatch.setenv("HASHLINKS_BRAVE_KEY_FILE", str(f))
    info = {
        "name": "mainKey",
        "key": "the-real-key",
        "key_id": "skey_x",
        "header": "X-Subscription-Token",
        "expires_at": "2999-01-14T03:13:48.145478Z",
        "base_url": "https://api.search.brave.com/res/v1",
    }
    f.write_text(json.dumps(info, indent=2))
    b = names.BraveAPI()
    assert b._key == "the-real-key" and str(b.expires.date()) == "2999-01-14"
    assert b.recipients()[0].endswith("with your key, which expires on 2999-01-14")
    f.write_text("  plain-key\n")
    assert names.BraveAPI()._key == "plain-key"
    f.write_text(json.dumps(dict(info, expires_at="2020-01-01T00:00:00Z")))
    with pytest.raises(RuntimeError, match="expired on 2020-01-01"):
        names.BraveAPI()
    f.write_text(json.dumps({"name": "no key here"}))
    with pytest.raises(RuntimeError, match='no "key"'):
        names.BraveAPI()


def test_brave_key_file_is_found_in_the_config_folder_without_settings(home, tmp_path, monkeypatch):
    monkeypatch.delenv("HASHLINKS_BRAVE_KEY", raising=False)
    monkeypatch.delenv("HASHLINKS_BRAVE_KEY_FILE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    with pytest.raises(RuntimeError, match="brave-key.json"):
        names.BraveAPI()
    (tmp_path / "config" / "hashlinks").mkdir(parents=True)
    (tmp_path / "config" / "hashlinks" / "brave-key.json").write_text(json.dumps({"key": "from-config"}))
    assert names.BraveAPI()._key == "from-config"


def test_result_pages_on_different_sites_are_read_at_once_but_one_site_one_at_a_time():
    assert hl.site_of("https://gist.github.com/x") == "github.com"
    assert hl.site_of("https://www.example.co.uk/a") == "example.co.uk"
    assert hl.site_of("https://archive.org/details/x") == "archive.org"
    lock = threading.Lock()
    busy, most, at_once = {}, {}, [0, 0]

    def read(url, name):
        site = hl.site_of(url)
        with lock:
            busy[site] = busy.get(site, 0) + 1
            most[site] = max(most.get(site, 0), busy[site])
            at_once[0] += 1
            at_once[1] = max(at_once[1], at_once[0])
        time.sleep(0.05)
        with lock:
            busy[site] -= 1
            at_once[0] -= 1
        if "broken" in url:
            raise OSError("no")
        return [url + "/Tool.zip"]

    urls = [f"https://{h}/{i}" for i in range(3) for h in ("a.com", "www.a.com", "b.org", "c.net", "d.io")]
    urls.append("https://e.dev/broken")
    got = hl.read_pages(urls, "Tool.zip", read)
    assert [u for u, _ in got] == urls  # the order given
    assert got[-1] == ("https://e.dev/broken", None)
    assert max(most.values()) == 1  # never two requests to one site at a time
    assert 1 < at_once[1] <= hl.PAGE_SITES


def test_progress_graphs_read_only_counts():
    spec = importlib.util.spec_from_file_location(
        "progress", os.path.join(os.path.dirname(__file__), "..", "tools", "progress.py")
    )
    progress = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(progress)
    row = progress.parse(
        [
            "This node holds 812 file(s) and 1034 link(s); 900 of the links were checked by someone.",
            "21 of 78 file(s) have known links (the 57 from folders without any aren't listed).",
        ]
    )
    assert row == {"links": "1034", "found": "21", "files": "78"}
    t = datetime.datetime(2026, 12, 14, 22, 38, tzinfo=datetime.timezone.utc)
    later = t + datetime.timedelta(hours=7)
    picture = progress.svg([(t, 465), (later, 60547)], [(later, 26.9)], [(later, 94.9)])
    assert picture.startswith("<svg") and "theoretical maximum (94.9%)" in picture
    assert ">Dec 14<" in picture and ">Dec 15<" in picture and ">00:00<" in picture
    assert "theoretical" not in progress.svg([(t, 465)], [(later, 26.9)])
    assert progress.nice_top(66601) == 100000 and progress.nice_top(3) == 10
    ticks = progress.hour_ticks(t, later)
    assert 2 <= len(ticks) <= 8 and all(t <= x <= later and x.minute == 0 for x in ticks)


def test_brave_searches_left_come_from_the_longest_window():
    assert names.brave_left("1, 1999") == 1999
    assert names.brave_left("1999, 0", "2000;w=2592000, 1;w=1") == 1999
    assert names.brave_left("0, 1954", "1;w=1, 2000;w=2592000") == 1954
    assert names.brave_left(None) is None and names.brave_left("") is None


def test_code_host_file_pages_become_download_addresses():
    assert (
        hl.raw_address("https://github.com/sz-games/sz-games.github.io/blob/main/Slope.html")
        == "https://raw.githubusercontent.com/sz-games/sz-games.github.io/main/Slope.html"
    )
    assert hl.raw_address("https://github.com/a/b") == "https://github.com/a/b"
    assert hl.raw_address("https://gitlab.com/a/b/-/blob/main/x.zip") == "https://gitlab.com/a/b/-/raw/main/x.zip"
    assert (
        hl.raw_address("https://codeberg.org/a/b/src/branch/main/x.zip")
        == "https://codeberg.org/a/b/raw/branch/main/x.zip"
    )
    got = hl.name_candidates(["https://github.com/a/b/blob/v1/dir/Tool.zip"], "Tool.zip", read_page=lambda u, n: [])
    assert got == ["https://raw.githubusercontent.com/a/b/v1/dir/Tool.zip"]


def test_app_catalogues_give_installers_with_their_hashes():
    from hashlinks.plugins import apps

    a, b, c = "a" * 64, "b" * 64, "c" * 64
    manifest = f"""# yaml
PackageIdentifier: Foo.Bar
InstallerType: exe
InstallerUrl: https://example.com/top.exe
InstallerSha256: {a.upper()}
Installers:
- Architecture: x64
  InstallerUrl: 'https://example.com/x64.exe'
  InstallerSha256: {b}
- Architecture: x86
ManifestType: installer
"""
    assert list(apps.winget_installers(manifest)) == [
        ("https://example.com/x64.exe", b),
        ("https://example.com/top.exe", a.upper()),
    ]

    def files(repo, wanted):
        rows = [
            ("manifests/f/Foo/Bar/1.9/Foo.Bar.installer.yaml", manifest),
            (
                "manifests/f/Foo/Bar/1.10/Foo.Bar.installer.yaml",
                f"InstallerUrl: https://example.com/new.exe\nInstallerSha256: {c}\n",
            ),
            ("manifests/f/Foo/Bar/1.10/Foo.Bar.yaml", "x"),
        ]
        return [(p, d.encode()) for p, d in rows if wanted(p)]

    got = list(apps.winget_records(10, files=files))
    assert got == [("sha256:" + c, {"url": "https://example.com/new.exe", "size": None, "via": "winget"})]

    scoop = {
        "version": "1",
        "url": "https://example.com/app.zip#/app.7z",
        "hash": a,
        "architecture": {
            "64bit": {"url": "https://example.com/64.zip", "hash": "sha256:" + b},
            "32bit": {"url": "https://example.com/32.zip", "hash": "md5:" + "d" * 32},
        },
    }
    got = list(
        apps.scoop_records(
            "ScoopInstaller/Main",
            10,
            files=lambda r, w: [("bucket/app.json", json.dumps(scoop).encode())] if w("bucket/app.json") else [],
        )
    )
    assert [(h, lk["url"]) for h, lk in got] == [
        ("sha256:" + a, "https://example.com/app.zip"),
        ("sha256:" + b, "https://example.com/64.zip"),
    ]

    casks = [
        {
            "url": "https://example.com/a.dmg",
            "sha256": a,
            "variations": {"sonoma": {"url": "https://example.com/b.dmg", "sha256": b}},
        },
        {"url": "https://example.com/c.dmg", "sha256": "no_check"},
    ]
    got = list(apps.cask_records(10, fetch=lambda u: casks))
    assert [lk["url"] for _h, lk in got] == ["https://example.com/a.dmg", "https://example.com/b.dmg"]

    index = {
        "packages": {
            "org.x": {
                "versions": {
                    a: {"file": {"name": "/org.x_2.apk", "sha256": a, "size": 5}},
                    b: {"file": {"name": "/../x.apk", "sha256": b}},
                }
            }
        }
    }
    got = list(apps.fdroid_records("https://f-droid.org/repo/", 10, fetch=lambda u: index))
    assert got == [("sha256:" + a, {"url": "https://f-droid.org/repo/org.x_2.apk", "size": 5, "via": "fdroid"})]

    ard = {
        "packages": [
            {
                "platforms": [{"url": "https://example.com/core.tar.bz2", "checksum": "SHA-256:" + a, "size": "12"}],
                "tools": [{"systems": [{"url": "https://example.com/t.zip", "checksum": "MD5:x"}]}],
            }
        ]
    }
    got = list(apps.arduino_records("https://example.com/package_index.json", 10, fetch=lambda u: ard))
    assert got == [("sha256:" + a, {"url": "https://example.com/core.tar.bz2", "size": 12, "via": "arduino"})]
    assert len(list(apps.cask_records(1, fetch=lambda u: casks))) == 1


def test_github_files_reads_a_project_tarball_as_it_arrives():
    import tarfile

    from hashlinks.plugins import apps

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in [("Main-abc/bucket/app.json", b"{}"), ("Main-abc/README.md", b"hi")]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    buf.seek(0)
    got = list(apps.github_files("ScoopInstaller/Main", lambda p: p.endswith(".json"), opener=lambda u: buf))
    assert got == [("bucket/app.json", b"{}")]
    with pytest.raises(ValueError):
        list(apps.github_files("not a repo", lambda p: True, opener=lambda u: buf))


def _three_mf(path, metadata, extra=()):
    import zipfile

    meta = "".join(f'<metadata name="{k}">{v}</metadata>' for k, v in metadata.items())
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", f'<?xml version="1.0"?><model unit="millimeter">{meta}<resources/></model>')
        for name in extra:
            z.writestr(name, "G1 X0\n")


@pytest.mark.parametrize("use_file", [True, False])
def test_own_work_is_recognised_from_the_file_and_its_name(tmp_path, use_file):
    import shutil

    from hashlinks import own

    if use_file and not shutil.which("file"):
        pytest.skip("no file command here")
    which = shutil.which if use_file else (lambda name: None)

    def why(name, data=None, make=None):
        p = tmp_path / name
        if make:
            make(p)
        else:
            p.write_bytes(data if data is not None else b"some bytes that are not anything in particular\0\1")
        return own.probably_own(str(p), which=which)

    assert "PrusaSlicer" in why("Shark.gcode", b"; generated by PrusaSlicer 2.9.0 on 2026-01-01\nG28\nG1 X10\n")
    assert "sliced" in why("renamed.txt", b";FLAVOR:Marlin\nG28\nM104 S200\n")
    assert "binary G-code" in why("job.bgcode", b"GCDE\x01\0\0\0\0\1\2\3")
    assert "Fusion" in why("strabrycar.3mf", make=lambda p: _three_mf(p, {"Application": "Fusion 360"}))
    assert why("dragon.3mf", make=lambda p: _three_mf(p, {"Application": "BambuStudio", "Designer": "someone"})) is None
    assert "sliced" in why(
        "plate.3mf", make=lambda p: _three_mf(p, {"Application": "BambuStudio"}, ["Metadata/plate_1.gcode"])
    )
    assert why("readme.txt", b"Just some notes about a model.\n") is None
    assert "print time" in why("Shark Base v2_PLA_41m32s.stl")
    assert "print time" in why("FridgeSeal_TPU_3h57m.stl")
    assert "CAD" in why("tungcube-Body.stl")
    assert "common" in why("BASE.stl") and "common" in why("Connector (2).stl")
    assert why("Velociraptor_articulated.stl") is None


def test_find_by_name_skips_own_work_unless_asked(home, tmp_path, capsys):
    p = tmp_path / "Rocktopus.gcode"
    p.write_bytes(b"; generated by OrcaSlicer 2.3\nG28\n")
    hashes, size = hl.file_hashes(str(p))
    TwoEngines.calls = []
    asked = []

    class Args:
        allow_private = True
        max_check = 1 << 30
        search_all = False

    found = run(hl.find_by_name(None, None, [TwoEngines()], [(str(p), hashes, size)], Args, ask=asked.append))
    out = capsys.readouterr().out
    assert found == {} and TwoEngines.calls == [] and asked == []
    assert "Rocktopus.gcode" in out and "OrcaSlicer" in out and "--search-all" in out

    Args.search_all = True
    run(
        hl.find_by_name(
            None, None, [TwoEngines()], [(str(p), hashes, size)], Args, ask=lambda q: asked.append(q) or "n"
        )
    )
    assert len(asked) == 1 and "Rocktopus.gcode" in capsys.readouterr().out


def test_find_by_name_keeps_a_hash_match_stored_under_another_name(home, web, tmp_path):
    base, root = web
    mine = tmp_path / "Tool (1).zip"
    mine.write_bytes((root / "file.bin").read_bytes())
    hashes, size = hl.file_hashes(str(mine))

    class ByHash(hl.NamePlugin):
        name = "by-hash"
        results_are_files = True

        def sites(self):
            return ["archive.example"]

        def search(self, site, name, size, hashes):
            return [base + "/file.bin"]

    class Args:
        allow_private = True
        max_check = 1 << 30

    async def go():
        nodes = await make_net(2)
        client = hl.Node(allow_private=True)
        try:
            await hl.join(client, [("127.0.0.1", nodes[0].port)])
            return await hl.find_by_name(
                client,
                hl.LocalDB(),
                [ByHash()],
                [(str(mine), hashes, size)],
                Args,
                clock=hl.SiteClock(0),
                ask=lambda q: "y",
            )
        finally:
            await stop_all(nodes)

    assert run(go()) == {str(mine): [base + "/file.bin"]}


def test_settings_files_are_not_taken_for_gcode(tmp_path):
    from hashlinks import own

    p = tmp_path / "EMP30.INI"
    p.write_bytes(b"[EMP30]\n; generated by setup\nM27=1\nG1=2\nPort=LPT1\n")
    assert own.probably_own(str(p), which=lambda n: None) is None
    q = tmp_path / "noheader.nc"
    q.write_bytes(b"G21\nG90\nG1 X10 Y5 F300\nG1 X20\nG0 Z5\nM5\n")
    assert "sliced" in own.probably_own(str(q), which=lambda n: None)


def test_archive_item_pages_in_results_and_numbered_names():
    assert names.archive_items_in(
        [
            "https://archive.org/details/manualzilla-id-6875122",
            "https://archive.org/download/batov39/",
            "https://archive.org/download/batov39/x.bin",
            "https://example.com/details/nope",
            "https://archive.org/search?query=x",
        ]
    ) == ["manualzilla-id-6875122", "batov39"]
    q = names.archive_query("2716598.pdf")
    assert "identifier:(manuallib-id-2716598 OR manualzilla-id-2716598)" in q
    assert "identifier" not in names.archive_query("Tool.zip")


def test_include_searches_a_name_that_would_be_left_out(home, tmp_path, capsys):
    p = tmp_path / "2716598.pdf"
    p.write_bytes(b"%PDF-1.4 datasheet")
    hashes, size = hl.file_hashes(str(p))
    asked = []

    class Args:
        allow_private = True
        max_check = 1 << 30
        include = None

    run(hl.find_by_name(None, None, [TwoEngines()], [(str(p), hashes, size)], Args, ask=asked.append))
    assert asked == [] and "long number" in capsys.readouterr().out
    Args.include = ["2716598.PDF"]
    run(
        hl.find_by_name(
            None, None, [TwoEngines()], [(str(p), hashes, size)], Args, ask=lambda q: asked.append(q) or "n"
        )
    )
    assert len(asked) == 1 and "  2716598.pdf\n" in capsys.readouterr().out


def test_an_archive_shared_lately_isnt_shared_again(home, tmp_path, capsys):
    import zipfile

    z = tmp_path / "lib.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("a.txt", "one")
        f.writestr("b.txt", "two")
    db = hl.LocalDB()
    sent = []

    class FakeNode:
        async def announce(self, h, recs):
            sent.append(h)
            return True

    links = [{"url": "https://example.com/lib.zip", "checked": 1.0}]
    assert run(hl.index_archive(FakeNode(), str(z), links, {}, db=db, archive_hash="ab")) == 2
    inside = {}
    assert run(hl.index_archive(FakeNode(), str(z), links, inside, db=db, archive_hash="ab")) == 0
    assert len(sent) == 2 and len(inside) == 2 and "were shared on" in capsys.readouterr().out


def test_links_keep_the_page_they_were_found_on():
    node = hl.Node(allow_private=False)
    node.accept(H, [{"url": "https://a.example/f.pdf", "page": "https://a.example/manuals/f"}])
    node.accept(H, [{"url": "https://a.example/g.pdf", "page": "javascript:alert(1)"}])
    node.accept(H, [{"url": "https://a.example/h.pdf", "page": "https://a.example/p?token=secret"}])
    got = {lk["url"]: lk.get("page") for lk in node.links_for(H)}
    assert got == {
        "https://a.example/f.pdf": "https://a.example/manuals/f",
        "https://a.example/g.pdf": None,
        "https://a.example/h.pdf": None,
    }
    # a later store without a page doesn't wipe the one already known
    node.accept(H, [{"url": "https://a.example/f.pdf"}])
    assert node.links_for(H)[0]["page"] == "https://a.example/manuals/f"


def test_name_candidates_say_which_page_each_link_was_on():
    pages = {"https://forum.example/thread/9": ["https://files.example/dl/tl074.pdf"]}
    origin = {}
    got = hl.name_candidates(
        [
            "https://cdn.example/tl074.pdf",
            "https://github.com/o/r/blob/main/tl074.pdf",
            "https://forum.example/thread/9",
        ],
        "tl074.pdf",
        read_page=lambda u, n: pages.get(u, []),
        origin=origin,
    )
    assert got == [
        "https://cdn.example/tl074.pdf",
        "https://raw.githubusercontent.com/o/r/main/tl074.pdf",
        "https://files.example/dl/tl074.pdf",
    ]
    assert origin == {
        "https://raw.githubusercontent.com/o/r/main/tl074.pdf": "https://github.com/o/r/blob/main/tl074.pdf",
        "https://files.example/dl/tl074.pdf": "https://forum.example/thread/9",
    }


def test_archive_item_page():
    assert names.item_page("https://archive.org/download/manuallib-id-2716598/2716598.pdf") == (
        "https://archive.org/details/manuallib-id-2716598"
    )
    assert names.item_page("https://example.com/download/x/y.pdf") is None


def test_lookup_json_lines(tmp_path):
    out = hl.JsonLines(str(tmp_path / "found.jsonl"))
    f = tmp_path / "a.bin"
    f.write_bytes(b"x")
    hashes = {"sha256": "ab" * 32, "sha1": "cd" * 20}
    out.write(str(f), hashes, 1, [], "hash")
    out.write(
        str(f),
        hashes,
        1,
        [{"url": "https://a.example/a.bin", "checked": 5.0, "via": "brave-api", "page": "https://a.example/", "x": 1}],
        "name",
    )
    out.close()
    lines = [json.loads(line) for line in (tmp_path / "found.jsonl").read_text().splitlines()]
    assert lines[0] == {
        "path": str(f),
        "sha256": "ab" * 32,
        "sha1": "cd" * 20,
        "size": 1,
        "found_by": None,
        "links": [],
    }
    assert lines[1]["found_by"] == "name"
    assert lines[1]["links"] == [
        {"url": "https://a.example/a.bin", "checked": 5.0, "via": "brave-api", "page": "https://a.example/"}
    ]
    hl.JsonLines(None).write("x", hashes, 1, [], "hash")  # no --json: nothing is written


def test_import_waits_for_a_node_that_is_restarting(home, monkeypatch, capsys):
    tries = []

    async def flaky_join(node, addrs, tor=False):
        tries.append(1)
        return len(tries) >= 3

    monkeypatch.setattr(hl, "join", flaky_join)
    monkeypatch.setattr(hl, "JOIN_RETRY_WAIT", 0)
    args = argparse.Namespace(tor=None, allow_private=True, bootstrap=["127.0.0.1:9"])
    run(hl.client_node(args, hl.LocalDB(), patient=True))
    assert len(tries) == 3
    assert "trying again" in capsys.readouterr().out
    tries.clear()
    with pytest.raises(SystemExit):
        run(hl.client_node(args, hl.LocalDB()))  # a person running lookup isn't kept waiting
    assert len(tries) == 1
