"""Searching for files by name: through your own SearXNG, and in the Internet Archive's search.

These send file names to outside services, so they're off unless named with --use, and
`lookup --by-name` lists every name and asks before it sends any."""

import atexit
import datetime
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from hashlinks import USER_AGENT, NamePlugin, data_dir, get_json, is_hex, robots_allows

# DuckDuckGo's html version is the one search page among these whose robots.txt lets programs in.
DEFAULT_ENGINES = "duckduckgo"

# The page SearXNG asks for each engine's results, to check its robots.txt before any name is sent.
SEARCH_PAGES = {
    "google": "https://www.google.com/wml/search?q=name",
    "startpage": "https://www.startpage.com/sp/search",
    "bing": "https://www.bing.com/search?q=name",
    "yahoo": "https://search.yahoo.com/search?p=name",
    "duckduckgo": "https://html.duckduckgo.com/html/",
    "brave": "https://search.brave.com/search?q=name",
    "mojeek": "https://www.mojeek.com/search?q=name",
    "qwant": "https://api.qwant.com/v3/search/web?q=name",
}
# The same search on each engine's own site, for --verbose, to try in a browser.
BY_HAND = {
    "google": "https://www.google.com/search?q=",
    "startpage": "https://www.startpage.com/do/search?q=",
    "bing": "https://www.bing.com/search?q=",
    "yahoo": "https://search.yahoo.com/search?p=",
    "duckduckgo": "https://duckduckgo.com/?q=",
    "brave": "https://search.brave.com/search?q=",
    "mojeek": "https://www.mojeek.com/search?q=",
    "qwant": "https://www.qwant.com/?q=",
}
# Engines that want fewer searches than one every 10 seconds; DuckDuckGo blocks for hours.
SLOWER = {"duckduckgo": 30}

# Engines that show another engine's results. They share that engine's turn and take turns among
# themselves, so adding one spreads the searches thinner over each site instead of asking the
# search engine behind them more often.
RESULTS_FROM = {"startpage": "google", "yahoo": "bing", "swisscows": "bing"}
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

# Refusals after which SearXNG itself won't ask the engine again for an hour or more, so asking
# again in this run would only print the same refusal. They're left out at once.
BLOCKED = ("suspended", "access denied", "captcha", "too many requests")


# Words too common in file names to tell items apart in the Internet Archive's search.
COMMON = set(
    "zip rar tar tgz pdf exe msi bin img iso apk setup master main firmware driver drivers linux windows "
    "source src release final version the and for with download install installer readme read html htm "
    "doc docs data file files new old copy full free latest".split()
)


def name_words(name):
    """The telling words of a file name, like magisk in Magisk-22.1.zip."""
    words = re.findall(r"[a-z0-9]+", name.lower())
    return [w for w in words if len(w) >= 3 and w not in COMMON and not w.isdigit()]


def plain(why):
    """SearXNG's reason for a refusal, in plain words."""
    low = why.lower()
    if "captcha" in low or "access denied" in low:
        return f"it's blocking searches from this computer for now ({why})"
    if "too many requests" in low:
        return f"it wants fewer searches from this computer ({why})"
    if "parsing error" in low:
        return f"SearXNG couldn't read its answer, which often means a page asking to prove you're human ({why})"
    if "timeout" in low or "timed out" in low:
        return f"it didn't answer in time ({why})"
    return why


class SearXNG(NamePlugin):
    name = "searxng"
    description = (
        "searches for file names through your own SearXNG, one engine at a time "
        "(set HASHLINKS_SEARXNG to its address; it needs JSON results turned on)"
    )

    def __init__(self):
        engines = os.environ.get("HASHLINKS_SEARXNG_ENGINES") or DEFAULT_ENGINES
        self.engines = [e.strip() for e in engines.split(",") if e.strip()]
        self.base = (os.environ.get("HASHLINKS_SEARXNG") or "").rstrip("/")
        self.own = None
        self.run = None
        if not self.base:
            # started at the first search, so nothing runs unless the names are going to be sent
            self.run = shutil.which(os.environ.get("HASHLINKS_SEARXNG_RUN") or "searxng-run")
            if not self.run:
                raise RuntimeError(
                    "set HASHLINKS_SEARXNG to your SearXNG's address, like http://localhost:8888, "
                    "or install SearXNG (the Nix package of hashlinks comes with it)"
                )
        elif not self.base.startswith(("http://", "https://")):
            raise RuntimeError("HASHLINKS_SEARXNG should be an address, like http://localhost:8888")
        self.groups = {}  # the engine whose results they show -> the engines that show them
        for e in self.engines:
            self.groups.setdefault(RESULTS_FROM.get(e, e), []).append(e)
        self.turn = {g: 0 for g in self.groups}
        self.strikes = {}
        self.used = {}  # site -> the engine its last search went to
        self.said = {}  # site -> why its engine gave no results last time, if it said
        self.asked = 0
        self.failed = {}
        self.checked = False  # each engine's robots.txt is read at the first search
        self.urls = {}  # site -> the addresses its last search used, for --verbose

    def sites(self):
        # one site per engine behind the results, each with its own 10-second clock;
        # a site whose engines all keep refusing is left alone for the rest of the run
        return [g for g, es in self.groups.items() if any(self.strikes.get(e, 0) < STRIKES for e in es)]

    def gap(self, site):
        return max((SLOWER.get(e, 0) for e in self.groups.get(site, [site])), default=0) or None

    def check_robots(self, allows=None):
        """Leave out every engine whose robots.txt asks programs not to fetch its search page."""
        self.checked = True
        allows = allows or robots_allows
        for e in self.engines:
            page = SEARCH_PAGES.get(e)
            if not page:
                why = "hashlinks doesn't know its search page, so it can't check its robots.txt"
            elif not allows(page):
                why = "its robots.txt asks programs not to use its search page"
            else:
                continue
            self.strikes[e] = STRIKES
            self.failed[e] = why
            print(f"Left out {SHOWN.get(e, e)}: {why}.")
        if not self.sites():
            print("No search engine's robots.txt lets programs search it, so SearXNG searched nothing.")

    def note(self, site):
        """Why the last search on this site came back empty, when the engine said."""
        return self.said.pop(site, None)

    def recipients(self):
        names = ", ".join(SHOWN.get(e, e) for e in self.engines)
        if self.run:
            return [f"{names}, through a SearXNG that runs on this computer only while hashlinks does"]
        return [f"your SearXNG at {self.base}, which passes each name on to {names}"]

    def start_own(self):
        """Start a SearXNG of our own on this computer, for this run only, and return its address.
        It listens only to this computer and has only the chosen engines turned on."""
        run = self.run
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        folder = tempfile.mkdtemp(prefix="hashlinks-searxng-")
        path = os.path.join(folder, "settings.yml")
        with open(path, "w") as f:
            f.write(own_settings(self.engines, port))
        log = open(os.path.join(folder, "log.txt"), "w")  # noqa: SIM115 (kept open while it runs)
        env = dict(os.environ, SEARXNG_SETTINGS_PATH=path)
        proc = subprocess.Popen([run], env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)

        def stop():
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
            log.close()
            shutil.rmtree(folder, ignore_errors=True)

        atexit.register(stop)
        base = f"http://127.0.0.1:{port}"
        print("Starting a SearXNG on this computer for name searches...")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                get_json(f"{base}/config", timeout=5)
                self.own = proc
                return base
            except Exception:
                time.sleep(0.5)
        with open(os.path.join(folder, "log.txt")) as f:
            tail = f.read()[-600:]
        stop()
        raise RuntimeError(f"the SearXNG it started didn't answer:\n{tail}")

    def engine_for(self, site):
        """The next engine in this site's turn, leaving out ones that keep failing."""
        group = self.groups.get(site, [site])
        live = [e for e in group if self.strikes.get(e, 0) < STRIKES] or group
        e = live[self.turn.get(site, 0) % len(live)]
        self.turn[site] = self.turn.get(site, 0) + 1
        return e

    def search(self, site, name, size, hashes):
        if not self.checked:
            self.check_robots()
            if site not in self.sites():
                return []
        if not self.base:
            try:
                self.base = self.start_own()
            except (OSError, RuntimeError) as e:
                self.run = None
                self.base = "-"
                self.failed["searxng"] = str(e)
                print(f"Couldn't start SearXNG, so it searched nothing: {e}")
                return []
        if self.base == "-":
            return []
        self.asked += 1
        engine = self.engine_for(site)
        self.used[site] = engine
        params = {"q": f'"{name}"', "format": "json", "engines": engine}
        url = f"{self.base}/search?{urllib.parse.urlencode(params)}"
        self.urls[site] = [url + "  (your SearXNG, while hashlinks runs)"]
        if engine in BY_HAND:
            hand = BY_HAND[engine] + urllib.parse.quote_plus(params["q"])
            self.urls[site].append(f"{hand}  (the same search on {SHOWN.get(engine, engine)}'s own site)")
        try:
            data = get_json(url, timeout=30)
        except Exception as e:
            self.failed[engine] = str(e)
            self.said[site] = f"your SearXNG didn't answer: {e}"
            self.strikes[engine] = self.strikes.get(engine, 0) + 1
            return []
        out = []
        for r in (data.get("results") or []) if isinstance(data, dict) else []:
            u = r.get("url") if isinstance(r, dict) else None
            if isinstance(u, str) and u not in out:
                out.append(u)
        out = out[:10]
        said_no = False
        for e in (data.get("unresponsive_engines") or []) if isinstance(data, dict) else []:
            if isinstance(e, list) and e:
                why = str(e[1]) if len(e) > 1 else "didn't answer"
                self.failed[str(e[0])] = why
                if str(e[0]) == engine:
                    said_no = True
                    self.said[site] = f"{SHOWN.get(engine, engine)} refused: {plain(why)}"
                    if any(b in why.lower() for b in BLOCKED):
                        self.strikes[engine] = STRIKES - 1  # this refusal makes it STRIKES
        if said_no:
            self.strikes[engine] = self.strikes.get(engine, 0) + 1
        else:
            self.strikes[engine] = 0
        if said_no and self.strikes[engine] == STRIKES:
            self.said[site] += "; it's left out for the rest of this run"
        return out

    def query_urls(self, site):
        return self.urls.pop(site, [])

    def summary(self):
        if not self.asked:
            return None
        line = f"{self.name}: {self.asked} search(es)"
        if self.failed:
            line += "; didn't answer: " + ", ".join(f"{e} ({why})" for e, why in self.failed.items())
        return line


SEARXNG_ADDONS = (
    "calculator",
    "infinite_scroll",
    "hash_plugin",
    "self_info",
    "unit_converter",
    "ahmia_filter",
    "hostnames",
    "time_zone",
    "oa_doi_rewrite",
    "tor_check",
    "tracker_url_remover",
)


def own_settings(engines, port):
    """Settings for a SearXNG that only this run uses. JSON works as YAML, so no YAML library is needed."""
    settings = {
        "use_default_settings": {"engines": {"keep_only": engines}},
        "general": {"instance_name": "hashlinks"},
        "server": {
            "bind_address": "127.0.0.1",
            "port": port,
            "secret_key": secrets.token_hex(32),
            "limiter": False,
            "public_instance": False,
            "image_proxy": False,
        },
        "search": {"formats": ["html", "json"]},
        # its add-ons fetch lists from other sites when it starts; searching needs none of them
        "plugins": {f"searx.plugins.{n}.SXNGPlugin": {"active": False} for n in SEARXNG_ADDONS},
        "engines": [{"name": e, "disabled": False, "inactive": False} for e in engines],
    }
    return json.dumps(settings, indent=2) + "\n"


def brave_base():
    return os.environ.get("HASHLINKS_BRAVE_BASE", "https://api.search.brave.com").rstrip("/")


def brave_key_default():
    """Where the key file is looked for when neither HASHLINKS_BRAVE_KEY nor HASHLINKS_BRAVE_KEY_FILE is set."""
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(config, "hashlinks", "brave-key.json")


def brave_key():
    """The Brave Search API key and when it expires (or None), from HASHLINKS_BRAVE_KEY or the file
    HASHLINKS_BRAVE_KEY_FILE names. The file can hold just the key, or the JSON Brave's dashboard
    gives for it, with its "key" and "expires_at"."""
    key = os.environ.get("HASHLINKS_BRAVE_KEY") or ""
    where = os.environ.get("HASHLINKS_BRAVE_KEY_FILE")
    if not key and not where and os.path.isfile(brave_key_default()):
        where = brave_key_default()  # so the key needn't be set again in every new terminal
    expires = None
    if not key and where:
        with open(os.path.expanduser(where)) as f:
            key = f.read()
        if key.lstrip().startswith("{"):
            try:
                info = json.loads(key)
            except ValueError:
                raise RuntimeError(f"the key file {where} looks like JSON but can't be read") from None
            key = info.get("key") if isinstance(info, dict) and isinstance(info.get("key"), str) else ""
            if not key:
                raise RuntimeError(f'the JSON in {where} has no "key" in it')
            when = info.get("expires_at")
            if isinstance(when, str):
                try:
                    expires = datetime.datetime.fromisoformat(when.replace("Z", "+00:00"))
                except ValueError:
                    expires = None
    return key.strip(), expires


def brave_left(remaining, policy=None):
    """Searches left in the longest window Brave reports (the month). X-RateLimit-Remaining lists
    one number per window, like "1, 1999"; X-RateLimit-Policy says which window each is, like
    "1;w=1, 2000;w=2592000". Without a policy the last number is taken, as Brave's docs show."""
    left = [int(n) for n in re.findall(r"\d+", remaining or "")]
    if not left:
        return None
    windows = [int(w) for w in re.findall(r"w=(\d+)", policy or "")]
    if len(windows) == len(left):
        return left[windows.index(max(windows))]
    return left[-1]


BRAVE_KEEP = 30 * 86400  # how long a Brave search's results are kept, so a name isn't searched again


class BraveAPI(NamePlugin):
    name = "brave-api"
    last_resort = True  # each search counts against the key's monthly allowance
    pages = 20  # every result that mentions the file is read, to get the most from each search
    description = (
        "searches for file names with Brave's search API, which is made for programs "
        "(your key goes in ~/.config/hashlinks/brave-key.json, or HASHLINKS_BRAVE_KEY "
        "or HASHLINKS_BRAVE_KEY_FILE; it goes only to Brave)"
    )

    def __init__(self):
        try:
            self._key, self.expires = brave_key()
        except OSError as e:
            raise RuntimeError(f"couldn't read the Brave key file ({e.strerror})") from None
        if not self._key:
            raise RuntimeError(
                f"put your Brave Search API key in {brave_key_default()}, "
                "or set HASHLINKS_BRAVE_KEY or HASHLINKS_BRAVE_KEY_FILE"
            )
        if self.expires and self.expires.tzinfo and self.expires <= datetime.datetime.now(datetime.timezone.utc):
            raise RuntimeError(f"your Brave key expired on {self.expires.date()}; make a new one in Brave's dashboard")
        self.asked = self.reused = 0
        self.stopped = None
        self.said = None
        self.urls = []
        self.left = None  # searches Brave says the key has left this month
        self.kept = os.path.join(data_dir(), "brave-searches.json")

    def __repr__(self):  # never shows the key
        return "BraveAPI()"

    def sites(self):
        return [] if self.stopped else ["brave-api"]

    def recipients(self):
        until = f", which expires on {self.expires.date()}" if self.expires else ""
        return [f"Brave's search API ({brave_base()}), with your key{until}"]

    def note(self, site):
        said, self.said = self.said, None
        return said

    def load(self):
        try:
            with open(self.kept) as f:
                kept = json.load(f)
        except (OSError, ValueError):
            return {}
        now = time.time()
        return {k: v for k, v in kept.items() if isinstance(v, dict) and now - v.get("at", 0) < BRAVE_KEEP}

    def keep(self, name, out):
        kept = self.load()
        kept[name.lower()] = {"at": time.time(), "results": out}
        os.makedirs(os.path.dirname(self.kept), exist_ok=True)
        tmp = self.kept + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(kept, f)
        os.replace(tmp, self.kept)

    def query_urls(self, site):
        urls, self.urls = self.urls, []
        return urls

    def search(self, site, name, size, hashes):
        if self.stopped:
            return []
        # Without quotes, Brave also finds pages that only name the file in a link or in pieces
        # (a repository page for Flash-CHIP-master.zip). Every result is read.
        query = name
        params = urllib.parse.urlencode({"q": query, "count": 20})
        url = f"{brave_base()}/res/v1/web/search?{params}"
        self.urls = [
            url + "  (Brave's API; the key goes in a header, not in the address)",
            f"{BY_HAND['brave']}{urllib.parse.quote_plus(query)}  (about the same search on Brave's own site)",
        ]
        done = self.load().get("web:" + query.lower())
        if done:
            # searched within the last 30 days: its results are read again without spending a search
            self.reused += 1
            self.said = "searched for this name in the last 30 days, so Brave wasn't asked again"
            # results kept before every result was read are read now, at no cost
            return list(done.get("results") or []) + list(done.get("unrelated") or [])
        self.asked += 1
        req = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json", "X-Subscription-Token": self._key},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read(4 << 20).decode("utf-8"))
                left = brave_left(resp.headers.get("X-RateLimit-Remaining"), resp.headers.get("X-RateLimit-Policy"))
                if left:
                    # Some plans send 0 here while searches still work, so 0 is never shown or
                    # acted on: a key that's really used up gets HTTP 429, which is reported.
                    self.left = left
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                self.stopped = f"Brave turned the key down (HTTP {e.code})"
                if self.expires:
                    self.stopped += f"; the key file says it expires on {self.expires.date()}"
            elif e.code == 429:
                self.said = "Brave says the key has used up its searches for now (HTTP 429)"
                return []
            else:
                self.said = f"Brave's API answered with an error (HTTP {e.code})"
                return []
            self.said = self.stopped + ", so it's left out for the rest of this run"
            return []
        except Exception as e:
            self.said = f"Brave's API couldn't be reached ({type(e).__name__})"
            return []
        out = []
        web = data.get("web") if isinstance(data, dict) else None
        for r in (web.get("results") or []) if isinstance(web, dict) else []:
            u = r.get("url") if isinstance(r, dict) else None
            if isinstance(u, str) and u not in out:
                out.append(u)
        if not out:
            self.said = "Brave found no pages for this name"
        try:
            self.keep("web:" + query.lower(), out)
        except OSError:
            pass
        return out

    def summary(self):
        if not self.asked and not self.reused:
            return None
        line = f"{self.name}: {self.asked} search(es)"
        if self.reused:
            line += f", {self.reused} name(s) answered from searches in the last 30 days"
        if self.left is not None:
            line += f"; Brave says the key has {self.left} left this month"
        return line + (f"; {self.stopped}" if self.stopped else "")


def ia_base():
    return os.environ.get("HASHLINKS_IA_BASE", "https://archive.org").rstrip("/")


ARCHIVE_ROWS = 10  # items whose file lists are read for each name


def archive_query(name):
    """The Archive's search reads item titles and descriptions, not the names of the files in an
    item, so the exact name rarely matches. Items that mention all of the name's telling words
    (DS1000E for "DS1000E(D) Firmware.zip") are asked for too. Loose is safe here: a file is only
    kept when the SHA-1 the Archive publishes for it matches yours."""
    exact = '"' + name.replace('"', "") + '"'
    words = name_words(name)
    return (f"{exact} OR ({' AND '.join(words)})" if words else exact) + numbered_items(name)


def item_files(base, ident, name, hashes):
    """Addresses of the files in an Archive item whose SHA-1 is the file's (or, with no SHA-1 to go
    by, that have its name); None if the item's file list couldn't be read."""
    want = (hashes.get("sha1") or "").lower()
    try:
        files = get_json(f"{base}/metadata/{urllib.parse.quote(ident)}/files", timeout=30)
    except Exception:
        return None
    out = []
    for f in (files.get("result") or []) if isinstance(files, dict) else []:
        fname, sha1 = f.get("name"), (f.get("sha1") or "").lower()
        if not isinstance(fname, str) or not is_hex(sha1, 40):
            continue
        if sha1 == want or (not want and os.path.basename(fname).lower() == name.lower()):
            out.append(f"{base}/download/{urllib.parse.quote(ident)}/{urllib.parse.quote(fname)}")
    return out


ITEM_PAGE = re.compile(r"^/(?:details|download)/([A-Za-z0-9._-]{1,100})(?:/|$)")


def archive_items_in(urls, most=5):
    """Archive items that search results point to (archive.org/details/ITEM or /download/ITEM)."""
    out = []
    for u in urls:
        p = urllib.parse.urlsplit(u)
        if (p.hostname or "").lower() not in ("archive.org", "www.archive.org"):
            continue
        m = ITEM_PAGE.match(p.path)
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out[:most]


def item_page(url):
    """The Archive item page a file in that item is listed on (archive.org/details/ITEM), or None."""
    p = urllib.parse.urlsplit(url)
    if (p.hostname or "").lower() not in ("archive.org", "www.archive.org"):
        return None
    m = ITEM_PAGE.match(p.path)
    return f"https://archive.org/details/{m.group(1)}" if m else None


def items_holding(urls, name, hashes):
    """Files with the file's SHA-1 in the Archive items that search results point to. A result page
    like archive.org/details/manuallib-id-2716598 doesn't link to its files by name, so its file list
    is read instead."""
    out = []
    for ident in archive_items_in(urls):
        for u in item_files("https://archive.org", ident, name, hashes) or []:
            if u not in out:
                out.append(u)
    return out


def numbered_items(name):
    """The Archive keeps many manuals in items named after another site's number, like
    manuallib-id-2716598 holding 2716598.pdf; a name that's only a number is looked for there too."""
    stem = os.path.splitext(name)[0]
    if not stem.isdigit() or not 4 <= len(stem) <= 12:
        return ""
    return " OR identifier:(" + " OR ".join(f"{site}-id-{stem}" for site in ("manuallib", "manualzilla")) + ")"


class ArchiveSearch(NamePlugin):
    name = "archive-search"
    # each result is a file whose SHA-1 matched, often under another name, so it's checked as it is
    # instead of being taken for a page to look for links on
    results_are_files = True
    description = (
        "searches the Internet Archive for file names and their words, then keeps only files whose SHA-1, "
        "which the Archive publishes, matches yours"
    )

    def __init__(self):
        self.asked = self.found = 0
        self.stopped = None
        self.said = None
        self.urls = []

    def sites(self):
        return [] if self.stopped else ["archive.org"]

    def recipients(self):
        return [f"the Internet Archive's search ({ia_base()})"]

    def note(self, site):
        said, self.said = self.said, None
        return said

    def query_urls(self, site):
        urls, self.urls = self.urls, []
        return urls

    def stop(self, why):
        self.stopped = why
        self.said = why + ", so it's left out for the rest of this run"
        return []

    def search(self, site, name, size, hashes):
        if self.stopped:
            return []
        self.asked += 1
        base = ia_base()
        query = archive_query(name)
        params = [("q", query), ("fl[]", "identifier"), ("rows", str(ARCHIVE_ROWS)), ("output", "json")]
        url = f"{base}/advancedsearch.php?{urllib.parse.urlencode(params)}"
        self.urls = [
            url,
            f"{base}/search?query={urllib.parse.quote_plus(query)}  (the same search on the Archive's own site)",
        ]
        try:
            data = get_json(url, timeout=30)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429, 503):
                return self.stop(f"the Archive is turning this computer's searches away for now (HTTP {e.code})")
            return self.stop(f"the Archive's search answered with an error (HTTP {e.code})")
        except ValueError:
            # a page (a block, a wait page) came back where the search's JSON should be
            return self.stop(
                "the Archive answered with a web page instead of search results, "
                "which usually means it's blocking searches from this computer for now"
            )
        except Exception as e:
            return self.stop(f"the Archive's search couldn't be reached ({type(e).__name__})")
        if not isinstance(data, dict) or data.get("error") or not isinstance(data.get("response"), dict):
            why = data.get("error") if isinstance(data, dict) else None
            why = str(why)[:100] if why else "an answer it doesn't usually give"
            return self.stop(f"the Archive's search didn't give results ({why})")
        status = (data.get("responseHeader") or {}).get("status") if isinstance(data.get("responseHeader"), dict) else 0
        if status not in (0, None):
            return self.stop(f"the Archive's search reported a problem (status {status})")
        response = data["response"]
        docs = response.get("docs") or []
        if not docs:
            self.said = "the Archive has no items whose title or description mentions this name or its words"
            return []
        out, looked, unread = [], 0, 0
        for doc in docs:
            ident = doc.get("identifier") if isinstance(doc, dict) else None
            if not isinstance(ident, str) or "/" in ident or not ident:
                continue
            looked += 1
            got = item_files(base, ident, name, hashes)
            if got is None:
                unread += 1
            else:
                out += got
        if not out:
            self.said = f"looked in {looked} item(s) the search found, and none holds your file"
            if unread:
                self.said += f" ({unread} couldn't be read)"
        self.found += bool(out)
        return out

    def summary(self):
        if not self.asked:
            return None
        line = f"{self.name}: found {self.found} of {self.asked} file(s) searched for"
        return line + (f"; {self.stopped}" if self.stopped else "")


PLUGINS = [SearXNG, BraveAPI, ArchiveSearch]
