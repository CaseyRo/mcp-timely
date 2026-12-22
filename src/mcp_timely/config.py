"""Configuration loaded from environment variables."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Server transport
    transport: Literal["stdio", "http"] = "stdio"
    host: str = "127.0.0.1"
    port: int = 8000

    # Bearer token auth for the MCP endpoint
    mcp_api_key: SecretStr = SecretStr("")

    # Optional second key for another organisation, limited to one project (auth.py)
    mcp_guest_api_key: SecretStr = SecretStr("")
    guest_org: str = ""
    guest_project_id: int = 0

    # Timely OAuth application + token persistence
    timely_client_id: str = ""
    timely_client_secret: SecretStr = SecretStr("")
    timely_token_file: Path = Path("timely_tokens.json")
    timely_api_base: str = "https://api.timelyapp.com"

    # Ignore empty: compose passes an unset GUEST_PROJECT_ID as "", which is no integer.
    model_config = {
        "env_prefix": "",
        "case_sensitive": False,
        "env_ignore_empty": True,
        "hide_input_in_errors": True,  # a refused start would log the keys
    }

    @model_validator(mode="after")
    def require_api_key_for_http(self) -> "Settings":
        if self.transport == "http" and not self.mcp_api_key.get_secret_value():
            raise ValueError(
                "MCP_API_KEY is required when TRANSPORT=http. "
                "Refusing to start an unauthenticated server."
            )
        return self

    @model_validator(mode="after")
    def refuse_half_configured_guest(self) -> "Settings":
        guest_key = self.mcp_guest_api_key.get_secret_value()
        if not guest_key:
            return self
        # Stripped: HTTP drops the space around a header value, so "key " arrives as "key".
        if guest_key.strip() == self.mcp_api_key.get_secret_value().strip():
            raise ValueError("MCP_GUEST_API_KEY must differ from MCP_API_KEY.")
        if not self.guest_org.strip() or self.guest_project_id <= 0:
            raise ValueError("MCP_GUEST_API_KEY needs GUEST_ORG and GUEST_PROJECT_ID.")
        return self


settings = Settings()
