import argparse
import json
import re
import subprocess
import sys
import tempfile
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from pathlib import Path
from typing import Literal, Optional

from mutagen import File as MutagenFile
from mutagen.id3 import COMM, TXXX
from pydantic import BaseModel, field_validator

from sync_library import audio_id

ROOT = Path(__file__).resolve().parent.parent
AUDIO_EXT = {".aiff", ".aif", ".mp3"}
TOKEN = re.compile(r"(^|\s)#([a-z0-9]+)(?::([a-z0-9]+))?(?=\s|$)")
SCALES = {"energy": {"1", "2", "3"}, "mood": {"warm", "cold"}, "bassweight": {"1", "2", "3"}}
COMM_KEY = "COMM::eng"
TXXX_KEY = "TXXX:comment"


class Tags(BaseModel):
    id: str
    energy: Optional[Literal[1, 2, 3]] = None
    mood: Optional[Literal["warm", "cold"]] = None
    bassweight: Optional[Literal[1, 2, 3]] = None
    free: list[str] = []
    updated_at: int

    @field_validator("free", mode="before")
    @classmethod
    def parse_free(cls, v):
        return json.loads(v) if isinstance(v, str) else v

    def tokens(self) -> list[str]:
        scales = [f"#{k}:{v}" for k, v in (("energy", self.energy), ("mood", self.mood), ("bassweight", self.bassweight)) if v]
        return scales + [f"#{f}" for f in self.free]


def library_key(path: Path) -> tuple[str, str]:
    """macOS hands out file names as NFC or NFD depending on the API, so compare them normalized."""
    return unicodedata.normalize("NFC", path.parent.name[:7]), unicodedata.normalize("NFC", path.name)


class LibraryTrack(BaseModel):
    id: str
    month: str
    filename: str


class Status(str, Enum):
    CHANGED = "changed"
    UNCHANGED = "unchanged"
    UNTAGGED = "untagged"
    NOT_IN_LIBRARY = "not in library"
    HASH_MISMATCH = "hash mismatch"


class FrameEdit(BaseModel):
    key: str
    before: str
    after: str
    kept: list[str]


class Plan(BaseModel):
    path: Path
    status: Status
    detail: str = ""
    edits: list[FrameEdit] = []


def rewrite(comment: str, tags: Tags) -> tuple[str, list[str]]:
    """Replace digger's tokens, keep other text. A scale token with an unknown value stays and is reported."""
    kept: list[str] = []

    def drop(m: re.Match) -> str:
        key, value = m[2], m[3]
        if key in SCALES and value is not None and value not in SCALES[key]:
            kept.append(m[0].strip())
            return m[0]
        return " "

    rest = re.sub(r"\s+", " ", TOKEN.sub(drop, comment)).strip()
    return " ".join(filter(None, [rest, *tags.tokens()])), kept


def frame_keys(path: Path, mp3_frame: str) -> list[str]:
    if path.suffix.lower() != ".mp3":
        return [COMM_KEY]
    return {"comm": [COMM_KEY], "txxx": [TXXX_KEY], "both": [COMM_KEY, TXXX_KEY]}[mp3_frame]


def frame_text(tags, key: str) -> str:
    frame = tags.get(key) if tags else None
    return "".join(str(t) for t in frame.text) if frame else ""


def plan(path: Path, library: dict[tuple[str, str], str], tags: dict[str, Tags], mp3_frame: str) -> Plan:
    expected = library.get(library_key(path))
    if expected is None:
        return Plan(path=path, status=Status.NOT_IN_LIBRARY)
    actual = audio_id(path)
    if actual != expected:
        return Plan(path=path, status=Status.HASH_MISMATCH, detail=f"library {expected}, file {actual}")
    t = tags.get(expected)
    if t is None:
        return Plan(path=path, status=Status.UNTAGGED)
    id3 = MutagenFile(path).tags
    edits = []
    for key in frame_keys(path, mp3_frame):
        before = frame_text(id3, key)
        after, kept = rewrite(before, t)
        edits.append(FrameEdit(key=key, before=before, after=after, kept=kept))
    status = Status.CHANGED if any(e.before != e.after for e in edits) else Status.UNCHANGED
    return Plan(path=path, status=status, edits=edits)


def write(p: Plan) -> None:
    f = MutagenFile(p.path)
    if f.tags is None:
        f.add_tags()
    version = f.tags.version[1] if f.tags.version[1] in (3, 4) else 4
    for e in p.edits:
        if e.before == e.after:
            continue
        f.tags.delall(e.key)
        if e.key == COMM_KEY:
            f.tags.add(COMM(encoding=3, lang="eng", desc="", text=[e.after]))
        else:
            f.tags.add(TXXX(encoding=3, desc="comment", text=[e.after]))
    f.save(v2_version=version)


def wrangler(*args: str) -> str:
    return subprocess.run(["npx", "wrangler", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout


def load_tags(path: Optional[Path]) -> dict[str, Tags]:
    if path:
        raw = json.loads(path.read_text())
    else:
        raw = json.loads(wrangler("d1", "execute", "digger", "--remote", "--json", "--command", "select * from tags"))
    rows = raw[0]["results"] if raw and isinstance(raw[0], dict) and "results" in raw[0] else raw
    return {r["id"]: Tags.model_validate(r) for r in rows}


def load_library(path: Optional[Path]) -> dict[tuple[str, str], str]:
    if path is None:
        path = Path(tempfile.mkdtemp()) / "library.json"
        wrangler("r2", "object", "get", "digger/library.json", "--remote", "--file", str(path))
    tracks = [LibraryTrack.model_validate(t) for t in json.loads(path.read_text())["tracks"]]
    return {library_key(Path(t.month) / t.filename): t.id for t in tracks}


def main() -> None:
    ap = argparse.ArgumentParser(description="Write digger tags from D1 into the Comments field of the files in month folders.")
    ap.add_argument("folders", nargs="+", type=Path)
    ap.add_argument("--dry-run", action="store_true", help="print the before and after of each changed file, write nothing")
    ap.add_argument("--mp3-frame", choices=["comm", "txxx", "both"], default="comm", help="mp3 frame to write; the other is left untouched")
    ap.add_argument("--tags", type=Path, help="tags JSON instead of querying D1 (rows, or wrangler --json output)")
    ap.add_argument("--library", type=Path, help="library.json instead of fetching it from R2")
    args = ap.parse_args()

    tags = load_tags(args.tags)
    library = load_library(args.library)
    files = sorted(p for d in args.folders for p in d.iterdir() if p.suffix.lower() in AUDIO_EXT)
    with ThreadPoolExecutor(max_workers=8) as pool:
        plans = list(pool.map(lambda p: plan(p, library, tags, args.mp3_frame), files))

    changed = [p for p in plans if p.status == Status.CHANGED]
    for p in plans:
        if p.status in (Status.HASH_MISMATCH, Status.NOT_IN_LIBRARY):
            print(f"SKIP {p.status.value}: {p.path} {p.detail}".rstrip(), file=sys.stderr)
        for e in p.edits:
            if e.kept:
                print(f"KEPT unknown tokens {' '.join(e.kept)}: {p.path} [{e.key}]", file=sys.stderr)

    if args.dry_run:
        for p in changed:
            print(f"\n{p.path.parent.name}/{p.path.name}")
            for e in p.edits:
                if e.before != e.after:
                    print(f"  [{e.key}]\n  - {e.before or '(empty)'}\n  + {e.after or '(empty)'}")
    else:
        for p in changed:
            write(p)
            if audio_id(p.path) != library[library_key(p.path)]:
                sys.exit(f"audio hash changed after write, stopping: {p.path}")
        print("\nChanged files:")
        for p in changed:
            print(p.path)

    counts = {s: sum(p.status == s for p in plans) for s in Status}
    print("\n" + ", ".join(f"{n} {s.value}" for s, n in counts.items()), file=sys.stderr)


if __name__ == "__main__":
    main()
