"""The download history of Chrome, Chromium and browsers built on them."""

import glob
import os

from hashlinks import DownloadHistoryPlugin, read_sqlite_copy

# Relative to the home folder: Linux, Flatpak, Snap, macOS.
ROOTS = [
    ".config/google-chrome",
    ".config/chromium",
    ".config/BraveSoftware/Brave-Browser",
    ".config/microsoft-edge",
    ".config/vivaldi",
    ".var/app/com.google.Chrome/config/google-chrome",
    ".var/app/org.chromium.Chromium/config/chromium",
    ".var/app/com.brave.Browser/config/BraveSoftware/Brave-Browser",
    ".var/app/com.microsoft.Edge/config/microsoft-edge",
    "snap/chromium/common/chromium",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Chromium",
    "Library/Application Support/BraveSoftware/Brave-Browser",
    "Library/Application Support/Microsoft Edge",
]
WINDOWS = [("Google", "Chrome"), ("Chromium",), ("BraveSoftware", "Brave-Browser"), ("Microsoft", "Edge")]

# The last address in each download's redirect chain is the one that served the file.
DOWNLOADS = """
    SELECT d.target_path, d.total_bytes,
           (SELECT u.url FROM downloads_url_chains u WHERE u.id = d.id ORDER BY u.chain_index DESC LIMIT 1)
      FROM downloads d
"""


class Chromium(DownloadHistoryPlugin):
    name = "chromium"
    description = "the download history of Chrome, Chromium, Brave, Edge and Vivaldi, read from a copy"

    def history_files(self):
        roots = [os.path.join(self.home, r) for r in ROOTS]
        if os.name == "nt" and self.home == os.path.expanduser("~") and os.environ.get("LOCALAPPDATA"):
            roots += [os.path.join(os.environ["LOCALAPPDATA"], *sub, "User Data") for sub in WINDOWS]
        for root in roots:
            yield from sorted(glob.glob(os.path.join(glob.escape(root), "*", "History")))

    def read(self, history_file):
        for path, size, url in read_sqlite_copy(history_file, DOWNLOADS):
            if url and path:
                yield {"path": path, "size": size if isinstance(size, int) and size > 0 else None, "url": url}


PLUGINS = [Chromium]
