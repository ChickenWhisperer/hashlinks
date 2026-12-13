# Going public

The repository starts private. Before making it public:

1. **Read it through once.** README, SECURITY.md and the license (MIT, with
   "The hashlinks authors" as the copyright holder; change it if you prefer
   your own name).
2. **Talk to a lawyer about the network**, as the README suggests, and keep
   the pitch about backups and preservation.
3. **Run a first node** at a fixed public address with TCP 4747 open, and
   add that address to the README's quick start so newcomers can join.
4. **Make the repository public** in GitHub: Settings, General, Danger Zone,
   Change visibility. Then turn on "Private vulnerability reporting" under
   Settings, Security, so the Report a vulnerability button in SECURITY.md
   works.

## Publishing to PyPI

The name `hashlinks` was free on PyPI on 2026-12-13.

1. On pypi.org, under Your projects, Publishing, add a pending trusted
   publisher: project `hashlinks`, owner `ChickenWhisperer`, repository
   `hashlinks`, workflow `release.yml`, environment `pypi`.
2. In GitHub, Settings, Environments, create an environment named `pypi`.
3. Set the version in both `pyproject.toml` and `VERSION` in
   `hashlinks.py`, move the CHANGELOG entry out of "unreleased", commit,
   and push.
4. Create a GitHub release with a tag like `v0.1.0`. The Release workflow
   builds the package and publishes it. After that, anyone can
   `pip install hashlinks`.
