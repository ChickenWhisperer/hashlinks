"""Files in a Wikimedia Commons category, with the SHA-1 and size Commons publishes."""

import os
import time
import urllib.parse

from hashlinks import ImportPlugin, get_json, is_hex, link_problem


def commons_records(category, limit=1000):
    """Files in a Wikimedia Commons category, each with the SHA-1 and size Commons publishes."""
    base = os.environ.get("HASHLINKS_COMMONS_API", "https://commons.wikimedia.org/w/api.php")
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


PLUGINS = [Commons]
