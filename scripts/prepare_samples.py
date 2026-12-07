import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mutagen import File as MutagenFile

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / ".build"
AUDIO_EXT = {".aiff", ".aif", ".mp3"}
BANDCAMP = re.compile(r"https?://[a-z0-9-]+\.bandcamp\.com\S*")


def audio_id(path: Path) -> str:
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a", "-f", "hash", "-hash", "sha256", "-"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return out.removeprefix("SHA256=")[:16]


def transcode(src: Path, dst: Path) -> None:
    if dst.exists():
        return
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(src), "-map", "0:a", "-c:a", "aac_at", "-b:a", "128k",
         "-movflags", "+faststart", str(dst)],
        check=True,
    )


def first(tags, *keys: str) -> str:
    for key in keys:
        value = tags.get(key)
        if value:
            return str(value.text[0]) if hasattr(value, "text") else str(value[0])
    return ""


def track(path: Path) -> dict:
    f = MutagenFile(path)
    tags = f.tags or {}
    comment = first(tags, "COMM::eng", "TXXX:comment")
    tid = audio_id(path)
    transcode(path, OUT / "audio" / f"{tid}.m4a")
    match = BANDCAMP.search(comment)
    return {
        "id": tid,
        "title": first(tags, "TIT2") or path.stem,
        "artist": first(tags, "TPE1"),
        "album": first(tags, "TALB"),
        "label": "",
        "bpm": None,
        "key": None,
        "duration": round(f.info.length),
        "month": path.parent.name[:7],
        "format": path.suffix.lstrip(".").lower(),
        "filename": path.name,
        "comment": comment,
        "bandcamp_url": match.group(0) if match else None,
    }


def main(folders: list[str]) -> None:
    (OUT / "audio").mkdir(parents=True, exist_ok=True)
    files = sorted(p for d in folders for p in Path(d).iterdir() if p.suffix.lower() in AUDIO_EXT)
    with ThreadPoolExecutor(max_workers=8) as pool:
        tracks = list(pool.map(track, files))
    tracks.sort(key=lambda t: (t["month"], t["artist"].lower(), t["title"].lower()), reverse=False)
    (OUT / "library.json").write_text(json.dumps({"tracks": tracks}, ensure_ascii=False, indent=1))
    print(f"{len(tracks)} tracks, {len({t['id'] for t in tracks})} unique ids")


if __name__ == "__main__":
    main(sys.argv[1:])
