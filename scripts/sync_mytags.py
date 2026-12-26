"""Mirror the digger tags into Rekordbox as native My Tags across its four columns in master.db.

Rekordbox's My Tag panel has four fixed columns (up to 50 tags each). This script maps digger's
four dimensions one-to-one onto those columns: `energy`, `mood`, `bass`, and `tags` (`#free` tags),
so Track Filter can combine cross-column AND with per-column OR. On first run it claims unused
default columns (`Genre`, `Components`, `Situation`, `Untitled Column`) — and migrates a legacy
single `digger` column into `tags` — removing unused Rekordbox factory placeholder tags while
keeping any custom or actively used tags untouched. Every write runs under a lock, with Rekordbox
closed, after a verified backup, in one commit, and is checked afterwards. A failed check restores
the backup.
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

COLUMNS = ("energy", "mood", "bass", "tags")
LEGACY_COLUMN = "digger"
FACTORY_COLUMNS = ("Genre", "Components", "Situation", "Untitled Column")
FACTORY_TAGS = frozenset(
    {
        "Acid House",
        "Deep House",
        "Techno",
        "Nu Disco",
        "Electro House",
        "Bass Music",
        "Trap",
        "Synth",
        "Vocal",
        "Beat",
        "Sub Bass",
        "Percussion",
        "Piano",
        "Dark",
        "Upper",
        "Main Floor",
        "Second Floor",
        "Lounge",
        "Mid Night",
        "Morning",
        "Build up",
        "Peak Time",
        "Build down",
        "My Comment",
        "My Comment (1)",
    }
)
MAX_TAGS_PER_COLUMN = 50
TAG_ATTR, SECTION_ATTR = 0, 1


class ColumnPlan(BaseModel):
    column: str
    rename_from: Optional[str] = None
    create: dict[str, list[str]] = {}
    add: dict[str, list[str]] = {}
    remove: dict[str, list[str]] = {}
    delete: list[str] = []
    reorder: bool = False
    unmanaged: list[str] = []

    def empty(self) -> bool:
        return not (self.rename_from or self.create or self.add or self.remove or self.delete or self.reorder)


class Plan(BaseModel):
    columns: dict[str, ColumnPlan] = {}

    def empty(self) -> bool:
        return all(p.empty() for p in self.columns.values())


def is_alive(row) -> bool:
    return not row.rb_local_deleted


def column_for(tag_name: str) -> str:
    if tag_name.startswith("energy "):
        return "energy"
    if tag_name.startswith("mood "):
        return "mood"
    if tag_name.startswith("bass "):
        return "bass"
    if tag_name.startswith("#"):
        return "tags"
    raise SyncError(f"unexpected managed tag name: {tag_name}")


def desired_by_column(
    tracks: list[Track], library: dict[tuple[str, str], str], tags: dict[str, Tags]
) -> dict[str, dict[str, list[str]]]:
    out: dict[str, dict[str, list[str]]] = {c: {} for c in COLUMNS}
    for name, cids in desired(tracks, library, tags).items():
        out[column_for(name)][name] = cids
    return out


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


def resolve_columns(db: MasterDatabase) -> dict[str, tuple[models.DjmdMyTag, Optional[str]]]:
    """Map each target column name to (DjmdMyTag, rename_from). Refuses to overwrite used non-digger columns."""
    cols = root_columns(db)
    assigned: dict[str, tuple[models.DjmdMyTag, Optional[str]]] = {}
    used_ids: set[str] = set()

    for target in COLUMNS:
        matches = [c for c in cols if c.Name == target]
        if len(matches) > 1:
            raise SyncError(f"{len(matches)} My Tag columns named '{target}', keep one")
        if matches:
            assigned[target] = (matches[0], None)
            used_ids.add(matches[0].ID)

    # Migrate a legacy single-column `digger` straight into `tags` to keep existing `#tag` IDs intact
    if "tags" not in assigned:
        legacy = [c for c in cols if c.ID not in used_ids and c.Name == LEGACY_COLUMN]
        if len(legacy) > 1:
            raise SyncError(f"{len(legacy)} My Tag columns named '{LEGACY_COLUMN}', keep one")
        if legacy:
            assigned["tags"] = (legacy[0], legacy[0].Name)
            used_ids.add(legacy[0].ID)

    claimable = [
        c
        for c in cols
        if c.ID not in used_ids and c.Name in FACTORY_COLUMNS and column_usage_count(db, c) == 0
    ]
    missing = [t for t in COLUMNS if t not in assigned]
    if len(claimable) < len(missing):
        in_use = [
            f"'{c.Name}' ({column_usage_count(db, c)} tagged)"
            for c in cols
            if c.ID not in used_ids and c not in claimable
        ]
        detail = f"; non-empty or custom columns left untouched: {', '.join(in_use)}" if in_use else ""
        raise SyncError(
            f"need {len(missing)} unused default My Tag column(s) for {', '.join(missing)}, "
            f"found {len(claimable)}{detail}"
        )
    for target, col in zip(missing, claimable):
        assigned[target] = (col, col.Name)
        used_ids.add(col.ID)

    return {target: assigned[target] for target in COLUMNS}


def read_current(column: models.DjmdMyTag) -> dict[str, set[str]]:
    return {
        name: {str(s.ContentID) for s in tag.MyTags if is_alive(s)}
        for name, tag in active_children(column).items()
    }


def is_removable_factory(name: str, cids: set[str]) -> bool:
    return name in FACTORY_TAGS and len(cids) == 0


def diff_column(
    current: dict[str, set[str]],
    want: dict[str, list[str]],
    column: str,
    rename_from: Optional[str] = None,
) -> ColumnPlan:
    """Diff one My Tag column. Deletes stale MANAGED tags and unused factory placeholders; keeps everything else."""
    delete = [n for n in current if n not in want and (MANAGED.match(n) or is_removable_factory(n, current[n]))]
    unmanaged = [n for n in current if n not in want and n not in delete]
    if len(want) + len(unmanaged) > MAX_TAGS_PER_COLUMN:
        raise SyncError(
            f"column '{column}' would have {len(want) + len(unmanaged)} My Tags "
            f"(Rekordbox limit is {MAX_TAGS_PER_COLUMN}); reduce tags in '{column}'"
        )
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
    return ColumnPlan(
        column=column,
        rename_from=rename_from,
        create=create,
        add=add,
        remove=remove,
        delete=delete,
        reorder=kept != [n for n in final if n in current],
        unmanaged=unmanaged,
    )


def diff(
    current_by_col: dict[str, dict[str, set[str]]],
    want_by_col: dict[str, dict[str, list[str]]],
    renames: Optional[dict[str, Optional[str]]] = None,
) -> Plan:
    renames = renames or {}
    return Plan(
        columns={
            c: diff_column(current_by_col.get(c, {}), want_by_col.get(c, {}), column=c, rename_from=renames.get(c))
            for c in COLUMNS
        }
    )


def outside_fingerprint(db: MasterDatabase, columns: dict[str, models.DjmdMyTag]) -> str:
    """Hash everything sync_mytags must not touch: unmanaged tags/links, other My Tags, playlists, tracks, cues."""
    col_ids = {c.ID for c in columns.values()}
    managed_tag_ids: set[str] = set()
    removable_factory_ids: set[str] = set()
    unmanaged_tag_ids: set[str] = set()
    for col in columns.values():
        cur = read_current(col)
        for name, tag in active_children(col).items():
            if MANAGED.match(name):
                managed_tag_ids.add(tag.ID)
            elif is_removable_factory(name, cur[name]):
                removable_factory_ids.add(tag.ID)
            else:
                unmanaged_tag_ids.add(tag.ID)
    mutable_tag_ids = managed_tag_ids | removable_factory_ids

    h = hashlib.sha256()
    for t in db.query(models.DjmdMyTag).order_by(models.DjmdMyTag.ID):
        if t.ID in col_ids:
            h.update(repr((t.ID, t.ParentID, t.Seq, t.Attribute, t.rb_local_deleted)).encode())
        elif t.ID in unmanaged_tag_ids:
            h.update(repr((t.ID, t.ParentID, t.Name, t.Attribute, t.rb_local_deleted)).encode())
        elif t.ID not in mutable_tag_ids:
            h.update(
                repr((t.ID, t.ParentID, t.Seq, t.Name, t.Attribute, t.rb_local_deleted, t.rb_local_usn, t.updated_at)).encode()
            )
    for s in db.query(models.DjmdSongMyTag).order_by(models.DjmdSongMyTag.ID):
        if is_alive(s) and s.MyTagID not in managed_tag_ids:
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


def apply(db: MasterDatabase, plan: Plan, want_by_col: dict[str, dict[str, list[str]]]) -> None:
    resolved = resolve_columns(db)
    now = datetime.now()
    kids_by_col: dict[str, dict[str, models.DjmdMyTag]] = {}

    # 1. Rename columns, delete stale/unused-factory tags, remove stale song links
    for col_name in COLUMNS:
        col, _ = resolved[col_name]
        cplan = plan.columns[col_name]
        if cplan.rename_from is not None:
            col.Name = col_name
            col.updated_at = now
        kids = active_children(col)
        kids_by_col[col_name] = kids

        for name in cplan.delete:
            tag = kids.pop(name)
            for s in list(tag.MyTags):
                db.delete(s)
            db.flush()
            db.delete(tag)

        for name, cids in cplan.remove.items():
            drop = set(cids)
            for s in list(kids[name].MyTags):
                if is_alive(s) and str(s.ContentID) in drop:
                    db.delete(s)
    db.flush()

    # 2. Create new managed tags across all four columns
    for col_name in COLUMNS:
        col, _ = resolved[col_name]
        cplan = plan.columns[col_name]
        kids = kids_by_col[col_name]
        next_seq = max((t.Seq or 0 for t in kids.values()), default=0)
        for name in cplan.create:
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

    # 3. Append new song-tag links in deterministic column + tag order after existing TrackNos
    to_link: list[tuple[models.DjmdMyTag, str]] = []
    for col_name in COLUMNS:
        cplan = plan.columns[col_name]
        kids = kids_by_col[col_name]
        for name in want_by_col[col_name]:
            cids = cplan.create.get(name) or cplan.add.get(name)
            if cids:
                for cid in cids:
                    to_link.append((kids[name], cid))
    if to_link:
        affected_cids = {cid for _, cid in to_link}
        max_track_no: dict[str, int] = defaultdict(int)
        existing_links = db.query(models.DjmdSongMyTag).filter(models.DjmdSongMyTag.ContentID.in_(affected_cids)).all()
        for s in existing_links:
            if is_alive(s):
                cid = str(s.ContentID)
                max_track_no[cid] = max(max_track_no[cid], s.TrackNo or 0)
        for tag, cid in to_link:
            max_track_no[cid] += 1
            link = models.DjmdSongMyTag.create(
                ID=str(uuid4()),
                MyTagID=str(tag.ID),
                ContentID=str(cid),
                TrackNo=max_track_no[cid],
                UUID=str(uuid4()),
                created_at=now,
                updated_at=now,
            )
            db.add(link)

    # 4. Enforce deterministic Seq order in each column: managed tags first, then unmanaged tags
    for col_name in COLUMNS:
        cplan = plan.columns[col_name]
        kids = kids_by_col[col_name]
        for seq, name in enumerate(list(want_by_col[col_name]) + cplan.unmanaged, 1):
            if kids[name].Seq != seq:
                kids[name].Seq = seq
                kids[name].updated_at = now

    db.commit()


def verify(db_path: Path, want_by_col: dict[str, dict[str, list[str]]], fingerprint: str) -> None:
    with open_db(db_path) as db:
        if (r := db.session.execute(text("PRAGMA integrity_check")).fetchall()) != [("ok",)]:
            raise SyncError(f"integrity_check: {r}")
        resolved = resolve_columns(db)
        cols: dict[str, models.DjmdMyTag] = {}
        for col_name in COLUMNS:
            col, rename_from = resolved[col_name]
            if rename_from is not None or col.Name != col_name:
                raise SyncError(f"My Tag column '{col_name}' missing after commit")
            cols[col_name] = col
            want = want_by_col[col_name]
            ours = {n: c for n, c in read_current(col).items() if n in want or MANAGED.match(n)}
            expected = {n: set(c) for n, c in want.items()}
            if list(ours.items()) != list(expected.items()):
                raise SyncError(f"My Tags in '{col_name}' differ from the plan after commit")
        if outside_fingerprint(db, cols) != fingerprint:
            raise SyncError("something outside the digger My Tag scope changed")


def print_plan(plan: Plan, current_by_col: dict[str, dict[str, set[str]]]) -> None:
    for col_name in COLUMNS:
        cplan = plan.columns[col_name]
        current = current_by_col.get(col_name, {})
        if cplan.rename_from is not None:
            print(f"~ column '{cplan.rename_from}' -> '{col_name}'")
        for n, c in cplan.create.items():
            print(f"+ {col_name}/{n}: {len(c)} tracks")
        for n in sorted(set(cplan.add) | set(cplan.remove)):
            added = len(cplan.add.get(n, ()))
            removed = len(cplan.remove.get(n, ()))
            before = len(current[n])
            after = before + added - removed
            print(f"~ {col_name}/{n}: {before} -> {after} tracks (+{added} -{removed})")
        for n in cplan.delete:
            print(f"- {col_name}/{n}: {len(current[n])} tracks")
        if cplan.reorder:
            print(f"~ {col_name}: reorder My Tags")
        for n in cplan.unmanaged:
            print(f"  {col_name}/{n}: not managed, kept", file=sys.stderr)


def sync(
    db_path: Path,
    tags: dict[str, Tags],
    library: dict[tuple[str, str], str],
    backup_root: Path,
    dry_run: bool,
) -> Plan:
    with lock(backup_root):
        if get_rekordbox_pid():
            raise SyncError("Rekordbox is running, quit it first")
        with open_db(db_path) as db:
            resolved = resolve_columns(db)
            cols = {name: col for name, (col, _) in resolved.items()}
            renames = {name: rename_from for name, (_, rename_from) in resolved.items()}
            current_by_col = {name: read_current(col) for name, col in cols.items()}
            tracks = [Track(content_id=str(c.ID), path=c.FolderPath or "") for c in db.get_content()]
            want_by_col = desired_by_column(tracks, library, tags)
            plan = diff(current_by_col, want_by_col, renames=renames)
            fingerprint = outside_fingerprint(db, cols)
        matched = {library.get(library_key(Path(t.path))) for t in tracks}
        print(f"{len(set(tags) - matched)} tagged tracks not in Rekordbox", file=sys.stderr)
        print_plan(plan, current_by_col)
        if plan.empty() or dry_run:
            print("digger My Tags up to date" if plan.empty() else "dry run, nothing written")
            return plan
        bak = backup(db_path.parent, backup_root)
        try:
            with open_db(db_path) as db:
                apply(db, plan, want_by_col)
            verify(db_path, want_by_col, fingerprint)
        except BaseException:
            restore(bak, db_path.parent)
            print(f"restored {db_path.parent} from {bak}", file=sys.stderr)
            raise
        print(f"written, backup in {bak}")
        return plan


def main() -> None:
    ap = argparse.ArgumentParser(description="Mirror digger tags into Rekordbox native My Tags (energy, mood, bass, tags).")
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
