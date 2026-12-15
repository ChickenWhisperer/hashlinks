"""Guesses which files are someone's own work, so `lookup --by-name` doesn't spend searches on them.

A file sliced for one printer, a part exported from a CAD program or a file with a name like BASE.stl
is almost never on the web byte for byte, so searching for its name only brings back pages about
something else. Everything here is read on this computer; nothing is sent anywhere.

The file's type comes from the `file` command when it's installed (it reads what the file is, not what
it's called), and otherwise from its first bytes."""

import os
import re
import shutil
import subprocess
import zipfile

HEAD = 64 << 10  # G-code and 3MF files say who made them near the start

SLICERS = re.compile(
    rb"(PrusaSlicer|SuperSlicer|QIDISlicer|OrcaSlicer|Bambu ?Studio|Creality ?Print|ElegooSlicer|AnycubicSlicer"
    rb"|Cura_SteamEngine|Cura|Simplify3D|ideaMaker|KISSlicer|FlashPrint|Slic3r)",
    re.I,
)
GCODE = re.compile(rb"^\s*(?:[GM]\d{1,3}\b|;\s*FLAVOR:|;\s*HEADER_BLOCK_START)", re.M)
CAD = re.compile(r"(Fusion|Autodesk|Inventor|SolidWorks|Onshape|FreeCAD|Shapr3D|Rhino|Solid Edge|Creo|CATIA)", re.I)
# a 3MF that came from a model site says who designed it or where it came from
SOURCE_KEYS = {"designer", "designeruserid", "designmodelid", "designprofileid", "copyright", "licenseterms", "origin"}
METADATA = re.compile(rb'<metadata\s+name="([^"]{1,64})"[^>]*>([^<]{0,300})</metadata>', re.I)
# print time that slicers put in the names they suggest, like _1h23m or _41m32s
PRINT_TIME = re.compile(r"(?:^|[_ .-])(?:\d+d\d+h(?:\d+m)?|\d+h\d+m(?:\d+s)?|\d+m\d+s)(?=$|[_ .-])", re.I)
CAD_EXPORT = re.compile(r"-(?:Body|Component)\d*$", re.I)
GENERIC = set(
    """base cover lid top bottom button knob cap case box mount holder bracket clip part piece test print
    model design body stand spacer adapter plate ring hook insert handle foot feet leg frame door panel
    shelf tray connector joint hinge pin peg bolt nut screw washer gear wheel arm tube pipe cube block
    sample untitled new copy final draft export output file document image scan sketch drawing""".split()
)


def file_type(path, which=shutil.which, run=subprocess.run):
    """'zip', 'text' or 'other', from the `file` command if it's there, else from the first bytes."""
    if which("file"):
        try:
            out = (
                run(["file", "--brief", "--mime-type", "--", path], capture_output=True, text=True, timeout=10)
                .stdout.strip()
                .lower()
            )
        except (OSError, subprocess.SubprocessError):
            out = ""
        if "zip" in out or "3mf" in out or "3dmanufacturing" in out:
            return "zip"
        if out.startswith("text/"):
            return "text"
        if out and out != "application/octet-stream":
            return "other"
    with open(path, "rb") as f:
        head = f.read(4096)
    if head.startswith(b"PK\x03\x04"):
        return "zip"
    if head and b"\0" not in head:
        try:
            head.decode("utf-8")
            return "text"
        except UnicodeDecodeError:
            pass
    return "other"


def _from_content(path, kind):
    if kind == "text":
        with open(path, "rb") as f:
            head = f.read(HEAD)
        if GCODE.search(head):
            m = SLICERS.search(head)
            by = f" by {m.group(1).decode()}" if m else ""
            return f"a print job sliced{by} for one printer; those are rarely shared as they are"
        return None
    if kind == "other":
        with open(path, "rb") as f:
            if f.read(4) == b"GCDE":
                return "a print job (binary G-code) sliced for one printer; those are rarely shared as they are"
        return None
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            if "3D/3dmodel.model" not in names:
                return None
            with z.open("3D/3dmodel.model") as f:
                head = f.read(HEAD)
    except (zipfile.BadZipFile, OSError, KeyError, RuntimeError):
        return None
    meta = {
        k.decode("utf-8", "replace").lower(): v.decode("utf-8", "replace").strip() for k, v in METADATA.findall(head)
    }
    if any(meta.get(k) for k in SOURCE_KEYS):
        return None  # says where it came from, so it's worth looking for
    if any(re.fullmatch(r"Metadata/plate_\d+\.gcode", n) for n in names):
        return "a sliced print job saved as a 3MF, with nothing saying where the model came from"
    m = CAD.search(meta.get("application", ""))
    if m:
        return f"a 3MF exported from {m.group(1)}, with nothing saying where the model came from"
    return None


def from_name(name):
    """Why a file's name alone says it's probably someone's own, or None."""
    stem = os.path.splitext(name)[0]
    if PRINT_TIME.search(stem):
        return "has a slicer's print time in its name"
    if CAD_EXPORT.search(stem):
        return "named like a part exported from a CAD program"
    if re.sub(r"[\d\s_.()-]+", "", stem).lower() in GENERIC:
        return "too common a name to find by searching"
    return None


def probably_own(path, which=shutil.which):
    """Why this file is probably someone's own work and not worth a web search, or None."""
    try:
        why = _from_content(path, file_type(path, which=which))
    except OSError:
        why = None
    return why or from_name(os.path.basename(path))
