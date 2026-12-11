import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord import app_commands

from argument_arena.admin_ui import OutputsView, RoutesView, show_admin
from argument_arena.client import ArenaClient
from argument_arena.config import Config
from argument_arena.curriculum import find_fallacy
from argument_arena.discord_gateway import DiscordGateway
from argument_arena.help_ui import HELP, show_help
from argument_arena.match_ui import (
    Draft,
    DraftView,
    MatchView,
    available_actions,
    filtered_result,
    show_claims,
    show_match,
    show_picker,
    show_staff,
    staff_outcome,
    summary,
)
from argument_arena.member_ui import (
    ProfileView,
    TrainingView,
    profile_preferences,
    show_leaderboard,
    show_profile,
    show_training,
    training_current,
    training_difficulty,
    training_library,
)
from argument_arena.providers import ProviderError
from argument_arena.settings import DEFAULTS, WEIGHTS, Actor, ArenaError
from argument_arena.settings_ui import (
    FeatureControls,
    FeatureView,
    SettingsTarget,
    parameters,
    show_settings,
)
from argument_arena.ui import Panel, parse_json
from tests.helpers import ADMIN, STAFF, A, B, active, drain, message, pending


def interaction(user=10, admin=False, guild=123, channel=999, roles=()):
    request = SimpleNamespace(
        guild_id=guild,
        channel_id=channel,
        channel=SimpleNamespace(id=channel, parent_id=None),
        user=SimpleNamespace(id=user, bot=False, roles=[SimpleNamespace(id=r) for r in roles]),
        permissions=discord.Permissions(administrator=admin),
        response=SimpleNamespace(
            is_done=Mock(return_value=False),
            send_message=AsyncMock(),
            edit_message=AsyncMock(),
            send_modal=AsyncMock(),
            defer=AsyncMock(),
        ),
        followup=SimpleNamespace(send=AsyncMock()),
    )

    async def done(*args, **kwargs):
        request.response.is_done.return_value = True

    request.response.defer.side_effect = done
    request.response.send_modal.side_effect = done
    request.response.send_message.side_effect = done
    request.response.edit_message.side_effect = done
    return request


def packet(request):
    call = request.followup.send.call_args or request.response.send_message.call_args
    if call:
        assert call.kwargs["ephemeral"] is True
    else:
        call = request.response.edit_message.call_args
    assert call.kwargs["allowed_mentions"].everyone is False
    return call


def view(request):
    return packet(request).kwargs["view"]


def content(request):
    call = packet(request)
    if "file" in call.kwargs:
        return call.kwargs["file"].fp.read().decode()
    if "embed" in call.kwargs:
        return str(call.kwargs["embed"].to_dict())
    if isinstance(call.kwargs.get("view"), discord.ui.LayoutView):
        return str(call.kwargs["view"].to_components())
    return call.args[0]


async def choose(panel, request, value, index=0):
    items = (
        list(panel.walk_children()) if isinstance(panel, discord.ui.LayoutView) else panel.children
    )
    button = next(
        (
            item
            for item in items
            if isinstance(item, discord.ui.Button) and item.custom_id == f"action:{value}"
        ),
        None,
    )
    if button is None and isinstance(panel, MatchView):
        more = interaction(
            request.user.id,
            request.permissions.administrator,
            request.guild_id,
            request.channel_id,
            tuple(role.id for role in request.user.roles),
        )
        await panel.more(more)
        panel = view(more)
        button = next(
            (
                item
                for item in panel.children
                if isinstance(item, discord.ui.Button) and item.custom_id == f"action:{value}"
            ),
            None,
        )
    if button is not None:
        await button.callback(request)
        return
    selector = [item for item in items if isinstance(item, discord.ui.Select)][index]
    assert value in [option.value for option in selector.options]
    selector._values = [value]
    await selector.callback(request)


async def submit_form(form, request, **values):
    for key, value in values.items():
        form.inputs[key]._value = value
    await form.on_submit(request)


@pytest.fixture
async def client(product, tmp_path):
    async with ArenaClient(Config(123, tmp_path / "token"), product.arena.repo.storage) as result:
        result.arena = product.arena
        result.assistance = product.assistance
        result.training = product.training
        result.profiles = product.profiles
        result.gateway = product.gateway
        yield result


def draft(client):
    return Draft(
        client,
        A.id,
        B.id,
        "https://discord.com/channels/123/888",
        deepcopy(DEFAULTS),
        {"default": deepcopy(DEFAULTS)},
        topic="Keep a public record",
        positions=["For", "Against"],
    )


async def test_registered_surface_is_seven_guild_only_commands_without_arguments(client):
    commands = client.tree.get_commands(guild=client.guild)
    assert {c.name for c in commands} == {
        "start",
        "match",
        "train",
        "profile",
        "leaderboard",
        "admin",
        "help",
    }
    assert not any(isinstance(c, app_commands.Group) for c in commands)
    for command in commands:
        schema = command.to_dict(client.tree)
        assert schema["dm_permission"] is False
        assert command.guild_only
        assert schema["options"] == []
        assert not command.parameters


@pytest.mark.parametrize("channel", [999, 888])
@pytest.mark.parametrize("claim", ["Publish a shared public record", "*" * 3990 + " FINAL END"])
async def test_start_opens_lfg_without_a_modal_and_retains_defaults_and_origin(
    client, product, channel, claim
):
    await product.arena.setup(ADMIN, {"defaults": {"inactivity": {"hours": 48}}})
    request = interaction(channel=channel)

    async def create(job):
        await product.arena.attach_channel(job["match_id"], "900")

    client.gateway.create.side_effect = create
    command = client.tree.get_command("start", guild=client.guild)
    await command._do_call(request, {})
    request.response.send_modal.assert_not_awaited()
    client.gateway.create.assert_awaited_once()
    assert "LFG" in content(request)
    async with product.arena.repo.unit() as unit:
        rows = await unit.rows("SELECT id FROM matches")
        assert len(rows) == 1
        assert len(await unit.rows("SELECT id FROM jobs WHERE kind='create'")) == 1
    match = await product.arena.repo.match(rows[0]["id"])
    assert match["topic"] == "" and match["players"] == [A.id]
    assert match["state"] == "lfg" and match["channel"] == "900"
    assert match["next"] is None and match["deadline"] is None
    assert match["settings"]["inactivity"]["hours"] == 48
    assert match["origin"].endswith(f"/{channel}")
    await message(product.arena, match, content=claim)
    await message(product.arena, match, B, "101", "Here is why I disagree.")
    match = await product.arena.repo.match(match["id"])
    assert match["topic"] == claim
    assert match["positions"] == [claim, "Challenges the claim."]
    assert match["state"] == "active" and match["players"] == [A.id, B.id]
    assert match["next"] == A.id and match["deadline"] == product.clock() + 48 * 3600
    if len(claim) > 700:
        shown = interaction(channel=900)
        await show_match(shown, client, match["id"])
        reading = interaction(channel=channel)
        await next(
            item for item in view(shown).children if item.label == "Read full claim"
        ).callback(reading)
        assert packet(reading).kwargs["embed"].description == claim


async def test_match_picker_starts_and_cancels_lfg_without_an_opponent(client, product):
    request = interaction()
    await show_picker(request, client)
    await next(item for item in view(request).children if item.label == "Start a match").callback(
        interaction()
    )
    listed = interaction()
    await show_picker(listed, client)
    selector = next(item for item in view(listed).children if isinstance(item, discord.ui.Select))
    assert selector.options[0].label.startswith("Awaiting claim")
    match_id = selector.options[0].value
    current = interaction()
    await show_match(current, client, match_id)
    assert not {"action:accept", "action:edit"} & {
        item.custom_id for item in view(current).children
    }
    cancel = interaction()
    await choose(view(current), cancel, "cancel")
    assert "immediately" in content(cancel)
    await view(cancel).confirm(interaction())
    assert (await product.arena.repo.match(match_id))["state"] == "closed"


async def test_start_keeps_durable_creation_when_discord_is_temporarily_unavailable(
    client, product
):
    client.gateway.create.side_effect = ProviderError("guild_unavailable")
    request = interaction()
    await client.tree.get_command("start", guild=client.guild)._do_call(request, {})
    assert "being created" in content(request)
    request.response.send_modal.assert_not_awaited()
    async with product.arena.repo.unit() as unit:
        assert len(await unit.rows("SELECT id FROM matches WHERE state='lfg'")) == 1
        assert (
            len(await unit.rows("SELECT id FROM jobs WHERE kind='create' AND state='pending'")) == 1
        )


async def test_gateway_keeps_the_official_reply_that_finishes_a_match(client, product):
    await product.arena.setup(
        ADMIN,
        {"defaults": {"judging": {"enabled": False}, "limits": {"enabled": True, "rounds": 1}}},
    )
    match = await product.arena.open_match(A, "url")
    await product.arena.attach_channel(match["id"], "900")
    client.gateway = DiscordGateway(client, product.arena)
    posts = [
        SimpleNamespace(
            id=100 + index,
            guild=SimpleNamespace(id=123),
            channel=SimpleNamespace(id=900),
            author=SimpleNamespace(id=member, bot=False, roles=[]),
            content="An opening argument.",
            jump_url=f"https://discord.com/channels/123/900/{100 + index}",
            created_at=datetime.now(UTC),
            delete=AsyncMock(),
        )
        for index, member in enumerate((10, 20))
    ]
    for post in posts:
        await client.on_message(post)
        post.delete.assert_not_awaited()
    assert (await product.arena.repo.match(match["id"]))["state"] == "closed"


async def test_draft_validation_cancel_expiry_and_double_send_leave_no_active_channel(
    client, product
):
    proposal = draft(client)
    panel = DraftView(proposal)
    form_request = interaction()
    await panel.edit(form_request)
    form = form_request.response.send_modal.call_args.args[0]
    for invalid_claim in ("x", " " * 10, "x" * 4001):
        invalid = interaction()
        await submit_form(form, invalid, claim=invalid_claim)
        assert "3–4000" in content(invalid)
        assert proposal.topic == "Keep a public record"
    await panel.cancel(interaction())
    with pytest.raises(ArenaError, match="cancelled"):
        await panel.send(interaction())
    expired = draft(client)
    expired.created -= 901
    with pytest.raises(ArenaError, match="expired"):
        expired.check()
    async with product.arena.repo.unit() as unit:
        assert not await unit.rows("SELECT id FROM matches")
    proposal = draft(client)
    results = await asyncio.gather(
        DraftView(proposal).send(interaction()),
        DraftView(proposal).send(interaction()),
        return_exceptions=True,
    )
    assert sum(isinstance(result, ArenaError) for result in results) == 1
    async with product.arena.repo.unit() as unit:
        assert len(await unit.rows("SELECT id FROM matches")) == 1
        assert not await unit.rows("SELECT id FROM jobs WHERE kind='create'")


async def test_draft_features_are_typed_and_dependencies_and_ranked_rules_apply(client):
    proposal = draft(client)
    target = SettingsTarget(client, A.id, draft=proposal)
    request = interaction()
    await show_settings(request, target)
    controls = view(request)
    assert isinstance(controls, FeatureControls)
    assert controls.total_children_count <= 40
    assert {
        item.custom_id.removeprefix("action:")
        for item in controls.walk_children()
        if isinstance(item, discord.ui.Button)
        and item.custom_id != "action:advanced"
        and item.custom_id != "action:summary"
    } == set(DEFAULTS)
    changed = interaction()
    await choose(controls, changed, "research")
    changed.response.edit_message.assert_awaited_once()
    assert isinstance(view(changed), FeatureControls)
    assert not proposal.settings["research"]["enabled"]
    assert not proposal.settings["corrections"]["enabled"]
    feature = FeatureView(target, proposal.snapshot(), "inactivity", True)
    request = interaction()
    await feature.parameter(request, "hours")
    await submit_form(request.response.send_modal.call_args.args[0], interaction(), value="48")
    assert proposal.settings["inactivity"]["hours"] == 48
    ranked = FeatureView(target, proposal.snapshot(), "ranked", True)
    await ranked.toggle(interaction())
    assert proposal.settings["ranked"]["enabled"]
    assert proposal.settings["inactivity"]["hours"] == 24
    assert proposal.settings["limits"]["enabled"]
    # All six weights can be changed atomically without JSON or an invalid intermediate sum.
    await ranked.toggle(interaction())
    judge = FeatureView(target, proposal.snapshot(), "judging", True)
    request = interaction()
    await judge.parameter(request, "weights")
    await submit_form(
        request.response.send_modal.call_args.args[0], interaction(), value="30 15 15 20 10 10"
    )
    assert proposal.settings["judging"]["weights"]["reasoning"] == 30
    assert sum(proposal.settings["judging"]["weights"].values()) == 100
    model_request = interaction()
    await judge.parameter(model_request, "model")
    assert [item.custom_id for item in view(model_request).children] == ["action:0"]
    assert dict(parameters(DEFAULTS["judging"]))[("weights",)] == WEIGHTS


async def test_feature_controls_toggle_in_place_apply_presets_and_keep_advanced_options(client):
    proposal = draft(client)
    target = SettingsTarget(client, A.id, draft=proposal)
    request = interaction()
    await show_settings(request, target)
    controls = view(request)
    assert "embed" not in packet(request).kwargs
    off = interaction()
    await choose(controls, off, "civility")
    assert not proposal.settings["civility"]["enabled"]
    off_button = next(
        item
        for item in view(off).walk_children()
        if isinstance(item, discord.ui.Button) and item.custom_id == "action:civility"
    )
    assert off_button.label.endswith("Off")
    assert off_button.style == discord.ButtonStyle.secondary
    coached = interaction()
    await choose(view(off), coached, "coaching")
    assert proposal.settings["coaching"]["enabled"]
    reset = interaction()
    await choose(view(coached), reset, "default")
    assert proposal.settings == DEFAULTS
    advanced = interaction()
    await choose(view(reset), advanced, "advanced")
    assert {option.value for option in view(advanced).children[0].options} == set(DEFAULTS)
    details = interaction()
    await choose(view(advanced), details, "research")
    assert isinstance(view(details), FeatureView)


async def test_feature_controls_reject_stale_changes_and_enforce_private_panel_owner(
    client, product
):
    match = await pending(product.arena)
    target = SettingsTarget(client, A.id, match_id=match["id"])
    request = interaction()
    await show_settings(request, target)
    controls = view(request)
    for denied in (interaction(30), interaction(guild=456)):
        assert not await controls.interaction_check(denied)
        assert "panel" in content(denied)
    await product.arena.settings(B, match["id"], {"coaching": {"enabled": True}})
    with pytest.raises(ArenaError, match="Settings changed"):
        await choose(controls, interaction(), "research")
    current = await product.arena.repo.match(match["id"])
    assert current["settings"]["research"]["enabled"]
    assert current["settings"]["coaching"]["enabled"]


async def test_feature_controls_are_read_only_for_spectators_and_after_acceptance(client, product):
    match = await pending(product.arena)
    spectator = interaction(30)
    target = SettingsTarget(client, "30", match_id=match["id"])
    await show_settings(spectator, target)
    controls = view(spectator)
    toggles = [
        item
        for item in controls.walk_children()
        if isinstance(item, discord.ui.Button)
        and item.custom_id not in {"action:advanced", "action:summary"}
    ]
    assert len(toggles) == len(DEFAULTS) and all(item.disabled for item in toggles)
    with pytest.raises(ArenaError, match="participants"):
        await choose(controls, interaction(30), "research")
    await product.arena.accept(A, match["id"], 1)
    await product.arena.accept(B, match["id"], 1)
    await product.arena.attach_channel(match["id"], "900")
    owner = interaction()
    await show_settings(owner, SettingsTarget(client, A.id, match_id=match["id"]))
    with pytest.raises(ArenaError, match="locked"):
        await choose(view(owner), interaction(), "research")


async def test_feature_controls_recheck_admin_role_before_changing_server_defaults(client, product):
    target = SettingsTarget(client, ADMIN.id, server=True)
    request = interaction(40, True)
    await show_settings(request, target)
    assert view(request).total_children_count <= 40
    with pytest.raises(ArenaError, match="Administrator"):
        await choose(view(request), interaction(40), "research")
    assert (await product.arena.config(A.guild))["defaults"]["research"]["enabled"]


@pytest.mark.parametrize("claim", ["Publish the revised public record", "r" * 4000])
async def test_negotiation_rejects_stale_confirmation_and_requires_both_on_same_revision(
    client, product, claim
):
    match = await pending(product.arena)
    config = await product.arena.config(A.guild)
    a_view = MatchView(client, match, A, config)
    await a_view.selected(interaction(), "accept")
    assert (await product.arena.repo.match(match["id"]))["confirmed"] == [A.id]
    b_view = MatchView(client, match, B, config)
    edit = interaction(20)
    await b_view.selected(edit, "edit")
    form = edit.response.send_modal.call_args.args[0]
    assert len(form.children) == 1
    assert form.inputs["claim"].default == match["positions"][0]
    await submit_form(
        form,
        interaction(20),
        claim=claim,
    )
    current = await product.arena.repo.match(match["id"])
    assert current["revision"] == 2 and current["confirmed"] == []
    assert current["topic"] == claim
    assert current["positions"] == [claim, "Challenges the claim."]
    with pytest.raises(ArenaError, match="Settings changed"):
        await a_view.selected(interaction(), "accept")
    await MatchView(client, current, A, config).selected(interaction(), "accept")
    assert (await product.arena.repo.match(match["id"]))["state"] == "challenge"
    await MatchView(client, current, B, config).selected(interaction(20), "accept")
    current = await product.arena.repo.match(match["id"])
    assert current["state"] == "starting" and current["channel"] is None
    async with product.arena.repo.unit() as unit:
        assert len(await unit.rows("SELECT id FROM jobs WHERE kind='create'")) == 1


async def test_settings_forms_reject_other_owner_guild_and_stale_revision(client, product):
    match = await pending(product.arena)
    target = SettingsTarget(client, A.id, match_id=match["id"])
    feature = FeatureView(target, match, "inactivity", True)
    request = interaction()
    await feature.parameter(request, "hours")
    form = request.response.send_modal.call_args.args[0]
    for denied in (interaction(30), interaction(guild=456)):
        await submit_form(form, denied, value="72")
        assert "panel" in content(denied)
    await product.arena.settings(B, match["id"], {"inactivity": {"hours": 48}})
    stale = interaction()
    await submit_form(form, stale, value="72")
    assert "Settings changed" in content(stale)
    assert (await product.arena.repo.match(match["id"]))["settings"]["inactivity"]["hours"] == 48


@pytest.mark.parametrize(
    "action,outcome", [("finish", "inconclusive"), ("draw", "draw"), ("cancel", "cancelled")]
)
async def test_mutual_endings_are_distinct_and_require_opponent_agreement(
    client, product, action, outcome
):
    match = await active(product.arena, {"judging": {"enabled": False}})
    config = await product.arena.config(A.guild)
    request = interaction()
    await MatchView(client, match, A, config).selected(request, action)
    await view(request).confirm(interaction())
    current = await product.arena.repo.match(match["id"])
    assert current["state"] == "active"
    assert current["proposal"]["action"] == action
    await MatchView(client, current, B, config).selected(interaction(20), "agree")
    assert (await product.arena.result(match["id"], A.guild))["outcome"] == outcome


async def test_concession_is_immediate_only_after_explicit_confirmation(client, product):
    match = await active(product.arena)
    request = interaction()
    await MatchView(client, match, A, await product.arena.config(A.guild)).selected(
        request, "concede"
    )
    assert (await product.arena.repo.match(match["id"]))["state"] == "active"
    assert "Immediate loss" in content(request)
    await view(request).confirm(interaction())
    result = await product.arena.result(match["id"], A.guild)
    assert result["outcome"] == "concession" and result["winner"] == B.id
    duplicate = interaction()
    await view(request).confirm(duplicate)
    assert "already been used" in content(duplicate)


async def test_stale_pending_proposal_cannot_be_agreed(client, product):
    match = await active(product.arena)
    await product.arena.action(A, match["id"], "pause")
    current = await product.arena.repo.match(match["id"])
    b_panel = MatchView(client, current, B, await product.arena.config(A.guild))
    await product.arena.action(A, match["id"], "draw")
    with pytest.raises(ArenaError, match="proposal changed"):
        await b_panel.selected(interaction(20), "agree")
    assert (await product.arena.repo.match(match["id"]))["state"] == "active"
    with pytest.raises(ArenaError, match="proposal changed"):
        await product.arena.action(B, match["id"], "pause", expected_proposal=current["proposal"])


async def test_lifecycle_menus_preserve_clock_and_extension_agreement(client, product):
    match = await active(product.arena, {"turns": {"structure": "submit"}})
    config = await product.arena.config(A.guild)
    await message(product.arena, match)
    await MatchView(client, match, A, config).selected(interaction(), "submit")
    match = await product.arena.repo.match(match["id"])
    assert match["next"] == B.id
    await MatchView(client, match, A, config).selected(interaction(), "pause")
    match = await product.arena.repo.match(match["id"])
    await MatchView(client, match, B, config).selected(interaction(20), "agree")
    match = await product.arena.repo.match(match["id"])
    assert match["state"] == "paused" and match["deadline"] is None
    original = match["remaining"]
    request = interaction()
    await MatchView(client, match, A, config).selected(request, "extend")
    await submit_form(request.response.send_modal.call_args.args[0], interaction(), hours="12")
    match = await product.arena.repo.match(match["id"])
    await MatchView(client, match, B, config).selected(interaction(20), "agree")
    match = await product.arena.repo.match(match["id"])
    assert match["remaining"] == original + 12 * 3600
    await MatchView(client, match, A, config).selected(interaction(), "resume")
    match = await product.arena.repo.match(match["id"])
    await MatchView(client, match, B, config).selected(interaction(20), "agree")
    match = await product.arena.repo.match(match["id"])
    assert match["deadline"] == product.clock() + original + 12 * 3600


async def test_flexible_speaker_request_and_audience_vote_use_member_selection(client, product):
    match = await active(
        product.arena, {"turns": {"enabled": False}, "audience": {"enabled": True}}
    )
    config = await product.arena.config(A.guild)
    assert match["next"] is None and match["deadline"] is None
    request = interaction()
    await MatchView(client, match, A, config).selected(request, "request")
    await choose(view(request), interaction(), B.id)
    match = await product.arena.repo.match(match["id"])
    await MatchView(client, match, B, config).selected(interaction(20), "agree")
    match = await product.arena.repo.match(match["id"])
    assert match["next"] == B.id and match["deadline"] == product.clock() + 24 * 3600
    await product.arena.action(A, match["id"], "concede")
    match = await product.arena.repo.match(match["id"])
    spectator = Actor("30", A.guild)
    vote = interaction(30)
    await MatchView(client, match, spectator, config).selected(vote, "vote")
    await choose(view(vote), interaction(30), A.id)
    result = await product.arena.result(match["id"], A.guild)
    assert result["audience_votes"][A.id] == 1 and result["winner"] == B.id


async def test_draft_preset_and_stale_review_do_not_send_old_configuration(client, product):
    proposal = draft(client)
    proposal.presets["slow"] = deepcopy(DEFAULTS)
    proposal.presets["slow"]["inactivity"]["hours"] = 48
    original = DraftView(proposal)
    request = interaction()
    await original.preset(request, "slow")
    assert proposal.settings["inactivity"]["hours"] == 48
    with pytest.raises(ArenaError, match="draft changed"):
        await original.send(interaction())
    await view(request).send(interaction())
    async with product.arena.repo.unit() as unit:
        rows = await unit.rows("SELECT data FROM matches")
    assert len(rows) == 1 and json.loads(rows[0]["data"])["settings"]["inactivity"]["hours"] == 48


async def test_moderation_outcome_forms_recheck_authority_and_record_decisions(client, product):
    match = await active(product.arena)
    request = interaction(50, roles=(7,))
    await show_staff(request, client, match)
    outcomes = interaction(50, roles=(7,))
    await staff_outcome(outcomes, view(request), match)
    reason = interaction(50, roles=(7,))
    await choose(view(outcomes), reason, "inconclusive")
    form = reason.response.send_modal.call_args.args[0]
    denied = interaction(50)
    await submit_form(form, denied, reason="The evidence is not sufficient for a decision.")
    assert "moderator" in content(denied)
    assert (await product.arena.repo.match(match["id"]))["state"] == "active"
    await submit_form(
        form, interaction(50, roles=(7,)), reason="The evidence is not sufficient for a decision."
    )
    result = await product.arena.result(match["id"], A.guild)
    assert result["outcome"] == "inconclusive" and result["staff_review"]["actor"] == STAFF.id


async def test_every_feature_can_be_inspected_and_parameters_have_valid_ui_components(client):
    proposal = draft(client)
    target = SettingsTarget(client, A.id, draft=proposal)
    for feature, values in proposal.settings.items():
        controls = FeatureView(target, proposal.snapshot(), feature, True)
        assert len(controls.to_components()) <= 5
        for path, _value in parameters(values):
            request = interaction()
            await controls.parameter(request, ".".join(path))
            if request.response.send_modal.called:
                form = request.response.send_modal.call_args.args[0]
                assert len(form.children) <= 5
                assert all(len(child.to_component_dict()["label"]) <= 45 for child in form.children)
            else:
                assert all(isinstance(item, discord.ui.Button) for item in view(request).children)
                assert 1 <= len(view(request).children) <= 5
        request = interaction()
        await controls.details(request)
        shown = content(request).lower()
        assert feature.replace("_", " ") in shown and "{" not in shown


async def test_state_and_permissions_control_actions_and_server_admin_enforces_at_execution(
    client, product
):
    match = await active(product.arena, {"turns": {"structure": "submit"}})
    config = await product.arena.config(A.guild)
    assert "submit" in available_actions(match, A, config, product.clock())
    assert "submit" not in available_actions(match, B, config, product.clock())
    spectator = Actor("30", "123")
    assert not set(available_actions(match, spectator, config, product.clock())) & {
        "pause",
        "cancel",
        "concede",
        "staff",
    }
    assert "staff" in available_actions(match, STAFF, config, product.clock())
    with pytest.raises(ArenaError, match="moderator"):
        await show_admin(interaction(30), client)
    admin_request = interaction(40, True)
    await show_admin(admin_request, client)
    denied = interaction(40)
    with pytest.raises(ArenaError, match="moderator"):
        await choose(view(admin_request), denied, "routes")
    admin_request = interaction(40, True)
    await show_admin(admin_request, client)
    advanced = interaction(40, True)
    await choose(view(admin_request), advanced, "advanced")
    revoked = interaction(40)
    await submit_form(
        advanced.response.send_modal.call_args.args[0], revoked, patch='{"max_concurrent": 9}'
    )
    assert "Administrator" in content(revoked)
    assert (await product.arena.config(A.guild))["max_concurrent"] == 3
    moderator = interaction(50, roles=(7,))
    await show_admin(moderator, client)
    assert [item.custom_id for item in view(moderator).children] == ["action:moderate"]


async def test_routes_and_outputs_use_native_pickers_and_preserve_unedited_fields(client, product):
    panel = RoutesView(client, "40")
    assert len(panel.to_components()) == 4
    for index, picker in enumerate(panel.children[:3]):
        picker._values = [SimpleNamespace(id=index + 11, guild=SimpleNamespace(id=123))]
        await picker.callback(interaction(40, True))
    await panel.save(interaction(40, True))
    config = await product.arena.config(A.guild)
    assert config["categories"]["active"] == "11"
    assert config["categories"] == {"active": "11", "completed": "12", "cancelled": "13"}
    outputs = OutputsView(client, "40")
    outputs.children[0]._values = [SimpleNamespace(id=55, guild=SimpleNamespace(id=123))]
    await outputs.children[0].callback(interaction(40, True))
    await outputs.save(interaction(40, True))
    config = await product.arena.config(A.guild)
    assert config["announcement"] == "55" and config["moderator_roles"] == ["7"]


async def test_match_picker_paginates_and_current_match_opens_inside_discussion_thread(
    client, product
):
    match = await active(product.arena)
    async with product.arena.repo.unit() as unit:
        for i in range(25):
            copy = deepcopy(match)
            copy.update(id=f"other-{i}", topic=f"Debate {i}", channel=None)
            await unit.save_match(copy)
    request = interaction()
    await show_picker(request, client)
    assert len(view(request).children[0].options) == 20
    second = interaction()
    await view(request).next_page(second)
    assert len(view(second).children[0].options) == 6
    thread = interaction(channel=888)
    thread.channel.parent_id = int(match["channel"])
    await client.tree.get_command("match", guild=client.guild)._do_call(thread, {})
    assert isinstance(view(thread), MatchView)
    assert view(thread).match["id"] == match["id"]


async def test_private_feedback_remains_filtered_in_results(client, product):
    match = await active(product.arena, {"feedback": {"delivery": "private"}})
    await message(product.arena, match)
    await message(product.arena, match, B, "101")
    await drain(product)
    await product.arena.action(A, match["id"], "finish")
    await product.arena.action(B, match["id"], "finish")
    await drain(product)
    spectator = json.dumps(await filtered_result(client, match, "30"))
    owner = json.dumps(await filtered_result(client, match, A.id))
    assert '"strengths"' not in spectator and '"scores"' in spectator
    assert '"strengths"' in owner


async def test_claim_navigation_rechecks_permissions_and_supports_fact_checks(client, product):
    match = await active(product.arena)
    await message(product.arena, match)
    await drain(product)
    request = interaction()
    await show_claims(request, client, match)
    claim_id = view(request).children[0].options[0].value
    selected = interaction()
    await choose(view(request), selected, claim_id)
    assert "Fact-check this claim" in [b.label for b in view(selected).children]
    spectator = interaction(30)
    await show_claims(spectator, client, match)
    details = interaction(30)
    await choose(view(spectator), details, claim_id)
    assert not view(details).children


async def test_training_entire_form_flow_and_progress_are_owner_scoped(client, product):
    request = interaction()
    await show_training(request, client)
    start = interaction()
    await choose(view(request), start, "start")
    mode = interaction()
    await choose(view(start), mode, "repair")
    difficulty = interaction()
    await choose(view(mode), difficulty, "2")
    submit = interaction()
    await submit_form(
        difficulty.response.send_modal.call_args.args[0], submit, topic="Public transport"
    )
    assert isinstance(view(submit), TrainingView)
    assert "repair" in content(submit)
    answer_request = interaction()
    await choose(view(submit), answer_request, "answer")
    submitted = interaction()
    await submit_form(
        answer_request.response.send_modal.call_args.args[0],
        submitted,
        answer="The premise does not establish the stated conclusion, so narrow the claim.",
    )
    assert "grading pending" in content(submitted)
    assert (await training_current(client, A))["state"] == "grading"
    assert await training_current(client, B) is None
    await drain(product)
    assert (await client.training.progress(A))["attempts"] == 1


async def test_optional_fallacy_selection_preserves_other_practice_modes(client, product):
    request = interaction()
    await training_difficulty(request, client, "repair")
    library = interaction()
    await next(
        item for item in view(request).children if item.label == "Choose a fallacy (optional)"
    ).callback(library)
    entry = view(library).children[0].options[0].value
    difficulty = interaction()
    await choose(view(library), difficulty, entry)
    topic = interaction()
    await choose(view(difficulty), topic, "3")
    await submit_form(
        topic.response.send_modal.call_args.args[0], interaction(), topic="Technology"
    )
    async with product.arena.repo.unit() as unit:
        session = await product.training._current(unit, A)
    assert (
        session["mode"] == "repair" and session["exercise"]["fallacy"] == find_fallacy(entry).name
    )


async def test_training_library_pagination_search_and_selection_beyond_page_one(client, product):
    request = interaction()
    await training_library(request, client)
    first_view = view(request)
    select = first_view.children[0]
    assert len(select.options) == 20
    assert "Page 1 of" in content(request)

    next_page_req = interaction()
    next_btn = next(
        item for item in first_view.children if getattr(item, "label", "") == "Next page"
    )
    await next_btn.callback(next_page_req)
    second_view = view(next_page_req)
    assert "Page 2 of" in content(next_page_req)
    assert len(second_view.children[0].options) == 20
    assert second_view.children[0].options[0].value != select.options[0].value

    search_req = interaction()
    search_btn = next(
        item for item in second_view.children if getattr(item, "label", "") == "Search fallacies"
    )
    await search_btn.callback(search_req)
    searched = interaction()
    await submit_form(
        search_req.response.send_modal.call_args.args[0], searched, query="sharpshooter"
    )
    searched_view = view(searched)
    assert len(searched_view.children[0].options) == 1
    assert searched_view.children[0].options[0].value == "Texas-Sharpshooter-Fallacy"
    assert any(getattr(item, "label", "") == "Clear search" for item in searched_view.children)

    details = interaction()
    await choose(searched_view, details, "Texas-Sharpshooter-Fallacy")
    assert "Texas Sharpshooter Fallacy" in content(details)
    assert "clustering illusion" in content(details)
    assert any(
        getattr(item, "label", "") == "Practice this fallacy" for item in view(details).children
    )


async def test_profiles_preserve_consent_privacy_and_public_history_navigation(client, product):
    request = interaction()
    await show_profile(request, client)
    assert isinstance(view(request), ProfileView)
    other = interaction(20)
    await show_profile(other, client, A.id)
    assert view(other).choices == {"view", "history"}
    private = interaction(20)
    await choose(view(other), private, "view")
    assert "private" in content(private)
    preferences = interaction()
    await profile_preferences(preferences, client)
    assert not (await client.profiles.settings(A))["analysis"]
    changed = interaction()
    await choose(view(preferences), changed, "analysis")
    assert (await client.profiles.settings(A))["analysis"]
    history = interaction(20)
    await choose(view(other), history, "history")
    assert "Wins" in content(history)


async def test_help_is_ephemeral_in_channels_and_threads_with_valid_guidance(client):
    for channel in (999, 888):
        request = interaction(30, channel=channel)
        await client.tree.get_command("help", guild=client.guild)._do_call(request, {})
        assert "/start" in content(request)
        assert "action:admin" not in [item.custom_id for item in view(request).children]
    for key, (title, description) in HELP.items():
        request = interaction(40, True)
        await show_help(request, client, key)
        assert packet(request).kwargs["embed"].title == title
        assert len(description) <= 4096
        assert len(view(request).to_components()) <= 5
    assert "24-hour" in HELP["automatic"][1]
    assert "immediately lose" in HELP["end"][1]
    assert "both agree" in HELP["end"][1]


async def test_summary_and_panels_fit_discord_limits_and_errors_do_not_expose_details(
    client, product
):
    match = await active(product.arena)
    match["topic"] = match["positions"][0] = "*" * 4000
    async with product.arena.repo.unit() as unit:
        await unit.save_match(match)
    embed = summary(match)
    assert len(embed) <= 6000
    assert all(len(field.value) <= 1024 for field in embed.fields)
    request = interaction()
    await show_match(request, client, match["id"])
    assert len(view(request).to_components()) <= 5
    config = await client.arena.config(A.guild)
    for state in ("challenge", "starting", "active", "paused", "judging", "closed"):
        for who in (A, B, STAFF, Actor(A.id, A.guild, ("7",)), Actor("30", A.guild)):
            current = deepcopy(match)
            current["state"] = state
            current["settings"]["turns"]["enabled"] = False
            current["proposal"] = {"by": B.id, "action": "extend", "data": {"hours": 2}}
            exposed = set()
            for expanded in (False, True):
                controls = MatchView(client, current, who, config, expanded=expanded)
                rows = controls.to_components()
                assert len(rows) <= 5 and all(len(row["components"]) <= 5 for row in rows)
                assert all(isinstance(item, discord.ui.Button) for item in controls.children)
                exposed.update(
                    item.custom_id.removeprefix("action:")
                    for item in controls.children
                    if item.custom_id.startswith("action:")
                )
            assert exposed == set(available_actions(current, who, config, product.clock()))
    panel = Panel(client, A.id)
    denied = interaction(30)
    assert not await panel.interaction_check(denied)
    failed = interaction()
    await panel.on_error(failed, RuntimeError("private payload"), None)
    assert "private payload" not in content(failed)
    leaderboard_request = interaction()
    await show_leaderboard(leaderboard_request, client)
    assert "Filter standings" in [b.label for b in view(leaderboard_request).children]


async def test_feedback_without_judging_does_not_change_outcome(product):
    match = await active(product.arena, {"judging": {"enabled": False}})
    await message(product.arena, match)
    await message(product.arena, match, B, "101")
    await product.arena.action(A, match["id"], "finish")
    await product.arena.action(B, match["id"], "finish")
    await drain(product)
    result = await product.arena.result(match["id"], A.guild)
    assert result["outcome"] == "inconclusive" and result["report"] is None
    assert result["feedback"][A.id]["needs"] and not result["rated"]


def test_invalid_advanced_settings_json_has_actionable_error():
    with pytest.raises(ArenaError, match="could not be read"):
        parse_json("{not-json}")
    with pytest.raises(ArenaError):
        parse_json("[]")


async def test_missing_routes_explain_setup_without_creating_a_match(client, product):
    await product.arena.setup(ADMIN, {"categories": {"active": None}})
    request = interaction()
    command = client.tree.get_command("start", guild=client.guild)
    await command._do_call(request, {})
    message = content(request)
    assert "folder" in message and "Set up routes" in message and "Save routes" in message
    assert "same category" in message and "forfeited" in message
    assert request.response.send_modal.call_count == 0
    async with product.arena.repo.unit() as unit:
        assert await unit.rows("SELECT id FROM matches") == []
        assert await unit.rows("SELECT id FROM jobs") == []


async def test_incomplete_category_setup_identifies_missing_choices_and_keeps_saved_routes(
    client, product
):
    original = await product.arena.config(A.guild)
    request = interaction(40, True)
    await show_admin(request, client)
    setup = interaction(40, True)
    await choose(view(request), setup, "routes")
    assert "Completed" in content(setup) and "forfeits" in content(setup)
    panel = view(setup)
    panel.children[0]._values = [SimpleNamespace(id=99, guild=SimpleNamespace(id=123))]
    await panel.children[0].callback(interaction(40, True))
    with pytest.raises(ArenaError) as rejected:
        await panel.save(interaction(40, True))
    assert "Completed, Cancelled" in str(rejected.value)
    assert "have not changed" in str(rejected.value)
    assert await product.arena.config(A.guild) == original


async def test_failed_grading_explains_recovery_and_reuses_only_its_owners_saved_answer(
    client, product
):
    await product.training.start(A)
    answer = "My private answer explains the unsupported conclusion in this argument."
    await product.training.answer(A, answer)
    product.llm.responses["grade"] = ProviderError("credential_rejected", retry=False)
    await product.worker.once()
    request = interaction()
    await show_training(request, client)
    message = content(request)
    assert "rejected the bot's API key" in message and "Retry failed grading" in message
    assert answer not in message and await training_current(client, B) is None
    async with product.arena.repo.unit() as unit:
        session = await product.training._current(unit, A)
        assert session["pending_answer"] == answer and session["state"] == "grading"
    product.llm.responses.pop("grade")
    await product.training.retry(A)
    await product.worker.once()
    assert (await product.training.progress(A))["attempts"] == 1


async def test_match_status_explains_failed_and_scheduled_work(client, product):
    match = await active(product.arena)
    async with product.arena.repo.unit() as unit:
        for key in ("failed-check", "waiting-check"):
            await unit.job(key, "research", match["id"], {}, product.clock())
    await product.arena.repo.job_failed(
        "failed-check", product.clock(), "active_category_unavailable", retry=False
    )
    await product.arena.repo.job_failed("waiting-check", product.clock(), "rate_limited")
    request = interaction()
    await MatchView(client, match, A, await product.arena.config(A.guild)).selected(
        request, "status"
    )
    message = content(request)
    assert "Set up routes" in message and "Retry failed work" in message
    assert "scheduled another attempt" in message and "no need to resubmit" in message
