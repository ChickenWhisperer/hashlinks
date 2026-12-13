# Development shell: `nix-shell`, then `hashlinks --help` or `pytest`.
{ pkgs ? import <nixpkgs> { } }:

let
  python = pkgs.python3.withPackages (ps: [ ps.pytest ]);

  # Runs the working copy directly, so edits take effect without reinstalling.
  hashlinks = pkgs.writeShellScriptBin "hashlinks" ''
    PYTHONPATH=${toString ./.} exec ${python}/bin/python3 -m hashlinks "$@"
  '';
in
pkgs.mkShell {
  packages = [
    python
    pkgs.ruff
    hashlinks
  ];

  shellHook = ''
    echo "hashlinks dev shell: 'hashlinks --help' to start, 'pytest' to run the tests"
  '';
}
