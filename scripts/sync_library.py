from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path

from mutagen import File as MutagenFile

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / ".build"
AUDIO_EXT = {".aiff", ".aif", ".mp3", ".m4a"}
BANDCAMP = re.compile(r"https?://[a-z0-9-]+\.bandcamp\.com\S*")
MONTH_DIR = re.compile(r"^\d{4}-\d{2}")
SF_DATALESS = 0x40000000
WORKERS = 8
DOWNLOAD_TIMEOUT_S = 300


@dataclass
class Track:
    id: str
    title: str
    artist: str
    album: str
    label: str
    bpm: int | None
    key: str | None
    duration: int
    month: str
    format: str
    filename: str
    comment: str
    bandcamp_url: str | None


def audio_id(path: Path) -> str:
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a", "-f", "hash", "-hash", "sha256", "-"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return out.removeprefix("SHA256=")[:16]


def transcode(src: Path, dst: Path) -> None:
    if dst.exists():
        return
    tmp = dst.with_suffix(".part.m4a")
    # aac_at refuses sample rates above 48 kHz, and some purchases are 96 kHz
    resample = ["-ar", "48000"] if MutagenFile(src).info.sample_rate > 48000 else []
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(src), "-map", "0:a", *resample, "-c:a", "aac_at", "-b:a", "128k",
         "-movflags", "+faststart", str(tmp)],
        check=True,
    )
    tmp.rename(dst)


def first(tags, *keys: str) -> str:
    for key in keys:
        value = tags.get(key)
        if value:
            return str(value.text[0]) if hasattr(value, "text") else str(value[0])
    return ""


def read_comment(tags) -> str:
    return first(tags, "COMM::eng", "TXXX:comment", "\xa9cmt")


def placeholder(path: Path) -> Path:
    return path.with_name(f".{path.name}.icloud")


def is_evicted(path: Path) -> bool:
    if placeholder(path).exists():
        return True
    return path.exists() and bool(os.stat(path).st_flags & SF_DATALESS)


def materialize(path: Path) -> None:
    if not is_evicted(path):
        return
    subprocess.run(["brctl", "download", str(path)], check=True, capture_output=True)
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT_S
    while is_evicted(path) or not path.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"iCloud download timed out after {DOWNLOAD_TIMEOUT_S}s")
        time.sleep(1)


def evict(path: Path) -> None:
    """Hand a file back to iCloud, so a full sync never holds more than the files in flight."""
    subprocess.run(["brctl", "evict", str(path)], capture_output=True)


def month_folders(root: Path) -> list[Path]:
    return [d for d in sorted(root.iterdir()) if d.is_dir() and MONTH_DIR.match(d.name)]


def audio_files(folder: Path) -> list[Path]:
    names = set()
    for p in folder.iterdir():
        name = p.name
        if name.startswith(".") and name.endswith(".icloud"):
            name = name[1:-len(".icloud")]
        if not name.startswith(".") and Path(name).suffix.lower() in AUDIO_EXT:
            names.add(name)
    return [folder / n for n in sorted(names)]


class TrackCache:
    """Tracks keyed by path, size and mtime. A hit needs no download from iCloud, because an evicted file keeps its size and mtime."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.data: dict[str, dict] = json.loads(path.read_text()) if path.exists() else {}

    def get(self, path: Path) -> Track | None:
        st = path.stat()
        with self.lock:
            hit = self.data.get(str(path.resolve()))
        if hit and hit["size"] == st.st_size and hit["mtime_ns"] == st.st_mtime_ns:
            return Track(**hit["track"])
        return None

    def put(self, path: Path, track: Track) -> None:
        st = path.stat()
        with self.lock:
            self.data[str(path.resolve())] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "track": asdict(track)}
            if len(self.data) % 25 == 0:
                self._save()

    def save(self) -> None:
        with self.lock:
            self._save()

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1))
        tmp.rename(self.path)


def read_track(path: Path, cache: TrackCache) -> tuple[Track, bool]:
    if path.exists() and (hit := cache.get(path)):
        return hit, True
    materialize(path)
    f = MutagenFile(path)
    tags = f.tags or {}
    comment = read_comment(tags)
    match = BANDCAMP.search(comment)
    track = Track(
        id=audio_id(path),
        title=first(tags, "TIT2", "\xa9nam") or path.stem,
        artist=first(tags, "TPE1", "\xa9ART"),
        album=first(tags, "TALB", "\xa9alb"),
        label="",
        bpm=None,
        key=None,
        duration=round(f.info.length),
        month=path.parent.name[:7],
        format=path.suffix.lstrip(".").lower(),
        filename=path.name,
        comment=comment,
        bandcamp_url=match.group(0) if match else None,
    )
    cache.put(path, track)
    return track, False


def put(bucket: str, key: str, file: Path, remote: bool, env: str | None) -> None:
    cmd = ["npx", "wrangler", "r2", "object", "put", f"{bucket}/{key}", "--file", str(file),
           "--remote" if remote else "--local"]
    if env:
        cmd += ["--env", env]
    subprocess.run(cmd, cwd=ROOT, check=True, capture_output=True, text=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="Sync a Bandcamp library of month folders into R2.")
    ap.add_argument("root", type=Path)
    ap.add_argument("--env", choices=["dev"], help="use the dev bucket")
    ap.add_argument("--local", action="store_true", help="write to the local wrangler bucket instead of remote")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    bucket = "digger-dev" if args.env == "dev" else "digger"
    remote = not args.local
    target = "remote" if remote else "local"
    resume_file = OUT / f"uploaded-{bucket}-{target}.txt"
    (OUT / "audio").mkdir(parents=True, exist_ok=True)

    files = [p for d in month_folders(args.root.expanduser()) for p in audio_files(d)]
    cache = TrackCache(OUT / "track-cache.json")
    failures: list[str] = []
    t0 = time.monotonic()
    uploaded = set(resume_file.read_text().split()) if resume_file.exists() else set()
    started: set[str] = set()
    started_lock = threading.Lock()

    def load(p: Path):
        # download, hash, transcode and evict in one pass, so the disk holds only the files in flight
        try:
            was_evicted = is_evicted(p)
            track, cached = read_track(p, cache)
            with started_lock:
                first_of_id = track.id not in started
                started.add(track.id)
            if not cached and not args.dry_run and track.id not in uploaded and first_of_id:
                transcode(p, OUT / "audio" / f"{track.id}.m4a")
            if was_evicted:
                evict(p)
            return p, track, cached
        except Exception as e:
            failures.append(f"{p}: {e}")
            return None

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        loaded = [r for r in pool.map(load, files) if r]
    cache.save()
    tracks = [t for _, t, _ in loaded]
    hashed = sum(1 for _, _, cached in loaded if not cached)
    print(f"{len(files)} files, {len(loaded)} read, {hashed} hashed, {len(failures)} failed ({time.monotonic() - t0:.1f}s)")

    src_by_id: dict[str, Path] = {}
    for p, t, _ in loaded:
        src_by_id.setdefault(t.id, p)

    todo = [i for i in sorted(src_by_id) if i not in uploaded]
    to_transcode = [i for i in todo if not (OUT / "audio" / f"{i}.m4a").exists()]
    print(f"{len(src_by_id)} unique ids, {len(src_by_id) - len(todo)} already uploaded to {bucket} ({target}), "
          f"{len(to_transcode)} to transcode, {len(todo)} to upload")

    tracks.sort(key=lambda t: (t.month, t.artist.lower(), t.title.lower()))
    library = OUT / "library.json"
    library.write_text(json.dumps({"tracks": [asdict(t) for t in tracks]}, ensure_ascii=False, indent=1))

    if args.dry_run:
        for f in failures:
            print("FAILED", f, file=sys.stderr)
        return 1 if failures else 0

    lock = threading.Lock()

    def encode(tid: str) -> None:
        try:
            was_evicted = is_evicted(src_by_id[tid])
            materialize(src_by_id[tid])
            transcode(src_by_id[tid], OUT / "audio" / f"{tid}.m4a")
            if was_evicted:
                evict(src_by_id[tid])
        except Exception as e:
            failures.append(f"{tid}: transcode failed: {e}")

    def ship(tid: str) -> None:
        try:
            put(bucket, f"audio/{tid}.m4a", OUT / "audio" / f"{tid}.m4a", remote, args.env)
        except subprocess.CalledProcessError as e:
            failures.append(f"{tid}: {(e.stderr or str(e)).strip()[-300:]}")
            return
        with lock, resume_file.open("a") as fh:
            fh.write(tid + "\n")
        (OUT / "audio" / f"{tid}.m4a").unlink()

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        list(pool.map(encode, to_transcode))
    ready = [i for i in todo if (OUT / "audio" / f"{i}.m4a").exists()]
    # parallel local puts collide on wrangler's sqlite state (SQLITE_BUSY)
    with ThreadPoolExecutor(max_workers=WORKERS if remote else 1) as pool:
        list(pool.map(ship, ready))

    for f in failures:
        print("FAILED", f, file=sys.stderr)
    if failures:
        print(f"{len(failures)} failures, library.json not uploaded", file=sys.stderr)
        return 1
    put(bucket, "library.json", library, remote, args.env)
    print(f"uploaded {len(todo)} audio files and library.json ({len(tracks)} tracks) in {time.monotonic() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
