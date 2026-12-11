import asyncio
import json

from argument_arena.client import ArenaClient
from argument_arena.config import Config
from argument_arena.stats_api import handle_stats_request, serve_stats
from tests.helpers import A, B, drain, message


async def _client_for(product, tmp_path):
    token = tmp_path / "token"
    token.write_text("offline-test-token\n")
    config = Config(int(A.guild), token, tmp_path, sync_commands=False)
    client = ArenaClient(config, product.arena.repo.storage)
    client.arena = product.arena
    client.profiles = product.profiles
    client.gateway_ready = True
    client.is_ready = lambda: True
    return client


async def test_stats_api_exposes_public_standings_and_respects_profile_privacy(product, tmp_path):
    client = await _client_for(product, tmp_path)
    match = await product.arena.challenge(
        A,
        B.id,
        "Public policy claim",
        ["Supports the claim.", "Challenges the claim."],
        "https://discord.com/channels/123/999",
        preset="ranked",
    )
    await product.arena.accept(A, match["id"], 1)
    await product.arena.accept(B, match["id"], 1)
    await product.arena.attach_channel(match["id"], "900")
    match = await product.arena.repo.match(match["id"])
    await message(product.arena, match, A, "100", "The measured value is 12.")
    await message(product.arena, match, B, "101", "The sample size is too small.")
    await product.arena.action(A, match["id"], "finish")
    await product.arena.action(B, match["id"], "finish")
    await drain(product)

    # User A stays private (default); user B opts in to analysis + public visibility.
    await product.profiles.settings(A, {"analysis": True, "visibility": "private"})
    await product.profiles.settings(B, {"analysis": True, "visibility": "public"})

    status, stats = await handle_stats_request(client, "GET", "/api/arena/stats")
    assert status == 200
    assert stats["repository"] == "https://github.com/klever-lab/argument-arena"
    assert stats["academy"] == "https://academy.klever.lol"
    assert stats["organization"] == "https://github.com/klever-lab"
    assert stats["counts"]["total"] == 1
    assert stats["counts"]["closed"] == 1
    assert stats["counts"]["rated"] == 1
    assert len(stats["leaderboard"]) == 2
    assert len(stats["recent_matches"]) == 1
    assert stats["recent_matches"][0]["topic"] == "Public policy claim"

    status, board = await handle_stats_request(client, "GET", "/api/arena/leaderboard?minimum=1")
    assert status == 200
    assert len(board["leaderboard"]) == 2

    status, priv = await handle_stats_request(client, "GET", f"/api/arena/profiles/{A.id}")
    assert status == 200
    assert priv["profile_visibility"] == "private"
    assert priv["profile"] is None
    assert (
        priv["statistics"]["wins"] + priv["statistics"]["losses"] + priv["statistics"]["draws"] == 1
    )

    status, pub = await handle_stats_request(client, "GET", f"/api/arena/profiles/{B.id}")
    assert status == 200
    assert pub["profile_visibility"] == "public"
    assert pub["profile"] is not None

    assert (await handle_stats_request(client, "POST", "/api/arena/stats"))[0] == 405
    assert (await handle_stats_request(client, "GET", "/api/arena/profiles/not-a-id"))[0] == 400
    assert (await handle_stats_request(client, "GET", "/api/unknown"))[0] == 404


async def test_stats_api_http_server_serves_healthz_and_stats(product, tmp_path):
    client = await _client_for(product, tmp_path)
    server_task = asyncio.create_task(serve_stats(client, "127.0.0.1", 0))
    # Give start_server a moment or bind directly via asyncio.start_server test helper.
    server_task.cancel()
    try:
        await server_task
    except asyncio.CancelledError:
        pass

    from argument_arena.stats_api import _handle_connection

    server = await asyncio.start_server(
        lambda r, w: _handle_connection(client, r, w), host="127.0.0.1", port=0
    )
    port = server.sockets[0].getsockname()[1]
    async with server:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await writer.drain()
        raw = await reader.read()
        writer.close()
        await writer.wait_closed()
        head, body = raw.split(b"\r\n\r\n", 1)
        assert b"200 OK" in head
        assert json.loads(body) == {"ok": True, "ready": True}

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"HEAD /api/arena/stats HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await writer.drain()
        raw = await reader.read()
        writer.close()
        await writer.wait_closed()
        head, body = raw.split(b"\r\n\r\n", 1)
        assert b"200 OK" in head
        assert body == b""
