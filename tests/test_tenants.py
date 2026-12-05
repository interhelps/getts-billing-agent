from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from billing_agent.config import REPO_ROOT, Settings
from billing_agent.tenants import TenantNotFoundError, load_tenant, load_tenant_file

GETTS = REPO_ROOT / "tenants" / "getts.yaml"


def test_getts_profile_loads_with_decimal_money() -> None:
    tenant = load_tenant("getts", settings=Settings(_env_file=None))
    assert tenant.school.id == "getts"
    assert tenant.prices["lesson_60"].price == Decimal("1500.00")
    assert tenant.prices["package_8"].lessons == 8
    assert isinstance(tenant.autonomy.max_auto_amount, Decimal)
    assert tenant.receipt.measure == "piece"
    assert tenant.receipt.internet is True
    assert tenant.mcp.url == "https://mcp.yookassa.ru/hackathon"


def test_token_is_read_from_named_env_variable_only() -> None:
    tenant = load_tenant_file(GETTS)
    assert tenant.mcp_token({}) is None
    assert tenant.mcp_token({"YOOKASSA_MCP_TOKEN": "t"}) == "t"


def test_unknown_tenant_raises() -> None:
    with pytest.raises(TenantNotFoundError):
        load_tenant("nope", settings=Settings(_env_file=None))


def _mutated(tmp_path: Path, mutate: object) -> Path:
    raw = yaml.safe_load(GETTS.read_text(encoding="utf-8"))
    mutate(raw)  # type: ignore[operator]
    path = tmp_path / "t.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["prices"]["lesson_60"].__setitem__("price", 1500.0),  # float money
        lambda r: r["prices"]["lesson_60"].__setitem__("price", "1500"),  # no kopecks
        lambda r: r["receipt"].__setitem__("measure", "hour"),
        lambda r: r["receipt"].__setitem__("internet", False),
        lambda r: r["mcp"].__setitem__("url", "http://mcp.yookassa.ru/hackathon"),
        lambda r: r.__setitem__("unexpected", 1),
    ],
)
def test_invalid_profiles_are_rejected(tmp_path: Path, mutate: object) -> None:
    with pytest.raises(ValidationError):
        load_tenant_file(_mutated(tmp_path, mutate))
