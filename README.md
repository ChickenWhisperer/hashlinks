# hashlinks

Your computer is full of files you downloaded at some point. Some of them
you could download again any time. Some might be the last copy anywhere.
hashlinks tells you which is which, so you know what you can delete and
what you should keep.

It compares your files against a shared list of where files can be
downloaded. When an exact copy of a file is still online on at least two
separate sites, it's safe to delete. When nobody knows of a copy, keep it.
`safe` only tells you. `free` deletes those files when you say so, leaving
a small note in place of each, and `restore` downloads them back when you
need them.

## Try it

You need Python 3.10 or newer and pipx, which installs Python programs
without touching the rest of your system:

| On | Get pipx with |
|---|---|
| macOS | `brew install pipx` |
| Ubuntu, Debian, Mint | `sudo apt install pipx` |
| Fedora | `sudo dnf install pipx` |
| Arch | `sudo pacman -S python-pipx` |
| Windows | `py -m pip install --user pipx` |
| NixOS | `nix-shell -p pipx` |

Then:

    pipx ensurepath          # once, then open a new terminal
    pipx install hashlinks
    hashlinks safe ~/Downloads

On Windows, use `py -m pipx ensurepath`, and `hashlinks safe $HOME\Downloads`
in PowerShell.

With Nix flakes there's nothing to install:
`nix run github:ChickenWhisperer/hashlinks -- safe ~/Downloads`.

No pipx? Download `hashlinks.pyz` from the
[latest release](https://github.com/ChickenWhisperer/hashlinks/releases/latest)
and run it with Python: `python3 hashlinks.pyz safe ~/Downloads`.

It sorts the folder into three groups:

    Checking 214 file(s) in /home/sam/Downloads
    3 safe to delete, 5 with some copies, 206 with no known copy

    Safe to delete (exact copies on 2+ sites): 3 file(s), 4.1 GB
      /home/sam/Downloads/debian-12.8.0-amd64-netinst.iso  (confirmed on debian.org, kernel.org)
      ...

    On fewer than 2 sites (keep these): 5 file(s), 210 MB
      /home/sam/Downloads/manual.pdf  (confirmed on example.com)
      ...

    No known copy anywhere (keep these): 206 file(s), 9.8 GB
      ...
      ...and 196 more (add --all to list every file)

    Downloaded 4.3 GB to confirm copies. Nothing was deleted.

### Free up the space, and get it back

    hashlinks free ~/Downloads

checks the folder the same way, lists the files that are safe to delete,
and asks before deleting them. Each deleted file leaves a small note beside
where it was, like `debian-12.8.0-amd64-netinst.iso.hashlinks`, which says
what the file was and where to download it. When you need it again:

    hashlinks restore ~/Downloads        # every freed file in the folder
    hashlinks restore ~/Downloads/debian-12.8.0-amd64-netinst.iso
    hashlinks restore ~/Downloads --list # what's been freed

`restore` downloads the file, checks it's identical to the one you had, and
puts it back with its old date. If the saved links have stopped working, it
asks the network for newer ones. `free` only deletes files it downloaded and
matched itself within the last week (`--recheck-days`), on at least two
separate sites (`--min-sites`). `--dry-run` shows what it would delete.

### What to expect

The network is new, so at first most files land in "No known copy". `safe`
also uses what your own computer remembers: your browser's download history
(Firefox, Chrome, Chromium, Brave, Edge and others built on them) and git
checkouts of public repositories. Those count once hashlinks has downloaded
them and found the same file, but `safe` never shares them.

It gets more useful as people share where their files came from. You can
help:

    hashlinks scan ~/Downloads --announce

shares the addresses your computer remembers, after checking that each one
still serves the exact same file. For a file it doesn't know about, give the
link yourself:

    hashlinks add ~/Downloads/manual.pdf https://example.com/files/manual.pdf

The link has to lead straight to the file, not to a page with a download
button on it. Some sites only send files to web browsers; links to those
are kept but marked unchecked.

### What it sends, and what it downloads

- To check a file, hashlinks sends its hash (a fingerprint that can't be
  turned back into the file) to a few computers on the network, which see
  your IP address. For a well-known file, the hash shows that you have it.
  `--tor` hides your address. File contents are never sent.
- Before calling a file safe to delete, it downloads the copies and checks
  they're byte-for-byte identical, stopping at the first byte that differs
  from yours. That uses up to 5 GB per run (`--max-download` changes it).
  Checks are remembered for 30 days. After that, a file of 4 MB or more is
  rechecked by comparing four 64 KB pieces with your copy (the first, the
  last and two at random), as long as the site still says it's the same
  version (same ETag or Last-Modified date, same size). Otherwise it's
  downloaded whole again. `--full-check` always downloads whole files.
- The addresses your browser and git remember are read on your computer.
  `safe` downloads from them to check, but only `scan --announce` shares
  them.
- Hidden files and folders (names starting with a dot, like `.ssh` or
  `.netrc`) and `__pycache__` folders are skipped: never hashed, looked up
  or sent.

## How it works

hashlinks is a shared table from a file's hash to the places it can be
downloaded. Each record says "the file with this SHA-256 is at these
links". A link can be a web address, an `.onion` address, a magnet link,
an IPFS address or an ed2k link.

### What "the network" is

The table is spread across everyone who runs `hashlinks node`. It's a
peer-to-peer network of hashlinks users, but what they share with each
other is only the table: hashes and links. Nobody in it stores, serves or
passes on file contents, and no message can be bigger than 64 KB.

The files themselves stay wherever the links point: a project's own
website, a mirror, the Internet Archive, Wikimedia Commons, a torrent, IPFS.
When `safe` checks a file, your computer downloads it from that site
directly, the way a browser would, and compares it byte for byte. (Only
web links get checked this way; torrent, IPFS and ed2k links stay
unchecked.) That
traffic never goes through hashlinks or through anyone's node.

There's no central server and no list someone has to host. The table is a
Kademlia DHT, the same method BitTorrent uses to find peers without a
tracker, but it's hashlinks' own network, separate from BitTorrent's. Each
record lives on the 20 nodes whose ids are closest to the file's hash.
Records fade 30 days after they were last announced, so dead links drop out
unless someone keeps confirming them, and nodes that check links drop the
ones that stop matching sooner. A new copy of hashlinks joins through the
nodes in `hashlinks/nodes.txt`, then remembers the nodes it met.

The network only suggests where to look. Your own computer downloads the
copies and checks them before it calls anything safe.

### Compared with BitTorrent and ed2k

BitTorrent's DHT is keyed by the infohash, a hash of the torrent's
metadata, not of your file. The same file in two torrents has two
infohashes, so from a file on your disk you can't find its torrent unless
you already have it. And it finds peers who are online sharing the file
right now.

ed2k (and its Kad network) is closer: it's keyed by a hash of the file
itself. But it too only finds other users sharing the file.

hashlinks keys on the plain SHA-256 of the whole file, which anyone can
compute and which many projects already publish next to their downloads.
It points at places that already host the file, and it can point at a
torrent or an ed2k link too.

`hashlinks torrent` closes the gap with BitTorrent: it makes a file's
*standard torrent*, built by fixed rules so that anyone with the same file
makes the same torrent, with the same infohash. Everyone seeding that file
then shares one swarm, and a magnet link announced for the file can be
checked against your own copy without downloading anything. TORRENTS.md
has the rules.

A small Python package, standard library only. Plugins find links, and
anyone can add their own (see PLUGINS.md).

### Other ways to install

    pipx install git+https://github.com/ChickenWhisperer/hashlinks   # the newest code
    pip install .                 # from a copy of this repository, in a virtualenv
    python3 -m hashlinks --help   # from a copy of this repository, nothing to install
    nix profile install github:ChickenWhisperer/hashlinks   # on Nix, with flakes
    nix-shell                     # on Nix, in a copy of this repository: a shell with `hashlinks`, pytest and ruff

## Commands

    hashlinks safe FOLDER            # which files have confirmed copies elsewhere
    hashlinks free FOLDER            # delete those, leaving a note to restore each
    hashlinks restore FOLDER_OR_FILE # download freed files back
    hashlinks lookup FILE_OR_FOLDER  # every known link for a file (or hash)
    hashlinks add FILE URL [URL ...] # check links for a file and announce them
    hashlinks scan FOLDER --announce # announce where your downloads came from
    hashlinks import checksums https://releases.ubuntu.com/24.04/SHA256SUMS
    hashlinks import wayback example.com/files/
    hashlinks import commons "Category name"
    hashlinks import packages https://deb.debian.org/debian/dists/trixie/main/binary-amd64/Packages.xz
    hashlinks import pypi top:1000
    hashlinks import github topjohnwu/Magisk
    hashlinks import torrents https://releases.ubuntu.com/26.04/ubuntu-26.04-live-server-amd64.iso.torrent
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
- **On fewer than 2 sites:** copies confirmed on fewer sites than
  `--min-sites`, and files whose only links can't be downloaded to check,
  like `.onion` or magnet links.
- **No known copy anywhere:** keep these.

Archives (the Wayback Machine, Wikimedia Commons, Software Heritage) are
checked first. Your checks are remembered for `--recheck-days` (default 30),
so a second run downloads nothing, and after that a recheck usually takes
256 KB instead of the whole file. `--max-download` caps the total download
(default 5G). `--trust-others` also counts copies other people checked, for
files you can't download yourself; it's off by default because anyone can
claim a link was checked.

### lookup

Looks a file up by SHA-256 and SHA-1, so it finds both links people added
and links imported from archive indexes (which publish SHA-1). Takes files,
folders (every file in them, listing the ones with links) or hashes (`sha256:...`, `sha1:...`, or bare hex). `--check` downloads each
link now and confirms it.

`--torrents` also finds torrents that hold the file, even ones made by
someone else with their own names and piece sizes. It hashes the start of
your copy the way a torrent would, finds .torrent files shared under that
hash, and checks every piece against your file before it shows a magnet
link. Only the small .torrent files are downloaded. `add FILE MAGNET`
shares one it found under the file's own hash.

`lookup` and `safe` can also ask outside services by hash, through lookup
plugins. These are off unless you name them with `--use`, because they tell
that service the hashes of your files. The ones that come with hashlinks:

- `software-heritage`: Software Heritage, the archive of public source
  code. Its anonymous limit is about 120 requests an hour.
- `wikimedia`: Wikimedia Commons, the media library behind Wikipedia,
  asked by each file's SHA-1.

    hashlinks safe ~/src --use software-heritage
    hashlinks lookup ~/Pictures --use wikimedia

#### Finding files by name

Most files have no hash published anywhere, so no hash lookup can find
them. `lookup --by-name` searches for those by their file names instead:

    hashlinks lookup ~/Downloads --by-name --use searxng --use archive-search

The Nix package comes with SearXNG: when `HASHLINKS_SEARXNG` isn't set,
hashlinks starts one on this computer at the first search, listening only
to this computer, and stops it when it's done. To use a SearXNG you already
run instead, set its address (it needs JSON results turned on):

    export HASHLINKS_SEARXNG=http://localhost:8888

It only searches for files nothing else found, and it never sends a name
until you've read the list and typed y. Names that look personal (with long
numbers or codes in them, or words like "secret" or "invoice") and names too
plain to search for are left out, and the list says which. The search sites
see the names and your computer's address, so it refuses to run with
`--tor` rather than look private when it isn't. Nodes never see names.
To search for a name that was left out, give it with `--include NAME`.

Files that look like your own work aren't searched for either, because a
copy of them is almost never on the web and searching their names only
brings back pages about something else: G-code sliced for your printer, a
3MF exported from a CAD program like Fusion or saved with a sliced print
job, and names with a slicer's print time (`_41m32s`), a CAD export ending
(`-Body`) or a common word like `BASE.stl`. A 3MF that names its designer
or the site it came from is still searched for. This is read on your
computer, using the `file` command when it's installed (the Nix package
includes it). The list before the y says which files were skipped and why,
and `--search-all` searches for them too.

##### Which search engines

SearXNG fetches search engines' result pages the way a program does, so
hashlinks only uses engines that allow that. Before the first search it reads
each engine's robots.txt and leaves out any that asks programs to stay off its
search page, and says so. Bing and Google ask programs to stay off /search;
DuckDuckGo's script-free version (html.duckduckgo.com) allows it, so it's the
default engine. `HASHLINKS_SEARXNG_ENGINES` picks others (google, startpage,
bing, yahoo, brave, mojeek, qwant), and each is checked the same way.

Each site is asked at most once every 10 seconds, and DuckDuckGo, which
blocks for hours when asked too often, once every 30. With several engines,
hashlinks takes turns, so the more engines, the faster it goes. Engines that
show another engine's results (Startpage shows Google's; Yahoo shows Bing's)
share that engine's turn, so adding one makes it easier on each site, not
harder on the engine behind them.

When an engine refuses a search, the line for that search says why in plain
words. One that's blocking this computer or wants fewer searches is left out
for the rest of the run at once, since SearXNG itself won't ask it again for
an hour or more; one that refuses for another reason is left out after three
in a row.

Search APIs are made for programs, so they're the cleaner way. `brave-api`
uses Brave's, with a key from your own Brave Search API account:

    mkdir -p ~/.config/hashlinks && chmod 700 ~/.config/hashlinks
    # save the key as ~/.config/hashlinks/brave-key.json, then:
    hashlinks lookup ~/Downloads --by-name --use brave-api --use searxng --use archive-search

That file is read without any setting, so a new terminal needs nothing set
(`HASHLINKS_BRAVE_KEY_FILE` names another file). It can hold just the key, or the whole JSON that Brave's dashboard
shows for it; then the warning before any search says when the key expires,
and an expired key is caught before anything is sent. `HASHLINKS_BRAVE_KEY`
works too, though a key typed in a shell can end up in its history. The key goes only to Brave's API, with each search, and is never
printed, stored or shared with nodes.

Brave's API gives a set number of searches a month, so hashlinks makes each
one count. Brave is only asked for a file once the free searches found
nothing, every result is read (not just the first
few), and the results are kept on this computer for 30 days, so running the
same lookup again doesn't search for the same names again. At the end it says
how many searches Brave says the key has left this month.

Every result that ends in the file's name, and every link on the first few
result pages that ends in the name, names it in its query
(`download.php?file=NAME`) or shows the name as its text, is downloaded and
compared with your copy. A wrong size stops the download at once. Result
pages from different sites are read at the same time, up to four at once,
but never two from one site. GitHub
release pages load their file lists afterwards, so those lists are read too,
and a name like `Flash-CHIP-master.zip` (what GitHub calls the zip it makes
of a repository) is tried as that repository's zip whenever a result is on
the repository. Only exact matches are shared, so the next lookup finds them by hash with no name
search at all. The Internet Archive's search reads item titles and
descriptions rather than the names of the files in an item, so
`archive-search` also asks for items that mention all of the name's telling
words (DS1000E for `DS1000E(D) Firmware.zip`), and reads the file lists of
up to ten. It keeps only Internet Archive files whose
published SHA-1 matches yours, so it rarely downloads a wrong file.

A file that's a copy of one already found under another name (an `.apk`
renamed to `.zip`, say) counts as found too. Add `--verbose` to see the
address each search used (and the same search on the site's own page, to
try in a browser), each search's result addresses, which pages opened, and
why each link tried didn't match. A Brave address shown this way never has
your key in it; the key goes in a header.

#### Files that came out of an archive

When `lookup` finds where a `.zip` or `.tar` archive you have can be
downloaded, it also hashes the files inside your copy and shares where each
one can be had: inside that archive. So the files you unpacked from it are
found too, by anyone. Such a link is the archive's address with
`#inside=` and the file's place in it; `lookup` shows it as
`fw/CapsuleApp.efi inside https://.../tool.zip`. Checking or restoring
the file downloads the whole archive and reads the file out of it. Nothing
is downloaded to share these links; they come from your own copy.

With `--by-name`, archives are searched for first, and files found inside
them aren't searched for at all, so their names are never sent.

`lookup` shares the links these plugins find, so the next person to look
the file up gets it from the network without asking that service again.
The network slowly learns what people actually look for. `--no-share`
turns that off.

#### Using the results in other programs

`lookup --json FILE` also writes what it found to FILE, one JSON object per
line, as each file is done:

    {"path": "/home/me/Downloads/tl074.pdf", "sha256": "...", "sha1": "...",
     "size": 182044, "found_by": "name",
     "links": [{"url": "https://archive.org/download/manuallib-id-2716598/2716598.pdf",
                "checked": 1765843200.0, "via": "archive-search",
                "page": "https://archive.org/details/manuallib-id-2716598"}]}

`found_by` is `hash`, `name` (`--by-name`), `inside` (in an archive found
in the same run) or null when nothing was found. A file can get a second
line later in the run, when it's found by name; go by the last line for a
path. In each link, `page` is the web page the link was found on, when it
was found on one (a forum post, a GitHub file page, an Archive item); a
sorter can read that page to tell what the file is. `via` is what found it,
`checked` when it last matched your copy (Unix time), and `holders` how many
nodes hold it. Fields that aren't known are left out. Nodes from before
0.5.1 don't keep `page`.

### add and scan

`add` downloads each http(s) link, checks it's an exact copy, and announces
the ones that match. Links that can't be checked by downloading (`.onion`,
magnet, ipfs, ed2k) are announced but marked unchecked.

`scan` lists files that remember where they were downloaded from (`safe`
and `free` use the same plugins, but never share what they find), using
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
- `checksums ADDRESS`: a `SHA256SUMS`-style list that a project publishes
  next to its downloads, like Linux install images. Each file in the list
  is linked to the address beside it, after a quick check that it's there.
- `packages ADDRESS`: a Debian or Ubuntu repository's `Packages.xz` index,
  which gives the hash of every `.deb` in it (tens of thousands). These are
  the files in `/var/cache/apt/archives`.
- `pypi top:N` or `pypi NAME,NAME`: the files of each Python package's
  newest release on PyPI, for the N most downloaded or the ones named.
- `github OWNER/NAME`: the files attached to a project's GitHub releases,
  by the SHA-256 GitHub publishes for each (the 100 newest releases).
  Set `GITHUB_TOKEN` to ask GitHub more than 60 times an hour.
- `torrents ADDRESS`: the files inside a `.torrent` published on the web,
  so `lookup --torrents` can find them from a copy of the file. `checksums`
  also does this for a disk image that has a `NAME.torrent` beside it, and
  adds its magnet link.
- `winget all`, `scoop BUCKET`, `homebrew-cask all`, `fdroid ADDRESS` and
  `arduino ADDRESS`: app catalogues that publish each installer's SHA-256:
  winget (newest version of each Windows app), a Scoop bucket like
  `ScoopInstaller/Main`, Homebrew's macOS casks, an F-Droid repository
  like `https://f-droid.org/repo`, and an Arduino board or library index.
  These are the installers people keep in their Downloads folders.

`contrib/seeds.txt` lists sources to start with, and `contrib/seed.sh`
imports them all.

`--limit` (default 1000) caps how many, and `--dry-run` shows what would be
announced. Imported links count as unchecked until someone confirms them.

### torrent

    hashlinks torrent movie.mkv --seed-dir ~/seeding --announce

Makes the file's standard torrent (`movie.mkv.torrent`) and prints its
magnet link. `--seed-dir` puts a link to the file in a folder under the
torrent's name, so your client can seed it from there; `--announce` shares
the magnet link for the file's hash. Links you confirmed yourself go in as
web seeds, so clients can also download from those sites. `lookup` marks
magnet links that are the standard torrent of your copy.

`--seeders` (on `torrent` and `lookup`) asks BitTorrent's own network how
many peers each torrent has right now, and about how many of them are
seeding, without connecting to any of them.

A magnet link is never counted toward "safe to delete": a seeder count is
only a snapshot, and seeders come and go.

### node

Serves other people's lookups, holds records for them, and re-announces
your own links once a day (rechecking each one weekly first), including the
links of files you freed, so they stay findable. It remembers what it holds
across restarts. It needs a
port others can reach: forward TCP 4747 on your router. On start it asks
other nodes to connect back; if none can, it only asks and doesn't serve.

`--check-budget 1G` lets the node download up to that much a day to confirm
links it holds for others. Links that clearly stopped serving the file are
dropped. Off by default.

`hashlinks held`, run on the node's computer, counts the files and links
the node holds, and which sites they point at; `--list` prints every one.
Each record lives on the 20 nodes closest to its hash, so while the
network is 20 nodes or fewer, any node's count is the whole network's.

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
- With `--seeders`, nodes in BitTorrent's network see your address asking
  about those torrents. You're never announced as a peer. It uses UDP, so
  it can't go through Tor.
- File contents never cross the network.

## How much it finds

How many links one node holds, and how much of one example Downloads
folder has known links, measured now and then. Only the counts are kept,
in `docs/progress.csv`; `tools/progress.py` adds a measurement and redraws
this graph. Links use the left axis and the share of files the right one;
the dashed line is the most there could be, every file in the folder but
the few that were never on the web (made by or sent only to its owner).
Time runs to scale, in UTC, with a dot for each measurement.

<!-- progress:start -->
![Links one node holds (left axis), and the share of one example Downloads folder's files with known links (right axis), over time](docs/progress.svg?v=129)
<!-- progress:end -->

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
