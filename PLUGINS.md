# Writing a plugin

A plugin finds links for files. It's a Python class, and there are four kinds:

| Kind | Used by | Asked | Returns |
|------|---------|-------|---------|
| `ScanPlugin` | `scan` | a file on this computer | addresses it may have come from |
| `LookupPlugin` | `lookup`, `safe` | a file's hashes | addresses where a service has it |
| `NamePlugin` | `lookup --by-name` | a file's name (after the person types y) | addresses that may serve it, or pages that may link to it |
| `ImportPlugin` | `import NAME WHAT` | what to import | hashes and addresses from a public index |

A `NamePlugin` gives `sites()`, the separate sites it asks (each is asked at
most once every 10 seconds), and `search(site, name, size, hashes)`. Send
only the name: the hashes are there for checking on this computer. Every
address it returns is downloaded and compared before anything is shared.
`recipients()` names everyone who receives the names, one line each, for the
warning shown before anything is sent; if the plugin passes names on to
other services, name those too. `note(site)` can say why the last search
on a site gave nothing, and `unrelated(site)` can list results it left out
as being about something else, for `--verbose`, and `gap(site)` can ask for
more than 10 seconds between two searches on a site, and
`query_urls(site)` can give the address the last search used, for
`--verbose` (never with a key in it). A plugin whose searches
cost something sets `last_resort = True`, so it's only asked once the free
ones found nothing, and can set `pages` to read more result pages than five. `hashlinks/plugins/names.py`
has two examples.

The plugins that come with hashlinks are in `hashlinks/plugins/` and make
good examples. `hashlinks plugins` lists every plugin it found and which are
on.

## A scan plugin

Save this as `~/.config/hashlinks/plugins/url_files.py`:

```python
from hashlinks import ScanPlugin


class UrlFiles(ScanPlugin):
    name = "url-files"
    description = "an address written in FILE.url next to the file"

    def urls_for(self, path):
        try:
            with open(path + ".url") as f:
                return [f.read().strip()]
        except OSError:
            return []


PLUGINS = [UrlFiles]
```

Now `hashlinks scan FOLDER` uses it, and `--skip url-files` turns it off.

For a program that keeps a list of its downloads, like a browser, subclass
`DownloadHistoryPlugin` instead. Give it `history_files()`, the files to
read, and `read(file)`, which yields `{"path": ..., "size": ..., "url": ...}`
for each download. It reads them once and matches moved files by name and
size. `read_sqlite_copy(path, query)` reads an SQLite file that the program
may have open. `hashlinks/plugins/firefox.py` is a short example.

## A lookup plugin

```python
from hashlinks import LookupPlugin, get_json


class MyMirror(LookupPlugin):
    name = "my-mirror"
    description = "asks my-mirror.example whether it has each file (sends the SHA-256)"

    def urls_for_hashes(self, hashes, size):
        data = get_json(f"https://my-mirror.example/api/{hashes['sha256']}")
        return [data["download"]] if data.get("download") else []


PLUGINS = [MyMirror]
```

`hashes` has `sha256` and `sha1` when hashlinks has the file, but only the
one that was typed when someone looks up a bare hash, so check which is
there. `size` is in bytes, or `None`.

Lookup plugins are off unless someone passes `--use NAME`, because they
tell an outside service the hashes of the user's files. Say what's sent in
the description. `hashlinks/plugins/software_heritage.py` is an example
that also stops politely at a rate limit.

## An import plugin

```python
from hashlinks import ImportPlugin


class MyArchive(ImportPlugin):
    name = "my-archive"
    description = "every file in a collection on my-archive.example"
    what = "a collection name"

    def records(self, what, limit):
        for item in fetch_collection(what)[:limit]:
            yield "sha1:" + item["sha1"], {"url": item["url"], "size": item["size"]}


PLUGINS = [MyArchive]
```

Then `hashlinks import my-archive NAME` announces them. Use a hash the
index itself publishes; don't download files to hash them.

## Rules every plugin gets for free

- Every address goes through the same checks as one typed by hand:
  addresses with a user name, password, access code or private host are
  refused.
- Nothing counts as a copy until it's downloaded and its hash matches.
  A wrong guess costs a download, nothing more.
- A plugin that raises an error is reported once and left out of the rest
  of the run.
- `summary()` can return one line that's printed when the command finishes,
  like how many downloads it read.

## Sharing a plugin

A plugin file only needs to be copied into someone's plugin folder:
`~/.config/hashlinks/plugins/` (or `%APPDATA%\hashlinks\plugins` on
Windows, or `$HASHLINKS_PLUGIN_DIR`). Every `.py` file there is loaded, so
only put files there that you trust, the same as any program you run.

To publish one on PyPI, list the module (or a class) under the
`hashlinks.plugins` entry point group:

```toml
[project.entry-points."hashlinks.plugins"]
my-mirror = "hashlinks_my_mirror"
```

Names are lower-case letters, digits and dashes. If two plugins share a
name, the first one found wins: built-in, then installed packages, then the
plugin folder.
