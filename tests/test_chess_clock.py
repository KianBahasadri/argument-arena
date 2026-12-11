import json
from types import SimpleNamespace

import pytest

from argument_arena.match_ui import available_actions, summary
from argument_arena.settings import DEFAULTS, ArenaError
from argument_arena.settings_ui import FeatureControls, SettingsTarget
from tests.helpers import A, B, message


async def _open_chess_lfg(
    product, *, minutes=5, increment=15, structure="message", extra=None, channel="555"
):
    settings = {
        "chess_clock": {
            "enabled": True,
            "initial_minutes": minutes,
            "increment_seconds": increment,
        },
        "turns": {"enabled": True, "structure": structure},
    }
    if extra:
        settings.update(extra)
    match = await product.arena.open_match(
        A, "https://discord.com/channels/123/1", settings=settings
    )
    await product.arena.attach_channel(match["id"], channel)
    return await product.arena.repo.match(match["id"])


async def _join_lfg(product, match, *, clock_advance=0):
    await message(
        product.arena,
        match,
        A,
        message_id=f"claim-{match['id']}",
        content="Carbon pricing reduces industrial emissions over time.",
    )
    if clock_advance:
        product.clock.advance(clock_advance)
    await message(
        product.arena,
        match,
        B,
        message_id=f"join-{match['id']}",
        content="I challenge that claim with sector compliance data.",
    )
    return await product.arena.repo.match(match["id"])


async def test_lfg_time_control_selection_and_lock_on_join(product):
    match = await product.arena.open_match(A, "https://discord.com/channels/123/1")
    await product.arena.attach_channel(match["id"], "555")
    config = await product.arena.config("123")
    assert "time_control" in available_actions(match, A, config, product.clock())
    assert "time_control" not in available_actions(match, B, config, product.clock())

    updated = await product.arena.settings(
        A,
        match["id"],
        {
            "chess_clock": {"enabled": True, "initial_minutes": 5, "increment_seconds": 15},
            "turns": {"enabled": True},
        },
        expected_revision=match["revision"],
    )
    assert updated["settings"]["chess_clock"]["enabled"]
    assert not updated["settings"]["inactivity"]["enabled"]
    assert updated["revision"] == 2

    async with product.arena.repo.unit() as unit:
        notices = await unit.rows(
            "SELECT id,data FROM jobs WHERE kind='notice' AND match_id=?", (match["id"],)
        )
    assert any(
        n["id"] == f"lfg-clock:{match['id']}:2"
        and "Chess clock 5m + 15s" in json.loads(n["data"])["text"]
        for n in notices
    )

    active_match = await _join_lfg(product, updated, clock_advance=600)
    assert active_match["state"] == "active"
    assert "time_control" not in available_actions(active_match, A, config, product.clock())
    with pytest.raises(ArenaError):
        await product.arena.settings(
            A, active_match["id"], {"chess_clock": {"enabled": False}}, expected_revision=2
        )


async def test_chess_clock_deduction_and_increment_message_mode(product):
    match = await _open_chess_lfg(product, minutes=5, increment=15, structure="message")
    match = await _join_lfg(product, match, clock_advance=120)
    # LFG wait and two opening turns never drain clocks.
    assert match["clocks"] == {A.id: 300.0, B.id: 300.0}
    assert match["next"] == A.id
    assert match["clock_started"] == product.clock()
    assert match["deadline"] == product.clock() + 300.0

    product.clock.advance(45)
    await message(product.arena, match, A, message_id="m-3", content="First rebuttal after 45s.")
    after_a = await product.arena.repo.match(match["id"])
    assert after_a["clocks"][A.id] == pytest.approx(270.0)
    assert after_a["clocks"][B.id] == pytest.approx(300.0)
    assert after_a["next"] == B.id
    assert after_a["clock_started"] == product.clock()
    assert after_a["deadline"] == product.clock() + 300.0

    async with product.arena.repo.unit() as unit:
        turn_notice = await unit.one(
            "SELECT data FROM jobs WHERE id=?", (f"turn:{match['id']}:{after_a['turn']}",)
        )
    body = json.loads(turn_notice["data"])["text"]
    assert f"<t:{int(after_a['deadline'])}:R>" in body
    assert "4m 30s" in body and "5m 00s" in body


async def test_chess_clock_deduction_and_increment_submit_mode(product):
    match = await _open_chess_lfg(product, minutes=5, increment=10, structure="submit")
    match = await _join_lfg(product, match)
    assert match["clocks"] == {A.id: 300.0, B.id: 300.0}
    assert match["next"] == A.id

    product.clock.advance(20)
    await message(
        product.arena, match, A, message_id="m-sub", content="Drafted response in submit mode."
    )
    # Posting alone in submit mode has not completed the turn yet.
    mid = await product.arena.repo.match(match["id"])
    assert mid["clocks"][A.id] == 300.0

    product.clock.advance(10)
    after = await product.arena.submit(A, match["id"])
    assert after["clocks"][A.id] == pytest.approx(280.0)
    assert after["next"] == B.id


async def test_chess_clock_forfeit_on_tick_and_late_post(product):
    m1 = await _open_chess_lfg(product, minutes=2, increment=10)
    m1 = await _join_lfg(product, m1)
    await product.arena.tick(True)
    for _ in range(2):
        product.clock.advance(60)
        await product.arena.tick(True)
    closed1 = await product.arena.repo.match(m1["id"])
    assert closed1["state"] == "closed"
    res1 = await product.arena.result(m1["id"], "123")
    assert res1["outcome"] == "forfeit"
    assert res1["winner"] == B.id
    assert res1["reason"] == "Chess clock expired"

    m2 = await _open_chess_lfg(product, minutes=2, increment=10, channel="556")
    m2 = await _join_lfg(product, m2)
    product.clock.advance(125)
    # Late post without an intervening tick still flags and forfeits.
    await message(product.arena, m2, A, message_id="m-late", content="Too late!")
    closed2 = await product.arena.repo.match(m2["id"])
    assert closed2["state"] == "closed"
    res2 = await product.arena.result(m2["id"], "123")
    assert res2["outcome"] == "forfeit"
    assert res2["winner"] == B.id
    assert res2["reason"] == "Chess clock expired"


async def test_pause_resume_channel_missing_and_minute_extensions(product):
    match = await _open_chess_lfg(product, minutes=5, increment=15)
    match = await _join_lfg(product, match)

    # Agreed pause after 30s
    product.clock.advance(30)
    await product.arena.action(A, match["id"], "pause")
    paused = await product.arena.action(B, match["id"], "pause")
    assert paused["state"] == "paused"
    assert paused["clocks"][A.id] == pytest.approx(270.0)
    assert paused["remaining"] == pytest.approx(270.0)
    assert paused["clock_started"] is None
    assert paused["deadline"] is None

    # Time passes while paused; resume restores exact remaining bank
    product.clock.advance(500)
    await product.arena.action(A, match["id"], "resume")
    resumed = await product.arena.action(B, match["id"], "resume")
    assert resumed["state"] == "active"
    assert resumed["clock_started"] == product.clock()
    assert resumed["deadline"] == product.clock() + 270.0

    # Agreed 3-minute extension adds 180s to active speaker
    await product.arena.action(A, match["id"], "extend", {"minutes": 3})
    extended = await product.arena.action(B, match["id"], "extend", {"minutes": 3})
    assert extended["clocks"][A.id] == pytest.approx(450.0)
    assert extended["deadline"] == product.clock() + 450.0

    with pytest.raises(ArenaError):
        await product.arena.action(A, match["id"], "extend", {"minutes": 0})

    # channel_missing freezes clock
    product.clock.advance(50)
    await product.arena.channel_missing("555")
    missing = await product.arena.repo.match(match["id"])
    assert missing["state"] == "paused"
    assert missing["clocks"][A.id] == pytest.approx(400.0)
    assert missing["clock_started"] is None
    assert missing["deadline"] is None


async def test_outage_compensation_shifts_clock_started_and_deadline(product):
    match = await _open_chess_lfg(product, minutes=5, increment=0)
    match = await _join_lfg(product, match)
    await product.arena.tick(True)

    # Simulate 300s outage (disconnected or >60s gap)
    product.clock.advance(300)
    await product.arena.tick(False)
    await product.arena.tick(True)
    compensated = await product.arena.repo.match(match["id"])
    assert compensated["state"] == "active"
    assert compensated["clock_started"] == product.clock()
    assert compensated["deadline"] == product.clock() + 300.0

    # Posting 10s after recovery only deducts 10s, not 310s
    product.clock.advance(10)
    await message(product.arena, compensated, A, message_id="m-rec", content="Recovered response.")
    after = await product.arena.repo.match(match["id"])
    assert after["clocks"][A.id] == pytest.approx(290.0)


async def test_low_time_warning_and_edits_do_not_alter_clock(product):
    match = await _open_chess_lfg(product, minutes=5, increment=0)
    match = await _join_lfg(product, match)
    await product.arena.tick(True)

    # Edits never pause, reset, or deduct extra clock time
    before_edit = await product.arena.repo.match(match["id"])
    product.clock.advance(20)
    await product.arena.edit_message(f"claim-{match['id']}", content="Edited claim text")
    after_edit = await product.arena.repo.match(match["id"])
    assert after_edit["clocks"] == before_edit["clocks"]
    assert after_edit["clock_started"] == before_edit["clock_started"]
    assert after_edit["deadline"] == before_edit["deadline"]

    # Threshold for 300s is max(60, 300*0.2) = 60s. Advance in <=60s ticks to 240s elapsed.
    await product.arena.tick(True)
    for _ in range(5):
        product.clock.advance(44)
        await product.arena.tick(True)
    # 20 + 5*44 = 240s elapsed -> 60s remaining
    warned = await product.arena.repo.match(match["id"])
    assert A.id in warned["low_time_warned"]

    # Subsequent tick should not emit a duplicate low-time warning
    product.clock.advance(10)
    await product.arena.tick(True)
    async with product.arena.repo.unit() as unit:
        warnings = await unit.rows(
            "SELECT id FROM jobs WHERE id LIKE ?", (f"low-time:{match['id']}:{A.id}%",)
        )
    assert len(warnings) == 1


async def test_legacy_match_and_worker_wake_interval(product):
    # Legacy guild config without chess_clock or chess-clock preset loads cleanly
    legacy_cfg = await product.arena.config("123")
    legacy_cfg["defaults"].pop("chess_clock")
    legacy_cfg["presets"].pop("chess-clock")
    async with product.arena.repo.unit() as unit:
        await unit.save("guild", "123", legacy_cfg)
    loaded = await product.arena.config("123")
    assert loaded["defaults"]["chess_clock"] == DEFAULTS["chess_clock"]

    # Legacy match document lacking chess_clock and clocks loads cleanly in UI
    match = await _open_chess_lfg(product, minutes=1, increment=0)
    match = await _join_lfg(product, match)
    legacy_match = dict(match)
    legacy_match["settings"] = dict(match["settings"])
    legacy_match["settings"].pop("chess_clock")
    legacy_match.pop("clocks", None)
    legacy_match.pop("clock_started", None)
    assert summary(legacy_match) is not None
    fake_client = SimpleNamespace(arena=product.arena, config=SimpleNamespace(guild_id="123"))
    components = FeatureControls(
        SettingsTarget(fake_client, A.id, match_id=legacy_match["id"]),
        legacy_match,
        False,
        {"default": loaded["defaults"]},
    ).to_components()
    assert components

    # Worker wakes ahead of 15s when active chess-clock match has < 15s left
    product.clock.advance(52)  # 8s remaining on 60s clock
    assert await product.worker._sleep_seconds() == pytest.approx(8.0)
