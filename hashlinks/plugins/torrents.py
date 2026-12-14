"""Files inside a .torrent that's published on the web.

A torrent doesn't give its files' SHA-256, so this shares each file under the hash of its first piece
("btpiece:"), pointing at the .torrent. `hashlinks lookup --torrents` hashes the same piece of your own
copy, finds the torrent, and checks every piece against your file before showing its magnet link."""

import urllib.request

from hashlinks import USER_AGENT, ImportPlugin, link_problem
from hashlinks import torrent as tt


def fetch_bytes(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(tt.MAX_TORRENT + 1)
    if len(data) > tt.MAX_TORRENT:
        raise tt.TorrentError("too big to be a .torrent file")
    return data


def piece_records(t, torrent_url):
    """("btpiece:key", link to the .torrent) for each file in it a local copy can be matched with."""
    for f, key in tt.torrent_keys(t):
        yield f"btpiece:{key}", {"url": torrent_url, "size": f["length"], "via": "torrent"}


def torrent_records(url, limit=100_000, fetch=fetch_bytes):
    if link_problem(url) or not url.lower().startswith(("https://", "http://")):
        raise ValueError(f"can't use {url}")
    t = tt.parse_torrent(fetch(url))
    for n, rec in enumerate(piece_records(t, url)):
        if n >= limit:
            return
        yield rec


class Torrents(ImportPlugin):
    name = "torrents"
    description = "files inside a .torrent published on the web, found later by `lookup --torrents`"
    what = "the address of a .torrent file"

    def records(self, what, limit):
        return torrent_records(what, limit=limit)


PLUGINS = [Torrents]
