#!/usr/bin/env python3
"""Keep the README's progress graphs up to date.

docs/progress.csv holds one row per measurement: when (UTC), how many links one node holds,
and how many files of one example Downloads folder have known links. Only those counts are
kept: never a file name, a path or a hash.

    python3 tools/progress.py add "$(ssh NODE hashlinks held | head -n 1)" \\
        "$(hashlinks lookup ~/Downloads | grep 'have known links')"
    python3 tools/progress.py draw

`add` takes the first line `hashlinks held` prints on a node and the summary line of a
`lookup`, in either order (or just one of them), adds a row and redraws the graphs.
`draw` only redraws them, after the CSV was edited by hand.
"""

import csv
import datetime
import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSV = os.path.join(HERE, "docs", "progress.csv")
README = os.path.join(HERE, "README.md")
START, END = "<!-- progress:start -->", "<!-- progress:end -->"
FIELDS = ["time", "links", "found", "files"]
MOST = 30  # points shown on a graph; older ones are thinned out evenly


def read_rows():
    try:
        with open(CSV, newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def parse(lines):
    """links from `hashlinks held`'s first line, found and files from a lookup's summary line."""
    row = {}
    for line in lines:
        held = re.search(r"holds (\d+) file\(s\) and (\d+) link\(s\)", line)
        if held:
            row["links"] = held.group(2)
        known = re.search(r"(\d+) of (\d+) file\(s\) have known links", line)
        if known:
            row["found"], row["files"] = known.group(1), known.group(2)
    return row


def thin(points):
    if len(points) <= MOST:
        return points
    step = (len(points) - 1) / (MOST - 1)
    return [points[round(i * step)] for i in range(MOST)]


def at(points, moments):
    """The latest measurement at or before each moment (the first one before any was taken)."""
    out = []
    for m in moments:
        before = [v for t, v in points if t <= m]
        out.append(before[-1] if before else points[0][1])
    return out


def labels(times):
    """Hours while the graph spans a couple of days, dates after that."""
    if not times:
        return []
    span = times[-1] - times[0]
    fmt = "%b %d %H:%M" if span <= datetime.timedelta(days=2) else "%Y-%m-%d"
    return [t.strftime(fmt) for t in times]


COLOR = "#1d4ed8"  # a dark blue that still shows on GitHub's dark background


def chart(title, y_label, moments, points, top=None):
    if not points:
        return f"_{title}: no measurements yet._\n"
    values = at(points, moments)
    xs = ", ".join(f'"{x}"' for x in labels(moments))
    hi = top if top is not None else max(10, int(max(values) * 1.2) + 1)
    vs = ", ".join(f"{v:g}" for v in values)
    theme = '{"themeVariables": {"xyChart": {"plotColorPalette": "' + COLOR + '"}}}'
    return (
        "```mermaid\n"
        f"%%{{init: {theme}}}%%\n"
        "xychart-beta\n"
        f'    title "{title}"\n'
        f"    x-axis [{xs}]\n"
        f'    y-axis "{y_label}" 0 --> {hi}\n'
        f"    line [{vs}]\n"
        "```\n"
    )


def draw(rows):
    links, share, times = [], [], []
    for r in rows:
        t = datetime.datetime.fromisoformat(r["time"])
        if r.get("links"):
            links.append((t, int(r["links"])))
            times.append(t)
        if r.get("found") and r.get("files") and int(r["files"]):
            share.append((t, round(100 * int(r["found"]) / int(r["files"]), 1)))
            times.append(t)
    # Both graphs share one time axis, every moment either was measured at, so the same
    # spot on each is the same moment; a count stays as it was until it's measured again.
    moments = thin(sorted(set(times)))
    block = (
        f"{START}\n"
        + chart("Links one node holds", "links", moments, links)
        + "\n"
        + chart("Files with known links, in one example Downloads folder", "% of files", moments, share, top=100)
        + f"{END}"
    )
    with open(README, encoding="utf-8") as f:
        text = f.read()
    if START not in text or END not in text:
        sys.exit(f"README.md has no {START} ... {END} section to draw into")
    a, b = text.index(START), text.index(END) + len(END)
    with open(README, "w", encoding="utf-8") as f:
        f.write(text[:a] + block + text[b:])


def main(argv):
    if not argv or argv[0] not in ("add", "draw"):
        sys.exit(__doc__)
    rows = read_rows()
    if argv[0] == "add":
        row = parse(argv[1:])
        if not row:
            sys.exit("Found no counts: give `hashlinks held`'s first line and/or a lookup's summary line.")
        row["time"] = datetime.datetime.now(datetime.timezone.utc).replace(second=0, microsecond=0).isoformat()
        rows.append(row)
        os.makedirs(os.path.dirname(CSV), exist_ok=True)
        with open(CSV, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, "") for k in FIELDS})
        print("Added: " + ", ".join(f"{k} {row[k]}" for k in FIELDS[1:] if row.get(k)))
    draw(rows)


if __name__ == "__main__":
    main(sys.argv[1:])
