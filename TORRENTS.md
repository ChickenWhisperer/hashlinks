# Standard torrents

A torrent's infohash is a hash of its description: the file names, the
piece size and the hash of every piece. Two people who make a torrent of
the same file nearly always pick different names or piece sizes, so their
torrents get different infohashes and their clients never find each other.
Starting from a file, there's no way to find a torrent of it.

A *standard torrent* is made by fixed rules, so the same file always gives
the same torrent:

1. One file per torrent (single-file mode, BEP 3).
2. `name` is the file's SHA-256, as 64 lowercase hex digits.
3. `piece length` is the smallest power of two, from 16 KiB (16384) up to
   16 MiB (16777216), that keeps the file within 2048 pieces. Files too big
   for that use 16 MiB.
4. The info dictionary holds exactly four keys: `length`, `name`,
   `piece length` and `pieces`. Nothing else, so no `private` flag.

Everything outside the info dictionary (trackers, web seeds, comments)
doesn't change the infohash, so copies can differ there and still share
one swarm.

Any tool can follow these rules; `hashlinks torrent` does.

## What it gives you

- **One swarm per file.** Everyone who seeds a file this way, whatever they
  called it, ends up in the same swarm.
- **Checkable magnet links.** Given a magnet link for a file's hash, anyone
  who has the file can rebuild the standard torrent and see whether the
  infohash matches, without downloading anything. `hashlinks lookup` does
  this and marks the link as "the standard torrent of this file".
- **Web seeds.** Links you confirmed yourself go into the `.torrent` file
  as web seeds (BEP 19), so a client can download from those sites too, and
  checks every piece as it does.

A matching magnet link only proves the torrent describes your file. To see
whether anyone has it, add `--seeders`:

    hashlinks lookup talk.mkv --seeders

asks BitTorrent's own network (the mainline DHT) for the torrent's peers,
and for a scrape (BEP 33), which estimates how many of them are seeding
without connecting to anyone. hashlinks only asks; it never announces you
as a peer. The nodes you ask do see your address and the torrent, and it
uses UDP, so it can't go through Tor.

Seeders come and go, so a seeder count is a snapshot, and hashlinks never
counts a magnet link toward "safe to delete".

## Seeding one

    hashlinks torrent ~/Videos/talk.mkv --seed-dir ~/seeding --announce

This writes `talk.mkv.torrent`, prints its magnet link, puts a link named
after the file's SHA-256 in `~/seeding`, and shares the magnet link. In
your client (qBittorrent, Transmission, Deluge...), open the `.torrent` and
choose `~/seeding` as the download folder; the client checks the file and
starts seeding. Make sure the client's DHT is on, since a standard torrent
has no trackers unless you add some with `--tracker`.

Without `--seed-dir`, choose the file's own folder in the client and rename
the torrent's file to its real name there. Renaming in the client doesn't
change the infohash.

If you later `hashlinks free` the file, the link in the seeding folder stops
working and so does the seeding, so seed the files you intend to keep.

## Other people's torrents

Most torrents don't follow these rules, and a torrent never says its files'
SHA-256, so hashlinks finds them another way. A file that starts at the start
of a piece (every single-file torrent, the first file of any torrent, and
files after padding) has a first piece that your own copy can reproduce:
hash its first 16 KiB, 32 KiB and so on up to 64 MiB, and one of those is
the torrent's first piece hash.

- `hashlinks import torrents URL` and `import checksums` (for disk images
  with a `.torrent` beside them) share each such file under a `btpiece:` key:
  a hash of the piece size, the file's length and its first piece hash. The
  link stored there is the `.torrent` file's address.
- `hashlinks lookup FILE --torrents` works out the same keys from your copy,
  downloads the `.torrent` files it finds, and compares every piece with your
  file. Only a full match is shown, as a magnet link that selects just that
  file. If the file's last piece is shared with the next file, those last
  bytes can't be compared, and lookup says how many.

This doesn't use v2 torrents' per-file hashes yet, and files in the middle
of a multi-file torrent without padding can't be found, because they don't
start where a piece does.
