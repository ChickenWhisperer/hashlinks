"""Software Heritage, the archive of public source code, looked up by hash."""

import os
import urllib.error

from hashlinks import LookupPlugin, get_json


def api_base():
    return os.environ.get("HASHLINKS_SWH_API", "https://archive.softwareheritage.org/api/1").rstrip("/")


class SoftwareHeritage(LookupPlugin):
    name = "software-heritage"
    description = (
        "asks Software Heritage, the archive of public source code, whether it has each file "
        "(sends it the file's SHA-256)"
    )

    def __init__(self):
        self.asked = self.found = 0
        self.stopped = None

    def urls_for_hashes(self, hashes, size):
        if self.stopped:
            return []
        kind = "sha256" if "sha256" in hashes else "sha1"
        if kind not in hashes:
            return []
        self.asked += 1
        try:
            data = get_json(f"{api_base()}/content/{kind}:{hashes[kind]}/", timeout=30)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []
            if e.code == 429:
                self.stopped = "its limit on anonymous requests was reached, so the rest weren't asked"
            else:
                self.stopped = f"it answered {e.code}, so the rest weren't asked"
            return []
        except (OSError, ValueError) as e:
            self.stopped = f"it couldn't be reached ({e}), so the rest weren't asked"
            return []
        url = data.get("data_url") if isinstance(data, dict) else None
        if isinstance(url, str) and url.startswith("https://"):
            self.found += 1
            return [url]
        return []

    def summary(self):
        if not self.asked:
            return None
        line = f"{self.name}: has {self.found} of {self.asked} file(s) asked about"
        return line + (f"; {self.stopped}" if self.stopped else "")


PLUGINS = [SoftwareHeritage]
