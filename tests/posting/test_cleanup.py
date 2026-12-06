"""Housekeeping: prune what no post can still send, never what one can."""

from __future__ import annotations

import os
import time

import pytest

from hub.posting.config import settings
from hub.posting.models import ScheduledPost
from hub.posting.services import housekeeping
from hub.posting.timeutils import utcnow

DAY = 86400


@pytest.fixture(autouse=True)
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    settings.ensure_media_dirs()


def _file(directory, name, *, age_days, size=10):
    path = directory / name
    path.write_bytes(b"x" * size)
    stamp = time.time() - age_days * DAY
    os.utime(path, (stamp, stamp))
    return path


async def _post(session, status, *paths, content_type="image"):
    post = ScheduledPost(
        source="manual",
        content_type=content_type,
        custom_text="x",
        platforms={"bluesky": {}},
        scheduled_time=utcnow(),
        status=status,
        cooldown_days=0,
        options={"image_paths": [str(p) for p in paths]} if paths else None,
    )
    session.add(post)
    await session.commit()
    await session.refresh(post)
    return post


def _names(group):
    return sorted(c.path.name for c in group)


async def test_an_old_unreferenced_upload_is_a_candidate(session):
    old = _file(settings.uploads_dir, "orphan.jpg", age_days=40)
    _file(settings.uploads_dir, "fresh.jpg", age_days=1)

    plan = await housekeeping.plan_cleanup(session, days=30)

    assert _names(plan.uploads) == ["orphan.jpg"]
    assert old.exists()  # planning deletes nothing


@pytest.mark.parametrize("status", ["pending", "processing"])
async def test_a_live_posts_photo_is_never_a_candidate(session, status):
    photo = _file(settings.uploads_dir, "live.jpg", age_days=400)
    await _post(session, status, photo)

    plan = await housekeeping.plan_cleanup(session, days=30)

    assert plan.uploads == [] and plan.protected == 1


@pytest.mark.parametrize(
    "status", ["posted", "cancelled", "skipped", "failed", "partial"]
)
async def test_a_finished_posts_photo_goes_once_it_is_old_enough(session, status):
    old = _file(settings.uploads_dir, "old.jpg", age_days=40)
    recent = _file(settings.uploads_dir, "recent.jpg", age_days=3)
    await _post(session, status, old)
    await _post(session, status, recent, content_type="custom_text")

    plan = await housekeeping.plan_cleanup(session, days=30)

    assert _names(plan.uploads) == ["old.jpg"]  # the recent one waits, retry may need it


async def test_a_photo_shared_with_a_live_post_is_kept(session):
    shared = _file(settings.uploads_dir, "shared.jpg", age_days=90)
    await _post(session, "posted", shared)
    await _post(session, "pending", shared)

    plan = await housekeeping.plan_cleanup(session, days=30)

    assert plan.uploads == []


async def test_stale_image_post_copies_follow_their_post(session):
    done = await _post(session, "posted")
    live = await _post(session, "pending")
    _file(settings.generated_dir, f"post-{done.id}.jpg", age_days=40)
    _file(settings.generated_dir, f"post-{done.id}-2-ig.jpg", age_days=40)
    _file(settings.generated_dir, f"post-{live.id}.jpg", age_days=40)
    _file(settings.generated_dir, "post-999999.jpg", age_days=40)  # its post is gone
    _file(settings.generated_dir, f"post-{done.id}-3.jpg", age_days=2)  # too recent
    _file(settings.generated_dir, "postcard-notes.jpg", age_days=40)  # not ours

    plan = await housekeeping.plan_cleanup(session, days=30)

    assert _names(plan.copies) == sorted(
        [f"post-{done.id}.jpg", f"post-{done.id}-2-ig.jpg", "post-999999.jpg"]
    )
    assert plan.protected == 1


async def test_old_cards_go_by_age_alone(session):
    _file(settings.generated_dir, "quote-abc.jpg", age_days=40)
    _file(settings.generated_dir, "quote-new.jpg", age_days=1)
    _file(settings.generated_dir, "theme-preview.jpg", age_days=400)

    plan = await housekeeping.plan_cleanup(session, days=30)

    assert _names(plan.cards) == ["quote-abc.jpg"]


async def test_apply_deletes_the_plan_and_tolerates_a_vanished_file(session):
    a = _file(settings.uploads_dir, "a.jpg", age_days=40, size=100)
    b = _file(settings.uploads_dir, "b.jpg", age_days=40, size=50)
    plan = await housekeeping.plan_cleanup(session, days=30)
    b.unlink()  # gone between planning and applying

    removed, freed = housekeeping.apply_cleanup(plan)

    assert (removed, freed) == (1, 100) and not a.exists()


async def test_missing_media_folders_are_not_an_error(session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_root", tmp_path / "nowhere")
    plan = await housekeeping.plan_cleanup(session, days=30)
    assert plan.total == 0


# --- the script ---


def _load_script():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "posting" / "cleanup.py"
    spec = importlib.util.spec_from_file_location("cleanup_script", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_script_reports_first_and_deletes_only_with_apply(
    session, engine, monkeypatch, capsys
):
    import argparse

    from sqlalchemy.ext.asyncio import async_sessionmaker

    script = _load_script()
    monkeypatch.setattr(
        script, "SessionLocal", async_sessionmaker(bind=engine, expire_on_commit=False)
    )
    orphan = _file(settings.uploads_dir, "orphan.jpg", age_days=40)

    assert await script.run(argparse.Namespace(days=30, apply=False)) == 0
    assert orphan.exists()
    assert "Re-run with --apply" in capsys.readouterr().out

    assert await script.run(argparse.Namespace(days=30, apply=True)) == 0
    assert not orphan.exists()
    assert "Deleted 1 file" in capsys.readouterr().out
