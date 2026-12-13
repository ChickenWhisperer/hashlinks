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

8. **Share it.** Add `ADDRESS:4747` to `hashlinks/nodes.txt` in a pull
   request. New copies of hashlinks read that list when they know no
   nodes yet, so nobody has to type `--bootstrap`.

Oracle may reclaim an Always Free machine that stays nearly idle for a
week. A hashlinks node uses very little, so if that happens, upgrading the
account to pay-as-you-go keeps the free resources free and stops it.

## Anywhere else

The same steps work on any Linux server: open TCP 4747 in its firewall,
install hashlinks, and run `hashlinks node` with the service file in
`contrib/`. `--check-budget 1G` lets it also confirm links others added,
downloading up to that much a day.
