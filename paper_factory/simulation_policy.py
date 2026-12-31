"""Historical Kolshe/perpetual simulation policy — superseded and not for Polymarket.

Retained only for auditable historical tests. Do not load this policy into the
current Polymarket prediction-market architecture. The token model, accounting
currency, risk units and execution assumptions must be independently specified.
"""
from __future__ import annotations

import re
import tomllib
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


class SimulationPolicyError(ValueError):
    """Raised when a versioned simulation policy is incomplete or unsafe."""

    def __init__(self, blockers: list[str]):
        self.blockers = tuple(blockers)
        super().__init__("Simulation policy is invalid: " + "; ".join(blockers))


def _section(raw: dict[str, Any], name: str, expected: set[str],
             blockers: list[str]) -> dict[str, Any]:
    value = raw.get(name)
    if not isinstance(value, dict):
        blockers.append(f"{name} must be a TOML table")
        return {}
    missing = expected - set(value)
    unexpected = set(value) - expected
    for key in sorted(missing):
        blockers.append(f"{name}.{key} is required")
    for key in sorted(unexpected):
        blockers.append(f"unknown {name} field: {key}")
    return value


def _decimal(table: dict[str, Any], key: str, section: str,
             blockers: list[str]) -> Decimal:
    value = table.get(key)
    if not isinstance(value, str) or not value.strip():
        blockers.append(f"{section}.{key} must be an exact decimal string")
        return Decimal("0")
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError):
        blockers.append(f"{section}.{key} must be a valid decimal string")
        return Decimal("0")
    if not parsed.is_finite():
        blockers.append(f"{section}.{key} must be finite")
        return Decimal("0")
    return parsed


def _positive_int(table: dict[str, Any], key: str, section: str,
                  blockers: list[str]) -> int:
    value = table.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        blockers.append(f"{section}.{key} must be a positive integer")
        return 0
    return value


def _required_text(table: dict[str, Any], key: str, section: str,
                   blockers: list[str]) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value.strip():
        blockers.append(f"{section}.{key} must be a non-empty string")
        return ""
    return value.strip()


def validate_simulation_policy(raw: Any) -> None:
    """Validate the immutable v1 baseline and its fail-closed activation state."""
    blockers: list[str] = []
    if not isinstance(raw, dict):
        raise SimulationPolicyError(["document must contain TOML tables"])

    expected_sections = {"meta", "account", "risk", "execution_stress", "activation"}
    for key in sorted(set(raw) - expected_sections):
        blockers.append(f"unknown top-level policy section: {key}")
    for key in sorted(expected_sections - set(raw)):
        blockers.append(f"missing top-level policy section: {key}")

    meta = _section(raw, "meta", {
        "schema_version", "policy_id", "status", "created_date_utc",
        "created_by", "purpose",
    }, blockers)
    account = _section(raw, "account", {
        "venue_id", "venue_identity_status", "initial_equity", "currency",
        "currency_status", "product_scope", "product_scope_status",
    }, blockers)
    risk = _section(raw, "risk", {
        "max_gross_leverage", "max_gross_notional", "max_position_notional",
        "max_positions", "max_daily_loss_fraction", "max_drawdown_fraction",
    }, blockers)
    execution = _section(raw, "execution_stress", {
        "maker_fee_rate", "taker_fee_rate", "spread_bps", "slippage_bps",
        "latency_ms", "cost_basis",
    }, blockers)
    activation = _section(raw, "activation", {
        "exposure_enabled", "activation_state", "required_gates",
    }, blockers)

    if meta.get("schema_version") != 1 or isinstance(meta.get("schema_version"), bool):
        blockers.append("meta.schema_version must be integer 1")
    if _required_text(meta, "policy_id", "meta", blockers) != "paper-defaults-v1":
        blockers.append("meta.policy_id must remain paper-defaults-v1; changes require a new policy version")
    if _required_text(meta, "status", "meta", blockers) != "provisional":
        blockers.append("meta.status must remain provisional")
    created_date = _required_text(meta, "created_date_utc", "meta", blockers)
    try:
        date.fromisoformat(created_date)
    except ValueError:
        blockers.append("meta.created_date_utc must be a valid ISO date")
    _required_text(meta, "created_by", "meta", blockers)
    _required_text(meta, "purpose", "meta", blockers)

    if _required_text(account, "venue_id", "account", blockers) != "Kolshe":
        blockers.append("account.venue_id must preserve the designated Kolshe venue")
    if _required_text(account, "venue_identity_status", "account", blockers) != "unverified":
        blockers.append("account.venue_identity_status must remain unverified until exchange-owned proof exists")
    equity = _decimal(account, "initial_equity", "account", blockers)
    if equity <= 0:
        blockers.append("account.initial_equity must be greater than zero")
    if _required_text(account, "currency", "account", blockers) != "USDT":
        blockers.append("account.currency for v1 is the provisional USDT target")
    if _required_text(account, "currency_status", "account", blockers) != "provisional":
        blockers.append("account.currency_status must remain provisional")
    scope = account.get("product_scope")
    if scope != ["linear-perpetual"]:
        blockers.append("account.product_scope v1 must remain [linear-perpetual]")
    if _required_text(account, "product_scope_status", "account", blockers) != "provisional":
        blockers.append("account.product_scope_status must remain provisional")

    gross_leverage = _decimal(risk, "max_gross_leverage", "risk", blockers)
    gross_notional = _decimal(risk, "max_gross_notional", "risk", blockers)
    position_notional = _decimal(risk, "max_position_notional", "risk", blockers)
    daily_loss = _decimal(risk, "max_daily_loss_fraction", "risk", blockers)
    drawdown = _decimal(risk, "max_drawdown_fraction", "risk", blockers)
    max_positions = _positive_int(risk, "max_positions", "risk", blockers)
    if gross_leverage <= 0 or gross_leverage > Decimal("0.25"):
        blockers.append("risk.max_gross_leverage must be positive and no greater than 0.25")
    if gross_notional <= 0 or gross_notional > equity * Decimal("0.25"):
        blockers.append("risk.max_gross_notional must not exceed 25% of initial equity")
    if (position_notional <= 0 or position_notional > equity * Decimal("0.05")
            or position_notional > gross_notional):
        blockers.append("risk.max_position_notional must not exceed 5% of equity or gross notional")
    if max_positions > 3:
        blockers.append("risk.max_positions must not exceed 3")
    if daily_loss <= 0 or daily_loss > Decimal("0.01"):
        blockers.append("risk.max_daily_loss_fraction must not exceed 0.01")
    if drawdown <= 0 or drawdown > Decimal("0.05"):
        blockers.append("risk.max_drawdown_fraction must not exceed 0.05")

    maker_fee = _decimal(execution, "maker_fee_rate", "execution_stress", blockers)
    taker_fee = _decimal(execution, "taker_fee_rate", "execution_stress", blockers)
    spread = _decimal(execution, "spread_bps", "execution_stress", blockers)
    slippage = _decimal(execution, "slippage_bps", "execution_stress", blockers)
    latency = _positive_int(execution, "latency_ms", "execution_stress", blockers)
    if maker_fee < Decimal("0.001"):
        blockers.append("execution_stress.maker_fee_rate must be at least 0.001")
    if taker_fee < Decimal("0.002") or taker_fee < maker_fee:
        blockers.append("execution_stress.taker_fee_rate must be at least 0.002 and no lower than maker")
    if spread < Decimal("20"):
        blockers.append("execution_stress.spread_bps must be at least 20")
    if slippage < Decimal("30"):
        blockers.append("execution_stress.slippage_bps must be at least 30")
    if latency < 2_000 or latency > 120_000:
        blockers.append("execution_stress.latency_ms must be between 2000 and 120000")
    if _required_text(execution, "cost_basis", "execution_stress", blockers) != (
        "per-fill stress assumptions; not venue-observed fees or market impact"
    ):
        blockers.append("execution_stress.cost_basis must identify the values as stress assumptions")

    if activation.get("exposure_enabled") is not False:
        blockers.append("activation.exposure_enabled must remain false until all gates pass")
    if _required_text(activation, "activation_state", "activation", blockers) != "blocked":
        blockers.append("activation.activation_state must remain blocked")
    required_gates = {
        "official_kolshe_identity_and_domain_verified",
        "official_public_perpetual_api_and_contract_rules_verified",
        "instrument_settlement_currency_matches_policy",
        "market_data_adapter_and_completeness_tests_pass",
        "paper_account_execution_and_risk_gates_integrated",
        "red_team_acceptance_checklist_passes",
    }
    supplied_gates = activation.get("required_gates")
    if (not isinstance(supplied_gates, list)
            or any(not isinstance(item, str) for item in supplied_gates)
            or not required_gates.issubset(set(supplied_gates))):
        blockers.append("activation.required_gates must include every v1 activation prerequisite")

    if blockers:
        raise SimulationPolicyError(blockers)


def load_simulation_policy(path: str | Path) -> dict[str, Any]:
    """Load and validate a policy document without activating an account."""
    policy_path = Path(path)
    try:
        with policy_path.open("rb") as stream:
            raw = tomllib.load(stream)
    except FileNotFoundError as exc:
        raise SimulationPolicyError([f"policy file not found: {policy_path}"]) from exc
    except tomllib.TOMLDecodeError as exc:
        raise SimulationPolicyError([f"invalid policy TOML: {exc}"]) from exc
    validate_simulation_policy(raw)
    return raw
