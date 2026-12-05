"""Smoke test against the real hackathon MCP. Skipped without a token."""

import os

import pytest

from billing_agent.config import Settings
from billing_agent.mcp.client import client_from_tenant
from billing_agent.tenants import load_tenant

EXPECTED_TOOLS = {
    "create_invoice",
    "get_invoice",
    "create_payment",
    "get_payment",
    "get_payments_list",
    "create_refund",
    "get_refund",
    "get_refunds_list",
    "get_receipts",
}

settings = Settings()
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not (os.environ.get("YOOKASSA_MCP_TOKEN") or settings.yookassa_mcp_token),
        reason="YOOKASSA_MCP_TOKEN is not set",
    ),
]


async def test_tools_list_and_payments_list() -> None:
    tenant = load_tenant(settings=settings)
    async with client_from_tenant(tenant, settings) as mcp:
        names = {t.name for t in await mcp.list_tools()}
        assert names >= EXPECTED_TOOLS
        result = await mcp.call_tool("get_payments_list", {"limit": 1})
        assert not result.is_error, result.text
