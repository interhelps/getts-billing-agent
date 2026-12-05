from __future__ import annotations

from datetime import UTC, datetime

import pytest

from billing_agent.config import REPO_ROOT
from billing_agent.tenants import Tenant, load_tenant_file

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


@pytest.fixture(scope="session")
def tenant() -> Tenant:
    return load_tenant_file(REPO_ROOT / "tenants" / "getts.yaml")
