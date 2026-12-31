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
from .polymarket import (
    EventIdentity,
    GammaCheckpoint,
    GammaDiscoveryAdapter,
    GammaDiscoveryError,
    GammaPageReceipt,
    GammaScanPage,
    MarketIdentity,
    OutcomeTokenIdentity,
)
from .risk import RiskDecision, evaluate_additive_exposure, require_allowed
from .sessions import Orientation, SessionAssignment, SessionStore
from .simulation_policy import (
    SimulationPolicyError,
    load_simulation_policy,
    validate_simulation_policy,
)

__all__ = [
    "AccountIntegrityError",
    "AppendOnlyLedger",
    "Candle",
    "ConfigurationError",
    "ExecutionConfig",
    "EventIdentity",
    "GammaCheckpoint",
    "GammaDiscoveryAdapter",
    "GammaDiscoveryError",
    "GammaPageReceipt",
    "GammaScanPage",
    "Instrument",
    "LedgerEvent",
    "LedgerIntegrityError",
    "MarketDataConfig",
    "MarketDataError",
    "MarketDataGateway",
    "MarketIdentity",
    "Orientation",
    "OutcomeTokenIdentity",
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
    "SimulationPolicyError",
    "UnconfiguredMarketDataAdapter",
    "evaluate_additive_exposure",
    "require_allowed",
    "load_simulation_policy",
    "validate_simulation_policy",
]
