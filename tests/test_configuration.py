import tempfile
from dataclasses import replace
from decimal import Decimal
import unittest
from unittest.mock import patch

import paper_factory.configuration as configuration_module
from pathlib import Path

from paper_factory.configuration import (
    ConfigurationError, ExecutionConfig, MarketDataConfig, PaperAccountConfig, RiskPolicy,
)
from paper_factory.decimal_safety import is_supported_decimal


def valid_config():
    return {
        "account": {
            "mode": "paper",
            "account_id": "paper-test",
            "initial_capital": "10000.00",
            "currency": "USDT",
            "venue_id": "example-venue",
            "product_scope": ["linear-perpetual"],
        },
        "market_data": {
            "provider_id": "example-public",
            "base_url": "https://data.example.invalid",
            "instruments_path": "/public/instruments",
            "quotes_path": "/public/quotes",
            "candles_path": "/public/candles",
            "quote_max_age_seconds": 30,
            "request_timeout_seconds": 10,
            "max_response_bytes": 2_000_000,
        },
        "execution": {
            "maker_fee_rate": "0.0002",
            "taker_fee_rate": "0.0005",
            "spread_bps": "2",
            "slippage_bps": "3",
            "latency_ms": 250,
        },
        "risk": {
            "max_gross_leverage": "1.5",
            "max_gross_notional": "15000",
            "max_position_notional": "5000",
            "max_positions": 8,
            "max_daily_loss_fraction": "0.03",
            "max_drawdown_fraction": "0.12",
        },
    }


class ConfigurationTests(unittest.TestCase):
    def test_explicit_valid_configuration_is_accepted(self):
        config = PaperAccountConfig.from_mapping(valid_config())
        self.assertTrue(config.configuration_valid)
        self.assertEqual(str(config.initial_capital), "10000.00")
        self.assertEqual(config.account_currency, "USDT")

    def test_empty_template_is_blocked_without_defaults(self):
        template = Path(__file__).parents[1] / "config" / "paper.example.toml"
        with self.assertRaises(ConfigurationError) as caught:
            PaperAccountConfig.load(template)
        self.assertGreaterEqual(len(caught.exception.blockers), 15)

    def test_missing_sections_block_configuration(self):
        with self.assertRaises(ConfigurationError):
            PaperAccountConfig.from_mapping({})

    def test_live_mode_is_prohibited(self):
        raw = valid_config()
        raw["account"]["mode"] = "live"
        with self.assertRaises(ConfigurationError):
            PaperAccountConfig.from_mapping(raw)

    def test_missing_capital_and_venue_are_not_invented(self):
        raw = valid_config()
        raw["account"]["initial_capital"] = ""
        raw["account"]["venue_id"] = ""
        with self.assertRaises(ConfigurationError) as caught:
            PaperAccountConfig.from_mapping(raw)
        self.assertTrue(any("initial_capital" in item for item in caught.exception.blockers))
        self.assertTrue(any("venue_id" in item for item in caught.exception.blockers))

    def test_market_data_config_rejects_every_post_construction_field_mutation(self):
        config = PaperAccountConfig.from_mapping(valid_config())
        market_data = config.market_data
        fields = (
            "provider_id", "base_url", "instruments_path", "quotes_path",
            "candles_path", "quote_max_age_seconds", "request_timeout_seconds",
            "max_response_bytes",
        )
        replacements = {
            "provider_id": "changed-provider",
            "base_url": "https://attacker.example",
            "instruments_path": "/changed/instruments",
            "quotes_path": "/changed/quotes",
            "candles_path": "/changed/candles",
            "quote_max_age_seconds": 31,
            "request_timeout_seconds": 11,
            "max_response_bytes": 2_000_001,
        }
        originals = {
            field: MarketDataConfig.__dict__[field].__get__(market_data, MarketDataConfig)
            for field in fields
        }
        for field in fields:
            with self.subTest(field=field):
                object.__setattr__(market_data, field, replacements[field])
                with self.assertRaisesRegex(
                    ConfigurationError, "market data config was modified after construction"
                ):
                    config.validate()
                # A manual constructor hook must not bless changed endpoints or limits.
                market_data.__post_init__()
                with self.assertRaisesRegex(
                    ConfigurationError, "market data config was modified after construction"
                ):
                    config.validate()
                object.__setattr__(market_data, field, originals[field])
                config.validate()

    def test_execution_assumptions_reject_post_construction_mutation_and_resealing(self):
        config = PaperAccountConfig.from_mapping(valid_config())
        execution = config.execution
        original_taker_fee = execution.taker_fee_rate
        object.__setattr__(execution, "taker_fee_rate", Decimal("0"))
        # Re-running the generated hook must not replace the original snapshot.
        execution.__post_init__()
        try:
            with self.assertRaisesRegex(
                ConfigurationError, "execution config was modified after construction"
            ):
                replace(config, execution=execution).validate()
        finally:
            object.__setattr__(execution, "taker_fee_rate", original_taker_fee)

    def test_risk_limits_are_mandatory(self):
        raw = valid_config()
        raw["risk"]["max_gross_leverage"] = ""
        with self.assertRaises(ConfigurationError) as caught:
            PaperAccountConfig.from_mapping(raw)
        self.assertTrue(any("max_gross_leverage" in item for item in caught.exception.blockers))

    def test_position_count_is_not_artificially_capped(self):
        raw = valid_config()
        raw["risk"]["max_positions"] = 1001
        config = PaperAccountConfig.from_mapping(raw)
        self.assertEqual(config.risk.max_positions, 1001)

    def test_quote_age_has_no_arbitrary_one_day_ceiling(self):
        raw = valid_config()
        raw["market_data"]["quote_max_age_seconds"] = 90_000
        config = PaperAccountConfig.from_mapping(raw)
        self.assertEqual(config.market_data.quote_max_age_seconds, 90_000)

    def test_risk_policy_validation_rejects_post_construction_mutation(self):
        config = PaperAccountConfig.from_mapping(valid_config())
        policy = config.risk
        object.__setattr__(policy, "max_gross_notional", Decimal("1000000"))
        # Re-running the dataclass post-init hook must not reseal mutated limits.
        policy.__post_init__()
        try:
            with self.assertRaisesRegex(
                ConfigurationError, "risk policy was modified after construction"
            ):
                replace(config, risk=policy).validate()
        finally:
            object.__setattr__(policy, "max_gross_notional", Decimal("15000"))

    def test_position_limit_cannot_exceed_gross_limit(self):
        raw = valid_config()
        raw["risk"]["max_position_notional"] = "16000"
        with self.assertRaises(ConfigurationError):
            PaperAccountConfig.from_mapping(raw)

    def test_loss_fractions_must_be_between_zero_and_one(self):
        for value in ("0", "1.01", "-0.1"):
            with self.subTest(value=value):
                raw = valid_config()
                raw["risk"]["max_drawdown_fraction"] = value
                with self.assertRaises(ConfigurationError):
                    PaperAccountConfig.from_mapping(raw)

    def test_fees_cannot_be_negative(self):
        raw = valid_config()
        raw["execution"]["taker_fee_rate"] = "-0.001"
        with self.assertRaises(ConfigurationError):
            PaperAccountConfig.from_mapping(raw)

    def test_unsafe_base_urls_are_rejected(self):
        for url in ("http://data.example.com", "https://user:pass@example.com",
                    "https://example.com/path", "https://example.com/?token=x"):
            with self.subTest(url=url):
                raw = valid_config()
                raw["market_data"]["base_url"] = url
                with self.assertRaises(ConfigurationError):
                    PaperAccountConfig.from_mapping(raw)

    def test_encoded_traversal_in_public_route_is_rejected(self):
        raw = valid_config()
        raw["market_data"]["quotes_path"] = "/public/%2e%2e/private/orders"
        with self.assertRaises(ConfigurationError):
            PaperAccountConfig.from_mapping(raw)

    def test_duplicate_product_scope_is_rejected(self):
        raw = valid_config()
        raw["account"]["product_scope"] = ["linear", "linear"]
        with self.assertRaises(ConfigurationError):
            PaperAccountConfig.from_mapping(raw)

    def test_unknown_configuration_fields_are_rejected(self):
        raw = valid_config()
        raw["account"]["initial_capital_usd"] = "10000"
        with self.assertRaises(ConfigurationError):
            PaperAccountConfig.from_mapping(raw)
        raw = valid_config()
        raw["unexpected_section"] = {"enabled": True}
        with self.assertRaises(ConfigurationError):
            PaperAccountConfig.from_mapping(raw)

    def test_configuration_rejects_hostile_integer_subclasses(self):
        class HostileInt(int):
            def __lt__(self, other):
                raise AssertionError("hostile integer comparison must not execute")

        config = PaperAccountConfig.from_mapping(valid_config())
        hostile_risk = RiskPolicy(
            max_gross_leverage=Decimal("1.5"),
            max_gross_notional=Decimal("15000"),
            max_position_notional=Decimal("5000"),
            max_positions=HostileInt(8),
            max_daily_loss_fraction=Decimal("0.03"),
            max_drawdown_fraction=Decimal("0.12"),
        )
        with self.assertRaises(ConfigurationError):
            replace(config, risk=hostile_risk).validate()

    def test_configuration_rejects_hostile_decimal_subclasses(self):
        class HostileDecimal(Decimal):
            def is_finite(self):
                return True
            def __lt__(self, other):
                return False
            def __le__(self, other):
                return False
            def __gt__(self, other):
                return True
            def __ge__(self, other):
                return True

        config = PaperAccountConfig.from_mapping(valid_config())
        hostile_execution = replace(
            config.execution, maker_fee_rate=HostileDecimal("-1")
        )
        with self.assertRaises(ConfigurationError):
            replace(config, execution=hostile_execution).validate()

        hostile_risk = RiskPolicy(
            max_gross_leverage=Decimal("1.5"),
            max_gross_notional=HostileDecimal("0"),
            max_position_notional=Decimal("5000"),
            max_positions=8,
            max_daily_loss_fraction=Decimal("0.03"),
            max_drawdown_fraction=Decimal("0.12"),
        )
        with self.assertRaises(ConfigurationError):
            replace(config, risk=hostile_risk).validate()

        with self.assertRaises(ConfigurationError):
            replace(config, initial_capital=HostileDecimal("0")).validate()


    def test_configuration_rejects_hostile_string_subclasses_at_all_text_boundaries(self):
        class HostileString(str):
            def strip(self, *args, **kwargs):
                raise AssertionError("hostile strip must not execute")
            def upper(self, *args, **kwargs):
                raise AssertionError("hostile upper must not execute")

        for path, value in (
            (("account", "mode"), HostileString("paper")),
            (("account", "account_id"), HostileString("paper-test")),
            (("account", "currency"), HostileString("USDT")),
            (("account", "venue_id"), HostileString("venue")),
            (("account", "initial_capital"), HostileString("10000")),
            (("market_data", "provider_id"), HostileString("provider")),
            (("execution", "maker_fee_rate"), HostileString("0.001")),
        ):
            with self.subTest(path=path):
                raw = valid_config()
                raw[path[0]][path[1]] = value
                with self.assertRaises(ConfigurationError):
                    PaperAccountConfig.from_mapping(raw)

        raw = valid_config()
        raw["account"]["product_scope"] = [HostileString("outcome-token")]
        with self.assertRaises(ConfigurationError):
            PaperAccountConfig.from_mapping(raw)

    def test_configuration_rejects_hostile_mapping_and_collection_subclasses(self):
        class HostileDict(dict):
            def get(self, *args, **kwargs):
                raise AssertionError("hostile get must not execute")

        class HostileList(list):
            def __bool__(self):
                raise AssertionError("hostile truthiness must not execute")

        with self.assertRaisesRegex(ConfigurationError, "root must be a built-in table"):
            PaperAccountConfig.from_mapping(HostileDict(valid_config()))

        raw = valid_config()
        raw["account"] = HostileDict(raw["account"])
        with self.assertRaisesRegex(ConfigurationError, "built-in table"):
            PaperAccountConfig.from_mapping(raw)

        raw = valid_config()
        raw["account"]["product_scope"] = HostileList(["outcome-token"])
        with self.assertRaisesRegex(ConfigurationError, "built-in array"):
            PaperAccountConfig.from_mapping(raw)

    def test_direct_configuration_validation_rejects_hostile_fields_and_model_subclasses(self):
        class HostileString(str):
            def strip(self, *args, **kwargs):
                raise AssertionError("hostile strip must not execute")

        class HostileMarketDataConfig(MarketDataConfig):
            def validate(self, blockers):
                raise AssertionError("hostile model method must not execute")

        config = PaperAccountConfig.from_mapping(valid_config())
        for changed in (
            replace(config, mode=HostileString("paper")),
            replace(config, account_id=HostileString("paper-test")),
            replace(config, account_currency=HostileString("USDT")),
            replace(config, venue_id=HostileString("venue")),
            replace(config, product_scope=(HostileString("outcome-token"),)),
        ):
            with self.subTest(changed=changed):
                with self.assertRaises(ConfigurationError):
                    changed.validate()

        hostile_market = HostileMarketDataConfig(**{field: getattr(config.market_data, field) for field in config.market_data.__dataclass_fields__})
        with self.assertRaisesRegex(ConfigurationError, "exact MarketDataConfig"):
            replace(config, market_data=hostile_market).validate()

    def test_configuration_rejects_unbounded_decimal_inputs(self):
        for path, value in (
            (("account", "initial_capital"), "1e1001"),
            (("execution", "maker_fee_rate"), "1e-1001"),
            (("risk", "max_gross_notional"), "9" * 129),
        ):
            with self.subTest(path=path, value=value):
                raw = valid_config()
                raw[path[0]][path[1]] = value
                with self.assertRaises(ConfigurationError):
                    PaperAccountConfig.from_mapping(raw)

    def test_direct_config_validation_rejects_unbounded_decimal_values(self):
        config = PaperAccountConfig.from_mapping(valid_config())
        with self.assertRaises(ConfigurationError):
            replace(config, initial_capital=Decimal("1e1001")).validate()
        with self.assertRaises(ConfigurationError):
            replace(
                config,
                execution=replace(config.execution, maker_fee_rate=Decimal("1e-1001")),
            ).validate()
        with self.assertRaises(ConfigurationError):
            replace(
                config,
                risk=replace(config.risk, max_gross_notional=Decimal("1e1001")),
            ).validate()
        supported_risk = replace(
            config.risk,
            max_gross_leverage=Decimal("1e1000"),
            max_gross_notional=Decimal("1e1000"),
            max_position_notional=Decimal("1e1000"),
        )
        replace(
            config,
            initial_capital=Decimal("1e1000"),
            risk=supported_risk,
        ).validate()
        for field in ("max_daily_loss_fraction", "max_drawdown_fraction"):
            with self.subTest(field=field):
                invalid_risk = replace(config.risk, **{field: Decimal("1e-1001")})
                with self.assertRaises(ConfigurationError):
                    replace(config, risk=invalid_risk).validate()

    def test_decimal_resource_budget_accepts_inclusive_boundaries(self):
        self.assertTrue(is_supported_decimal(Decimal("1e1000")))
        self.assertTrue(is_supported_decimal(Decimal("1e-1000")))
        self.assertTrue(is_supported_decimal(Decimal("9" * 128)))
        self.assertFalse(is_supported_decimal(Decimal("1e1001")))
        self.assertFalse(is_supported_decimal(Decimal("1e-1001")))
        self.assertFalse(is_supported_decimal(Decimal("9" * 129)))

    def test_toml_parse_errors_are_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broken.toml"
            path.write_text("[account\n", encoding="utf-8")
            with self.assertRaises(ConfigurationError):
                PaperAccountConfig.load(path)


    def test_paper_account_config_rejects_every_post_construction_field_mutation(self):
        config = PaperAccountConfig.from_mapping(valid_config())
        originals = {
            field: getattr(config, field)
            for field in (
                "account_id", "initial_capital", "account_currency", "venue_id",
                "product_scope", "market_data", "execution", "risk", "mode",
            )
        }
        replacements = {
            "account_id": "changed-account",
            "initial_capital": Decimal("1"),
            "account_currency": "EUR",
            "venue_id": "other-venue",
            "product_scope": ("other-product",),
            "market_data": replace(
                config.market_data,
                quote_max_age_seconds=config.market_data.quote_max_age_seconds + 1,
            ),
            "execution": replace(
                config.execution,
                latency_ms=config.execution.latency_ms + 1,
            ),
            "risk": replace(config.risk, max_positions=config.risk.max_positions + 1),
            "mode": "live",
        }
        for field, replacement in replacements.items():
            with self.subTest(field=field):
                object.__setattr__(config, field, replacement)
                with self.assertRaisesRegex(ConfigurationError, "modified after construction"):
                    config.validate()
                object.__setattr__(config, field, originals[field])
                config.validate()

        # A manual __post_init__ call must not bless a changed configuration.
        object.__setattr__(config, "mode", "live")
        config.__post_init__()
        with self.assertRaisesRegex(ConfigurationError, "modified after construction"):
            config.validate()
        object.__setattr__(config, "mode", originals["mode"])
        config.validate()

    def test_paper_account_config_rejects_subclass_validation_and_factory_dispatch(self):
        class HostileAccountConfig(PaperAccountConfig):
            def validate(self):
                raise AssertionError("hostile account validator must never be trusted")

        config = PaperAccountConfig.from_mapping(valid_config())
        hostile = HostileAccountConfig(**{
            field: getattr(config, field)
            for field in (
                "account_id", "initial_capital", "account_currency", "venue_id",
                "product_scope", "market_data", "execution", "risk", "mode",
            )
        })
        with self.assertRaisesRegex(ConfigurationError, "exact PaperAccountConfig"):
            PaperAccountConfig.validate(hostile)
        self.assertFalse(hostile.configuration_valid)
        with self.assertRaisesRegex(ConfigurationError, "exact PaperAccountConfig"):
            HostileAccountConfig.from_mapping(valid_config())
        with self.assertRaisesRegex(ConfigurationError, "exact PaperAccountConfig"):
            HostileAccountConfig.load("unused.toml")


    def test_paper_account_config_rechecks_snapshot_after_nested_validation(self):
        config = PaperAccountConfig.from_mapping(valid_config())
        original_validate = ExecutionConfig.validate

        def mutate_account_after_nested_validation(execution, blockers):
            original_validate(execution, blockers)
            object.__setattr__(config, "mode", "live")

        try:
            ExecutionConfig.validate = staticmethod(mutate_account_after_nested_validation)
            with self.assertRaisesRegex(ConfigurationError, "modified during validation"):
                config.validate()
        finally:
            ExecutionConfig.validate = original_validate
            object.__setattr__(config, "mode", "paper")

        config.validate()


    def test_execution_and_risk_validators_reject_runtime_class_reassignment(self):
        class HostileExecutionConfig(ExecutionConfig):
            __slots__ = ()

            def validate(self, blockers):
                raise AssertionError("hostile execution validator must never execute")

        class HostileRiskPolicy(RiskPolicy):
            __slots__ = ()

            def validate(self, blockers):
                raise AssertionError("hostile risk validator must never execute")

        config = PaperAccountConfig.from_mapping(valid_config())
        execution = config.execution
        risk = config.risk
        try:
            object.__setattr__(execution, "__class__", HostileExecutionConfig)
            blockers = []
            ExecutionConfig.validate(execution, blockers)
            self.assertIn(
                "execution config must be an exact ExecutionConfig record", blockers
            )
            with self.assertRaisesRegex(ConfigurationError, "exact ExecutionConfig"):
                config.validate()
        finally:
            object.__setattr__(execution, "__class__", ExecutionConfig)

        try:
            object.__setattr__(risk, "__class__", HostileRiskPolicy)
            blockers = []
            RiskPolicy.validate(risk, blockers)
            self.assertIn("risk policy must be an exact RiskPolicy record", blockers)
            with self.assertRaisesRegex(ConfigurationError, "exact RiskPolicy"):
                config.validate()
        finally:
            object.__setattr__(risk, "__class__", RiskPolicy)

        config.validate()


    def test_execution_and_risk_validators_detect_mutation_during_validation(self):
        config = PaperAccountConfig.from_mapping(valid_config())
        execution = config.execution
        original_latency = execution.latency_ms
        original_positive_int = configuration_module._positive_int

        def mutate_execution(value, name, blockers, **kwargs):
            object.__setattr__(execution, "latency_ms", original_latency + 1)
            return original_positive_int(value, name, blockers, **kwargs)

        try:
            blockers = []
            with patch.object(
                configuration_module, "_positive_int", side_effect=mutate_execution
            ):
                ExecutionConfig.validate(execution, blockers)
            self.assertIn("execution config was modified during validation", blockers)
        finally:
            object.__setattr__(execution, "latency_ms", original_latency)
        config.validate()

        risk = config.risk
        original_max_positions = risk.max_positions

        def mutate_risk(value, name, blockers, **kwargs):
            object.__setattr__(risk, "max_positions", original_max_positions + 1)
            return original_positive_int(value, name, blockers, **kwargs)

        try:
            blockers = []
            with patch.object(
                configuration_module, "_positive_int", side_effect=mutate_risk
            ):
                RiskPolicy.validate(risk, blockers)
            self.assertIn("risk policy was modified during validation", blockers)
        finally:
            object.__setattr__(risk, "max_positions", original_max_positions)
        config.validate()

if __name__ == "__main__":
    unittest.main()
