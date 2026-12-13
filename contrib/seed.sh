#!/bin/sh
# Imports every checksum list in seeds.txt. A list that fails is reported
# and skipped; the rest still run. Usage: ./seed.sh [seeds.txt]
here=$(dirname "$0")
list=${1:-$here/seeds.txt}
hashlinks=${HASHLINKS:-hashlinks}
grep -v '^[[:space:]]*\(#\|$\)' "$list" | while read -r url; do
    echo "== $url"
    "$hashlinks" import checksums "$url" --limit 5000 || echo "   (skipped: that list didn't work)"
done
