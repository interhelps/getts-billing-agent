"""School profile (tenant) schema and loader.

A second school is a second YAML file in ``tenants/``; the code does not change.
"""

from __future__ import annotations

import os
import re
from decimal import Decimal
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from billing_agent.config import Settings, get_settings

MONEY_PATTERN = r"^\d+\.\d{2}$"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SchoolInfo(_Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str
    timezone: str
    tone: str
    rules: str
    refund_policy: str


class McpProfile(_Strict):
    url: str
    token_env: str = "YOOKASSA_MCP_TOKEN"

    @field_validator("url")
    @classmethod
    def _https_only(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("MCP url must use https")
        return v


class DataSource(_Strict):
    kind: Literal["seed", "getts_api"]
    seed_path: str | None = None


class PriceItem(_Strict):
    title: str = Field(min_length=1, max_length=128)
    price: Decimal
    lessons: int | None = Field(default=None, gt=0)

    @field_validator("price", mode="before")
    @classmethod
    def _money_string(cls, v: object) -> object:
        # Prices must be written as strings in YAML so they never pass through float.
        if not isinstance(v, str):
            raise ValueError("price must be a quoted string like '1500.00'")
        if not re.match(MONEY_PATTERN, v):
            raise ValueError("price must have exactly two decimals, e.g. '1500.00'")
        return Decimal(v)


PaymentMode = Literal["full_payment", "full_prepayment", "advance", "partial_prepayment"]


class ReceiptProfile(_Strict):
    tax_system_code: int = Field(ge=1, le=6)
    vat_code: int = Field(ge=1, le=12)
    payment_subject: str = "service"
    payment_mode_by_kind: dict[str, PaymentMode]
    measure: Literal["piece"] = "piece"
    internet: Literal[True] = True


class Autonomy(_Strict):
    max_auto_amount: Decimal
    require_approval: list[Literal["refund", "autopay", "nonstandard_invoice"]]

    @field_validator("max_auto_amount", mode="before")
    @classmethod
    def _money_string(cls, v: object) -> object:
        if not isinstance(v, str):
            raise ValueError("max_auto_amount must be a quoted string")
        return Decimal(v)


class Reminders(_Strict):
    max_per_invoice: int = Field(ge=0)
    min_hours_between: int = Field(ge=1)
    quiet_hours: tuple[str, str]


class InvoiceProfile(_Strict):
    expires_in_days: int = Field(ge=1, le=30)
    description_prefix: str = Field(pattern=r"^[A-Z][A-Z0-9]{1,15}$")


class TelegramProfile(_Strict):
    teacher_chat_env: str
    owner_chat_env: str


class Tenant(_Strict):
    school: SchoolInfo
    mcp: McpProfile
    data_source: DataSource
    prices: dict[str, PriceItem]
    receipt: ReceiptProfile
    autonomy: Autonomy
    reminders: Reminders
    invoice: InvoiceProfile
    telegram: TelegramProfile

    @model_validator(mode="after")
    def _seed_path_required(self) -> Tenant:
        if self.data_source.kind == "seed" and not self.data_source.seed_path:
            raise ValueError("data_source.seed_path is required when kind is 'seed'")
        return self

    def mcp_token(self, environ: dict[str, str] | None = None) -> str | None:
        """Read the MCP token from the env variable the profile names. Never stored on the model."""
        env = os.environ if environ is None else environ
        return env.get(self.mcp.token_env) or None


class TenantNotFoundError(FileNotFoundError):
    pass


def load_tenant(name: str | None = None, *, settings: Settings | None = None) -> Tenant:
    settings = settings or get_settings()
    tenant_name = name or settings.tenant
    path = Path(settings.tenants_dir) / f"{tenant_name}.yaml"
    if not path.is_file():
        raise TenantNotFoundError(f"tenant profile not found: {path}")
    tenant = load_tenant_file(path)
    if settings.demo_mode:  # demo: no quiet hours (equal start and end = never quiet)
        reminders = tenant.reminders.model_copy(update={"quiet_hours": ("00:00", "00:00")})
        tenant = tenant.model_copy(update={"reminders": reminders})
    return tenant


def load_tenant_file(path: Path) -> Tenant:
    with path.open(encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)
    if not isinstance(raw, dict):
        raise ValueError(f"tenant profile {path} must be a mapping")
    return Tenant.model_validate(raw)
