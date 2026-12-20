"""Mirror the digger tags into Rekordbox as playlists in a `digger` folder of master.db.

One playlist per tag value (`energy 2`, `mood warm`, `bass 1`, `#acid`), so the tags reach the
XDJ through a normal USB export. The script owns only the playlists in that folder whose names
match MANAGED. Every write runs under a lock, with Rekordbox closed, after a verified backup, in
one commit, and is checked afterwards. A failed check restores the backup.
"""

import argparse
import fcntl
import hashlib
import re
import shutil
import sys
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

from pydantic import BaseModel
from pyrekordbox import MasterDatabase
from pyrekordbox.config import get_config
from pyrekordbox.masterdb import models
from pyrekordbox.utils import get_rekordbox_pid
from sqlalchemy import text

from write_tags import Tags, library_key, load_library, load_tags

FOLDER = "digger"
SCALES = ["energy 1", "energy 2", "energy 3", "mood warm", "mood cold", "bass 1", "bass 2", "bass 3"]
MANAGED = re.compile(r"^(energy [123]|mood (warm|cold)|bass [123]|#[a-z0-9]+)$")
DB_FILES = ("master.db", "master.db-wal", "master.db-shm", "masterPlaylists6.xml")
DEFAULT_BACKUPS = Path.home() / "Library/Application Support/digger/rekordbox-backups"
KEEP_BACKUPS = 30
PLAYLIST, FOLDER_ATTR = 0, 1


class Track(BaseModel):
    content_id: str
    path: str


class Plan(BaseModel):
    create_folder: bool = False
    create: dict[str, list[str]] = {}
    refill: dict[str, list[str]] = {}
    delete: list[str] = []
    reorder: bool = False
    unmanaged: list[str] = []

    def empty(self) -> bool:
        return not (self.create_folder or self.create or self.refill or self.delete or self.reorder)


class SyncError(Exception):
    pass


def playlist_names(t: Tags) -> list[str]:
    scales = [f"{k} {v}" for k, v in (("energy", t.energy), ("mood", t.mood), ("bass", t.bassweight)) if v]
    return scales + [f"#{f}" for f in t.free]


def desired(tracks: list[Track], library: dict[tuple[str, str], str], tags: dict[str, Tags]) -> dict[str, list[str]]:
    """Playlist name to ContentIDs, playlists in SCALES order then free tags A-Z, tracks by month then file name."""
    out = defaultdict(list)
    for tr in sorted(tracks, key=lambda t: (library_key(Path(t.path)), t.content_id)):
        t = tags.get(library.get(library_key(Path(tr.path)), ""))
        for name in playlist_names(t) if t else []:
            out[name].append(tr.content_id)
    return {n: out[n] for n in sorted(out, key=lambda n: (0, SCALES.index(n), "") if n in SCALES else (1, 0, n))}


def diff(current: dict[str, list[str]], want: dict[str, list[str]], folder_exists: bool) -> Plan:
    """`current` is the folder's children in Seq order, as name to ContentIDs."""
    unmanaged = [n for n in current if n not in want and not MANAGED.match(n)]
    delete = [n for n in current if n not in want and MANAGED.match(n)]
    kept = [n for n in current if n not in delete]
    final = list(want) + unmanaged
    return Plan(
        create_folder=not folder_exists,
        create={n: c for n, c in want.items() if n not in current},
        refill={n: c for n, c in want.items() if n in current and current[n] != c},
        delete=delete,
        reorder=kept != [n for n in final if n in current],
        unmanaged=unmanaged,
    )


def find_folder(db: MasterDatabase) -> Optional[models.DjmdPlaylist]:
    found = db.get_playlist(Name=FOLDER, Attribute=FOLDER_ATTR).all()
    if len(found) > 1:
        raise SyncError(f"{len(found)} playlist folders named '{FOLDER}', keep one")
    return found[0] if found else None


def children(folder: Optional[models.DjmdPlaylist]) -> dict[str, models.DjmdPlaylist]:
    out: dict[str, models.DjmdPlaylist] = {}
    for p in sorted(folder.Children, key=lambda p: p.Seq) if folder else []:
        if p.Name in out:
            raise SyncError(f"two entries named '{p.Name}' in '{FOLDER}', rename or delete one")
        out[p.Name] = p
    return out


def read_current(folder: Optional[models.DjmdPlaylist]) -> dict[str, list[str]]:
    return {
        n: [s.ContentID for s in sorted(p.Songs, key=lambda s: s.TrackNo)] if p.Attribute == PLAYLIST else []
        for n, p in children(folder).items()
    }


def subtree_ids(folder: Optional[models.DjmdPlaylist]) -> set[str]:
    ids, todo = set(), [folder] if folder else []
    while todo:
        p = todo.pop()
        ids.add(p.ID)
        todo.extend(p.Children)
    return ids


def outside_fingerprint(db: MasterDatabase, folder: Optional[models.DjmdPlaylist]) -> str:
    """Hash of everything a playlist sync must not touch: other playlists, their entries, tracks, cues, My Tags."""
    ours = subtree_ids(folder)
    h = hashlib.sha256()
    for p in db.query(models.DjmdPlaylist).order_by(models.DjmdPlaylist.ID):
        if p.ID not in ours:
            h.update(repr((p.ID, p.ParentID, p.Seq, p.Name, p.Attribute, p.SmartList)).encode())
    for s in db.query(models.DjmdSongPlaylist).order_by(models.DjmdSongPlaylist.ID):
        if s.PlaylistID not in ours:
            h.update(repr((s.ID, s.PlaylistID, s.ContentID, s.TrackNo)).encode())
    for m in (models.DjmdContent, models.DjmdCue, models.DjmdMyTag, models.DjmdSongMyTag):
        for row in db.query(m.ID, m.rb_local_usn, m.updated_at).order_by(m.ID):
            h.update(repr(tuple(row)).encode())
    return h.hexdigest()


def apply(db: MasterDatabase, plan: Plan, want: dict[str, list[str]]) -> None:
    folder = find_folder(db) or db.create_playlist_folder(FOLDER)
    kids = children(folder)
    for name in plan.delete:
        db.delete_playlist(kids.pop(name))
    for name, cids in plan.refill.items():
        # remove_from_playlist commits on its own, so delete the rows directly and keep one commit
        for s in list(kids[name].Songs):
            db.delete(s)
        db.flush()
        for cid in cids:
            db.add_to_playlist(kids[name], cid)
    for name, cids in plan.create.items():
        kids[name] = db.create_playlist(name, parent=folder)
        for cid in cids:
            db.add_to_playlist(kids[name], cid)
    for seq, name in enumerate(list(want) + plan.unmanaged, 1):
        if kids[name].Seq != seq:
            kids[name].Seq = seq
    db.commit()


def verify(db_path: Path, want: dict[str, list[str]], fingerprint: str) -> None:
    with open_db(db_path) as db:
        if (r := db.session.execute(text("PRAGMA integrity_check")).fetchall()) != [("ok",)]:
            raise SyncError(f"integrity_check: {r}")
        folder = find_folder(db)
        ours = {n: c for n, c in read_current(folder).items() if n in want or MANAGED.match(n)}
        if list(ours.items()) != list(want.items()):
            raise SyncError("digger playlists differ from the plan after commit")
        if outside_fingerprint(db, folder) != fingerprint:
            raise SyncError("something outside the digger folder changed")
        if db.playlist_xml is not None and any(db.playlist_xml.get(i) is None for i in subtree_ids(folder)):
            raise SyncError("masterPlaylists6.xml is missing a digger playlist")


@contextmanager
def open_db(db_path: Path):
    db = MasterDatabase(path=db_path)
    try:
        yield db
    finally:
        db.close()
        db.engine.dispose()


@contextmanager
def lock(backup_root: Path):
    backup_root.mkdir(parents=True, exist_ok=True)
    with open(backup_root / "sync.lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncError("another sync_playlists run holds the lock")
        yield


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def backup(db_dir: Path, backup_root: Path) -> Path:
    dest = backup_root / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest.mkdir(parents=True)
    for name in DB_FILES:
        if (db_dir / name).exists():
            shutil.copy2(db_dir / name, dest / name)
            if sha256(db_dir / name) != sha256(dest / name):
                raise SyncError(f"backup copy of {name} differs from the original")
    for old in sorted(p for p in backup_root.iterdir() if p.is_dir())[:-KEEP_BACKUPS]:
        shutil.rmtree(old)
    return dest


def restore(bak: Path, db_dir: Path) -> None:
    for name in DB_FILES:
        if (bak / name).exists():
            shutil.copy2(bak / name, db_dir / name)
        else:
            (db_dir / name).unlink(missing_ok=True)


def print_plan(plan: Plan, current: dict[str, list[str]]) -> None:
    if plan.create_folder:
        print(f"+ folder {FOLDER}")
    for n, c in plan.create.items():
        print(f"+ {FOLDER}/{n}: {len(c)} tracks")
    for n, c in plan.refill.items():
        added, removed = len(set(c) - set(current[n])), len(set(current[n]) - set(c))
        print(f"~ {FOLDER}/{n}: {len(current[n])} -> {len(c)} tracks (+{added} -{removed})")
    for n in plan.delete:
        print(f"- {FOLDER}/{n}: {len(current[n])} tracks")
    if plan.reorder:
        print(f"~ {FOLDER}: reorder playlists")
    for n in plan.unmanaged:
        print(f"  {FOLDER}/{n}: not managed, kept", file=sys.stderr)


def sync(db_path: Path, tags: dict[str, Tags], library: dict[tuple[str, str], str], backup_root: Path, dry_run: bool) -> Plan:
    with lock(backup_root):
        if get_rekordbox_pid():
            raise SyncError("Rekordbox is running, quit it first")
        with open_db(db_path) as db:
            folder = find_folder(db)
            current = read_current(folder)
            tracks = [Track(content_id=str(c.ID), path=c.FolderPath or "") for c in db.get_content()]
            want = desired(tracks, library, tags)
            plan = diff(current, want, folder is not None)
            fingerprint = outside_fingerprint(db, folder)
        matched = {library.get(library_key(Path(t.path))) for t in tracks}
        print(f"{len(set(tags) - matched)} tagged tracks not in Rekordbox", file=sys.stderr)
        print_plan(plan, current)
        if plan.empty() or dry_run:
            print("digger playlists up to date" if plan.empty() else "dry run, nothing written")
            return plan
        bak = backup(db_path.parent, backup_root)
        try:
            with open_db(db_path) as db:
                apply(db, plan, want)
            verify(db_path, want, fingerprint)
        except BaseException:
            restore(bak, db_path.parent)
            print(f"restored {db_path.parent} from {bak}", file=sys.stderr)
            raise
        print(f"written, backup in {bak}")
        return plan


def main() -> None:
    ap = argparse.ArgumentParser(description="Mirror digger tags into Rekordbox playlists in a 'digger' folder.")
    ap.add_argument("--db", type=Path, help="master.db to write (default: the live Rekordbox library)")
    ap.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")
    ap.add_argument("--tags", type=Path, help="tags JSON instead of querying D1")
    ap.add_argument("--library", type=Path, help="library.json instead of fetching it from R2")
    ap.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUPS)
    args = ap.parse_args()
    db_path = args.db or Path((get_config("rekordbox7") or get_config("rekordbox6"))["db_path"])
    try:
        sync(db_path, load_tags(args.tags), load_library(args.library), args.backup_dir, args.dry_run)
    except SyncError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
