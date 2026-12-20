"""Unit tests run anywhere. The integration tests need a real master.db and run on a copy of it:

    DIGGER_RB_DB=~/Library/Pioneer/rekordbox/master.db .venv/bin/pytest tests
"""

import os
import shutil
import sys
import unicodedata
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import sync_playlists as sp  # noqa: E402
from sync_playlists import Plan, SyncError, Tags, Track, desired, diff  # noqa: E402

BASE = "/Users/x/iCloudDrive/bandcamp_exports"


def tag(id_, energy=None, mood=None, bass=None, free=()):
    return Tags(id=id_, energy=energy, mood=mood, bassweight=bass, free=list(free), updated_at=1)


def test_desired_groups_by_value_in_fixed_order():
    tracks = [Track(content_id="2", path=f"{BASE}/2026-11/b.aiff"), Track(content_id="1", path=f"{BASE}/2026-11/a.aiff")]
    library = {("2026-11", "a.aiff"): "A", ("2026-11", "b.aiff"): "B"}
    tags = {"A": tag("A", energy=2, mood="cold", free=["zz", "acid"]), "B": tag("B", energy=2, bass=1)}
    assert desired(tracks, library, tags) == {
        "energy 2": ["1", "2"],
        "mood cold": ["1"],
        "bass 1": ["2"],
        "#acid": ["1"],
        "#zz": ["1"],
    }
    assert list(desired(tracks, library, tags)) == ["energy 2", "mood cold", "bass 1", "#acid", "#zz"]


def test_desired_matches_nfd_paths_and_skips_untagged_and_unknown():
    nfd = unicodedata.normalize("NFD", "Zemög.aiff")
    tracks = [
        Track(content_id="1", path=f"{BASE}/2026-10_dj_healer/{nfd}"),
        Track(content_id="2", path=f"{BASE}/2026-10_dj_healer/untagged.aiff"),
        Track(content_id="3", path="/elsewhere/2019-01/other.mp3"),
    ]
    library = {("2026-10", unicodedata.normalize("NFC", "Zemög.aiff")): "Z", ("2026-10", "untagged.aiff"): "U"}
    assert desired(tracks, library, {"Z": tag("Z", mood="warm")}) == {"mood warm": ["1"]}


def test_diff_no_change_is_empty():
    want = {"energy 1": ["1"], "#acid": ["1", "2"]}
    assert diff(dict(want), want, folder_exists=True).empty()


def test_diff_create_refill_delete_keep_unmanaged():
    current = {"energy 1": ["1"], "my picks": ["9"], "#gone": ["3"], "#acid": ["1"]}
    want = {"energy 1": ["1"], "energy 2": ["2"], "#acid": ["1", "2"]}
    plan = diff(current, want, folder_exists=True)
    assert plan.create == {"energy 2": ["2"]}
    assert plan.refill == {"#acid": ["1", "2"]}
    assert plan.delete == ["#gone"]
    assert plan.unmanaged == ["my picks"]


def test_diff_reorder_only():
    want = {"energy 1": ["1"], "#acid": ["1"]}
    plan = diff({"#acid": ["1"], "energy 1": ["1"]}, want, folder_exists=True)
    assert plan.reorder and not (plan.create or plan.refill or plan.delete)


def test_diff_missing_folder():
    assert diff({}, {}, folder_exists=False) == Plan(create_folder=True)


# -- integration, on a copy of a real master.db -------------------------------------------------

LIVE = os.environ.get("DIGGER_RB_DB")
needs_db = pytest.mark.skipif(not LIVE, reason="set DIGGER_RB_DB to a master.db to run on a copy of it")


@pytest.fixture
def rb(tmp_path):
    src = Path(LIVE).expanduser()
    db_dir = tmp_path / "rekordbox"
    db_dir.mkdir()
    for name in sp.DB_FILES:
        if (src.parent / name).exists():
            shutil.copy2(src.parent / name, db_dir / name)
    with sp.open_db(db_dir / "master.db") as db:
        if sp.find_folder(db):
            pytest.skip("source db already has a digger folder")
        paths = [c.FolderPath for c in db.get_content().order_by(models_id()).limit(6)]
    library = {sp.library_key(Path(p)): f"id{i}" for i, p in enumerate(paths)}
    return db_dir / "master.db", library, tmp_path / "backups"


def models_id():
    return sp.models.DjmdContent.ID


def files_sha(db_path):
    return {n: sp.sha256(db_path.parent / n) for n in sp.DB_FILES if (db_path.parent / n).exists()}


def state(db_path):
    with sp.open_db(db_path) as db:
        return sp.read_current(sp.find_folder(db))


TAGS = {
    "id0": tag("id0", energy=1, mood="warm", free=["acid"]),
    "id1": tag("id1", energy=1, bass=3, free=["acid", "dubby"]),
    "id2": tag("id2", mood="cold"),
}


@needs_db
def test_sync_writes_then_is_idempotent(rb):
    db_path, library, backups = rb
    plan = sp.sync(db_path, TAGS, library, backups, dry_run=False)
    assert plan.create_folder and set(plan.create) == {"energy 1", "mood warm", "mood cold", "bass 3", "#acid", "#dubby"}
    assert list(state(db_path)) == ["energy 1", "mood warm", "mood cold", "bass 3", "#acid", "#dubby"]
    assert len(list(backups.iterdir())) == 2  # one backup plus the lock file
    before = files_sha(db_path)
    assert sp.sync(db_path, TAGS, library, backups, dry_run=False).empty()
    assert files_sha(db_path) == before


@needs_db
def test_sync_follows_tag_changes(rb):
    db_path, library, backups = rb
    sp.sync(db_path, TAGS, library, backups, dry_run=False)
    changed = {**TAGS, "id1": tag("id1", energy=2, bass=3, free=["acid"]), "id3": tag("id3", free=["dubby"])}
    plan = sp.sync(db_path, changed, library, backups, dry_run=False)
    assert set(plan.create) == {"energy 2"}
    assert set(plan.refill) == {"energy 1", "#dubby"}
    after = state(db_path)
    assert list(after) == ["energy 1", "energy 2", "mood warm", "mood cold", "bass 3", "#acid", "#dubby"]
    assert after == state_of(changed, library, db_path)
    gone = {k: v for k, v in changed.items() if k != "id3"}
    assert sp.sync(db_path, gone, library, backups, dry_run=False).delete == ["#dubby"]
    assert sp.sync(db_path, gone, library, backups, dry_run=False).empty()


def state_of(tags, library, db_path):
    with sp.open_db(db_path) as db:
        tracks = [Track(content_id=str(c.ID), path=c.FolderPath or "") for c in db.get_content()]
    return desired(tracks, library, tags)


@needs_db
def test_sync_keeps_unmanaged_playlists(rb):
    db_path, library, backups = rb
    sp.sync(db_path, TAGS, library, backups, dry_run=False)
    with sp.open_db(db_path) as db:
        db.create_playlist("my picks", parent=sp.find_folder(db))
        db.commit()
    plan = sp.sync(db_path, {k: v for k, v in TAGS.items() if k != "id2"}, library, backups, dry_run=False)
    assert plan.delete == ["mood cold"] and plan.unmanaged == ["my picks"]
    assert list(state(db_path))[-1] == "my picks"


@needs_db
def test_dry_run_writes_nothing(rb):
    db_path, library, backups = rb
    before = files_sha(db_path)
    assert not sp.sync(db_path, TAGS, library, backups, dry_run=True).empty()
    assert files_sha(db_path) == before


@needs_db
def test_refuses_while_rekordbox_runs(rb, monkeypatch):
    db_path, library, backups = rb
    before = files_sha(db_path)
    monkeypatch.setattr(sp, "get_rekordbox_pid", lambda: 4242)
    with pytest.raises(SyncError, match="running"):
        sp.sync(db_path, TAGS, library, backups, dry_run=False)
    assert files_sha(db_path) == before


@needs_db
def test_refuses_while_locked(rb):
    db_path, library, backups = rb
    with sp.lock(backups), pytest.raises(SyncError, match="lock"):
        sp.sync(db_path, TAGS, library, backups, dry_run=False)


@needs_db
def test_failed_check_restores_backup(rb, monkeypatch):
    db_path, library, backups = rb
    before = files_sha(db_path)

    def broken(*_):
        raise SyncError("simulated")

    monkeypatch.setattr(sp, "verify", broken)
    with pytest.raises(SyncError, match="simulated"):
        sp.sync(db_path, TAGS, library, backups, dry_run=False)
    assert files_sha(db_path) == before
    assert state(db_path) == {}
