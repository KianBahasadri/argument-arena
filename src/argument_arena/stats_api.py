"""Read-only internal HTTP API exposing public Argument Arena stats for KLEVER Academy."""

import asyncio
import json
import logging
from http import HTTPStatus
from urllib.parse import parse_qs, urlsplit

from argument_arena.competition import leaderboard
from argument_arena.profiles import preferences
from argument_arena.settings import Actor

logger = logging.getLogger(__name__)

MAX_REQUEST_BYTES = 8192
REQUEST_TIMEOUT_SECONDS = 5.0
REPOSITORY_URL = "https://github.com/klever-lab/argument-arena"
ORGANIZATION_URL = "https://github.com/klever-lab"
ACADEMY_URL = "https://academy.klever.lol"


def _display_name(client, user_id: str) -> str:
    guild = client.get_guild(client.config.guild_id)
    if guild is not None:
        member = guild.get_member(int(user_id))
        if member is not None:
            return str(getattr(member, "display_name", getattr(member, "name", user_id)))
    user = client.get_user(int(user_id))
    if user is not None:
        return str(getattr(user, "display_name", getattr(user, "name", user_id)))
    return f"Player #{user_id[-4:]}"


def _valid_snowflake(value: str) -> bool:
    return bool(value) and value.isascii() and value.isdecimal() and 0 < int(value) < 2**64


async def arena_stats(client) -> dict:
    guild_id = str(client.config.guild_id)
    counts = {
        "total": 0,
        "lfg": 0,
        "active": 0,
        "paused": 0,
        "judging": 0,
        "closed": 0,
        "rated": 0,
        "chess_clock": 0,
    }
    recent = []
    async with client.arena.repo.unit() as unit:
        rows = await unit.rows(
            "SELECT data FROM matches WHERE guild=? ORDER BY created DESC, id DESC",
            (guild_id,),
        )
        results_rows = await unit.rows(
            "SELECT match_id, data FROM results WHERE guild=?",
            (guild_id,),
        )
        results_by_match = {r["match_id"]: json.loads(r["data"]) for r in results_rows}
    for row in rows:
        match = json.loads(row["data"])
        state = match["state"]
        counts["total"] += 1
        if state in counts:
            counts[state] += 1
        cc = match["settings"].get("chess_clock")
        is_chess_clock = bool(cc and cc.get("enabled"))
        if is_chess_clock:
            counts["chess_clock"] += 1
        result = results_by_match.get(match["id"], {})
        if result.get("rated"):
            counts["rated"] += 1
        if len(recent) < 25 and result.get("outcome") != "cancelled":
            winner = result.get("winner")
            recent.append(
                {
                    "id": match["id"],
                    "state": state,
                    "topic": match["topic"] or "Awaiting claim",
                    "created": match["created"],
                    "turns": match["turn"],
                    "players": [_display_name(client, p) for p in match["players"]],
                    "outcome": result.get("outcome"),
                    "winner": _display_name(client, winner) if winner else None,
                    "rated": bool(result.get("rated", False)),
                    "chess_clock": is_chess_clock,
                    "link": result.get("link")
                    or (
                        f"https://discord.com/channels/{guild_id}/{match['channel']}"
                        if match.get("channel")
                        else match["origin"]
                    ),
                }
            )
    standings = await leaderboard(client.arena.repo, guild_id)
    board = [
        {
            "rank": index,
            "user": entry["user"],
            "display_name": _display_name(client, entry["user"]),
            "rating": round(entry["rating"], 1),
            "wins": entry["wins"],
            "losses": entry["losses"],
            "draws": entry["draws"],
            "forfeits": entry["forfeits"],
            "matches": len(entry["matches"]),
        }
        for index, entry in enumerate(standings[:50], 1)
    ]
    return {
        "organization": ORGANIZATION_URL,
        "academy": ACADEMY_URL,
        "repository": REPOSITORY_URL,
        "updated_at": client.arena.clock(),
        "ready": bool(client.gateway_ready and client.is_ready()),
        "counts": counts,
        "leaderboard": board,
        "recent_matches": recent,
    }


async def leaderboard_stats(client, params: dict[str, list[str]]) -> dict:
    guild_id = str(client.config.guild_id)
    topic = (params.get("topic") or [""])[0][:100]
    format_name = (params.get("format") or [""])[0][:100]
    days_raw = (params.get("days") or ["0"])[0]
    minimum_raw = (params.get("minimum") or ["1"])[0]
    try:
        days = max(0, int(days_raw))
        minimum = max(1, int(minimum_raw))
    except ValueError as exc:
        raise ValueError("days and minimum must be integers") from exc
    since = client.arena.clock() - days * 86400 if days else 0
    standings = await leaderboard(
        client.arena.repo,
        guild_id,
        topic=topic,
        since=since,
        format_name=format_name,
        minimum=minimum,
    )
    return {
        "updated_at": client.arena.clock(),
        "leaderboard": [
            {
                "rank": index,
                "user": entry["user"],
                "display_name": _display_name(client, entry["user"]),
                "rating": round(entry["rating"], 1),
                "wins": entry["wins"],
                "losses": entry["losses"],
                "draws": entry["draws"],
                "forfeits": entry["forfeits"],
                "matches": len(entry["matches"]),
            }
            for index, entry in enumerate(standings[:50], 1)
        ],
    }


async def public_profile_stats(client, user_id: str) -> dict:
    guild_id = str(client.config.guild_id)
    history = await client.arena.history(guild_id, user_id)
    async with client.arena.repo.unit() as unit:
        prefs = await unit.document("profile_prefs", f"{guild_id}:{user_id}", preferences())
    public_profile = None
    if prefs.get("visibility") == "public":
        spectator = Actor("0", guild_id)
        public_profile = await client.profiles.view(spectator, user_id)
    return {
        "user": user_id,
        "display_name": _display_name(client, user_id),
        "profile_visibility": "public" if public_profile is not None else "private",
        "statistics": history["statistics"],
        "matches": history["matches"][:25],
        "profile": public_profile,
    }


async def handle_stats_request(client, method: str, target: str) -> tuple[int, dict]:
    if method not in {"GET", "HEAD"}:
        return 405, {"error": "Method not allowed"}
    parsed = urlsplit(target)
    path = parsed.path.rstrip("/") or "/"
    params = parse_qs(parsed.query)
    if path == "/healthz":
        return 200, {"ok": True, "ready": bool(client.gateway_ready and client.is_ready())}
    if path in {"/api/arena/stats", "/api/arena/summary"}:
        return 200, await arena_stats(client)
    if path == "/api/arena/leaderboard":
        try:
            return 200, await leaderboard_stats(client, params)
        except ValueError as error:
            return 400, {"error": str(error)}
    if path.startswith("/api/arena/profiles/"):
        user_id = path.removeprefix("/api/arena/profiles/")
        if not _valid_snowflake(user_id):
            return 400, {"error": "Invalid user ID"}
        return 200, await public_profile_stats(client, user_id)
    return 404, {"error": "Not found"}


def _http_response(status: int, payload: dict, *, head: bool = False) -> bytes:
    reason = HTTPStatus(status).phrase
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    headers = [
        f"HTTP/1.1 {status} {reason}",
        "Content-Type: application/json; charset=utf-8",
        f"Content-Length: {len(body)}",
        "Cache-Control: no-store",
        "X-Content-Type-Options: nosniff",
        "Connection: close",
    ]
    if status == 405:
        headers.append("Allow: GET, HEAD")
    raw = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
    return raw if head else raw + body


async def _handle_connection(
    client, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    try:
        raw = await asyncio.wait_for(
            reader.readuntil(b"\r\n\r\n"),
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if len(raw) > MAX_REQUEST_BYTES:
            writer.write(_http_response(431, {"error": "Request header fields too large"}))
            await writer.drain()
            return
        first_line = raw.split(b"\r\n", 1)[0].decode("latin-1")
        parts = first_line.split(" ")
        if len(parts) < 2:
            writer.write(_http_response(400, {"error": "Bad request"}))
            await writer.drain()
            return
        method, target = parts[0], parts[1]
        status, payload = await handle_stats_request(client, method, target)
        writer.write(_http_response(status, payload, head=method == "HEAD"))
        await writer.drain()
    except (asyncio.IncompleteReadError, TimeoutError):
        pass
    except asyncio.LimitOverrunError:
        writer.write(_http_response(431, {"error": "Request header fields too large"}))
        await writer.drain()
    except Exception:
        logger.exception("stats_api_error")
        try:
            writer.write(_http_response(500, {"error": "Internal server error"}))
            await writer.drain()
        except OSError:
            pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass


async def serve_stats(client, host: str, port: int) -> None:
    server = await asyncio.start_server(
        lambda r, w: _handle_connection(client, r, w),
        host=host,
        port=port,
        limit=MAX_REQUEST_BYTES,
    )
    logger.info("stats_api_listening", extra={"host": host, "port": port})
    async with server:
        await server.serve_forever()
