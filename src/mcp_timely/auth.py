"""Bearer token authentication for the MCP server.

Two keys: the owner's, and an optional guest key for another organisation that is
limited to one Timely project. A guest token carries the organisation as its scope;
the owner's token carries none.
"""

import hmac

from fastmcp.server.auth import AccessToken, AuthContext, TokenVerifier
from fastmcp.server.dependencies import get_access_token

from .config import settings

GUEST_TAG = "guest"


class BearerTokenVerifier(TokenVerifier):
    """Verify a static bearer token (API key) using timing-safe comparison."""

    def __init__(
        self, api_key: str, guest_key: str = "", guest_org: str = "", **kwargs
    ):
        super().__init__(**kwargs)
        self._api_key = api_key
        self._guest_key = guest_key
        self._guest_org = guest_org

    async def verify_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(token, self._api_key):
            return AccessToken(token=token, client_id="bearer", scopes=[])
        if self._guest_key and hmac.compare_digest(token, self._guest_key):
            return AccessToken(token=token, client_id="guest", scopes=[self._guest_org])
        return None


def guest_project() -> int | None:
    """The one project this request is limited to, or None for the owner."""
    token = get_access_token()
    return settings.guest_project_id if token and token.scopes else None


def guest_sees_only_tagged(ctx: AuthContext) -> bool:
    """AuthMiddleware check over tools, resources and prompts: closed until tagged."""
    return guest_project() is None or GUEST_TAG in ctx.component.tags
