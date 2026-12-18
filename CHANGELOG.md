# Changelog

## Unreleased

- The seed timer runs every day instead of every two weeks, so new releases
  and packages reach the network within a day. Reinstall it on a node with
  `cp ~/hashlinks/contrib/hashlinks-seed.timer ~/.config/systemd/user/ &&
  systemctl --user daemon-reload && systemctl --user restart hashlinks-seed.timer`.
- A node's seed run now fetches the newest `contrib/seeds.txt` first (a
  `git pull` of `~/hashlinks`), so sources added to the list reach it
  without anyone logging in. Reinstall the service on a node with
  `git -C ~/hashlinks pull && cp ~/hashlinks/contrib/hashlinks-seed.service
  ~/.config/systemd/user/ && systemctl --user daemon-reload`.

## 0.5.1 (2026-12-15)

- Links found by name keep the web page they were found on (`page`), and
  nodes share it with the link. `lookup` shows it under the link as
  `found on PAGE`.
- `lookup --json FILE` writes what was found as JSON lines, one per file,
  for other programs such as a file sorter.
- `import` skips files this computer shared in the last 15 days (a running
  node shares them again when they're due), so the daily seed gets to new
  sources instead of spending hours re-announcing old ones. `--again`
  announces everything. Files no node took are retried by the node soon,
  instead of waiting 15 days.
- `import` keeps trying to join for up to 5 minutes when no node answers,
  so a seed that starts while a node restarts no longer skips sources.
- The README's progress graph carries the folder's last count on to the
  latest measurement, and GitHub no longer shows an old copy of it.

## 0.5.0 (2026-12-15)

- `--search-known` searches by name for files that already have links too,
  to test that a search site still finds things after many searches.
- `--include NAME` searches for a name `--by-name` would leave out (a long
  number, a personal-looking name, or one that looks like your own work).
- When a web search finds an Internet Archive item page (archive.org/details/
  or /download/), the item's file list is compared with your file by SHA-1,
  so a manual stored as `2716598.pdf` is found from a page that names it by
  title. A name that's only a number is also looked for in the Archive's
  manual collections (manuallib, manualzilla).
- A big archive whose files were shared at the same address in the last 15
  days isn't shared again on every lookup (KiCad-Spice-Library's 2,083 files
  took minutes).
- Settings files with lines like `M27=...` are no longer taken for G-code.
- Ctrl-C stops a lookup at once, without a traceback.

- `archive-search`: a file the Archive holds under another name (a match by
  SHA-1, like `Tool v2.zip` for your `Tool (1).zip`) was taken for a web
  page and lost before it was checked. It's now checked and shared.

- `--by-name` skips files that look like your own work, so searches (and
  Brave's monthly allowance) go to files that can be found: G-code sliced
  for a printer, 3MF files exported from a CAD program or saved with a
  sliced print job, and names with a slicer's print time, a CAD export
  ending like `-Body`, or a common word like `BASE`. It reads the files on
  this computer, with the `file` command when it's there. The list before
  the y shows what was skipped and why; `--search-all` searches them too.

- New import plugins for app catalogues that publish each installer's
  SHA-256: `winget` (Windows; newest version of each app), `scoop` (a Scoop
  bucket), `homebrew-cask` (macOS), `fdroid` (an F-Droid repository) and
  `arduino` (an Arduino board or library index). `contrib/seeds.txt` adds
  them, plus Kali, Proxmox and more OpenWrt checksum lists, more Debian and
  Ubuntu indexes, Chrome, VS Code and Docker's apt repositories, and the
  5,000 most downloaded PyPI packages instead of 2,000.

- Nodes keep what they hold in an SQLite file (`held.sqlite`) instead of in
  memory, so a 1 GB server can hold millions of records instead of running
  out of memory near half a million; a node now accepts up to 20 million
  hashes. On its first start after the update a node moves `held.json` into
  the database (this takes a minute) and renames it `held.json.imported`.
  Nothing is lost on a crash, and `hashlinks held` reads the database while
  the node runs.
- A node no longer re-announces every imported link each day. Imported
  links are announced when imported and then again only if they haven't been
  for 15 days (the seed timer re-imports its lists every 14), and a node
  reads its own links a few thousand at a time instead of all at once, so
  millions of imported links fit in a small server's memory.

- Files inside archives: when `lookup` finds where a `.zip` or `.tar`
  archive can be downloaded, it hashes the files in your copy and shares
  where each can be had, inside that archive. Files you unpacked from it are
  then found too, in the same lookup and by everyone after. `check`,
  `restore` and nodes' link checks download the archive and read the file
  out of it. Nodes older than this release can't check such links and may
  drop them, so update nodes first.
- `searxng`: engines that show another engine's results (Startpage shows
  Google's; Yahoo and DuckDuckGo show Bing's) share that engine's turn and
  take turns among themselves, so each site gets fewer searches and the
  engine behind them no more.
- The Nix package comes with SearXNG. When `HASHLINKS_SEARXNG` isn't set,
  `--use searxng` starts one on this computer at the first search (after
  you've typed y), listening only to this computer, with its add-ons off so
  it fetches nothing else, and stops it at the end.
- `--by-name` no longer stops when a result page breaks off midway; that
  page is skipped.
- `--by-name` says when a search engine refused a search and why, and stops
  asking an engine that refused three in a row for the rest of the run.
- The `--by-name` warning lists everyone who receives the names, including
  the search engines your SearXNG passes them on to. Name search plugins
  give that list with `recipients()`.
- `--by-name` finds more: links that name the file in their query or show
  it as their text count, GitHub release pages' file lists are read, and a
  name like `Flash-CHIP-master.zip` is tried as that GitHub repository's zip.
  A copy of a file found under another name counts as found.
- `--by-name` says how many result pages opened, and `--verbose` lists each
  search's results, which pages opened and why each link didn't match.
- `searxng` respects robots.txt: before the first search it reads each
  engine's robots.txt and leaves out any that asks programs to stay off its
  search page. Google and Bing do; DuckDuckGo's script-free version doesn't,
  so it's the only default engine now, asked at most once every 30 seconds.
- New `brave-api` name search plugin: Brave's search API, which is made for
  programs, with your own key (`HASHLINKS_BRAVE_KEY` or
  `HASHLINKS_BRAVE_KEY_FILE`). The key goes only to Brave and is never
  printed or shared. Each search counts against the key's monthly allowance, so
  Brave is only asked once the free searches found nothing, every
  result is read, results are kept for 30 days so a name isn't searched
  twice, and the end of the run says how many searches the key has left.
  The key file can be the JSON Brave's dashboard gives; its expiry date is
  shown before any search, and an expired key stops the run early.
- Name search plugins that cost something can set `last_resort` (asked only
  when the free ones found nothing) and `pages` (how many result pages to
  read). Name search plugins' summaries are printed at the end of the run.
- Name search plugins can ask for a longer wait between searches with
  `gap(site)`.
- `--verbose` shows the address each name search used, and the same search
  on the site's own page to try in a browser (`query_urls(site)` for
  plugins). Brave's never shows the key.
- `brave-api` searches for the name without quotes, so pages that mention
  the file only in pieces or in a link are found too. Searches kept from
  before this change are asked again once.
- `brave-api` reads how many searches the key has left from the window
  Brave labels as the longest, and no longer says a key that still works has
  0 left.
- A search result that's a code host's page for one file (a GitHub, GitLab
  or Codeberg "blob" page) is tried, and shared, as the address that
  downloads the file. A different copy of an `.html` file is reported as
  differing, not as a web page.
- `searxng` and `brave-api` open every result again: the check that left
  out results which didn't seem to mention the file was skipping real
  download pages. Brave searches kept from earlier runs have their skipped
  results read too, without searching again.
- `archive-search` also finds items that mention all of the name's telling
  words, not only the exact name, since the Archive's search doesn't read
  the names of files inside items. Files are still only kept when their
  SHA-1 matches.
- The README has a graph of how many links one node holds and how much of
  one example Downloads folder has known links, on two axes with time to
  scale, and a theoretical maximum line that leaves out the folder's files
  that were never on the web. `tools/progress.py` adds a measurement (counts
  only) to `docs/progress.csv` and redraws `docs/progress.svg`.
- `--by-name` reads result pages from different sites at the same time, up
  to four at once, so searches that give many pages finish sooner. Pages on
  one site are still read one after another.
- `brave-api` reads the key from `~/.config/hashlinks/brave-key.json`
  when no setting names one, so a new terminal needs nothing set.
- `archive-search` says why it found nothing: no items mention the name,
  the items it found don't hold your file, or the Archive turned the search
  away (a block page, HTTP 403, 429 or 503), in which case it's left out
  for the rest of the run.
- `searxng`: an engine that's blocking this computer or wants fewer searches
  is left out at once, since SearXNG won't ask it again for a while anyway,
  and refusals are explained in plain words.
- `--by-name` searches for archives first and skips files found inside
  them, so fewer names are sent.

- `held`: on a node, counts the files and links it holds and which sites
  they point at; `--list` prints them all.
- Big imports and the daily re-share no longer lose links. A node takes 200
  stores a minute from one computer and quietly turned the rest away, so
  seeding 4,000 files left about 450. Senders now keep under that pace, wait
  and retry when a node says it's busy, and `import` says how many files no
  node took.
- Nodes now take 1,000 stores a minute from one sender and tell senders
  their limit, so imports go about five times faster. Older nodes still get
  the slower pace.
- `lookup --by-name`: searches for files nothing else found by their names,
  through your own SearXNG (`searxng`) or the Internet Archive's search
  (`archive-search`). It lists every name and waits for you to type y,
  leaves out names that look personal, asks each site at most once every
  10 seconds while taking turns between sites, and shares only results
  that match your copy byte for byte. Name search plugins are a new kind,
  `NamePlugin`.
- Big imports lost most of their files once a node was slow to answer: one
  timed-out request dropped that node, and after both were dropped every
  remaining file failed in seconds (the first seed shared about 60,000 of
  250,000). Now a node is only dropped after 3 failures in a row, a sender
  that has lost every node joins again, a node saves what it holds without
  pausing its answers, and an import that still can't reach anyone stops
  and says so instead of running through the rest.
- The seed list now takes FreeBSD 15.1 and 14.4; 14.3 had moved off the
  download site.
- New import plugins: `packages` reads a Debian or Ubuntu `Packages.xz`
  index (every `.deb` and its hash) and `pypi` reads PyPI's published
  hashes for the most downloaded Python packages. The seed list now has
  about 250,000 files, including Node.js, Linux Mint and FreeBSD releases.
- `import github OWNER/NAME`: files attached to a project's GitHub
  releases, by the SHA-256 GitHub publishes. The seed list has 27 projects.
- Torrents as a source: `lookup --torrents` finds torrents that hold your
  file, made by anyone, by hashing its first piece, then confirms every
  piece against your copy. `import torrents URL` shares the files inside a
  published `.torrent`, and `import checksums` adds the magnet link of a
  disk image's `.torrent` when one is published beside it.
- A node no longer copies a hash to other nodes when it arrived in the last
  12 hours, since whoever sent it is copying it too.
- `lookup` now shares the links its lookup plugins find, so the next lookup
  gets them from the network instead of asking that service again.
  `--no-share` turns it off.
- `lookup` on more than one file shows a counter while it works.
- New lookup plugin `wikimedia`: asks Wikimedia Commons for each file by
  its SHA-1, one request a second, and waits when Commons asks it to slow
  down.
- Requests now say where hashlinks comes from (its GitHub page), which some
  sites, Wikimedia's among them, want before they answer at full speed.

## 0.4.0 (2026-12-14)

- `torrent FILE`: makes the file's standard torrent, built by fixed rules
  (TORRENTS.md) so that everyone with the same file makes the same
  torrent and joins one swarm. Prints the magnet link, and with
  `--announce` shares it for the file's hash. `--seed-dir` links the file
  into a folder under the torrent's name for seeding. Links you confirmed
  go in as web seeds.
- `lookup` marks magnet links that are the standard torrent of your copy.
- `--seeders` on `lookup` and `torrent` asks BitTorrent's DHT how many
  peers each torrent has now, and estimates how many are seeding (BEP 33),
  without connecting to them or announcing you.
- `restore` lists magnet links when no web link works.
- Smaller downloads: checking a link stops at the first byte that differs
  from your copy, and a link you once confirmed in full is rechecked by
  comparing four 64 KB pieces with your copy, while the site says it's the
  same version (ETag or Last-Modified, and size). Files under 4 MB, sites
  without those, and `--full-check` still download whole files.
- A second public node, at 129.146.240.142.

## 0.3.0 (2026-12-13)

- Links now last 30 days after they were last announced, up from one day.
  Nodes that check links still drop the ones that stop matching sooner.
- A node remembers what it holds across restarts (`held.json`).
- `free` hands the links of the files it deleted to your node, which keeps
  announcing them every day and checks once a week that each one is still
  there. If one stops working, the node says so, and `restore --list`
  counts it.
- `import checksums ADDRESS` reads a `SHA256SUMS`-style list that a project
  publishes beside its downloads and announces each file in it.
  `contrib/seeds.txt`, `contrib/seed.sh` and a systemd timer seed a node
  with Linux install images and other well-known files.

## 0.2.0 (2026-12-13)

- `free FOLDER`: deletes the files `safe` calls safe to delete, after
  asking, and leaves a small `NAME.hashlinks` note in place of each.
  It only deletes files it downloaded and matched itself within the last
  week, on at least two separate sites.
- `restore`: downloads freed files back to where they were, checks they're
  identical, and puts back their old date. If the saved links stopped
  working, it asks the network for newer ones. `--list` shows what's freed.
- Hidden files (names starting with a dot) and `__pycache__` folders are
  never hashed or looked up. Hidden folders already weren't.
- `lookup` takes folders.
- `scan` lists ten files unless asked for `--all`, and `scan --announce`
  checks four links at a time, shows a counter, and ends with a short
  summary, including files no node took.
- Clearer `--help` with where to start; `add` explains what to do with a
  folder or a missing link; "Some copies, but fewer than that" is now
  "On fewer than 2 sites (keep these)".

## 0.1.1 (2026-12-13)

- `safe` now also uses what this computer remembers: browser download
  history and git checkouts. Those links are checked by downloading, like
  any other, and are never shared by `safe`; it says how to share them.
- `safe` starts with a one-line count, keeps the "no known copy" list to
  ten files (`--all` lists them all), and ends with what to do next.
- A link the site won't send to hashlinks (HTTP 401, 403 or 429) is kept
  as unchecked instead of being dropped, with a note saying why.
- A link that leads to a web page instead of the file now says so.

## 0.1.0 (2026-12-13)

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
