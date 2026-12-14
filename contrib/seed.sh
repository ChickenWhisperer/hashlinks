#!/bin/sh
# Imports every source in seeds.txt. A source that fails is reported and
# skipped; the rest still run. Usage: ./seed.sh [seeds.txt]
here=$(dirname "$0")
list=${1:-$here/seeds.txt}
hashlinks=${HASHLINKS:-hashlinks}
grep -v '^[[:space:]]*\(#\|$\)' "$list" | while read -r first rest; do
    if [ -n "$rest" ]; then plugin=$first what=$rest; else plugin=checksums what=$first; fi
    echo "== $plugin $what"
    "$hashlinks" import "$plugin" "$what" --limit 200000 </dev/null || echo "   (skipped: that source didn't work)"
done
