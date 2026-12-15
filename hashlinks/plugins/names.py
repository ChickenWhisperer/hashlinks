"""Searching for files by name: through your own SearXNG, and in the Internet Archive's search.

These send file names to outside services, so they're off unless named with --use, and
`lookup --by-name` lists every name and asks before it sends any."""

import os
import urllib.parse

from hashlinks import NamePlugin, get_json, is_hex

DEFAULT_ENGINES = "google,startpage,bing,yahoo,brave,mojeek,qwant"

# Engines that show another engine's results. They share that engine's turn and take turns among
# themselves, so adding one spreads the searches thinner over each site instead of asking the
# search engine behind them more often.
RESULTS_FROM = {"startpage": "google", "yahoo": "bing", "duckduckgo": "bing", "swisscows": "bing"}
SHOWN = {
    "google": "Google",
    "startpage": "Startpage",
    "bing": "Bing (Microsoft)",
    "yahoo": "Yahoo",
    "duckduckgo": "DuckDuckGo",
    "swisscows": "Swisscows",
    "brave": "Brave Search",
    "mojeek": "Mojeek",
    "qwant": "Qwant",
}
STRIKES = 3  # searches in a row an engine fails before it's left out


class SearXNG(NamePlugin):
    name = "searxng"
    description = (
        "searches for file names through your own SearXNG, one engine at a time "
        "(set HASHLINKS_SEARXNG to its address; it needs JSON results turned on)"
    )

    def __init__(self):
        self.base = (os.environ.get("HASHLINKS_SEARXNG") or "").rstrip("/")
        if not self.base.startswith(("http://", "https://")):
            raise RuntimeError("set HASHLINKS_SEARXNG to your SearXNG's address, like http://localhost:8888")
        engines = os.environ.get("HASHLINKS_SEARXNG_ENGINES") or DEFAULT_ENGINES
        self.engines = [e.strip() for e in engines.split(",") if e.strip()]
        self.groups = {}  # the engine whose results they show -> the engines that show them
        for e in self.engines:
            self.groups.setdefault(RESULTS_FROM.get(e, e), []).append(e)
        self.turn = {g: 0 for g in self.groups}
        self.strikes = {}
        self.used = {}  # site -> the engine its last search went to
        self.asked = 0
        self.failed = {}

    def sites(self):
        # one site per engine behind the results, each with its own 10-second clock
        return list(self.groups)

    def recipients(self):
        names = ", ".join(SHOWN.get(e, e) for e in self.engines)
        return [f"your SearXNG at {self.base}, which passes each name on to {names}"]

    def engine_for(self, site):
        """The next engine in this site's turn, leaving out ones that keep failing."""
        group = self.groups.get(site, [site])
        live = [e for e in group if self.strikes.get(e, 0) < STRIKES] or group
        e = live[self.turn.get(site, 0) % len(live)]
        self.turn[site] = self.turn.get(site, 0) + 1
        return e

    def search(self, site, name, size, hashes):
        self.asked += 1
        engine = self.engine_for(site)
        self.used[site] = engine
        params = {"q": f'"{name}"', "format": "json", "engines": engine}
        try:
            data = get_json(f"{self.base}/search?{urllib.parse.urlencode(params)}", timeout=30)
        except (OSError, ValueError) as e:
            self.failed[engine] = str(e)
            self.strikes[engine] = self.strikes.get(engine, 0) + 1
            return []
        out = []
        for r in (data.get("results") or []) if isinstance(data, dict) else []:
            u = r.get("url") if isinstance(r, dict) else None
            if isinstance(u, str) and u not in out:
                out.append(u)
        said_no = False
        for e in (data.get("unresponsive_engines") or []) if isinstance(data, dict) else []:
            if isinstance(e, list) and e:
                self.failed[str(e[0])] = str(e[1]) if len(e) > 1 else "didn't answer"
                said_no = said_no or str(e[0]) == engine
        self.strikes[engine] = self.strikes.get(engine, 0) + 1 if said_no else 0
        return out[:10]

    def summary(self):
        if not self.asked:
            return None
        line = f"{self.name}: {self.asked} search(es)"
        if self.failed:
            line += "; didn't answer: " + ", ".join(f"{e} ({why})" for e, why in self.failed.items())
        return line


def ia_base():
    return os.environ.get("HASHLINKS_IA_BASE", "https://archive.org").rstrip("/")


class ArchiveSearch(NamePlugin):
    name = "archive-search"
    description = (
        "searches the Internet Archive for file names, then keeps only files whose SHA-1, "
        "which the Archive publishes, matches yours"
    )

    def __init__(self):
        self.asked = self.found = 0
        self.stopped = None

    def sites(self):
        return ["archive.org"]

    def recipients(self):
        return [f"the Internet Archive's search ({ia_base()})"]

    def search(self, site, name, size, hashes):
        if self.stopped:
            return []
        self.asked += 1
        base = ia_base()
        params = [("q", f'"{name}"'), ("fl[]", "identifier"), ("rows", "5"), ("output", "json")]
        try:
            data = get_json(f"{base}/advancedsearch.php?{urllib.parse.urlencode(params)}", timeout=30)
        except (OSError, ValueError) as e:
            self.stopped = f"its search couldn't be reached ({e})"
            return []
        docs = ((data.get("response") or {}).get("docs") or []) if isinstance(data, dict) else []
        want = (hashes.get("sha1") or "").lower()
        out = []
        for doc in docs:
            ident = doc.get("identifier") if isinstance(doc, dict) else None
            if not isinstance(ident, str) or "/" in ident or not ident:
                continue
            try:
                files = get_json(f"{base}/metadata/{urllib.parse.quote(ident)}/files", timeout=30)
            except (OSError, ValueError):
                continue
            for f in (files.get("result") or []) if isinstance(files, dict) else []:
                fname, sha1 = f.get("name"), (f.get("sha1") or "").lower()
                if not isinstance(fname, str) or not is_hex(sha1, 40):
                    continue
                if sha1 == want or (not want and os.path.basename(fname).lower() == name.lower()):
                    out.append(f"{base}/download/{urllib.parse.quote(ident)}/{urllib.parse.quote(fname)}")
        self.found += bool(out)
        return out

    def summary(self):
        if not self.asked:
            return None
        line = f"{self.name}: found {self.found} of {self.asked} file(s) searched for"
        return line + (f"; {self.stopped}" if self.stopped else "")


PLUGINS = [SearXNG, ArchiveSearch]
