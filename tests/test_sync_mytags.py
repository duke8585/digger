"""Unit and local MasterDatabase tests run anywhere. Live integration tests run on a copy of a real master.db:

    DIGGER_RB_DB=~/Library/Pioneer/rekordbox/master.db .venv/bin/pytest tests
"""

from contextlib import contextmanager
from datetime import datetime
import os
import shutil
import sys
from pathlib import Path

import pytest
from pyrekordbox import MasterDatabase
from pyrekordbox.masterdb import models
from pyrekordbox.masterdb.registry import RekordboxAgentRegistry
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import sync_mytags as sm  # noqa: E402
from sync_mytags import MAX_TAGS_PER_COLUMN, Plan, SyncError, Tags, diff  # noqa: E402

BASE = "/Users/x/iCloudDrive/bandcamp_exports"


def tag(id_, energy=None, mood=None, bass=None, free=()):
    return Tags(id=id_, energy=energy, mood=mood, bassweight=bass, free=list(free), updated_at=1)


# -- unit tests --------------------------------------------------------------------------------


def test_diff_no_change_is_empty():
    current = {"energy 1": {"1"}, "#acid": {"1", "2"}}
    want = {"energy 1": ["1"], "#acid": ["1", "2"]}
    assert diff(current, want).empty()


def test_diff_create_add_remove_delete_keep_unmanaged():
    current = {"energy 1": {"1", "9"}, "My Comment": set(), "#gone": {"3"}, "#acid": {"1"}}
    want = {"energy 1": ["1"], "energy 2": ["2"], "#acid": ["1", "2"]}
    plan = diff(current, want)
    assert plan.create == {"energy 2": ["2"]}
    assert plan.add == {"#acid": ["2"]}
    assert plan.remove == {"energy 1": ["9"]}
    assert plan.delete == ["#gone"]
    assert plan.unmanaged == ["My Comment"]


def test_diff_reorder_only():
    current = {"#acid": {"1"}, "energy 1": {"1"}}
    want = {"energy 1": ["1"], "#acid": ["1"]}
    plan = diff(current, want)
    assert plan.reorder and not (plan.create or plan.add or plan.remove or plan.delete)


def test_diff_rename_column_only():
    plan = diff({}, {}, column="digger", rename_column="Untitled Column")
    assert plan == Plan(column="digger", rename_column="Untitled Column")
    assert not plan.empty()


def test_diff_enforces_rekordbox_50_tag_column_limit():
    want = {f"#tag{i:02d}": ["1"] for i in range(MAX_TAGS_PER_COLUMN)}
    current = {"My Comment": set()}
    with pytest.raises(SyncError, match="limit is 50"):
        diff(current, want)


# -- local MasterDatabase end-to-end tests -----------------------------------------------------


@contextmanager
def open_unencrypted_db(db_path: Path):
    db = MasterDatabase(path=db_path, unlock=False)
    try:
        yield db
    finally:
        db.close()
        db.engine.dispose()


def create_rekordbox_tables(engine) -> None:
    """Create Rekordbox tables with nullable non-PK columns, matching real master.db DDL."""
    with engine.begin() as conn:
        for tbl in (
            models.AgentRegistry.__table__,
            models.DjmdMyTag.__table__,
            models.DjmdSongMyTag.__table__,
            models.DjmdContent.__table__,
            models.DjmdCue.__table__,
            models.DjmdPlaylist.__table__,
            models.DjmdSongPlaylist.__table__,
        ):
            cols = [
                f'"{c.name}" {c.type.compile(dialect=conn.dialect)}{" PRIMARY KEY" if c.primary_key else ""}'
                for c in tbl.columns
            ]
            conn.execute(text(f'CREATE TABLE "{tbl.name}" ({", ".join(cols)})'))


def build_fixture_db(db_path: Path) -> dict[tuple[str, str], str]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.touch()
    now = datetime(2026, 12, 1, 12, 0, 0)
    with open_unencrypted_db(db_path) as db:
        create_rekordbox_tables(db.engine)
        with RekordboxAgentRegistry.disabled():
            db.session.add(
                models.AgentRegistry(
                    registry_id="localUpdateCount",
                    id_1="",
                    id_2="",
                    int_1=100,
                    int_2=0,
                    str_1="",
                    str_2="",
                    date_1=now,
                    date_2=now,
                    text_1="",
                    text_2="",
                    created_at=now,
                    updated_at=now,
                )
            )
            columns = [
                ("1", 1, "Genre", [("101", 1, "Techno")]),
                ("2", 2, "Components", [("201", 1, "Vocal")]),
                ("3", 3, "Situation", [("301", 1, "Peak Time")]),
                ("4", 4, "Untitled Column", [("401", 1, "My Comment")]),
            ]
            for cid, cseq, cname, children in columns:
                db.session.add(
                    models.DjmdMyTag(
                        ID=cid, Seq=cseq, Name=cname, Attribute=1, ParentID="root",
                        UUID=cid, rb_local_usn=1, created_at=now, updated_at=now,
                    )
                )
                for tid, tseq, tname in children:
                    db.session.add(
                        models.DjmdMyTag(
                            ID=tid, Seq=tseq, Name=tname, Attribute=0, ParentID=cid,
                            UUID=f"u-{tid}", rb_local_usn=1, created_at=now, updated_at=now,
                        )
                    )
            paths = [
                f"{BASE}/2026-11/a.aiff",
                f"{BASE}/2026-11/b.aiff",
                f"{BASE}/2026-11/c.aiff",
                f"{BASE}/2026-12/d.aiff",
            ]
            for i, path in enumerate(paths):
                db.session.add(
                    models.DjmdContent(
                        ID=str(10 + i), FolderPath=path, Title=f"Track {i}",
                        UUID=f"content-{i}", rb_local_usn=2, created_at=now, updated_at=now,
                    )
                )
            # Pre-existing manual My Tag in Genre column on track 10 (must survive untouched)
            db.session.add(
                models.DjmdSongMyTag(
                    ID="existing-link-1", MyTagID="101", ContentID="10", TrackNo=1,
                    UUID="existing-link-1", rb_local_usn=3, created_at=now, updated_at=now,
                )
            )
        db.session.commit()
    return {sm.library_key(Path(p)): f"id{i}" for i, p in enumerate(paths)}


@pytest.fixture
def local_rb(tmp_path, monkeypatch):
    db_path = tmp_path / "rekordbox" / "master.db"
    library = build_fixture_db(db_path)
    monkeypatch.setattr(sm, "open_db", open_unencrypted_db)
    monkeypatch.setattr(sm, "get_rekordbox_pid", lambda: None)
    return db_path, library, tmp_path / "backups"


def files_sha(db_path: Path):
    return {n: sm.sha256(db_path.parent / n) for n in sm.DB_FILES if (db_path.parent / n).exists()}


def column_state(db_path: Path, open_fn, column_name: str = sm.COLUMN):
    with open_fn(db_path) as db:
        col, _ = sm.find_column(db, column_name)
        return col.Name, sm.read_current(col)


TAGS = {
    "id0": tag("id0", energy=1, mood="warm", free=["acid"]),
    "id1": tag("id1", energy=1, bass=3, free=["acid", "dubby"]),
    "id2": tag("id2", mood="cold"),
}


def test_local_sync_renames_untitled_column_and_is_idempotent(local_rb):
    db_path, library, backups = local_rb
    plan = sm.sync(db_path, TAGS, library, backups, dry_run=False)
    assert plan.rename_column == "Untitled Column"
    assert set(plan.create) == {"energy 1", "mood warm", "mood cold", "bass 3", "#acid", "#dubby"}
    assert plan.unmanaged == ["My Comment"]

    name, state = column_state(db_path, open_unencrypted_db)
    assert name == "digger"
    assert list(state) == ["energy 1", "mood warm", "mood cold", "bass 3", "#acid", "#dubby", "My Comment"]
    assert state["energy 1"] == {"10", "11"}
    assert state["mood warm"] == {"10"}
    assert state["mood cold"] == {"12"}
    assert state["bass 3"] == {"11"}
    assert state["#acid"] == {"10", "11"}
    assert state["#dubby"] == {"11"}
    assert state["My Comment"] == set()

    # Track 10 kept its pre-existing Genre/Techno link at TrackNo=1 and appended digger tags after it
    with open_unencrypted_db(db_path) as db:
        links = (
            db.query(models.DjmdSongMyTag)
            .filter_by(ContentID="10")
            .order_by(models.DjmdSongMyTag.TrackNo)
            .all()
        )
        assert [(s.MyTag.Name, s.TrackNo) for s in links] == [
            ("Techno", 1),
            ("energy 1", 2),
            ("mood warm", 3),
            ("#acid", 4),
        ]
        assert db.registry.get_local_update_count() > 100

    before = files_sha(db_path)
    assert sm.sync(db_path, TAGS, library, backups, dry_run=False).empty()
    assert files_sha(db_path) == before


def test_local_sync_follows_tag_changes_and_deletes_empty_tags(local_rb):
    db_path, library, backups = local_rb
    sm.sync(db_path, TAGS, library, backups, dry_run=False)
    changed = {**TAGS, "id1": tag("id1", energy=2, bass=3, free=["acid"]), "id3": tag("id3", free=["dubby"])}
    plan = sm.sync(db_path, changed, library, backups, dry_run=False)
    assert set(plan.create) == {"energy 2"}
    assert plan.remove == {"energy 1": ["11"], "#dubby": ["11"]}
    assert plan.add == {"#dubby": ["13"]}

    _, state = column_state(db_path, open_unencrypted_db)
    assert list(state) == ["energy 1", "energy 2", "mood warm", "mood cold", "bass 3", "#acid", "#dubby", "My Comment"]
    assert state["energy 1"] == {"10"}
    assert state["energy 2"] == {"11"}
    assert state["#dubby"] == {"13"}

    gone = {k: v for k, v in changed.items() if k != "id3"}
    assert sm.sync(db_path, gone, library, backups, dry_run=False).delete == ["#dubby"]
    assert sm.sync(db_path, gone, library, backups, dry_run=False).empty()


def test_local_sync_keeps_unmanaged_tags_and_their_assignments(local_rb):
    db_path, library, backups = local_rb
    sm.sync(db_path, TAGS, library, backups, dry_run=False)
    now = datetime(2026, 12, 2, 12, 0, 0)
    with open_unencrypted_db(db_path) as db:
        with RekordboxAgentRegistry.disabled():
            db.session.add(
                models.DjmdSongMyTag(
                    ID="manual-comment-link", MyTagID="401", ContentID="12", TrackNo=2,
                    UUID="manual-comment-link", rb_local_usn=999, created_at=now, updated_at=now,
                )
            )
        db.session.commit()

    plan = sm.sync(db_path, {k: v for k, v in TAGS.items() if k != "id2"}, library, backups, dry_run=False)
    assert plan.delete == ["mood cold"] and plan.unmanaged == ["My Comment"]
    _, state = column_state(db_path, open_unencrypted_db)
    assert state["My Comment"] == {"12"}


def test_local_sync_refuses_to_overwrite_used_untitled_column(local_rb):
    db_path, library, backups = local_rb
    now = datetime(2026, 12, 2, 12, 0, 0)
    with open_unencrypted_db(db_path) as db:
        with RekordboxAgentRegistry.disabled():
            db.session.add(
                models.DjmdSongMyTag(
                    ID="used-untitled", MyTagID="401", ContentID="10", TrackNo=2,
                    UUID="used-untitled", rb_local_usn=50, created_at=now, updated_at=now,
                )
            )
        db.session.commit()

    before = files_sha(db_path)
    with pytest.raises(SyncError, match="no unused 'Untitled Column'"):
        sm.sync(db_path, TAGS, library, backups, dry_run=False)
    assert files_sha(db_path) == before


def test_local_sync_custom_column_keeps_existing_tags(local_rb):
    db_path, library, backups = local_rb
    plan = sm.sync(db_path, TAGS, library, backups, dry_run=False, column_name="Situation")
    assert plan.rename_column is None
    assert plan.unmanaged == ["Peak Time"]
    name, state = column_state(db_path, open_unencrypted_db, "Situation")
    assert name == "Situation"
    assert list(state)[-1] == "Peak Time"


def test_local_dry_run_writes_nothing(local_rb):
    db_path, library, backups = local_rb
    before = files_sha(db_path)
    assert not sm.sync(db_path, TAGS, library, backups, dry_run=True).empty()
    assert files_sha(db_path) == before


def test_local_refuses_while_rekordbox_runs(local_rb, monkeypatch):
    db_path, library, backups = local_rb
    before = files_sha(db_path)
    monkeypatch.setattr(sm, "get_rekordbox_pid", lambda: 4242)
    with pytest.raises(SyncError, match="running"):
        sm.sync(db_path, TAGS, library, backups, dry_run=False)
    assert files_sha(db_path) == before


def test_local_refuses_while_locked(local_rb):
    db_path, library, backups = local_rb
    with sm.lock(backups), pytest.raises(SyncError, match="lock"):
        sm.sync(db_path, TAGS, library, backups, dry_run=False)


def test_local_failed_verify_restores_backup(local_rb, monkeypatch):
    db_path, library, backups = local_rb
    before = files_sha(db_path)

    def broken(*_):
        raise SyncError("simulated")

    monkeypatch.setattr(sm, "verify", broken)
    with pytest.raises(SyncError, match="simulated"):
        sm.sync(db_path, TAGS, library, backups, dry_run=False)
    assert files_sha(db_path) == before
    with open_unencrypted_db(db_path) as db:
        assert [c.Name for c in sm.root_columns(db)] == ["Genre", "Components", "Situation", "Untitled Column"]


# -- live integration, on a copy of a real master.db -------------------------------------------

LIVE = os.environ.get("DIGGER_RB_DB")
needs_db = pytest.mark.skipif(not LIVE, reason="set DIGGER_RB_DB to a master.db to run on a copy of it")


@pytest.fixture
def rb(tmp_path):
    src = Path(LIVE).expanduser()
    db_dir = tmp_path / "rekordbox"
    db_dir.mkdir()
    for name in sm.DB_FILES:
        if (src.parent / name).exists():
            shutil.copy2(src.parent / name, db_dir / name)
    with sm.open_db(db_dir / "master.db") as db:
        paths = [c.FolderPath for c in db.get_content().order_by(models.DjmdContent.ID).limit(4)]
    library = {sm.library_key(Path(p)): f"id{i}" for i, p in enumerate(paths)}
    return db_dir / "master.db", library, tmp_path / "backups"


@needs_db
def test_live_sync_writes_then_is_idempotent(rb):
    db_path, library, backups = rb
    plan = sm.sync(db_path, TAGS, library, backups, dry_run=False)
    assert set(plan.create) == {"energy 1", "mood warm", "mood cold", "bass 3", "#acid", "#dubby"}
    before = files_sha(db_path)
    assert sm.sync(db_path, TAGS, library, backups, dry_run=False).empty()
    assert files_sha(db_path) == before
