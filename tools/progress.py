#!/usr/bin/env python3
"""Keep the README's progress graph up to date.

docs/progress.csv holds one row per measurement: when (UTC), how many links one node holds,
and how many files of one example Downloads folder have known links. Only those counts are
kept: never a file name, a path or a hash.

    python3 tools/progress.py add "$(ssh NODE hashlinks held | head -n 1)" \\
        "$(hashlinks lookup ~/Downloads | grep 'have known links')"
    python3 tools/progress.py draw

`add` takes the first line `hashlinks held` prints on a node and the summary line of a
`lookup`, in either order (or just one of them), adds a row and redraws the graph (docs/progress.svg).
`--unfindable N` says how many of the folder's files were never on the web (made by or sent
only to its owner); the theoretical maximum line leaves them out. It's kept from the last
measurement until given again.
`draw` only redraws it, after the CSV was edited by hand.
"""

import csv
import datetime
import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSV = os.path.join(HERE, "docs", "progress.csv")
README = os.path.join(HERE, "README.md")
SVG = os.path.join(HERE, "docs", "progress.svg")
START, END = "<!-- progress:start -->", "<!-- progress:end -->"
FIELDS = ["time", "links", "found", "files", "unfindable"]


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


def nice_top(n):
    """The smallest 1, 2 or 5 times a power of ten that's at least n."""
    n, scale = max(n, 10), 1
    while True:
        for m in (1, 2, 5):
            if m * scale >= n:
                return m * scale
        scale *= 10


def hour_ticks(first, last, most=8):
    """Whole hours (or days) along the time axis, no more than `most` of them."""
    span = max((last - first).total_seconds() / 3600, 1)
    step = next((h for h in (1, 2, 3, 6, 12, 24, 48, 168, 720) if span / h <= most - 1), 720)
    start = first.replace(minute=0, second=0, microsecond=0)
    start -= datetime.timedelta(hours=start.hour % step) if step < 24 else datetime.timedelta(hours=start.hour)
    out, t = [], start
    while t <= last:
        if t >= first:
            out.append(t)
        t += datetime.timedelta(hours=step)
    return out


def esc(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


W, H = 760, 400
LEFT, RIGHT, TOP, BOTTOM = 80, 80, 70, 70
STYLE = """
  text { font: 13px sans-serif; fill: #24292f; }
  .axis { stroke: #57606a; stroke-width: 1; fill: none; }
  .grid { stroke: #d0d7de; stroke-width: 1; }
  .links { stroke: #1d4ed8; fill: #1d4ed8; }
  .share { stroke: #b45309; fill: #b45309; }
  text.links, text.share { stroke: none; font-weight: bold; }
  .line { stroke-width: 3; fill: none; }
  .max { stroke-dasharray: 8 6; stroke-width: 2; fill: none; }
  @media (prefers-color-scheme: dark) {
    text { fill: #e6edf3; }
    .axis { stroke: #8b949e; }
    .grid { stroke: #30363d; }
    .links { stroke: #60a5fa; fill: #60a5fa; }
    .share { stroke: #f59e0b; fill: #f59e0b; }
  }
"""


def svg(links, share, most=()):
    """One graph: links on the left axis, the share of files on the right, time to scale below."""
    times = sorted({t for t, _ in links} | {t for t, _ in share})
    if not times:
        return None
    first, last = times[0], times[-1]
    if first == last:
        first, last = first - datetime.timedelta(hours=1), last + datetime.timedelta(hours=1)
    pw, ph = W - LEFT - RIGHT, H - TOP - BOTTOM
    top_links = nice_top(max([v for _, v in links], default=0) * 1.1)

    def x(t):
        return LEFT + pw * (t - first).total_seconds() / (last - first).total_seconds()

    def y(v, top):
        return TOP + ph * (1 - v / top)

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">',
        f"<style>{STYLE}</style>",
        f'<text x="{W / 2}" y="24" text-anchor="middle" style="font-size:16px">'
        "Links one node holds, and how much of one example Downloads folder has known links</text>",
    ]
    for i in range(6):  # gridlines and both y-axes' labels
        yy = TOP + ph * i / 5
        out.append(f'<line class="grid" x1="{LEFT}" x2="{LEFT + pw}" y1="{yy:.1f}" y2="{yy:.1f}"/>')
        out.append(
            f'<text class="links" x="{LEFT - 8}" y="{yy + 4:.1f}" text-anchor="end">{top_links * (5 - i) // 5:,}</text>'
        )
        out.append(f'<text class="share" x="{LEFT + pw + 8}" y="{yy + 4:.1f}">{20 * (5 - i)}%</text>')
    out.append(f'<path class="axis" d="M{LEFT},{TOP} V{TOP + ph} H{LEFT + pw} V{TOP}"/>')
    out.append(
        f'<text class="links" transform="translate(18,{TOP + ph / 2}) rotate(-90)" text-anchor="middle">links</text>'
    )
    out.append(
        f'<text class="share" transform="translate({W - 14},{TOP + ph / 2}) rotate(90)" text-anchor="middle">'
        "% of files with known links</text>"
    )
    day = None
    for t in hour_ticks(first, last):  # the time of day on each tick, and the date where it changes
        xx = x(t)
        out.append(f'<line class="axis" x1="{xx:.1f}" x2="{xx:.1f}" y1="{TOP + ph}" y2="{TOP + ph + 6}"/>')
        out.append(f'<text x="{xx:.1f}" y="{TOP + ph + 22}" text-anchor="middle">{t:%H:%M}</text>')
        if t.date() != day:
            day = t.date()
            out.append(f'<text x="{xx:.1f}" y="{TOP + ph + 40}" text-anchor="middle">{t:%b} {t.day}</text>')
    out.append(f'<text x="{LEFT + pw}" y="{H - 8}" text-anchor="end">time (UTC)</text>')
    # the most there could be: every file but the ones that were never on the web (made or
    # sent to the owner alone), held level between measurements
    if most:
        d = [f"M{LEFT},{y(most[0][1], 100):.1f}"]  # the same before it was first counted
        d += [f"H{x(t):.1f} V{y(v, 100):.1f}" for t, v in most[1:]]
        d.append(f"H{LEFT + pw}")
        out.append(f'<path class="share max" d="{" ".join(d)}"/>')
        out.append(
            f'<text class="share" x="{LEFT + pw - 6}" y="{y(most[-1][1], 100) - 8:.1f}" text-anchor="end">'
            f"theoretical maximum ({most[-1][1]:g}%)</text>"
        )
    for cls, points, top in (("links", links, top_links), ("share", share, 100)):
        if not points:
            continue
        d = " ".join(f"{'M' if i == 0 else 'L'}{x(t):.1f},{y(v, top):.1f}" for i, (t, v) in enumerate(points))
        if cls == "share" and points[-1][0] < last:
            d += f" H{LEFT + pw}"  # the last count holds until the folder is looked up again
        out.append(f'<path class="{cls} line" d="{d}"/>')
        for t, v in points:
            out.append(f'<circle class="{cls}" cx="{x(t):.1f}" cy="{y(v, top):.1f}" r="4"/>')
    legend = (("links", "links one node holds"), ("share", "% of the folder's files with known links"))
    lx = LEFT
    for cls, label in legend:
        out.append(f'<line class="{cls} line" x1="{lx}" x2="{lx + 24}" y1="46" y2="46"/>')
        out.append(f'<text class="{cls}" x="{lx + 30}" y="50">{esc(label)}</text>')
        lx += 320
    out.append("</svg>")
    return "\n".join(out) + "\n"


def draw(rows):
    links, share, most = [], [], []
    for r in rows:
        t = datetime.datetime.fromisoformat(r["time"])
        if r.get("links"):
            links.append((t, int(r["links"])))
        if r.get("found") and r.get("files") and int(r["files"]):
            share.append((t, round(100 * int(r["found"]) / int(r["files"]), 1)))
            if r.get("unfindable"):
                files = int(r["files"])
                most.append((t, round(100 * (files - int(r["unfindable"])) / files, 1)))
    picture = svg(links, share, most)
    if picture is None:
        block = f"{START}\n_No measurements yet._\n{END}"
    else:
        with open(SVG, "w", encoding="utf-8") as f:
            f.write(picture)
        block = (
            f"{START}\n"
            "![Links one node holds (left axis), and the share of one example Downloads folder's "
            f"files with known links (right axis), over time](docs/progress.svg?v={len(rows)})\n"
            f"{END}"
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
        args = list(argv[1:])
        unfindable = None
        if "--unfindable" in args:  # files in the folder that were never on the web
            i = args.index("--unfindable")
            unfindable = args[i + 1]
            del args[i : i + 2]
        row = parse(args)
        if row.get("files"):
            if unfindable is None:  # the same as last time, until told otherwise
                unfindable = next((r["unfindable"] for r in reversed(rows) if r.get("unfindable")), None)
            if unfindable is not None:
                row["unfindable"] = str(int(unfindable))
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
