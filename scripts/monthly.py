#!/usr/bin/env python3
"""One month of Bandcamp purchases, end to end.

Downloads the month with bandcamp-downloader into .build/loaded/<YYYY-MM>, flattens it to audio
files only, moves the folder into the iCloud bandcamp_exports folder, then runs sync_library.py to
upload it to R2.

    .venv/bin/python scripts/monthly.py                 # the previous month
    .venv/bin/python scripts/monthly.py 2026-11         # a given month
    .venv/bin/python scripts/monthly.py 2026-11 --skip-download --no-sync
"""

import argparse
import shutil
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOADED = HERE.parent / ".build" / "loaded"
AUDIO = {".aiff", ".aif", ".mp3", ".m4a"}
ICLOUD = Path.home() / "Library/Mobile Documents/com~apple~CloudDocs/bandcamp_exports"
DOWNLOADER = Path.home() / "devel/bandcamp-downloader"


def previous_month() -> str:
    return (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")


def next_month(month: str) -> str:
    first = date.fromisoformat(f"{month}-01")
    return (first.replace(day=28) + timedelta(days=4)).strftime("%Y-%m")


def die(msg: str) -> None:
    sys.exit(f"error: {msg}")


def download(args: argparse.Namespace, out: Path) -> None:
    subprocess.run(
        # run by path, so the downloader's shebang picks the Python that has its dependencies
        [str(args.downloader / "bandcamp-downloader.py"), args.user, "--browser", args.browser, "--format", args.format,
         "--parallel-downloads", str(args.parallel), "--directory", str(out),
         "--download-since", f"{args.month}-01", "--download-until", f"{next_month(args.month)}-01", "--extract"],
        check=True,
    )


def flatten(out: Path) -> list[str]:
    """Move every audio file to the folder root, delete everything else. Returns notes on renamed files."""
    notes = []
    for p in sorted(out.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in AUDIO:
            continue
        # Finder hides dot names and sync_library skips them, e.g. the artist ".Vril"
        name = p.name.lstrip(".")
        dest = out / name
        if p == dest:
            continue
        if dest.exists():
            dest = out / f"{Path(name).stem} ({p.parent.name}){p.suffix}"
        if dest.exists():
            die(f"cannot place {p}: {dest.name} exists too")
        if dest.name != p.name:
            notes.append(f"{p.relative_to(out)} -> {dest.name}")
        p.rename(dest)
    for p in sorted(out.rglob("*"), reverse=True):
        if p.is_file() and p.suffix.lower() not in AUDIO:
            p.unlink()
        elif p.is_dir() and not any(p.iterdir()):
            p.rmdir()
    if leftovers := [p for p in out.iterdir() if p.is_dir()]:
        die(f"folders left after flattening: {leftovers}")
    return notes


def main() -> None:
    ap = argparse.ArgumentParser(description="Download, flatten, move to iCloud and sync to R2 one month of Bandcamp purchases.")
    ap.add_argument("month", nargs="?", default=previous_month(), help="YYYY-MM, default the previous month")
    ap.add_argument("--user", default="duke8585")
    ap.add_argument("--browser", default="brave")
    ap.add_argument("--format", default="aiff-lossless")
    ap.add_argument("--parallel", type=int, default=6, help="parallel downloads")
    ap.add_argument("--icloud", type=Path, default=ICLOUD, help="folder that holds the month folders")
    ap.add_argument("--downloader", type=Path, default=DOWNLOADER, help="bandcamp-downloader checkout")
    ap.add_argument("--skip-download", action="store_true", help="reuse loaded/<month> from an earlier run")
    ap.add_argument("--no-move", action="store_true", help="stop after flattening")
    ap.add_argument("--no-sync", action="store_true", help="move to iCloud but do not upload to R2")
    args = ap.parse_args()
    try:
        next_month(args.month)
    except ValueError:
        die(f"month must be YYYY-MM, got {args.month}")

    out = LOADED / args.month
    dest = args.icloud / args.month
    if dest.exists() and not args.no_move:
        die(f"{dest} exists already, months must not mix")
    if args.skip_download:
        if not out.is_dir():
            die(f"{out} does not exist, run without --skip-download")
    else:
        if out.exists() and any(out.iterdir()):
            die(f"{out} is not empty, months must not mix (use --skip-download to reuse it)")
        out.mkdir(parents=True, exist_ok=True)
        download(args, out)

    notes = flatten(out)
    files = sorted(p.name for p in out.iterdir())
    if not files:
        die(f"no audio in {out}")
    counts = {ext: sum(f.lower().endswith(ext) for f in files) for ext in sorted(AUDIO)}
    print(f"{len(files)} audio files in {out}: " + ", ".join(f"{n} {e[1:]}" for e, n in counts.items() if n))
    for n in notes:
        print(f"  renamed {n}")
    if args.no_move:
        return

    shutil.move(str(out), str(dest))
    print(f"moved to {dest}")
    if args.no_sync:
        return
    subprocess.run([sys.executable, str(HERE / "sync_library.py"), str(args.icloud)], check=True)


if __name__ == "__main__":
    main()
