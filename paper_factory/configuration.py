"""Strict configuration contract for a paper-only trading account.

No financial or venue defaults are supplied. A configuration is accepted only
when every required account, market-data, execution and risk parameter has
been explicitly provided and validated.
"""
from __future__ import annotations

import re
import tomllib
from threading import Lock
import weakref
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .decimal_safety import MAX_DECIMAL_TEXT_LENGTH, is_supported_decimal


class ConfigurationError(ValueError):
    """Raised when paper-account configuration is incomplete or unsafe."""

    def __init__(self, blockers: list[str] | tuple[str, ...]):
        self.blockers = tuple(blockers)
        super().__init__("Paper account is not ready: " + "; ".join(self.blockers))


def _required_text(value: Any, name: str, blockers: list[str]) -> str:
    if type(value) is not str or not value.strip():
        blockers.append(f"{name} must be explicitly configured as a built-in string")
        return ""
    return value.strip()


def _decimal(value: Any, name: str, blockers: list[str], *, positive: bool = False,
             nonnegative: bool = False, fraction: bool = False) -> Decimal:
    if type(value) is not str or not value.strip():
        blockers.append(f"{name} must be explicitly configured as a built-in decimal string")
        return Decimal("0")
    if len(value) > MAX_DECIMAL_TEXT_LENGTH:
        blockers.append(f"{name} exceeds the supported decimal representation length")
        return Decimal("0")
    try:
        number = Decimal(value)
    except InvalidOperation:
        blockers.append(f"{name} must be a valid decimal string")
        return Decimal("0")
    if not number.is_finite():
        blockers.append(f"{name} must be finite")
        return Decimal("0")
    if not is_supported_decimal(number):
        blockers.append(f"{name} exceeds the supported decimal precision/exponent budget")
        return Decimal("0")
    elif positive and number <= 0:
        blockers.append(f"{name} must be greater than zero")
    elif nonnegative and number < 0:
        blockers.append(f"{name} cannot be negative")
    elif fraction and not (Decimal("0") < number <= Decimal("1")):
        blockers.append(f"{name} must be greater than zero and at most one")
    return number


def _positive_int(value: Any, name: str, blockers: list[str], *, minimum: int = 1,
                  maximum: int | None = None) -> int:
    if type(value) is not int or value < minimum:
        blockers.append(f"{name} must be an integer of at least {minimum}")
        return 0
    if maximum is not None and value > maximum:
        blockers.append(f"{name} must not exceed {maximum}")
        return 0
    return value


@dataclass(frozen=True, slots=True, weakref_slot=True)
class MarketDataConfig:
    provider_id: str
    base_url: str
    instruments_path: str
    quotes_path: str
    candles_path: str
    quote_max_age_seconds: int
    request_timeout_seconds: int
    max_response_bytes: int

    def __post_init__(self) -> None:
        _register_market_data_config(self)

    def validate(self, blockers: list[str]) -> None:
        if type(self) is not MarketDataConfig:
            blockers.append("market data config must be an exact MarketDataConfig record")
            return
        snapshot = _market_data_config_snapshot(self)
        if snapshot is None:
            blockers.append("market data config has no trusted constructor snapshot")
            return
        current = tuple(
            MarketDataConfig.__dict__[name].__get__(self, MarketDataConfig)
            for name in _MARKET_DATA_CONFIG_FIELDS
        )
        if any(value is not original for value, original in zip(current, snapshot)):
            blockers.append("market data config was modified after construction")
            return
        (
            provider_id, base_url, instruments_path, quotes_path, candles_path,
            quote_max_age_seconds, request_timeout_seconds, max_response_bytes,
        ) = snapshot
        _required_text(provider_id, "market_data.provider_id", blockers)
        base_url = _required_text(base_url, "market_data.base_url", blockers)
        if base_url:
            parsed = urlsplit(base_url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                blockers.append("market_data.base_url must be an HTTPS origin without embedded credentials")
            if parsed.path not in ("", "/"):
                blockers.append("market_data.base_url must be an origin only, without a path")
            if parsed.query or parsed.fragment:
                blockers.append("market_data.base_url must not contain a query or fragment")
        for field_name, path in (
            ("instruments_path", instruments_path),
            ("quotes_path", quotes_path),
            ("candles_path", candles_path),
        ):
            value = _required_text(path, f"market_data.{field_name}", blockers)
            decoded = unquote(value) if value else ""
            if value and (not value.startswith("/") or value.startswith("//") or "://" in value
                          or any(segment in (".", "..") for segment in decoded.split("/"))
                          or "\\" in decoded or any(ord(char) < 32 for char in decoded)
                          or "?" in value or "#" in value):
                blockers.append(f"market_data.{field_name} must be an absolute-path route without query, fragment or traversal")
        _positive_int(quote_max_age_seconds, "market_data.quote_max_age_seconds", blockers)
        _positive_int(request_timeout_seconds, "market_data.request_timeout_seconds", blockers,
                      maximum=120)
        _positive_int(max_response_bytes, "market_data.max_response_bytes", blockers,
                      minimum=1_024, maximum=50_000_000)
        # Validation consumes only the constructor snapshot. Recheck the live
        # object so concurrent mutation or runtime-class reassignment fails closed.
        if type(self) is not MarketDataConfig:
            blockers.append("market data config runtime type changed during validation")
            return
        current = tuple(
            MarketDataConfig.__dict__[name].__get__(self, MarketDataConfig)
            for name in _MARKET_DATA_CONFIG_FIELDS
        )
        if any(value is not original for value, original in zip(current, snapshot)):
            blockers.append("market data config was modified during validation")


_MARKET_DATA_CONFIG_FIELDS = (
    "provider_id",
    "base_url",
    "instruments_path",
    "quotes_path",
    "candles_path",
    "quote_max_age_seconds",
    "request_timeout_seconds",
    "max_response_bytes",
)
_MARKET_DATA_CONFIG_SNAPSHOTS: dict[
    int, tuple[weakref.ReferenceType[MarketDataConfig], tuple[object, ...]]
] = {}
_MARKET_DATA_CONFIG_SNAPSHOTS_LOCK = Lock()


def _register_market_data_config(config: MarketDataConfig) -> None:
    """Seal the exact market-data endpoint and resource-budget assumptions."""
    identity = id(config)
    with _MARKET_DATA_CONFIG_SNAPSHOTS_LOCK:
        existing = _MARKET_DATA_CONFIG_SNAPSHOTS.get(identity)
        if existing is not None and existing[0]() is config:
            # __post_init__ is callable manually; never reseal mutated fields.
            return
        values = tuple(
            MarketDataConfig.__dict__[name].__get__(config, MarketDataConfig)
            for name in _MARKET_DATA_CONFIG_FIELDS
        )

        def discard(reference: weakref.ReferenceType[MarketDataConfig]) -> None:
            with _MARKET_DATA_CONFIG_SNAPSHOTS_LOCK:
                current = _MARKET_DATA_CONFIG_SNAPSHOTS.get(identity)
                if current is not None and current[0] is reference:
                    _MARKET_DATA_CONFIG_SNAPSHOTS.pop(identity, None)

        reference = weakref.ref(config, discard)
        _MARKET_DATA_CONFIG_SNAPSHOTS[identity] = (reference, values)


def _market_data_config_snapshot(
    config: MarketDataConfig,
) -> tuple[object, ...] | None:
    """Return constructor-time assumptions for this exact market-data object."""
    with _MARKET_DATA_CONFIG_SNAPSHOTS_LOCK:
        entry = _MARKET_DATA_CONFIG_SNAPSHOTS.get(id(config))
        if entry is None or entry[0]() is not config:
            return None
        return entry[1]


@dataclass(frozen=True, slots=True, weakref_slot=True)
class ExecutionConfig:
    maker_fee_rate: Decimal
    taker_fee_rate: Decimal
    spread_bps: Decimal
    slippage_bps: Decimal
    latency_ms: int

    def validate(self, blockers: list[str]) -> None:
        if type(self) is not ExecutionConfig:
            blockers.append("execution config must be an exact ExecutionConfig record")
            return
        snapshot = _execution_config_snapshot(self)
        if snapshot is None:
            blockers.append("execution config has no trusted constructor snapshot")
            return
        current = tuple(
            ExecutionConfig.__dict__[name].__get__(self, ExecutionConfig)
            for name in _EXECUTION_CONFIG_FIELDS
        )
        if any(value is not original for value, original in zip(current, snapshot)):
            blockers.append("execution config was modified after construction")
            return
        (
            maker_fee_rate,
            taker_fee_rate,
            spread_bps,
            slippage_bps,
            latency_ms,
        ) = snapshot
        for name, value in (
            ("execution.maker_fee_rate", maker_fee_rate),
            ("execution.taker_fee_rate", taker_fee_rate),
            ("execution.spread_bps", spread_bps),
            ("execution.slippage_bps", slippage_bps),
        ):
            if not is_supported_decimal(value) or value < 0:
                blockers.append(f"{name} must be a finite nonnegative Decimal")
        if ((type(maker_fee_rate) is Decimal and maker_fee_rate > 1)
                or (type(taker_fee_rate) is Decimal and taker_fee_rate > 1)):
            blockers.append("execution fee rates must not exceed 1 (100%)")
        _positive_int(latency_ms, "execution.latency_ms", blockers, minimum=0,
                      maximum=3_600_000)
        if type(self) is not ExecutionConfig:
            blockers.append("execution config runtime type changed during validation")
            return
        current = tuple(
            ExecutionConfig.__dict__[name].__get__(self, ExecutionConfig)
            for name in _EXECUTION_CONFIG_FIELDS
        )
        if any(value is not original for value, original in zip(current, snapshot)):
            blockers.append("execution config was modified during validation")

    def __post_init__(self) -> None:
        _register_execution_config(self)


_EXECUTION_CONFIG_SNAPSHOTS: dict[
    int, tuple[weakref.ReferenceType[ExecutionConfig], tuple[object, ...]]
] = {}
_EXECUTION_CONFIG_SNAPSHOTS_LOCK = Lock()
_EXECUTION_CONFIG_FIELDS = (
    "maker_fee_rate",
    "taker_fee_rate",
    "spread_bps",
    "slippage_bps",
    "latency_ms",
)


def _register_execution_config(config: ExecutionConfig) -> None:
    """Register execution assumptions once for the exact object."""
    identity = id(config)
    with _EXECUTION_CONFIG_SNAPSHOTS_LOCK:
        existing = _EXECUTION_CONFIG_SNAPSHOTS.get(identity)
        if existing is not None and existing[0]() is config:
            # __post_init__ can be called manually; do not reseal mutated assumptions.
            return
        values = tuple(
            ExecutionConfig.__dict__[name].__get__(config, ExecutionConfig)
            for name in _EXECUTION_CONFIG_FIELDS
        )

        def discard(reference: weakref.ReferenceType[ExecutionConfig]) -> None:
            with _EXECUTION_CONFIG_SNAPSHOTS_LOCK:
                current = _EXECUTION_CONFIG_SNAPSHOTS.get(identity)
                if current is not None and current[0] is reference:
                    _EXECUTION_CONFIG_SNAPSHOTS.pop(identity, None)

        reference = weakref.ref(config, discard)
        _EXECUTION_CONFIG_SNAPSHOTS[identity] = (reference, values)


def _execution_config_snapshot(config: ExecutionConfig) -> tuple[object, ...] | None:
    """Return constructor-time assumptions for this exact config object."""
    with _EXECUTION_CONFIG_SNAPSHOTS_LOCK:
        entry = _EXECUTION_CONFIG_SNAPSHOTS.get(id(config))
        if entry is None or entry[0]() is not config:
            return None
        return entry[1]


@dataclass(frozen=True, slots=True, weakref_slot=True)
class RiskPolicy:
    max_gross_leverage: Decimal
    max_gross_notional: Decimal
    max_position_notional: Decimal
    max_positions: int
    max_daily_loss_fraction: Decimal
    max_drawdown_fraction: Decimal

    def validate(self, blockers: list[str]) -> None:
        if type(self) is not RiskPolicy:
            blockers.append("risk policy must be an exact RiskPolicy record")
            return
        snapshot = _risk_policy_snapshot(self)
        if snapshot is None:
            blockers.append("risk policy has no trusted constructor snapshot")
            return
        current = tuple(
            RiskPolicy.__dict__[name].__get__(self, RiskPolicy)
            for name in _RISK_POLICY_FIELDS
        )
        if any(value is not original for value, original in zip(current, snapshot)):
            blockers.append("risk policy was modified after construction")
            return
        (
            max_gross_leverage,
            max_gross_notional,
            max_position_notional,
            max_positions,
            max_daily_loss_fraction,
            max_drawdown_fraction,
        ) = snapshot
        for name, value in (
            ("risk.max_gross_leverage", max_gross_leverage),
            ("risk.max_gross_notional", max_gross_notional),
            ("risk.max_position_notional", max_position_notional),
        ):
            if not is_supported_decimal(value) or value <= 0:
                blockers.append(f"{name} must be a finite Decimal greater than zero")
        if (type(max_position_notional) is Decimal
                and type(max_gross_notional) is Decimal
                and max_position_notional > max_gross_notional):
            blockers.append("risk.max_position_notional cannot exceed risk.max_gross_notional")
        _positive_int(max_positions, "risk.max_positions", blockers)
        for name, value in (
            ("risk.max_daily_loss_fraction", max_daily_loss_fraction),
            ("risk.max_drawdown_fraction", max_drawdown_fraction),
        ):
            if not is_supported_decimal(value):
                blockers.append(f"{name} must be a supported finite Decimal")
            elif not (Decimal("0") < value <= Decimal("1")):
                blockers.append(f"{name} must be a Decimal greater than zero and at most one")
        if type(self) is not RiskPolicy:
            blockers.append("risk policy runtime type changed during validation")
            return
        current = tuple(
            RiskPolicy.__dict__[name].__get__(self, RiskPolicy)
            for name in _RISK_POLICY_FIELDS
        )
        if any(value is not original for value, original in zip(current, snapshot)):
            blockers.append("risk policy was modified during validation")

    def __post_init__(self) -> None:
        _register_risk_policy(self)


_RISK_POLICY_SNAPSHOTS: dict[
    int, tuple[weakref.ReferenceType[RiskPolicy], tuple[object, ...]]
] = {}
_RISK_POLICY_SNAPSHOTS_LOCK = Lock()
_RISK_POLICY_FIELDS = (
    "max_gross_leverage",
    "max_gross_notional",
    "max_position_notional",
    "max_positions",
    "max_daily_loss_fraction",
    "max_drawdown_fraction",
)


def _register_risk_policy(policy: RiskPolicy) -> None:
    """Register constructor-time limits once, without retaining the policy."""
    identity = id(policy)
    with _RISK_POLICY_SNAPSHOTS_LOCK:
        existing = _RISK_POLICY_SNAPSHOTS.get(identity)
        if existing is not None and existing[0]() is policy:
            # __post_init__ is callable after construction. Never let a manual
            # second call reseal fields that were changed with object.__setattr__.
            return
        values = tuple(
            RiskPolicy.__dict__[name].__get__(policy, RiskPolicy)
            for name in _RISK_POLICY_FIELDS
        )

        def discard(reference: weakref.ReferenceType[RiskPolicy]) -> None:
            with _RISK_POLICY_SNAPSHOTS_LOCK:
                current = _RISK_POLICY_SNAPSHOTS.get(identity)
                if current is not None and current[0] is reference:
                    _RISK_POLICY_SNAPSHOTS.pop(identity, None)

        reference = weakref.ref(policy, discard)
        _RISK_POLICY_SNAPSHOTS[identity] = (reference, values)


def _risk_policy_snapshot(policy: RiskPolicy) -> tuple[object, ...] | None:
    """Return constructor-time limits for this exact policy object."""
    with _RISK_POLICY_SNAPSHOTS_LOCK:
        entry = _RISK_POLICY_SNAPSHOTS.get(id(policy))
        if entry is None or entry[0]() is not policy:
            return None
        return entry[1]



@dataclass(frozen=True, slots=True, weakref_slot=True)
class PaperAccountConfig:
    account_id: str
    initial_capital: Decimal
    account_currency: str
    venue_id: str
    product_scope: tuple[str, ...]
    market_data: MarketDataConfig
    execution: ExecutionConfig
    risk: RiskPolicy
    mode: str = "paper"

    @property
    def configuration_valid(self) -> bool:
        """Whether the declared settings validate; this is not runtime readiness.

        A market-data adapter, execution engine, integrated risk gate and
        operational acceptance checks are separate prerequisites before any
        paper order may be created.
        """
        try:
            PaperAccountConfig.validate(self)
            return True
        except ConfigurationError:
            return False

    def __post_init__(self) -> None:
        _register_paper_account_config(self)

    def validate(self) -> None:
        if type(self) is not PaperAccountConfig:
            raise ConfigurationError(["account config must be an exact PaperAccountConfig record"])
        snapshot = _paper_account_config_snapshot(self)
        if snapshot is None:
            raise ConfigurationError(["account config has no trusted constructor snapshot"])
        current = tuple(
            PaperAccountConfig.__dict__[name].__get__(self, PaperAccountConfig)
            for name in _PAPER_ACCOUNT_CONFIG_FIELDS
        )
        if any(value is not original for value, original in zip(current, snapshot)):
            raise ConfigurationError(["account config was modified after construction"])
        (
            mode,
            account_id,
            initial_capital,
            account_currency,
            venue_id,
            product_scope,
            market_data,
            execution,
            risk,
        ) = snapshot
        blockers: list[str] = []
        if type(mode) is not str or mode != "paper":
            blockers.append("account.mode must be exactly the built-in string 'paper'; live trading is prohibited")
        if (type(account_id) is not str
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", account_id)):
            blockers.append("account.account_id must be an explicit stable identifier")
        if not is_supported_decimal(initial_capital) or initial_capital <= 0:
            blockers.append("account.initial_capital must be a finite Decimal greater than zero")
        if (type(account_currency) is not str
                or not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{1,19}", account_currency)):
            blockers.append("account.currency must be an explicit currency code")
        if (type(venue_id) is not str
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", venue_id)):
            blockers.append("account.venue_id must be an explicit venue identifier")
        if (type(product_scope) is not tuple or not product_scope
                or any(type(item) is not str or not item.strip() for item in product_scope)):
            blockers.append("account.product_scope must be a tuple of non-empty built-in strings")
        elif len(set(product_scope)) != len(product_scope):
            blockers.append("account.product_scope must not contain duplicates")
        if type(market_data) is not MarketDataConfig:
            blockers.append("market_data must be an exact MarketDataConfig record")
        else:
            MarketDataConfig.validate(market_data, blockers)
        if type(execution) is not ExecutionConfig:
            blockers.append("execution must be an exact ExecutionConfig record")
        else:
            ExecutionConfig.validate(execution, blockers)
        if type(risk) is not RiskPolicy:
            blockers.append("risk must be an exact RiskPolicy record")
        else:
            RiskPolicy.validate(risk, blockers)
        if type(self) is not PaperAccountConfig:
            raise ConfigurationError(["account config runtime type changed during validation"])
        current = tuple(
            PaperAccountConfig.__dict__[name].__get__(self, PaperAccountConfig)
            for name in _PAPER_ACCOUNT_CONFIG_FIELDS
        )
        if any(value is not original for value, original in zip(current, snapshot)):
            raise ConfigurationError(["account config was modified during validation"])
        if blockers:
            raise ConfigurationError(blockers)

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "PaperAccountConfig":
        if cls is not PaperAccountConfig:
            raise ConfigurationError(["configuration factory requires exact PaperAccountConfig class"])
        blockers: list[str] = []
        if type(raw) is not dict:
            raise ConfigurationError(["configuration root must be a built-in table"])
        if any(type(key) is not str for key in raw):
            raise ConfigurationError(["top-level configuration keys must be built-in strings"])
        allowed_sections = {"account", "market_data", "execution", "risk"}
        for unexpected in sorted(set(raw) - allowed_sections):
            blockers.append(f"unknown top-level configuration section: {unexpected}")
        account = raw.get("account", {})
        market = raw.get("market_data", {})
        execution = raw.get("execution", {})
        risk = raw.get("risk", {})
        for name, section in (("account", account), ("market_data", market),
                              ("execution", execution), ("risk", risk)):
            if type(section) is not dict:
                blockers.append(f"{name} section must be a built-in table")
        if blockers:
            raise ConfigurationError(blockers)
        allowed_keys = {
            "account": {"mode", "account_id", "initial_capital", "currency", "venue_id", "product_scope"},
            "market_data": {"provider_id", "base_url", "instruments_path", "quotes_path", "candles_path",
                            "quote_max_age_seconds", "request_timeout_seconds", "max_response_bytes"},
            "execution": {"maker_fee_rate", "taker_fee_rate", "spread_bps", "slippage_bps", "latency_ms"},
            "risk": {"max_gross_leverage", "max_gross_notional", "max_position_notional",
                     "max_positions", "max_daily_loss_fraction", "max_drawdown_fraction"},
        }
        for section_name, section in (("account", account), ("market_data", market),
                                      ("execution", execution), ("risk", risk)):
            if any(type(key) is not str for key in section):
                blockers.append(f"{section_name} configuration keys must be built-in strings")
                continue
            for unexpected in sorted(set(section) - allowed_keys[section_name]):
                blockers.append(f"unknown {section_name} configuration field: {unexpected}")
        if blockers:
            raise ConfigurationError(blockers)

        mode = _required_text(account.get("mode"), "account.mode", blockers)
        account_id = _required_text(account.get("account_id"), "account.account_id", blockers)
        initial_capital = _decimal(account.get("initial_capital"), "account.initial_capital",
                                   blockers, positive=True)
        currency = _required_text(account.get("currency"), "account.currency", blockers).upper()
        venue_id = _required_text(account.get("venue_id"), "account.venue_id", blockers)
        product_scope_raw = account.get("product_scope")
        if type(product_scope_raw) is not list or not product_scope_raw:
            blockers.append("account.product_scope must be a non-empty built-in array of strings")
            product_scope: tuple[str, ...] = ()
        elif any(type(item) is not str or not item.strip() for item in product_scope_raw):
            blockers.append("account.product_scope entries must be non-empty built-in strings")
            product_scope = ()
        else:
            product_scope = tuple(item.strip() for item in product_scope_raw)

        md = MarketDataConfig(
            provider_id=_required_text(market.get("provider_id"), "market_data.provider_id", blockers),
            base_url=_required_text(market.get("base_url"), "market_data.base_url", blockers),
            instruments_path=_required_text(market.get("instruments_path"), "market_data.instruments_path", blockers),
            quotes_path=_required_text(market.get("quotes_path"), "market_data.quotes_path", blockers),
            candles_path=_required_text(market.get("candles_path"), "market_data.candles_path", blockers),
            quote_max_age_seconds=_positive_int(market.get("quote_max_age_seconds"),
                "market_data.quote_max_age_seconds", blockers),
            request_timeout_seconds=_positive_int(market.get("request_timeout_seconds"),
                "market_data.request_timeout_seconds", blockers, maximum=120),
            max_response_bytes=_positive_int(market.get("max_response_bytes"),
                "market_data.max_response_bytes", blockers, minimum=1_024, maximum=50_000_000),
        )
        ex = ExecutionConfig(
            maker_fee_rate=_decimal(execution.get("maker_fee_rate"), "execution.maker_fee_rate",
                                    blockers, nonnegative=True),
            taker_fee_rate=_decimal(execution.get("taker_fee_rate"), "execution.taker_fee_rate",
                                    blockers, nonnegative=True),
            spread_bps=_decimal(execution.get("spread_bps"), "execution.spread_bps",
                                blockers, nonnegative=True),
            slippage_bps=_decimal(execution.get("slippage_bps"), "execution.slippage_bps",
                                  blockers, nonnegative=True),
            latency_ms=_positive_int(execution.get("latency_ms"), "execution.latency_ms",
                                     blockers, minimum=0, maximum=3_600_000),
        )
        rp = RiskPolicy(
            max_gross_leverage=_decimal(risk.get("max_gross_leverage"), "risk.max_gross_leverage",
                                        blockers, positive=True),
            max_gross_notional=_decimal(risk.get("max_gross_notional"), "risk.max_gross_notional",
                                         blockers, positive=True),
            max_position_notional=_decimal(risk.get("max_position_notional"),
                                            "risk.max_position_notional", blockers, positive=True),
            max_positions=_positive_int(risk.get("max_positions"), "risk.max_positions",
                                        blockers),
            max_daily_loss_fraction=_decimal(risk.get("max_daily_loss_fraction"),
                "risk.max_daily_loss_fraction", blockers, fraction=True),
            max_drawdown_fraction=_decimal(risk.get("max_drawdown_fraction"),
                "risk.max_drawdown_fraction", blockers, fraction=True),
        )
        if blockers:
            raise ConfigurationError(blockers)
        config = cls(
            account_id=account_id,
            initial_capital=initial_capital,
            account_currency=currency,
            venue_id=venue_id,
            product_scope=product_scope,
            market_data=md,
            execution=ex,
            risk=rp,
            mode=mode,
        )
        PaperAccountConfig.validate(config)
        return config

    @classmethod
    def load(cls, path: str | Path) -> "PaperAccountConfig":
        if cls is not PaperAccountConfig:
            raise ConfigurationError(["configuration loader requires exact PaperAccountConfig class"])
        config_path = Path(path)
        try:
            with config_path.open("rb") as stream:
                raw = tomllib.load(stream)
        except FileNotFoundError as exc:
            raise ConfigurationError([f"configuration file not found: {config_path}"]) from exc
        except tomllib.TOMLDecodeError as exc:
            raise ConfigurationError([f"invalid TOML configuration: {exc}"]) from exc
        return PaperAccountConfig.from_mapping(raw)

_PAPER_ACCOUNT_CONFIG_FIELDS = (
    "mode",
    "account_id",
    "initial_capital",
    "account_currency",
    "venue_id",
    "product_scope",
    "market_data",
    "execution",
    "risk",
)
_PAPER_ACCOUNT_CONFIG_SNAPSHOTS: dict[
    int, tuple[weakref.ReferenceType[PaperAccountConfig], tuple[object, ...]]
] = {}
_PAPER_ACCOUNT_CONFIG_SNAPSHOTS_LOCK = Lock()


def _register_paper_account_config(config: PaperAccountConfig) -> None:
    """Seal the exact account configuration's constructor-time field identities."""
    identity = id(config)
    with _PAPER_ACCOUNT_CONFIG_SNAPSHOTS_LOCK:
        existing = _PAPER_ACCOUNT_CONFIG_SNAPSHOTS.get(identity)
        if existing is not None and existing[0]() is config:
            # __post_init__ is callable manually; never reseal a mutated object.
            return
        values = tuple(
            PaperAccountConfig.__dict__[name].__get__(config, PaperAccountConfig)
            for name in _PAPER_ACCOUNT_CONFIG_FIELDS
        )

        def discard(reference: weakref.ReferenceType[PaperAccountConfig]) -> None:
            with _PAPER_ACCOUNT_CONFIG_SNAPSHOTS_LOCK:
                current = _PAPER_ACCOUNT_CONFIG_SNAPSHOTS.get(identity)
                if current is not None and current[0] is reference:
                    _PAPER_ACCOUNT_CONFIG_SNAPSHOTS.pop(identity, None)

        reference = weakref.ref(config, discard)
        _PAPER_ACCOUNT_CONFIG_SNAPSHOTS[identity] = (reference, values)


def _paper_account_config_snapshot(
    config: PaperAccountConfig,
) -> tuple[object, ...] | None:
    """Return constructor-time values for this exact configuration object."""
    with _PAPER_ACCOUNT_CONFIG_SNAPSHOTS_LOCK:
        entry = _PAPER_ACCOUNT_CONFIG_SNAPSHOTS.get(id(config))
        if entry is None or entry[0]() is not config:
            return None
        return entry[1]

