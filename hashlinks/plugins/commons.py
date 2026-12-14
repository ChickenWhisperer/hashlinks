"""Wikimedia Commons: files in a category, with the SHA-1 and size Commons publishes, and
looking a single file up by its SHA-1."""

import os
import time
import urllib.error
import urllib.parse

from hashlinks import ImportPlugin, LookupPlugin, get_json, is_hex, link_problem


def api_base():
    return os.environ.get("HASHLINKS_COMMONS_API", "https://commons.wikimedia.org/w/api.php")


def plain_url(url):
    """The address without the utm_ tracking tags Commons now adds, so every copy of a link looks the same."""
    parts = urllib.parse.urlsplit(url)
    keep = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if not k.startswith("utm_")]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(keep)))


def commons_records(category, limit=1000):
    """Files in a Wikimedia Commons category, each with the SHA-1 and size Commons publishes."""
    base = api_base()
    title = category if category.lower().startswith("category:") else f"Category:{category}"
    params = {
        "action": "query",
        "format": "json",
        "generator": "categorymembers",
        "gcmtitle": title,
        "gcmtype": "file",
        "gcmlimit": "50",
        "prop": "imageinfo",
        "iiprop": "sha1|url|size",
    }
    n = 0
    while n < limit:
        data = get_json(f"{base}?{urllib.parse.urlencode(params)}")
        for page in ((data.get("query") or {}).get("pages") or {}).values():
            for info in page.get("imageinfo") or []:
                hx, url, size = info.get("sha1"), info.get("url"), info.get("size")
                url = plain_url(url) if isinstance(url, str) else None
                if is_hex(hx, 40) and url and not link_problem(url):
                    yield f"sha1:{hx}", {"url": url, "size": size if isinstance(size, int) else None, "via": "commons"}
                    n += 1
                    if n >= limit:
                        return
        cont = data.get("continue")
        if not cont:
            return
        params.update(cont)
        time.sleep(1)  # be polite


class Commons(ImportPlugin):
    name = "commons"
    description = "the files in a Wikimedia Commons category"
    what = "a category name"

    def records(self, what, limit):
        return commons_records(what, limit=limit)


def commons_urls(sha1, size=None):
    """Commons files with this SHA-1 (and this size, when it's known), in one request."""
    params = {
        "action": "query",
        "format": "json",
        "list": "allimages",
        "aisha1": sha1,
        "aiprop": "url|size|sha1",
        "ailimit": "10",
    }
    data = get_json(f"{api_base()}?{urllib.parse.urlencode(params)}", timeout=30)
    out = []
    for img in ((data.get("query") or {}).get("allimages") or []) if isinstance(data, dict) else []:
        url = img.get("url")
        if img.get("sha1") != sha1 or not isinstance(url, str) or not url.startswith("https://"):
            continue
        if size is not None and img.get("size") != size:
            continue
        url = plain_url(url)
        if not link_problem(url):
            out.append(url)
    return out


class Wikimedia(LookupPlugin):
    name = "wikimedia"
    description = "asks Wikimedia Commons whether it has each file (sends it the file's SHA-1)"

    gap = 1.0  # seconds between requests, the pace Wikimedia asks of tools like this one
    longest_wait = 60  # how long a "slow down" may ask us to wait before we give up

    def __init__(self):
        self.asked = self.found = 0
        self.stopped = None
        self.last = 0.0

    def ask(self, sha1, size):
        for attempt in range(3):
            time.sleep(max(0.0, self.last + self.gap - time.monotonic()))
            self.last = time.monotonic()
            try:
                return commons_urls(sha1, size)
            except urllib.error.HTTPError as e:
                if e.code != 429 or attempt == 2:
                    raise
                try:
                    wait = float(e.headers.get("Retry-After") or 5)
                except ValueError:
                    wait = 5.0
                if wait > self.longest_wait:
                    raise
                self.gap = min(self.gap * 2, 10.0)  # and stay slower afterwards
                time.sleep(wait)

    def urls_for_hashes(self, hashes, size):
        sha1 = hashes.get("sha1")
        if self.stopped or not is_hex(sha1, 40):
            return []
        self.asked += 1
        try:
            urls = self.ask(sha1.lower(), size)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                self.stopped = "it kept asking us to slow down, so the rest weren't asked"
            else:
                self.stopped = f"it answered {e.code}, so the rest weren't asked"
            return []
        except (OSError, ValueError) as e:
            self.stopped = f"it couldn't be reached ({e}), so the rest weren't asked"
            return []
        self.found += bool(urls)
        return urls

    def summary(self):
        if not self.asked:
            return None
        line = f"{self.name}: has {self.found} of {self.asked} file(s) asked about"
        return line + (f"; {self.stopped}" if self.stopped else "")


PLUGINS = [Commons, Wikimedia]
