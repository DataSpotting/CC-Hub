from datetime import datetime, time
from zoneinfo import ZoneInfo

from cypher_metrics.schedule import is_due, next_run

CHI = ZoneInfo("America/Chicago")
AT = time(5, 0)


def test_next_run_is_the_next_local_five_am():
    # 2026-10-28 10:00Z is 05:00 CDT: strictly after means tomorrow's.
    assert next_run(datetime(2026, 10, 28, 9, 59), AT, CHI) == datetime(2026, 10, 28, 10, 0)
    assert next_run(datetime(2026, 10, 28, 10, 0), AT, CHI) == datetime(2026, 10, 29, 10, 0)


def test_stays_at_five_local_across_the_clocks_going_back():
    # CDT ends 2026-11-01 at 02:00: 05:00 local is 10:00Z before it, 11:00Z (CST) from that morning on.
    assert next_run(datetime(2026, 10, 31, 9, 0), AT, CHI) == datetime(2026, 10, 31, 10, 0)
    assert next_run(datetime(2026, 10, 31, 10, 0), AT, CHI) == datetime(2026, 11, 1, 11, 0)
    assert next_run(datetime(2026, 11, 1, 11, 0), AT, CHI) == datetime(2026, 11, 2, 11, 0)


def test_stays_at_five_local_across_the_clocks_going_forward():
    # CST ends 2027-03-14 at 02:00: 11:00Z before, 10:00Z after.
    assert next_run(datetime(2027, 3, 13, 11, 0), AT, CHI) == datetime(2027, 3, 14, 10, 0)


def test_the_local_day_decides_not_the_utc_day():
    # 03:00Z on the 29th is still the evening of the 28th in Chicago.
    assert next_run(datetime(2026, 10, 29, 3, 0), AT, CHI) == datetime(2026, 10, 29, 10, 0)


def test_a_restart_catches_up_only_when_todays_pull_is_missing():
    now = datetime(2026, 10, 28, 15, 0)  # 10:00 local, after today's 05:00
    assert is_due(None, now, AT, CHI)
    assert is_due(datetime(2026, 10, 27, 10, 5), now, AT, CHI)  # yesterday's
    assert not is_due(datetime(2026, 10, 28, 10, 5), now, AT, CHI)  # this morning's
    early = datetime(2026, 10, 28, 8, 0)  # 03:00 local, before today's
    assert not is_due(datetime(2026, 10, 27, 10, 5), early, AT, CHI)


def test_heartbeat_health(tmp_path):
    import os

    from cypher_metrics.health import healthy

    beat = tmp_path / "beat"
    assert not healthy(str(beat))  # no file: the loop never started
    beat.touch()
    now = os.stat(beat).st_mtime
    assert healthy(str(beat), now + 60)
    assert not healthy(str(beat), now + 600)


async def test_the_heartbeat_is_kept_while_a_long_pull_runs(tmp_path, monkeypatch):
    import asyncio

    from cypher_metrics import run as run_module

    beat = tmp_path / "beat"
    monkeypatch.setattr(run_module, "HEARTBEAT", beat)
    task = asyncio.create_task(run_module._beat())
    await asyncio.sleep(0.05)
    task.cancel()
    assert beat.exists()  # written at once, independent of whatever else the loop is doing
