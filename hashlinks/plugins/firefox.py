"""Firefox's download history, and that of browsers built on it."""

import glob
import json
import os

from hashlinks import DownloadHistoryPlugin, file_uri_to_path, read_sqlite_copy

# Relative to the home folder: Linux, Flatpak, Snap, macOS.
ROOTS = [
    ".mozilla/firefox",
    ".librewolf",
    ".floorp",
    ".waterfox",
    ".var/app/org.mozilla.firefox/.mozilla/firefox",
    ".var/app/io.gitlab.librewolf-community/.librewolf",
    "snap/firefox/common/.mozilla/firefox",
    "Library/Application Support/Firefox/Profiles",
    "Library/Application Support/librewolf/Profiles",
]

DOWNLOADS = """
    SELECT p.url, a.content,
           (SELECT m.content FROM moz_annos m JOIN moz_anno_attributes mn ON mn.id = m.anno_attribute_id
             WHERE m.place_id = p.id AND mn.name = 'downloads/metaData')
      FROM moz_annos a
      JOIN moz_anno_attributes n ON n.id = a.anno_attribute_id
      JOIN moz_places p ON p.id = a.place_id
     WHERE n.name = 'downloads/destinationFileURI'
"""


class Firefox(DownloadHistoryPlugin):
    name = "firefox"
    description = "Firefox's download history (also LibreWolf, Floorp, Waterfox), read from a copy"

    def history_files(self):
        roots = [os.path.join(self.home, r) for r in ROOTS]
        if os.name == "nt" and self.home == os.path.expanduser("~") and os.environ.get("APPDATA"):
            roots.append(os.path.join(os.environ["APPDATA"], "Mozilla", "Firefox", "Profiles"))
        for root in roots:
            yield from sorted(glob.glob(os.path.join(glob.escape(root), "*", "places.sqlite")))

    def read(self, history_file):
        for url, dest, meta in read_sqlite_copy(history_file, DOWNLOADS):
            size = None
            try:
                size = json.loads(meta).get("fileSize") if meta else None
            except (ValueError, AttributeError):
                pass
            path = file_uri_to_path(dest or "")
            if url and path:
                yield {"path": path, "size": size if isinstance(size, int) else None, "url": url}


PLUGINS = [Firefox]
