{
  description = "Find out which of your files you can safely delete, because exact copies exist elsewhere";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAllSystems (pkgs: {
        default = pkgs.python3Packages.buildPythonApplication {
          pname = "hashlinks";
          version = "0.5.1";
          pyproject = true;
          src = ./.;
          build-system = [ pkgs.python3Packages.setuptools ];
          # `lookup --by-name --use searxng` starts this SearXNG for itself when HASHLINKS_SEARXNG isn't set
          # `--by-name` uses `file` to tell what a file is before deciding whether it's worth searching for
          makeWrapperArgs = [ "--suffix" "PATH" ":" "${pkgs.searxng}/bin:${pkgs.file}/bin" ];
          # The tests run in CI; some need git and local sockets, which the build sandbox may not allow.
          doCheck = false;
          pythonImportsCheck = [ "hashlinks" ];
          meta = {
            description = "Find out which of your files you can safely delete, because exact copies exist elsewhere";
            homepage = "https://github.com/ChickenWhisperer/hashlinks";
            license = pkgs.lib.licenses.mit;
            mainProgram = "hashlinks";
          };
        };
      });

      devShells = forAllSystems (pkgs: {
        default = import ./shell.nix { inherit pkgs; };
      });
    };
}
