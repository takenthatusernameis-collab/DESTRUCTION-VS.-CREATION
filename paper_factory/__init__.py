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
from .polymarket_account import (
    PolymarketAccountIntegrityError,
    PolymarketPaperAccountProjection,
)
from .polymarket_audit import (
    PolymarketAuditError,
    PolymarketAuditReport,
    audit_polymarket_database,
)
from .polymarket_clob import (
    BookLevel,
    PolymarketClobClient,
    PolymarketClobError,
    PolymarketOrderBook,
    parse_order_book,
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
    "BookLevel",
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
    "PolymarketAccountIntegrityError",
    "PolymarketAuditError",
    "PolymarketAuditReport",
    "PolymarketClobClient",
    "PolymarketClobError",
    "PolymarketOrderBook",
    "PolymarketPaperAccountProjection",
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
    "audit_polymarket_database",
    "evaluate_additive_exposure",
    "load_simulation_policy",
    "parse_order_book",
    "require_allowed",
    "validate_simulation_policy",
]
