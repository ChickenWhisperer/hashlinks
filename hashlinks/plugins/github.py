"""Files attached to a project's GitHub releases.

GitHub publishes a SHA-256 ("digest") for every file attached to a release, so importing a project
puts its downloads (apps, firmware, installers) on the network without downloading them. Files that
GitHub hasn't hashed are skipped. GitHub lets a computer ask 60 times an hour without signing in;
set GITHUB_TOKEN to a token (no permissions needed) to ask more."""

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from hashlinks import USER_AGENT, ImportPlugin, link_problem

API = "https://api.github.com"
MAX_JSON = 16 << 20
MAX_PAGES = 1  # the 100 newest releases, one request per project, so a seed run stays under 60 an hour
REPO = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")
FILE_HOSTS = {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}


def fetch_json(url, timeout=60):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(MAX_JSON + 1)
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            raise ValueError("GitHub says to slow down; wait an hour, or set GITHUB_TOKEN") from e
        if e.code == 404:
            raise ValueError("GitHub has no such project") from e
        raise
    if len(data) > MAX_JSON:
        raise ValueError("GitHub's answer was too big")
    return json.loads(data)


def parse_repos(what):
    """'owner/repo', or several separated by commas; a github.com address works too."""
    out = []
    for part in what.split(","):
        part = part.strip().removeprefix("https://").removeprefix("github.com/").strip("/")
        if part.endswith(".git"):
            part = part[:-4]
        if not REPO.match(part):
            raise ValueError(f"not a GitHub project: {part or what} (give owner/name)")
        out.append(part)
    return out


def release_records(repo, limit, fetch=fetch_json):
    """("sha256:hex", link) for the hashed files of a project's newest releases."""
    n = 0
    for page in range(1, MAX_PAGES + 1):
        releases = fetch(f"{API}/repos/{repo}/releases?per_page=100&page={page}")
        if not isinstance(releases, list) or not releases:
            return
        for rel in releases:
            if not isinstance(rel, dict) or rel.get("draft"):
                continue
            for asset in rel.get("assets") or []:
                if n >= limit:
                    return
                if not isinstance(asset, dict):
                    continue
                digest, url, size = asset.get("digest"), asset.get("browser_download_url"), asset.get("size")
                if not isinstance(digest, str) or not digest.lower().startswith("sha256:"):
                    continue
                hx = digest[7:].lower()
                if len(hx) != 64 or any(c not in "0123456789abcdef" for c in hx) or not isinstance(url, str):
                    continue
                if urllib.parse.urlsplit(url).hostname not in FILE_HOSTS or link_problem(url):
                    continue
                n += 1
                yield f"sha256:{hx}", {"url": url, "size": size if isinstance(size, int) else None, "via": "github"}
        if len(releases) < 100:
            return


def github_records(what, limit=100_000, fetch=fetch_json):
    n = 0
    for repo in parse_repos(what):
        for rec in release_records(repo, limit - n, fetch):
            n += 1
            yield rec
        if n >= limit:
            return


class GitHub(ImportPlugin):
    name = "github"
    description = "files attached to a project's GitHub releases, by the SHA-256 GitHub publishes"
    what = "owner/name of a GitHub project, or several separated by commas"

    def records(self, what, limit):
        return github_records(what, limit=limit)


PLUGINS = [GitHub]
