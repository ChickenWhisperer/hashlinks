# Running a node others can join

A node that others can reach keeps the network going: it answers lookups,
holds records, and gives new copies of hashlinks somewhere to join. It
needs very little: a small always-on machine, Python 3.10 or newer, and
one open TCP port (4747).

Running one at home works, but its address becomes public to everyone who
joins through it. A small rented server keeps your home address out of it.

## On Oracle Cloud's free tier

1. **Make the machine.** In the Oracle Cloud console, open Compute,
   Instances, Create instance. Pick an Ubuntu image and an "Always Free
   eligible" shape (Ampere A1 or E2.1.Micro), and add your SSH public key.

2. **Keep its address.** Under Networking, Reserved public IPs, reserve an
   address and attach it to the machine, so it doesn't change if the
   machine is ever rebuilt.

3. **Open port 4747 in Oracle's firewall.** Open the machine's subnet, then
   its security list, and add an ingress rule: source `0.0.0.0/0`, protocol
   TCP, destination port `4747`.

4. **Open it on the machine too.** Oracle's Ubuntu images block incoming
   ports on the machine itself as well:

       sudo iptables -I INPUT -p tcp --dport 4747 -j ACCEPT
       sudo netfilter-persistent save

5. **Install hashlinks.** From a copy of the repository on your own
   computer:

       scp -r hashlinks ubuntu@ADDRESS:

   Then on the server:

       sudo apt update && sudo apt install -y pipx
       pipx install ./hashlinks

6. **Keep it running.**

       mkdir -p ~/.config/systemd/user
       cp hashlinks/contrib/hashlinks.service ~/.config/systemd/user/
       systemctl --user daemon-reload
       systemctl --user enable --now hashlinks
       sudo loginctl enable-linger $USER
       journalctl --user -u hashlinks -f     # watch it; Ctrl-C to stop watching

7. **Try it from home.**

       hashlinks lookup some-file --bootstrap ADDRESS:4747

   "no known links" means it worked: you reached the node, and nobody has
   announced that file yet.

8. **Check links, and seed it.** Give the node a daily download budget so
   it can confirm links it holds and drop ones that stopped working, and
   give it some well-known files to announce:

       sed -i 's/--port 4747/--port 4747 --check-budget 1G/' ~/.config/systemd/user/hashlinks.service
       cp hashlinks/contrib/hashlinks-seed.service hashlinks/contrib/hashlinks-seed.timer ~/.config/systemd/user/
       systemctl --user daemon-reload
       systemctl --user restart hashlinks
       systemctl --user enable --now hashlinks-seed.timer

   The seed timer imports the sources in `contrib/seeds.txt` (checksum
   lists, Debian, Ubuntu and other apt indexes, Windows, macOS, Android
   and Arduino app catalogues and popular PyPI packages, well over 500,000
   files) once a day. A run skips files this node shared in the last 15
   days, so after the first full run, which takes a few hours (each node
   takes 1,000 links a minute from one computer), a day's run only adds
   new releases and packages. Records are kept on disk (about 400 bytes each), not in memory,
   so a node with 1 GB of memory can hold millions. The service
   expects the repository copy at `~/hashlinks`, which step 5 put there. Each
   run updates that copy first (`git pull`), so the node follows the seed
   list as it grows; take the `ExecStartPre` line out of
   `hashlinks-seed.service` if you'd rather update it yourself.

9. **Share it.** Add `ADDRESS:4747` to `hashlinks/nodes.txt` in a pull
   request. New copies of hashlinks read that list when they know no
   nodes yet, so nobody has to type `--bootstrap`.

### When Oracle says "Out of capacity"

Free servers are often all taken. `contrib/oracle/retry-free-server.sh`
asks again every few minutes, trying every availability domain with the
free Ampere shape and then the free AMD shape, until one launch works. It
only asks for Always Free shapes. It also does steps 2 to 4 for you: it
makes a network with ports 22 and 4747 open, reserves the address, and
opens 4747 on the machine.

1. **Get Oracle's command-line tool ready.** In `contrib/oracle`, run
   `nix-shell`, then `oci setup config`. It asks for your user OCID and
   tenancy OCID (both in the console: the profile menu at the top right,
   then My profile, and Tenancy), and your region (for example
   `us-phoenix-1`). Let it make a new API key.

2. **Add that key to your account.** In the console, open My profile,
   then API keys, then Add API key, and paste the contents of
   `~/.oci/oci_api_key_public.pem`.

3. **Start it and leave it running.** Still in the nix-shell:

       systemd-inhibit --what=sleep ./retry-free-server.sh

   `systemd-inhibit` keeps the computer from sleeping while it runs; a
   locked screen is fine. `SSH_KEY=/path/to/key.pub` picks a key other
   than `~/.ssh/id_ed25519.pub`. Ctrl-C stops it, and running it again
   picks up where it left off.

When it gets a server it prints the address. Carry on from step 5.

Oracle may reclaim an Always Free machine that stays nearly idle for a
week. A hashlinks node uses very little, so if that happens, upgrading the
account to pay-as-you-go keeps the free resources free and stops it.

## Anywhere else

The same steps work on any Linux server: open TCP 4747 in its firewall,
install hashlinks, and run `hashlinks node` with the service file in
`contrib/`. `--check-budget 1G` lets it also confirm links others added,
downloading up to that much a day, and `contrib/seed.sh` seeds it with
well-known files (step 8 above). A node keeps what it holds in an SQLite
file, `held.sqlite`, in its data folder, so a restart doesn't empty it.
A node updated from a version that kept `held.json` moves it into the
database when it starts and renames the old file to `held.json.imported`.
