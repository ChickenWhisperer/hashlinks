"""Apps from software catalogues that publish each download's SHA-256: winget and Scoop (Windows),
Homebrew casks (macOS), F-Droid (Android) and the Arduino board index.

Each catalogue lists where an app's installer can be downloaded together with its hash, so importing
one puts thousands of installers on the network without downloading any of them. These are the files
that sit in people's Downloads folders."""

import gzip
import io
import json
import re
import tarfile
import urllib.parse
import urllib.request

from hashlinks import USER_AGENT, ImportPlugin, link_problem

MAX_JSON = 256 << 20  # F-Droid's index is about 50 MB; Homebrew's cask list about 30 MB
MAX_TARBALL = 2 << 30  # winget's catalogue is a few hundred MB unpacked
MAX_MANIFEST = 1 << 20
REPO = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")
HEX = re.compile(r"^[0-9a-f]{64}$")


class _Capped(io.RawIOBase):
    """Reads at most `cap` bytes from a stream, then fails, so a huge reply can't fill the disk or memory."""

    def __init__(self, raw, cap):
        self.raw, self.left = raw, cap

    def readable(self):
        return True

    def readinto(self, b):
        n = self.raw.readinto(b)
        self.left -= n or 0
        if self.left < 0:
            raise ValueError("that's too big to be a catalogue")
        return n


def _open(url, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_json(url, timeout=120):
    with _open(url, timeout) as resp:
        stream = io.BufferedReader(_Capped(resp, MAX_JSON))
        if url.split("?", 1)[0].endswith(".gz"):
            stream = io.BufferedReader(_Capped(gzip.GzipFile(fileobj=stream), MAX_JSON))
        return json.load(stream)


def github_files(repo, wanted, opener=_open):
    """(path, bytes) for each file in a GitHub project's newest code whose path `wanted` accepts.
    Reads the project's tarball as it arrives, so nothing is written to disk."""
    if not REPO.match(repo):
        raise ValueError(f"not a GitHub project: {repo} (give owner/name)")
    resp = opener(f"https://codeload.github.com/{repo}/tar.gz/HEAD")
    with resp, tarfile.open(fileobj=io.BufferedReader(_Capped(resp, MAX_TARBALL)), mode="r|gz") as tar:
        for m in tar:
            if not m.isfile() or m.size > MAX_MANIFEST:
                continue
            path = m.name.split("/", 1)[-1]  # drop the "repo-commit/" folder at the top
            if not wanted(path):
                continue
            f = tar.extractfile(m)
            if f:
                yield path, f.read()


def _link(url, size, via, hx, algo="sha256"):
    if not isinstance(url, str) or not isinstance(hx, str):
        return None
    hx = hx.strip().lower()
    url = url.strip().split("#", 1)[0]  # Scoop adds "#/name.ext" to say what to save the file as
    if not HEX.match(hx) or not url.startswith("https://") or link_problem(url):
        return None
    return f"{algo}:{hx}", {"url": url, "size": size if isinstance(size, int) and size >= 0 else None, "via": via}


def _take(records, limit):
    seen = set()
    for rec in records:
        if len(seen) >= limit:
            return
        if rec and (rec[0], rec[1]["url"]) not in seen:
            seen.add((rec[0], rec[1]["url"]))
            yield rec


def _version_key(v):
    return [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in re.split(r"[.\-_+]", v)]


# ---------------------------------------------------------------- winget


def _yaml_value(line):
    v = line.split(":", 1)[1].split(" #", 1)[0].strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1]
    return v


def winget_installers(text):
    """(url, sha256) for each installer in a winget *.installer.yaml manifest. Fields at the top of the
    manifest apply to every installer that doesn't set its own."""
    top, items, cur, in_list = {}, [], None, False
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)
        if indent == 0 and not stripped.startswith("-"):
            in_list = stripped.startswith("Installers:")
            cur = None
        if in_list and stripped.startswith("- ") and indent <= 2:
            cur = {}
            items.append(cur)
            stripped = stripped[2:].lstrip()
        for key in ("InstallerUrl", "InstallerSha256"):
            if stripped.startswith(key + ":"):
                (cur if cur is not None and in_list else top)[key] = _yaml_value(stripped)
    for item in items or [{}]:
        url, hx = (
            item.get("InstallerUrl", top.get("InstallerUrl")),
            item.get("InstallerSha256", top.get("InstallerSha256")),
        )
        if url and hx:
            yield url, hx


def winget_records(limit, repo="microsoft/winget-pkgs", files=github_files):
    """The installers of each package's newest version in the winget catalogue."""
    newest = {}  # package folder -> (version, [(url, sha256)])
    for path, data in files(repo, lambda p: p.startswith("manifests/") and p.endswith(".installer.yaml")):
        parts = path.split("/")
        if len(parts) < 5:
            continue
        package, version = "/".join(parts[1:-2]), parts[-2]
        installers = list(winget_installers(data.decode("utf-8", "replace")))
        have = newest.get(package)
        if installers and (have is None or _version_key(version) > _version_key(have[0])):
            newest[package] = (version, installers)
    yield from _take(
        (_link(url, None, "winget", hx) for _v, installers in newest.values() for url, hx in installers), limit
    )


class Winget(ImportPlugin):
    name = "winget"
    description = "Windows apps in the winget catalogue (newest version of each)"
    what = "all, or a GitHub project with the same layout as microsoft/winget-pkgs"

    def records(self, what, limit):
        what = what.strip()
        return winget_records(limit, "microsoft/winget-pkgs" if what in ("", "all") else what)


# ---------------------------------------------------------------- Scoop


def scoop_links(manifest):
    """(url, sha256) for each download in a Scoop manifest."""

    def pairs(d):
        urls, hashes = d.get("url"), d.get("hash")
        urls = urls if isinstance(urls, list) else [urls]
        hashes = hashes if isinstance(hashes, list) else [hashes]
        for url, hx in zip(urls, hashes, strict=False):
            if not isinstance(hx, str):
                continue
            if ":" in hx:
                algo, hx = hx.split(":", 1)
                if algo.lower() != "sha256":
                    continue
            yield url, hx

    if not isinstance(manifest, dict):
        return
    yield from pairs(manifest)
    for arch in (manifest.get("architecture") or {}).values():
        if isinstance(arch, dict):
            yield from pairs(arch)


def scoop_records(repo, limit, files=github_files):
    def wanted(p):
        return p.endswith(".json") and (p.startswith("bucket/") or "/" not in p)

    def gen():
        for _path, data in files(repo, wanted):
            try:
                manifest = json.loads(data.decode("utf-8-sig"))
            except ValueError:
                continue
            for url, hx in scoop_links(manifest):
                yield _link(url, None, "scoop", hx)

    yield from _take(gen(), limit)


class Scoop(ImportPlugin):
    name = "scoop"
    description = "Windows apps in a Scoop bucket"
    what = "a bucket's GitHub project, like ScoopInstaller/Main or ScoopInstaller/Extras"

    def records(self, what, limit):
        return scoop_records(what.strip().removeprefix("https://github.com/").strip("/"), limit)


# ---------------------------------------------------------------- Homebrew casks

CASK_LIST = "https://formulae.brew.sh/api/cask.json"


def cask_records(limit, fetch=fetch_json, url=CASK_LIST):
    def gen():
        casks = fetch(url)
        for cask in casks if isinstance(casks, list) else []:
            if not isinstance(cask, dict):
                continue
            yield _link(cask.get("url"), None, "homebrew", cask.get("sha256"))
            for var in (cask.get("variations") or {}).values():
                if isinstance(var, dict):
                    yield _link(var.get("url", cask.get("url")), None, "homebrew", var.get("sha256"))

    yield from _take(gen(), limit)


class HomebrewCask(ImportPlugin):
    name = "homebrew-cask"
    description = "macOS apps in Homebrew's cask list (the .dmg and .zip files people download)"
    what = "all"

    def records(self, what, limit):
        return cask_records(limit)


# ---------------------------------------------------------------- F-Droid


def fdroid_records(repo, limit, fetch=fetch_json):
    """Every APK in an F-Droid repository's index-v2.json (F-Droid keeps the last few versions)."""
    repo = repo.strip().rstrip("/")
    if repo.endswith("/index-v2.json"):
        repo = repo[: -len("/index-v2.json")]
    if not repo.startswith("https://") or link_problem(repo + "/"):
        raise ValueError(f"can't use {repo}")

    def gen():
        index = fetch(repo + "/index-v2.json")
        for pkg in (index.get("packages") or {}).values() if isinstance(index, dict) else []:
            for ver in ((pkg or {}).get("versions") or {}).values():
                f = (ver or {}).get("file") or {}
                name = f.get("name")
                if not isinstance(name, str) or ".." in name or not name.startswith("/"):
                    continue
                yield _link(repo + urllib.parse.quote(name), f.get("size"), "fdroid", f.get("sha256"))

    yield from _take(gen(), limit)


class FDroid(ImportPlugin):
    name = "fdroid"
    description = "Android apps in an F-Droid repository"
    what = "the repository's address, like https://f-droid.org/repo"

    def records(self, what, limit):
        return fdroid_records(what, limit)


# ---------------------------------------------------------------- Arduino


def arduino_records(url, limit, fetch=fetch_json):
    """Board packages, tools and libraries in an Arduino index (package_*_index.json or library_index.json)."""
    if not url.startswith("https://") or link_problem(url):
        raise ValueError(f"can't use {url}")

    def walk(x):
        if isinstance(x, dict):
            ck = x.get("checksum")
            if isinstance(ck, str) and ck.upper().startswith("SHA-256:"):
                size = x.get("size")
                size = int(size) if isinstance(size, str) and size.isdigit() else size
                yield _link(x.get("url"), size, "arduino", ck.split(":", 1)[1])
            for v in x.values():
                if isinstance(v, (dict, list)):
                    yield from walk(v)
        elif isinstance(x, list):
            for v in x:
                yield from walk(v)

    yield from _take(walk(fetch(url)), limit)


class Arduino(ImportPlugin):
    name = "arduino"
    description = "Arduino boards, tools and libraries from an Arduino index file"
    what = "the index's address, like https://downloads.arduino.cc/packages/package_index.json"

    def records(self, what, limit):
        return arduino_records(what.strip(), limit)


PLUGINS = [Winget, Scoop, HomebrewCask, FDroid, Arduino]
