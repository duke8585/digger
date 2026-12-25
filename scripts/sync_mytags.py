"""Mirror the digger tags into Rekordbox as native My Tags in a `digger` column of master.db.

Rekordbox's My Tag panel has four fixed columns (up to 50 tags each). By default this script owns
one column named `digger` — renaming an unused `Untitled Column` on first run — and leaves the
other three columns untouched. Within `digger`, it manages only tags whose names match MANAGED
(`energy 1..3`, `mood warm/cold`, `bass 1..3`, `#free`), preserving any other tags in that column.
Every write runs under a lock, with Rekordbox closed, after a verified backup, in one commit, and
is checked afterwards. A failed check restores the backup.
"""

import argparse
import hashlib
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Optional
from uuid import uuid4

from pydantic import BaseModel
from pyrekordbox import MasterDatabase
from pyrekordbox.config import get_config
from pyrekordbox.masterdb import models
from pyrekordbox.utils import get_rekordbox_pid
from sqlalchemy import text

from sync_playlists import (
    DB_FILES,
    DEFAULT_BACKUPS,
    MANAGED,
    SyncError,
    Track,
    backup,
    desired,
    lock,
    open_db,
    restore,
    sha256,
)
from write_tags import Tags, library_key, load_library, load_tags

COLUMN = "digger"
FALLBACK_COLUMNS = ("Untitled Column",)
MAX_TAGS_PER_COLUMN = 50
TAG_ATTR, SECTION_ATTR = 0, 1


class Plan(BaseModel):
    column: str = COLUMN
    rename_column: Optional[str] = None
    create: dict[str, list[str]] = {}
    add: dict[str, list[str]] = {}
    remove: dict[str, list[str]] = {}
    delete: list[str] = []
    reorder: bool = False
    unmanaged: list[str] = []

    def empty(self) -> bool:
        return not (self.rename_column or self.create or self.add or self.remove or self.delete or self.reorder)


def is_alive(row) -> bool:
    return not row.rb_local_deleted


def root_columns(db: MasterDatabase) -> list[models.DjmdMyTag]:
    rows = (
        db.query(models.DjmdMyTag)
        .filter_by(ParentID="root", Attribute=SECTION_ATTR)
        .order_by(models.DjmdMyTag.Seq, models.DjmdMyTag.ID)
        .all()
    )
    return [r for r in rows if is_alive(r)]


def active_children(column: models.DjmdMyTag) -> dict[str, models.DjmdMyTag]:
    out: dict[str, models.DjmdMyTag] = {}
    kids = [c for c in column.Children if is_alive(c) and c.Attribute == TAG_ATTR]
    for t in sorted(kids, key=lambda c: (c.Seq or 0, c.ID)):
        if t.Name in out:
            raise SyncError(f"two My Tags named '{t.Name}' in '{column.Name}', rename or delete one")
        out[t.Name] = t
    return out


def column_usage_count(db: MasterDatabase, column: models.DjmdMyTag) -> int:
    tag_ids = [t.ID for t in active_children(column).values()]
    if not tag_ids:
        return 0
    rows = db.query(models.DjmdSongMyTag).filter(models.DjmdSongMyTag.MyTagID.in_(tag_ids)).all()
    return sum(1 for r in rows if is_alive(r))


def find_column(db: MasterDatabase, column_name: str = COLUMN) -> tuple[models.DjmdMyTag, Optional[str]]:
    """Return (column, rename_from). Never creates a 5th root column or overwrites a used column."""
    cols = root_columns(db)
    matches = [c for c in cols if c.Name == column_name]
    if len(matches) > 1:
        raise SyncError(f"{len(matches)} My Tag columns named '{column_name}', keep one")
    if matches:
        return matches[0], None
    for fallback in FALLBACK_COLUMNS:
        for c in cols:
            if c.Name == fallback and column_usage_count(db, c) == 0:
                return c, c.Name
    names = ", ".join(f"'{c.Name}'" for c in cols) or "none"
    raise SyncError(
        f"no My Tag column named '{column_name}' and no unused 'Untitled Column' to rename "
        f"(existing columns: {names}); free a column in Rekordbox or pass --column <name>"
    )


def read_current(column: models.DjmdMyTag) -> dict[str, set[str]]:
    return {
        name: {str(s.ContentID) for s in tag.MyTags if is_alive(s)}
        for name, tag in active_children(column).items()
    }


def diff(
    current: dict[str, set[str]],
    want: dict[str, list[str]],
    column: str = COLUMN,
    rename_column: Optional[str] = None,
) -> Plan:
    """`current` is the column's child My Tags in Seq order, as name to ContentID set."""
    unmanaged = [n for n in current if n not in want and not MANAGED.match(n)]
    if len(want) + len(unmanaged) > MAX_TAGS_PER_COLUMN:
        raise SyncError(
            f"column '{column}' would have {len(want) + len(unmanaged)} My Tags "
            f"(Rekordbox limit is {MAX_TAGS_PER_COLUMN}); reduce tags in '{column}'"
        )
    delete = [n for n in current if n not in want and MANAGED.match(n)]
    create = {n: c for n, c in want.items() if n not in current}
    add: dict[str, list[str]] = {}
    remove: dict[str, list[str]] = {}
    for n, cids in want.items():
        if n not in current:
            continue
        want_set = set(cids)
        to_add = [c for c in cids if c not in current[n]]
        to_remove = sorted(current[n] - want_set)
        if to_add:
            add[n] = to_add
        if to_remove:
            remove[n] = to_remove
    kept = [n for n in current if n not in delete]
    final = list(want) + unmanaged
    return Plan(
        column=column,
        rename_column=rename_column,
        create=create,
        add=add,
        remove=remove,
        delete=delete,
        reorder=kept != [n for n in final if n in current],
        unmanaged=unmanaged,
    )


def outside_fingerprint(db: MasterDatabase, column: models.DjmdMyTag) -> str:
    """Hash of everything a My Tag sync must not touch: other columns, unmanaged tags/links, playlists, tracks, cues."""
    kids = active_children(column)
    managed_tag_ids = {t.ID for name, t in kids.items() if MANAGED.match(name)}
    unmanaged_tag_ids = {t.ID for name, t in kids.items() if not MANAGED.match(name)}
    h = hashlib.sha256()
    for t in db.query(models.DjmdMyTag).order_by(models.DjmdMyTag.ID):
        if t.ID == column.ID:
            h.update(repr((t.ID, t.ParentID, t.Seq, t.Attribute, t.rb_local_deleted)).encode())
        elif t.ID in unmanaged_tag_ids:
            h.update(repr((t.ID, t.ParentID, t.Name, t.Attribute, t.rb_local_deleted)).encode())
        elif t.ID not in managed_tag_ids:
            h.update(
                repr((t.ID, t.ParentID, t.Seq, t.Name, t.Attribute, t.rb_local_deleted, t.rb_local_usn, t.updated_at)).encode()
            )
    for s in db.query(models.DjmdSongMyTag).order_by(models.DjmdSongMyTag.ID):
        if s.MyTagID not in managed_tag_ids:
            h.update(repr((s.ID, s.MyTagID, s.ContentID, s.TrackNo, s.rb_local_deleted, s.rb_local_usn, s.updated_at)).encode())
    for m in (models.DjmdContent, models.DjmdCue, models.DjmdPlaylist, models.DjmdSongPlaylist):
        for row in db.query(m.ID, m.rb_local_usn, m.updated_at).order_by(m.ID):
            h.update(repr(tuple(row)).encode())
    return h.hexdigest()


def new_mytag_id(db: MasterDatabase) -> str:
    existing = {str(r[0]) for r in db.query(models.DjmdMyTag.ID)}
    while True:
        candidate = str(db.generate_unused_id(models.DjmdMyTag, is_28_bit=True))
        if candidate not in existing:
            return candidate


def apply(db: MasterDatabase, column_name: str, plan: Plan, want: dict[str, list[str]]) -> None:
    col, _ = find_column(db, column_name)
    now = datetime.now()
    if plan.rename_column is not None:
        col.Name = column_name
        col.updated_at = now
    kids = active_children(col)

    for name in plan.delete:
        tag = kids.pop(name)
        for s in list(tag.MyTags):
            db.delete(s)
        db.flush()
        db.delete(tag)

    for name, cids in plan.remove.items():
        drop = set(cids)
        for s in list(kids[name].MyTags):
            if is_alive(s) and str(s.ContentID) in drop:
                db.delete(s)
    db.flush()

    next_seq = max((t.Seq or 0 for t in kids.values()), default=0)
    for name in plan.create:
        next_seq += 1
        tag = models.DjmdMyTag.create(
            ID=new_mytag_id(db),
            Seq=next_seq,
            Name=name,
            Attribute=TAG_ATTR,
            ParentID=str(col.ID),
            UUID=str(uuid4()),
            created_at=now,
            updated_at=now,
        )
        db.add(tag)
        kids[name] = tag
    db.flush()

    to_link: list[tuple[str, str]] = []
    for name in want:
        cids = plan.create.get(name) or plan.add.get(name)
        if cids:
            for cid in cids:
                to_link.append((name, cid))
    if to_link:
        affected_cids = {cid for _, cid in to_link}
        max_track_no: dict[str, int] = defaultdict(int)
        existing_links = db.query(models.DjmdSongMyTag).filter(models.DjmdSongMyTag.ContentID.in_(affected_cids)).all()
        for s in existing_links:
            if is_alive(s):
                cid = str(s.ContentID)
                max_track_no[cid] = max(max_track_no[cid], s.TrackNo or 0)
        for name, cid in to_link:
            max_track_no[cid] += 1
            link = models.DjmdSongMyTag.create(
                ID=str(uuid4()),
                MyTagID=str(kids[name].ID),
                ContentID=str(cid),
                TrackNo=max_track_no[cid],
                UUID=str(uuid4()),
                created_at=now,
                updated_at=now,
            )
            db.add(link)

    for seq, name in enumerate(list(want) + plan.unmanaged, 1):
        if kids[name].Seq != seq:
            kids[name].Seq = seq
            kids[name].updated_at = now

    db.commit()


def verify(db_path: Path, column_name: str, want: dict[str, list[str]], fingerprint: str) -> None:
    with open_db(db_path) as db:
        if (r := db.session.execute(text("PRAGMA integrity_check")).fetchall()) != [("ok",)]:
            raise SyncError(f"integrity_check: {r}")
        col, rename_from = find_column(db, column_name)
        if rename_from is not None or col.Name != column_name:
            raise SyncError(f"My Tag column '{column_name}' missing after commit")
        ours = {n: c for n, c in read_current(col).items() if n in want or MANAGED.match(n)}
        expected = {n: set(c) for n, c in want.items()}
        if list(ours.items()) != list(expected.items()):
            raise SyncError("digger My Tags differ from the plan after commit")
        if outside_fingerprint(db, col) != fingerprint:
            raise SyncError("something outside the digger My Tag scope changed")


def print_plan(plan: Plan, current: dict[str, set[str]]) -> None:
    if plan.rename_column is not None:
        print(f"~ column '{plan.rename_column}' -> '{plan.column}'")
    for n, c in plan.create.items():
        print(f"+ {plan.column}/{n}: {len(c)} tracks")
    for n in sorted(set(plan.add) | set(plan.remove)):
        added = len(plan.add.get(n, ()))
        removed = len(plan.remove.get(n, ()))
        before = len(current[n])
        after = before + added - removed
        print(f"~ {plan.column}/{n}: {before} -> {after} tracks (+{added} -{removed})")
    for n in plan.delete:
        print(f"- {plan.column}/{n}: {len(current[n])} tracks")
    if plan.reorder:
        print(f"~ {plan.column}: reorder My Tags")
    for n in plan.unmanaged:
        print(f"  {plan.column}/{n}: not managed, kept", file=sys.stderr)


def sync(
    db_path: Path,
    tags: dict[str, Tags],
    library: dict[tuple[str, str], str],
    backup_root: Path,
    dry_run: bool,
    column_name: str = COLUMN,
) -> Plan:
    with lock(backup_root):
        if get_rekordbox_pid():
            raise SyncError("Rekordbox is running, quit it first")
        with open_db(db_path) as db:
            col, rename_from = find_column(db, column_name)
            current = read_current(col)
            tracks = [Track(content_id=str(c.ID), path=c.FolderPath or "") for c in db.get_content()]
            want = desired(tracks, library, tags)
            plan = diff(current, want, column=column_name, rename_column=rename_from)
            fingerprint = outside_fingerprint(db, col)
        matched = {library.get(library_key(Path(t.path))) for t in tracks}
        print(f"{len(set(tags) - matched)} tagged tracks not in Rekordbox", file=sys.stderr)
        print_plan(plan, current)
        if plan.empty() or dry_run:
            print("digger My Tags up to date" if plan.empty() else "dry run, nothing written")
            return plan
        bak = backup(db_path.parent, backup_root)
        try:
            with open_db(db_path) as db:
                apply(db, column_name, plan, want)
            verify(db_path, column_name, want, fingerprint)
        except BaseException:
            restore(bak, db_path.parent)
            print(f"restored {db_path.parent} from {bak}", file=sys.stderr)
            raise
        print(f"written, backup in {bak}")
        return plan


def main() -> None:
    ap = argparse.ArgumentParser(description="Mirror digger tags into Rekordbox native My Tags in one column.")
    ap.add_argument("--db", type=Path, help="master.db to write (default: the live Rekordbox library)")
    ap.add_argument("--column", default=COLUMN, help=f"My Tag column name (default: '{COLUMN}')")
    ap.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")
    ap.add_argument("--tags", type=Path, help="tags JSON instead of querying D1")
    ap.add_argument("--library", type=Path, help="library.json instead of fetching it from R2")
    ap.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUPS)
    args = ap.parse_args()
    db_path = args.db or Path((get_config("rekordbox7") or get_config("rekordbox6"))["db_path"])
    try:
        sync(db_path, load_tags(args.tags), load_library(args.library), args.backup_dir, args.dry_run, args.column)
    except SyncError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
