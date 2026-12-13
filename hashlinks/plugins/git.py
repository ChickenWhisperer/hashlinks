"""Files in git checkouts, linked to the copy the git host serves.

Only files identical to a commit that's already on the host get a link; local edits
and unpushed commits are left out."""

import os
import re
import shutil
import subprocess
import urllib.parse

from hashlinks import ScanPlugin

# Where a public git host serves one file of one commit, unchanged.
GIT_RAW = {
    "github.com": "https://raw.githubusercontent.com/{repo}/{commit}/{path}",
    "gitlab.com": "https://gitlab.com/{repo}/-/raw/{commit}/{path}",
    "codeberg.org": "https://codeberg.org/{repo}/raw/commit/{commit}/{path}",
    "bitbucket.org": "https://bitbucket.org/{repo}/raw/{commit}/{path}",
}


def parse_remote(url):
    """(host, "owner/repo") for a git remote on a host in GIT_RAW, else None."""
    url = url.strip()
    m = re.match(r"^(?:[\w.+-]+@)?([\w.-]+):(.+)$", url)
    if m and "://" not in url:  # scp-like: git@github.com:owner/repo.git
        host, path = m.group(1), m.group(2)
    else:
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("https", "http", "ssh", "git"):
            return None
        host, path = u.hostname or "", u.path
    path = path.strip("/").removesuffix(".git")
    parts = path.split("/")
    if host.lower() not in GIT_RAW or len(parts) < 2 or any(x in ("", ".", "..") for x in parts):
        return None
    return host.lower(), path


class Git(ScanPlugin):
    name = "git"
    description = (
        "files in git checkouts from GitHub, GitLab, Codeberg or Bitbucket that are unchanged since the "
        "upstream commit, linked to the host's raw copy"
    )

    def __init__(self):
        self.git = shutil.which("git")
        self.roots = {}  # folder -> repo root, or None
        self.repos = {}  # repo root -> {file path: url}

    def _run(self, root, *args):
        cmd = [self.git, "-c", "core.fsmonitor=false", "-c", "core.quotepath=off", "-C", root, *args]
        return subprocess.run(cmd, capture_output=True, timeout=120, check=True).stdout

    def _root(self, folder):
        seen = []
        while folder not in self.roots:
            seen.append(folder)
            if os.path.exists(os.path.join(folder, ".git")):
                self.roots[folder] = folder
                break
            parent = os.path.dirname(folder)
            if parent == folder:
                self.roots[folder] = None
                break
            folder = parent
        root = self.roots[folder]
        for f in seen:
            self.roots[f] = root
        return root

    def _load(self, root):
        out = {}
        try:
            parsed = parse_remote(self._run(root, "config", "--get", "remote.origin.url").decode())
            if not parsed:
                return out
            commit = None
            for ref in ("@{upstream}", "refs/remotes/origin/HEAD"):
                try:
                    commit = self._run(root, "rev-parse", "--verify", "-q", ref + "^{commit}").decode().strip()
                    break
                except subprocess.CalledProcessError:
                    continue
            if not commit:
                return out
            files = self._run(root, "ls-tree", "-r", "-z", "--name-only", commit).split(b"\0")
            changed = set(self._run(root, "diff", "--no-ext-diff", "--name-only", "-z", commit).split(b"\0"))
            template = GIT_RAW[parsed[0]]
            for f in files:
                if not f or f in changed:
                    continue
                rel = os.fsdecode(f)
                key = os.path.normcase(os.path.join(root, *rel.split("/")))
                out[key] = template.format(repo=parsed[1], commit=commit, path=urllib.parse.quote(rel))
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
            pass
        return out

    def urls_for(self, path):
        if not self.git:
            return []
        path = os.path.realpath(path)
        root = self._root(os.path.dirname(path))
        if root is None:
            return []
        if root not in self.repos:
            self.repos[root] = self._load(root)
        url = self.repos[root].get(os.path.normcase(path))
        return [url] if url else []


PLUGINS = [Git]
