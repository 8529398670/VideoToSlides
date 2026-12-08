"""Agent keys (spec KEY-31..35, MCP-18): an agent on MCP mints a short-lived
key for itself and calls the HTTP API with it. Go's twin is
server/routes/agent_keys_test.go."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from app.core.error_codes import CODE_KEY_MINTING_OFF
from app.models import utc_now
from app.models.api_keys import AGENT_KEY_MAX_PER_PARENT
from app.tests.route_support import RoutesTestCase


class AgentKeysTest(RoutesTestCase):
    config_changes = {"mcp_enabled": True, "api_keys_enabled": True}

    def rpc(self, key: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        status, reply = self.call("POST", "/mcp", key=key, body={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        self.assertEqual(status, 200, reply)
        return reply["result"]

    def test_instructions_point_at_mint_api_key(self) -> None:
        text = self.rpc(self.user_key, "initialize", {"protocolVersion": "2025-06-18"})["instructions"]
        self.assertIn("mint_api_key", text)
        self.assertIn("/api/keys/self/revoke", text)

    def test_an_agent_mints_a_key_through_mcp(self) -> None:
        result = self.rpc(self.user_key, "tools/call", {"name": "mint_api_key", "arguments": {}})
        self.assertFalse(result["isError"], result)
        minted = json.loads(result["content"][0]["text"])
        credential = minted["credential"]
        self.assertTrue(credential and minted["agent_key"] is True and minted["role"] == "user", minted)
        self.assertIn("revoke_url", minted)
        self.assertIn("base_url", minted)
        remaining = minted["expires_at"]
        self.assertTrue(timedelta(minutes=50) < datetime.fromisoformat(remaining.replace("Z", "+00:00")) - utc_now() <= timedelta(hours=1), remaining)

        # It works over HTTP, cannot mint its own, and dies when revoked.
        self.assertEqual(self.call("GET", "/api/me", key=credential)[0], 200)
        status, refused = self.call("POST", "/api/keys/self/mint", key=credential, body={})
        self.assertEqual((status, refused.get("code")), (403, CODE_KEY_MINTING_OFF), refused)
        self.assertEqual(self.call("POST", "/api/keys/self/revoke", key=credential, body={})[0], 200)
        self.assertEqual(self.call("GET", "/api/me", key=credential)[0], 401)

    def test_agent_keys_keep_their_limits(self) -> None:
        # Never above the calling key's role, nor past 24 hours.
        status, reply = self.call("POST", "/api/keys/self/mint", key=self.user_key, body={"role": "admin"})
        self.assertEqual((status, reply.get("field")), (400, "role"), reply)
        self.assertEqual(self.call("POST", "/api/keys/self/mint", key=self.user_key, body={"expires_in_minutes": 1441})[0], 400)
        # Five live ones per key.
        children = []
        for _ in range(AGENT_KEY_MAX_PER_PARENT):
            status, reply = self.call("POST", "/api/keys/self/mint", key=self.admin_key, body={"role": "viewer"})
            self.assertEqual((status, reply.get("role")), (201, "viewer"), reply)
            children.append(reply["credential"])
        self.assertEqual(self.call("POST", "/api/keys/self/mint", key=self.admin_key, body={})[0], 400)
        # A viewer agent key may revoke itself; revoking the parent ends the rest.
        self.assertEqual(self.call("POST", "/api/keys/self/revoke", key=children[0], body={})[0], 200)
        self.assertEqual(self.call("POST", "/api/keys/self/revoke", key=self.admin_key, body={})[0], 200)
        self.assertEqual(self.call("GET", "/api/me", key=children[1])[0], 401)
