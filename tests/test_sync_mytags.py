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
from sync_mytags import COLUMNS, MAX_TAGS_PER_COLUMN, ColumnPlan, SyncError, Tags, Track, desired_by_column, diff_column  # noqa: E402

BASE = "/Users/x/iCloudDrive/bandcamp_exports"


def tag(id_, energy=None, mood=None, bass=None, free=()):
    return Tags(id=id_, energy=energy, mood=mood, bassweight=bass, free=list(free), updated_at=1)


# -- unit tests --------------------------------------------------------------------------------


def test_desired_by_column_splits_dimensions_in_order():
    tracks = [Track(content_id="2", path=f"{BASE}/2026-11/b.aiff"), Track(content_id="1", path=f"{BASE}/2026-11/a.aiff")]
    library = {("2026-11", "a.aiff"): "A", ("2026-11", "b.aiff"): "B"}
    tags = {"A": tag("A", energy=2, mood="cold", free=["zz", "acid"]), "B": tag("B", energy=1, bass=3)}
    want = desired_by_column(tracks, library, tags)
    assert want == {
        "energy": {"energy 1": ["2"], "energy 2": ["1"]},
        "mood": {"mood cold": ["1"]},
        "bass": {"bass 3": ["2"]},
        "tags": {"#acid": ["1"], "#zz": ["1"]},
    }
    assert list(want["energy"]) == ["energy 1", "energy 2"]
    assert list(want["tags"]) == ["#acid", "#zz"]


def test_diff_column_no_change_is_empty():
    current = {"energy 1": {"1"}, "energy 2": {"2"}}
    want = {"energy 1": ["1"], "energy 2": ["2"]}
    assert diff_column(current, want, column="energy").empty()


def test_diff_column_deletes_unused_factory_and_stale_managed_keeps_custom_and_used():
    current = {
        "Acid House": set(),  # unused factory -> delete
        "Techno": {"9"},  # factory tag WITH track assigned -> keep as unmanaged
        "My Custom": set(),  # custom tag even with 0 tracks -> keep as unmanaged
        "energy 1": {"1", "9"},
        "mood warm": {"3"},  # managed tag from wrong column (legacy migration) -> delete
    }
    want = {"energy 1": ["1"], "energy 2": ["2"]}
    plan = diff_column(current, want, column="energy")
    assert plan.create == {"energy 2": ["2"]}
    assert plan.remove == {"energy 1": ["9"]}
    assert plan.delete == ["Acid House", "mood warm"]
    assert plan.unmanaged == ["Techno", "My Custom"]


def test_diff_column_reorder_only():
    current = {"#dubby": {"1"}, "#acid": {"1"}}
    want = {"#acid": ["1"], "#dubby": ["1"]}
    plan = diff_column(current, want, column="tags")
    assert plan.reorder and not (plan.create or plan.add or plan.remove or plan.delete)


def test_diff_column_rename_only():
    plan = diff_column({}, {}, column="energy", rename_from="Genre")
    assert plan == ColumnPlan(column="energy", rename_from="Genre")
    assert not plan.empty()


def test_diff_column_enforces_rekordbox_50_tag_limit():
    want = {f"#tag{i:02d}": ["1"] for i in range(MAX_TAGS_PER_COLUMN)}
    current = {"My Custom": set()}
    with pytest.raises(SyncError, match="limit is 50"):
        diff_column(current, want, column="tags")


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


def build_fixture_db(db_path: Path, legacy_digger: bool = False) -> dict[tuple[str, str], str]:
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
            col4_name = "digger" if legacy_digger else "Untitled Column"
            col4_children = (
                [("401", 1, "energy 1"), ("402", 2, "#acid"), ("403", 3, "My Comment"), ("404", 4, "My Comment (1)")]
                if legacy_digger
                else [("401", 1, "My Comment")]
            )
            columns = [
                ("1", 1, "Genre", [("101", 1, "Acid House"), ("102", 2, "Techno")]),
                ("2", 2, "Components", [("201", 1, "Synth"), ("202", 2, "Vocal")]),
                ("3", 3, "Situation", [("301", 1, "Main Floor"), ("302", 2, "Peak Time")]),
                ("4", 4, col4_name, col4_children),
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
            if legacy_digger:
                db.session.add(
                    models.DjmdSongMyTag(
                        ID="legacy-e1", MyTagID="401", ContentID="10", TrackNo=1,
                        UUID="legacy-e1", rb_local_usn=3, created_at=now, updated_at=now,
                    )
                )
                db.session.add(
                    models.DjmdSongMyTag(
                        ID="legacy-acid", MyTagID="402", ContentID="10", TrackNo=2,
                        UUID="legacy-acid", rb_local_usn=3, created_at=now, updated_at=now,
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


def all_columns_state(db_path: Path, open_fn):
    with open_fn(db_path) as db:
        resolved = sm.resolve_columns(db)
        return {name: sm.read_current(col) for name, (col, _) in resolved.items()}


TAGS = {
    "id0": tag("id0", energy=1, mood="warm", free=["acid"]),
    "id1": tag("id1", energy=1, bass=3, free=["acid", "dubby"]),
    "id2": tag("id2", mood="cold"),
}


def test_local_sync_claims_four_columns_cleans_factory_defaults_and_is_idempotent(local_rb):
    db_path, library, backups = local_rb
    plan = sm.sync(db_path, TAGS, library, backups, dry_run=False)
    assert {c: plan.columns[c].rename_from for c in COLUMNS} == {
        "energy": "Genre",
        "mood": "Components",
        "bass": "Situation",
        "tags": "Untitled Column",
    }

    state = all_columns_state(db_path, open_unencrypted_db)
    assert state == {
        "energy": {"energy 1": {"10", "11"}},
        "mood": {"mood warm": {"10"}, "mood cold": {"12"}},
        "bass": {"bass 3": {"11"}},
        "tags": {"#acid": {"10", "11"}, "#dubby": {"11"}},
    }
    assert list(state["mood"]) == ["mood warm", "mood cold"]
    assert list(state["tags"]) == ["#acid", "#dubby"]

    # Track 10 has TrackNo 1..3 in energy -> mood -> tags order
    with open_unencrypted_db(db_path) as db:
        links = (
            db.query(models.DjmdSongMyTag)
            .filter_by(ContentID="10")
            .order_by(models.DjmdSongMyTag.TrackNo)
            .all()
        )
        assert [(s.MyTag.Name, s.TrackNo) for s in links] == [
            ("energy 1", 1),
            ("mood warm", 2),
            ("#acid", 3),
        ]
        assert db.registry.get_local_update_count() > 100

    before = files_sha(db_path)
    assert sm.sync(db_path, TAGS, library, backups, dry_run=False).empty()
    assert files_sha(db_path) == before


def test_local_sync_migrates_legacy_single_digger_column(tmp_path, monkeypatch):
    db_path = tmp_path / "rekordbox" / "master.db"
    library = build_fixture_db(db_path, legacy_digger=True)
    backups = tmp_path / "backups"
    monkeypatch.setattr(sm, "open_db", open_unencrypted_db)
    monkeypatch.setattr(sm, "get_rekordbox_pid", lambda: None)

    plan = sm.sync(db_path, TAGS, library, backups, dry_run=False)
    assert plan.columns["tags"].rename_from == "digger"
    assert plan.columns["tags"].delete == ["energy 1", "My Comment", "My Comment (1)"]
    assert plan.columns["tags"].add == {"#acid": ["11"]}
    assert plan.columns["tags"].create == {"#dubby": ["11"]}

    # Existing `#acid` row in col4 kept its original ID ("402")
    with open_unencrypted_db(db_path) as db:
        cols = {c.Name: c for c in sm.root_columns(db)}
        assert list(cols) == ["energy", "mood", "bass", "tags"]
        assert sm.active_children(cols["tags"])["#acid"].ID == "402"

    assert all_columns_state(db_path, open_unencrypted_db) == {
        "energy": {"energy 1": {"10", "11"}},
        "mood": {"mood warm": {"10"}, "mood cold": {"12"}},
        "bass": {"bass 3": {"11"}},
        "tags": {"#acid": {"10", "11"}, "#dubby": {"11"}},
    }
    assert sm.sync(db_path, TAGS, library, backups, dry_run=False).empty()


def test_local_sync_follows_tag_changes_and_deletes_empty_tags(local_rb):
    db_path, library, backups = local_rb
    sm.sync(db_path, TAGS, library, backups, dry_run=False)
    changed = {**TAGS, "id1": tag("id1", energy=2, bass=3, free=["acid"]), "id3": tag("id3", free=["dubby"])}
    plan = sm.sync(db_path, changed, library, backups, dry_run=False)
    assert plan.columns["energy"].create == {"energy 2": ["11"]}
    assert plan.columns["energy"].remove == {"energy 1": ["11"]}
    assert plan.columns["tags"].remove == {"#dubby": ["11"]}
    assert plan.columns["tags"].add == {"#dubby": ["13"]}

    state = all_columns_state(db_path, open_unencrypted_db)
    assert list(state["energy"]) == ["energy 1", "energy 2"]
    assert state["energy"] == {"energy 1": {"10"}, "energy 2": {"11"}}
    assert state["tags"] == {"#acid": {"10", "11"}, "#dubby": {"13"}}

    gone = {k: v for k, v in changed.items() if k != "id3"}
    assert sm.sync(db_path, gone, library, backups, dry_run=False).columns["tags"].delete == ["#dubby"]
    assert sm.sync(db_path, gone, library, backups, dry_run=False).empty()


def test_local_sync_keeps_custom_unmanaged_tags_and_assignments(local_rb):
    db_path, library, backups = local_rb
    sm.sync(db_path, TAGS, library, backups, dry_run=False)
    now = datetime(2026, 12, 2, 12, 0, 0)
    with open_unencrypted_db(db_path) as db:
        cols = {c.Name: c for c in sm.root_columns(db)}
        with RekordboxAgentRegistry.disabled():
            db.session.add(
                models.DjmdMyTag(
                    ID="900", Seq=99, Name="vinyl rip", Attribute=0, ParentID=cols["tags"].ID,
                    UUID="u-900", rb_local_usn=900, created_at=now, updated_at=now,
                )
            )
            db.session.add(
                models.DjmdSongMyTag(
                    ID="manual-link", MyTagID="900", ContentID="12", TrackNo=5,
                    UUID="manual-link", rb_local_usn=901, created_at=now, updated_at=now,
                )
            )
        db.session.commit()

    plan = sm.sync(db_path, {k: v for k, v in TAGS.items() if k != "id2"}, library, backups, dry_run=False)
    assert plan.columns["mood"].delete == ["mood cold"]
    assert plan.columns["tags"].unmanaged == ["vinyl rip"]
    state = all_columns_state(db_path, open_unencrypted_db)
    assert state["tags"]["vinyl rip"] == {"12"}


def test_local_sync_refuses_to_overwrite_used_default_column(local_rb):
    db_path, library, backups = local_rb
    now = datetime(2026, 12, 2, 12, 0, 0)
    with open_unencrypted_db(db_path) as db:
        with RekordboxAgentRegistry.disabled():
            db.session.add(
                models.DjmdSongMyTag(
                    ID="used-genre", MyTagID="102", ContentID="10", TrackNo=1,
                    UUID="used-genre", rb_local_usn=50, created_at=now, updated_at=now,
                )
            )
        db.session.commit()

    before = files_sha(db_path)
    with pytest.raises(SyncError, match="Genre"):
        sm.sync(db_path, TAGS, library, backups, dry_run=False)
    assert files_sha(db_path) == before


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
    assert not plan.empty()
    before = files_sha(db_path)
    assert sm.sync(db_path, TAGS, library, backups, dry_run=False).empty()
    assert files_sha(db_path) == before
