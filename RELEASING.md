# Going public

The repository starts private. Before making it public:

1. **Read it through once.** README, SECURITY.md and the license (MIT, with
   "The hashlinks authors" as the copyright holder; change it if you prefer
   your own name).
2. **Check the node list.** `hashlinks/nodes.txt` should list at least one
   node that's up (the first one is 144.24.37.220:4747).
3. **Make the repository public** in GitHub: Settings, General, Danger Zone,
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
   `hashlinks/__init__.py`, move the CHANGELOG entry out of "unreleased", commit,
   and push.
4. Create a GitHub release with a tag like `v0.1.0`. The Release workflow
   builds the package and publishes it, and attaches `hashlinks.pyz`
   (a single file that runs with Python) to the release. After that, anyone
   can `pipx install hashlinks`.
