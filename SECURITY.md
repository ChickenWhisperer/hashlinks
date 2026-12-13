# Security

Please report security problems privately, using GitHub's "Report a
vulnerability" button on the Security tab of this repository, rather than in
a public issue.

Things that count as security problems here:

- A way to make `safe` call a file safe to delete when no confirmed copy
  exists.
- A way to learn which files a person holds, beyond what the README's
  "What others learn" section describes.
- A way to make a node send file contents, or more than 64 KB in one
  message, over the network or through Tor.
- A way to make a node connect anywhere other than the asking node's own
  address during a reachability check.
- Crashing or exhausting other nodes with crafted messages.
