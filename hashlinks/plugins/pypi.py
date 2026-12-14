"""Python packages from PyPI, linked to files.pythonhosted.org.

PyPI publishes the SHA-256 and size of every file it hosts. This imports the files of each package's
newest release, which is what lands in pip's cache and in downloaded wheel folders."""

import json
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from hashlinks import USER_AGENT, ImportPlugin, link_problem

MAX_JSON = 32 << 20  # a package with thousands of releases is a few MB
# a list of the most downloaded packages, rebuilt monthly from PyPI's public download statistics
TOP_LISTS = [
    "https://hugovk.github.io/top-pypi-packages/top-pypi-packages.min.json",
    "https://hugovk.github.io/top-pypi-packages/top-pypi-packages-30-days.min.json",
]
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")
FILE_HOSTS = {"files.pythonhosted.org"}


def fetch_json(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(MAX_JSON + 1)
    if len(data) > MAX_JSON:
        raise ValueError(f"{url} is too big")
    return json.loads(data)


def top_names(n, fetch=fetch_json):
    last = None
    for url in TOP_LISTS:
        try:
            rows = fetch(url).get("rows", [])
        except Exception as e:
            last = e
            continue
        names = [r.get("project") for r in rows if isinstance(r, dict)]
        return [x for x in names if isinstance(x, str) and NAME.match(x)][:n]
    raise ValueError(f"couldn't get the list of popular packages ({last})")


def package_names(what, fetch=fetch_json):
    """'top:N' for the N most downloaded packages, or names separated by commas."""
    what = what.strip()
    if what.startswith("top:"):
        n = what[4:]
        if not n.isdigit() or not 0 < int(n) <= 100_000:
            raise ValueError("give top: and a number, like top:1000")
        return top_names(int(n), fetch)
    names = [x.strip() for x in what.split(",") if x.strip()]
    bad = [x for x in names if not NAME.match(x)]
    if bad or not names:
        raise ValueError(f"not a package name: {', '.join(bad) or what}")
    return names


def release_files(name, fetch=fetch_json):
    """(sha256, url, size) for each file of the package's newest release; [] if it can't be read."""
    try:
        data = fetch(f"https://pypi.org/pypi/{urllib.parse.quote(name)}/json")
    except Exception:
        return []
    out = []
    for f in data.get("urls") or []:
        if not isinstance(f, dict) or f.get("yanked"):
            continue
        hx = str((f.get("digests") or {}).get("sha256") or "").lower()
        url = f.get("url")
        size = f.get("size")
        if len(hx) != 64 or any(c not in "0123456789abcdef" for c in hx) or not isinstance(url, str):
            continue
        if urllib.parse.urlsplit(url).hostname not in FILE_HOSTS or link_problem(url):
            continue
        out.append((hx, url, size if isinstance(size, int) and size >= 0 else None))
    return out


def pypi_records(what, limit=100_000, fetch=fetch_json, workers=8):
    names = package_names(what, fetch)
    n = 0
    with ThreadPoolExecutor(workers) as pool:
        for files in pool.map(lambda x: release_files(x, fetch), names):
            for hx, url, size in files:
                if n >= limit:
                    return
                n += 1
                yield f"sha256:{hx}", {"url": url, "size": size, "via": "pypi"}


class PyPI(ImportPlugin):
    name = "pypi"
    description = "files of Python packages on PyPI (the newest release of each)"
    what = "top:N for the N most downloaded packages, or package names separated by commas"

    def records(self, what, limit):
        return pypi_records(what, limit=limit)


PLUGINS = [PyPI]
