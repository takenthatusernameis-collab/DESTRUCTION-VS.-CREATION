"""Core primitives for the Creation vs. Destruction paper simulation."""

from .account import AccountIntegrityError, PaperAccountProjection, Position
from .configuration import (
    ConfigurationError,
    ExecutionConfig,
    MarketDataConfig,
    PaperAccountConfig,
    RiskPolicy,
)
from .ledger import AppendOnlyLedger, LedgerEvent, LedgerIntegrityError
from .market_data import (
    Candle,
    Instrument,
    MarketDataError,
    MarketDataGateway,
    Quote,
    UnconfiguredMarketDataAdapter,
)
from .public_http import PublicDataTransportError, PublicJsonClient
from .risk import RiskDecision, evaluate_additive_exposure, require_allowed
from .sessions import Orientation, SessionAssignment, SessionStore

__all__ = [
    "AccountIntegrityError",
    "AppendOnlyLedger",
    "Candle",
    "ConfigurationError",
    "ExecutionConfig",
    "Instrument",
    "LedgerEvent",
    "LedgerIntegrityError",
    "MarketDataConfig",
    "MarketDataError",
    "MarketDataGateway",
    "Orientation",
    "PaperAccountConfig",
    "PaperAccountProjection",
    "Position",
    "PublicDataTransportError",
    "PublicJsonClient",
    "Quote",
    "RiskDecision",
    "RiskPolicy",
    "SessionAssignment",
    "SessionStore",
    "UnconfiguredMarketDataAdapter",
    "evaluate_additive_exposure",
    "require_allowed",
]
