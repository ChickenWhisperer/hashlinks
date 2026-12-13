# hashlinks

Find out which of your files you can safely delete, because exact copies
are already stored somewhere else.

hashlinks is a shared hash table of where files can be downloaded. Each
record says "the file with this hash is at these links": web addresses,
`.onion` addresses, magnet links, IPFS or ed2k. Point it at a folder and it
tells you which files have confirmed copies on two or more sites, which
have fewer, and which exist nowhere else. Add the links you know, and
everyone else learns them too.

No one runs a server and no one hosts a list. Every copy of hashlinks joins
one network (Kademlia, the method BitTorrent uses to find peers without a
tracker). Each record lives on the 20 nodes whose ids are closest to the
file's hash. Records fade a day after they were last announced, so dead
links drop out unless someone keeps confirming them.

The network only suggests where to look. Before hashlinks calls a file safe
to delete, your own computer downloads the copies and checks that they are
byte-for-byte identical. hashlinks never deletes anything itself.

A small Python package, standard library only, Python 3.10 or newer.
Plugins find links, and anyone can add their own (see PLUGINS.md).

## Install

    pip install hashlinks    # once it's on PyPI
    pip install .            # from a copy of this repository
    python3 -m hashlinks --help   # from a copy of this repository, nothing to install
    nix-shell                     # on Nix: a shell with `hashlinks`, pytest and ruff

## Commands

    hashlinks safe FOLDER            # which files have confirmed copies elsewhere
    hashlinks lookup FILE_OR_HASH    # every known link for a file
    hashlinks add FILE URL [URL ...] # check links for a file and announce them
    hashlinks scan FOLDER --announce # announce where your downloads came from
    hashlinks import wayback example.com/files/
    hashlinks import commons "Category name"
    hashlinks node                   # serve others and keep your links alive
    hashlinks plugins                # the plugins that find links, and which are on

hashlinks joins the network through the nodes listed in
`hashlinks/nodes.txt` (the copy that came with it, then the newest one on
GitHub, which isn't fetched when you use `--tor`). `--bootstrap HOST:PORT`
joins through a node you name instead. Nodes it meets are remembered.

### safe

Sorts a folder into:

- **Safe to delete:** exact copies confirmed on at least `--min-sites`
  separate sites (default 2).
- **Some copies, but fewer than that:** includes files whose only links
  can't be downloaded to check, like `.onion` or magnet links.
- **No known copy anywhere:** keep these.

Archives (the Wayback Machine, Wikimedia Commons, Software Heritage) are
checked first. Your checks are remembered for `--recheck-days` (default 30),
so a second run downloads nothing. `--max-download` caps the total download
(default 5G). `--trust-others` also counts copies other people checked, for
files you can't download yourself; it's off by default because anyone can
claim a link was checked.

### lookup

Looks a file up by SHA-256 and SHA-1, so it finds both links people added
and links imported from archive indexes (which publish SHA-1). Takes files
or hashes (`sha256:...`, `sha1:...`, or bare hex). `--check` downloads each
link now and confirms it.

`lookup` and `safe` can also ask outside services by hash, through lookup
plugins. These are off unless you name them with `--use`, because they tell
that service the hashes of your files. The one that comes with hashlinks:

- `software-heritage`: Software Heritage, the archive of public source
  code. Its anonymous limit is about 120 requests an hour.

    hashlinks safe ~/src --use software-heritage

### add and scan

`add` downloads each http(s) link, checks it's an exact copy, and announces
the ones that match. Links that can't be checked by downloading (`.onion`,
magnet, ipfs, ed2k) are announced but marked unchecked.

`scan` lists files that remember where they were downloaded from, using
these plugins (all on; turn one off with `--skip NAME`):

- `system-tags`: the address saved on the file itself (Linux
  `user.xdg.origin.url`, set by Chrome-based browsers and `wget`/`curl
  --xattr`; macOS "Where from"; Windows Mark of the Web).
- `firefox`: Firefox's download history, and LibreWolf's, Floorp's and
  Waterfox's.
- `chromium`: the download history of Chrome, Chromium, Brave, Edge and
  Vivaldi.
- `git`: files in git checkouts from GitHub, GitLab, Codeberg or
  Bitbucket that are unchanged since the upstream commit get the host's raw
  address. Local edits and unpushed commits are left out.

A moved download is still found if its name and size are the same.
Everything is read on your computer, and history databases from a temporary
copy. Nothing is sent anywhere unless you add `--announce`, which downloads
each address and announces only the ones that still match.

### import

Announces files straight from a public archive's own index, without
downloading them. Each source is an import plugin:

- `wayback ADDRESS`: everything the Wayback Machine captured under a site
  or folder, linked to the archived copy. Web pages are skipped, because
  they change too often; files are the point.
- `commons CATEGORY`: files in a Wikimedia Commons category.

`--limit` (default 1000) caps how many, and `--dry-run` shows what would be
announced. Imported links count as unchecked until someone confirms them.

### node

Serves other people's lookups, holds records for them, and re-announces
your own links every 12 hours (rechecking each one weekly first). It needs a
port others can reach: forward TCP 4747 on your router. On start it asks
other nodes to connect back; if none can, it only asks and doesn't serve.

`--check-budget 1G` lets the node download up to that much a day to confirm
links it holds for others. Links that clearly stopped serving the file are
dropped. Off by default.

To keep a node running, `contrib/hashlinks.service` is a systemd user
service; the install steps are at the top of the file. RUNNING-A-NODE.md shows how to run
one others can join, on a free cloud server.

## Tor

`--tor` (default 127.0.0.1:9050) sends lookups and announcements through
Tor. Only those small messages ever go through Tor: every message is capped
at 64 KB, and a Tor user never serves others. Downloading a link to check it
always goes direct, never through Tor, and `.onion` links are never
downloaded at all.

## What others learn

- The nodes closest to a hash see that someone looked it up or announced a
  link for it, and from which address. `--tor` hides the address.
- Websites you check links on see that you downloaded the file, like any
  download.
- Links themselves are public; that's the point. Links that carry a user
  name, a password, an access code (token, signature and the like) or a
  private address are refused, so private share links don't leak.
- A lookup plugin you turn on with `--use` sends your files' hashes to the
  service it asks, and nothing else.
- File contents never cross the network.

## Limits

- The network is new and small, so most files have no known links yet.
  It gets more useful as more people announce what they know.
- Someone running many fake nodes could hide or flood a hash. Confirming
  copies yourself (the default in `safe`) means a fake link costs you a
  wasted download, not a lost file.
- A node behind a router with no forwarded port can ask but not serve.
- "Site" means a host name's last two parts (`example.com`), or three
  under common shared endings like `co.uk` or `github.io`. It isn't the
  full Public Suffix List, so a few unusual endings will group separate
  owners together.

## Plugins

Plugins find links. There are three kinds: scan plugins say where a file on
your computer came from, lookup plugins ask a service by hash, and import
plugins read a public index. A plugin is a short Python class; drop the file
in `~/.config/hashlinks/plugins/`, or publish it as a package. PLUGINS.md
shows how.

Every link a plugin gives goes through the same checks as one you type: no
passwords, access codes or private addresses, and nothing counts as a copy
until it's downloaded and matches.

## Contributing

See CONTRIBUTING.md. Security problems: see SECURITY.md.

## License

MIT.
