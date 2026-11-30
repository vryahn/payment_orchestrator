"""Check the production ASGI entry point using only runtime dependencies."""

import os
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.index import app


def test_startup():
    token = "local-startup-test"
    with patch.dict(os.environ, {"MCP_TOKEN": token}), TestClient(app) as client:
        # Match the URL Vercel passes to the Python function after rewriting.
        meta = client.get("/api/index?__p=meta")
        meta.raise_for_status()
        assert meta.json()["psps"], "API returned no payment providers"
        print("API responded with payment providers")

        mcp_path = "/api/index?__p=mcp"
        assert client.post(mcp_path).status_code == 401
        headers = {
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
        }
        initialization = client.post(
            mcp_path,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "startup-test", "version": "1"},
                },
            },
        )
        initialization.raise_for_status()
        headers["MCP-Protocol-Version"] = initialization.json()["result"]["protocolVersion"]
        listing = client.post(
            mcp_path,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        listing.raise_for_status()
        tools = {tool["name"] for tool in listing.json()["result"]["tools"]}
        assert "route_transaction" in tools, "MCP did not list the routing tool"
        print(f"MCP initialized and listed {len(tools)} tools")


if __name__ == "__main__":
    test_startup()
