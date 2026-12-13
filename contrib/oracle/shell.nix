# Tools for retry-free-server.sh: `nix-shell`, then `./retry-free-server.sh`.
{ pkgs ? import <nixpkgs> { } }:

pkgs.mkShell {
  packages = [ pkgs.oci-cli pkgs.jq pkgs.libnotify ];
}
