# Contributing

Thanks for helping. A few things keep hashlinks easy to run anywhere:

- **Standard library only.** hashlinks runs on any Python 3.10 or newer
  with nothing installed. New dependencies need a very good reason. A new
  source of links is usually best as a plugin (see PLUGINS.md), which can
  have whatever dependencies it likes.
- **The network suggests, your computer confirms.** Anything that decides a
  file is safe to delete must rest on a download the user's own computer
  checked, unless the user opts in to trusting others.
- **Small messages only.** Nothing sent between nodes may carry file
  contents, and every message stays under 64 KB, so the network is cheap to
  use over Tor.
- **Nothing private leaves the computer.** Links with credentials or access
  codes are refused, and file contents are never sent anywhere.

## Development

    python3 -m venv .venv && . .venv/bin/activate
    pip install -e '.[test]' ruff
    # or, with Nix: nix-shell
    pytest
    ruff check . && ruff format --check .

Tests start real nodes on 127.0.0.1 and a local web server; they don't
touch the internet.

Changes to the wire format (the JSON messages between nodes) need a note in
CHANGELOG.md, because older nodes will keep running for a long time.
