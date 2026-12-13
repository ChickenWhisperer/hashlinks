# Changelog

## 0.1.0 (unreleased)

First public version.

- A shared hash table (Kademlia over TCP) of where files can be downloaded,
  keyed by SHA-256, with SHA-1 for records imported from archive indexes.
- `safe`: sorts a folder by which files have confirmed copies on other
  sites. Copies are confirmed by downloading them; nothing is deleted.
- `lookup`, `add`, `scan`, `import` and `plugins`.
- `contrib/oracle/retry-free-server.sh` keeps asking Oracle Cloud for an
  Always Free server until one is free, for running a node.
- `hashlinks.pyz`, attached to each release: one file that runs with
  Python 3.10+, nothing to install. `tools/build_pyz.py` builds it.
- Running `hashlinks` with no command shows the help and where to start.
- Plugins that find links: scan plugins (`system-tags`, `firefox`,
  `chromium`, `git`), lookup plugins (`software-heritage`, off by default)
  and import plugins (`wayback`, `commons`). Others can be added as a file
  in the plugin folder or as an installed package.
- Joins through `hashlinks/nodes.txt` when it knows no nodes yet, so
  `--bootstrap` is only needed to pick a node yourself.
- `node`: serves others, re-announces your links, checks whether it can be
  reached, and can confirm links in the background within a daily limit.
- `--tor` for lookups and announcements; downloads never go through Tor.
- Links carrying user names, passwords, access codes or private addresses
  are refused.
