"""Files the Wayback Machine captured, from its own index, which gives each capture's SHA-1."""

import base64
import os
import urllib.parse

from hashlinks import ImportPlugin, get_json, link_problem


def wayback_digest_to_hex(d):
    """The Wayback Machine and Common Crawl give SHA-1 in base32."""
    try:
        raw = base64.b32decode(d.strip().upper())
    except Exception:
        return None
    return raw.hex() if len(raw) == 20 else None


def wayback_records(url_prefix, limit=1000):
    """Captures of a site or folder from the Wayback Machine's index, each with its own SHA-1.

    Yields ("sha1:hex", link) where link opens the archived copy exactly as captured.
    """
    base = os.environ.get("HASHLINKS_WAYBACK_CDX", "https://web.archive.org/cdx/search/cdx")
    q = urllib.parse.urlencode(
        {
            "url": url_prefix,
            "matchType": "prefix",
            "output": "json",
            "fl": "timestamp,original,digest,mimetype",
            "filter": "statuscode:200",
            "collapse": "digest",
            "limit": str(limit),
        }
    )
    rows = get_json(f"{base}?{q}")
    if not rows:
        return
    header = rows[0]
    for row in rows[1:]:
        r = dict(zip(header, row, strict=False))
        hx = wayback_digest_to_hex(r.get("digest", ""))
        if not hx or (r.get("mimetype") or "").startswith("text/html"):
            continue  # web pages change too often to be useful here; files are the point
        link = f"https://web.archive.org/web/{r['timestamp']}id_/{r['original']}"
        if not link_problem(link):
            yield f"sha1:{hx}", {"url": link, "via": "wayback"}


class Wayback(ImportPlugin):
    name = "wayback"
    description = "everything the Wayback Machine captured under a site or folder, linked to the archived copy"
    what = "a site or folder address"

    def records(self, what, limit):
        return wayback_records(what, limit=limit)


PLUGINS = [Wayback]
