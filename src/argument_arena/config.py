"""Non-secret environment configuration; secrets are read only at runtime."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_LLM_MODEL = "minimax-m3.1-flash"
DEFAULT_LLM_ENDPOINT = "https://opencode.ai/inference/go/openai/v1/chat/completions"
GO_LLM_ENDPOINTS = frozenset(
    {
        DEFAULT_LLM_ENDPOINT,
        "https://opencode.ai/inference/go/openai/v1/responses",
    }
)


class ConfigurationError(ValueError):
    """Invalid operator input. Messages never contain input values."""


@dataclass(frozen=True)
class Config:
    guild_id: int
    token_file: Path
    data_dir: Path = Path(".state")
    sync_commands: bool = True
    log_level: str = "INFO"
    llm_key_file: str | None = None
    search_key_file: str | None = None
    llm_model: str = DEFAULT_LLM_MODEL
    llm_endpoint: str = DEFAULT_LLM_ENDPOINT
    stats_host: str = "127.0.0.1"
    stats_port: int | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if env is None else env
        guild = env.get("AA_GUILD_ID", "")
        if not guild.isascii() or not guild.isdecimal() or not 0 < int(guild) < 2**64:
            raise ConfigurationError("AA_GUILD_ID must be a positive Discord snowflake")
        token_file = env.get("AA_DISCORD_TOKEN_FILE", "").strip()
        if not token_file:
            raise ConfigurationError("AA_DISCORD_TOKEN_FILE must name a mounted token file")
        data_dir = env.get("AA_DATA_DIR", ".state").strip()
        if not data_dir:
            raise ConfigurationError("AA_DATA_DIR must name a writable data directory")
        sync = env.get("AA_SYNC_COMMANDS", "true").lower()
        if sync not in {"true", "false"}:
            raise ConfigurationError("AA_SYNC_COMMANDS must be true or false")
        level = env.get("AA_LOG_LEVEL", "INFO").upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ConfigurationError("AA_LOG_LEVEL must be a standard logging level")
        model = env.get("AA_LLM_MODEL", DEFAULT_LLM_MODEL)
        if not model or len(model) > 100 or any(c.isspace() for c in model):
            raise ConfigurationError("AA_LLM_MODEL must name a model")
        endpoint = env.get("AA_LLM_ENDPOINT", DEFAULT_LLM_ENDPOINT)
        if endpoint not in GO_LLM_ENDPOINTS:
            raise ConfigurationError(
                "AA_LLM_ENDPOINT must name an OpenCode Go Responses or Chat Completions URL"
            )
        stats_host = env.get("AA_STATS_HOST", "127.0.0.1").strip()
        if not stats_host or any(c.isspace() for c in stats_host):
            raise ConfigurationError("AA_STATS_HOST must name a bind address")
        stats_port_raw = env.get("AA_STATS_PORT", "").strip()
        stats_port: int | None = None
        if stats_port_raw:
            if (
                not stats_port_raw.isascii()
                or not stats_port_raw.isdecimal()
                or not 1 <= int(stats_port_raw) <= 65535
            ):
                raise ConfigurationError("AA_STATS_PORT must be a TCP port from 1 to 65535")
            stats_port = int(stats_port_raw)
        return cls(
            int(guild),
            Path(token_file),
            Path(data_dir),
            sync == "true",
            level,
            env.get("AA_LLM_KEY_FILE") or None,
            env.get("AA_SEARCH_KEY_FILE") or None,
            model,
            endpoint,
            stats_host,
            stats_port,
        )

    def read_token(self) -> str:
        try:
            # Bound the read; neither the contents nor filesystem exception is reported.
            with self.token_file.open(encoding="utf-8") as handle:
                token = handle.read(4097).strip()
        except (OSError, UnicodeError):
            raise ConfigurationError("Discord token file must be readable UTF-8") from None
        if not token or len(token) > 4096 or any(char.isspace() for char in token):
            raise ConfigurationError("Discord token file must contain one non-empty token")
        return token
