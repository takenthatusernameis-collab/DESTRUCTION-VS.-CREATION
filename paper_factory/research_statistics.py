"""Multiple-testing corrections and descriptive OOS robustness diagnostics.

All inputs are caller-supplied research outputs. This module does not infer
p-values from returns, manufacture missing trials, or make promotion decisions.
Unreported members of a declared hypothesis family are conservatively treated
as p=1 for multiplicity adjustments. Benjamini-Yekutieli is available when
arbitrary dependence between hypotheses cannot be ruled out.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Context, Decimal, ROUND_CEILING, ROUND_HALF_EVEN, localcontext
from fractions import Fraction
from typing import Iterable, Mapping


class ResearchStatisticsError(ValueError):
    """Raised when statistical evidence is malformed or incomplete."""


# Bound exact arithmetic before Fraction or Decimal context construction.
# 100,000 coefficient/scale digits is far beyond practical research precision,
# while preventing untrusted exponents from allocating enormous integers or contexts.
MAX_EXACT_DECIMAL_SCALE = 100_000
# Bound aggregate caller input before allocating exact Fractions or OOS arrays.
MAX_STATISTICAL_OBSERVATIONS = 100_000
MAX_TOTAL_EXACT_DECIMAL_DIGITS = 1_000_000
MAX_HYPOTHESIS_ID_LENGTH = 4_096
MAX_TOTAL_HYPOTHESIS_ID_CHARS = 1_000_000
# Bound exact harmonic-factor construction for Benjamini-Yekutieli.
MAX_BENJAMINI_YEKUTIELI_FAMILY_SIZE = 10_000
# Match Python's default integer-to-decimal digit limit explicitly. Do not rely
# on the process-wide sys.set_int_max_str_digits setting for this resource gate.
MAX_FAMILY_SIZE_DECIMAL_DIGITS = 4_300
MAX_FAMILY_SIZE = 10 ** MAX_FAMILY_SIZE_DECIMAL_DIGITS - 1


def _integer_decimal_digits(value: int) -> int:
    """Return an exact base-10 digit count without integer string conversion."""
    if value == 0:
        return 1
    # 0.30103 is a close rational approximation to log10(2). Correct the
    # estimate with exact powers-of-ten comparisons; the loop is bounded by
    # the explicit family-size digit cap enforced by the caller.
    digits = ((value.bit_length() - 1) * 30_103) // 100_000 + 1
    power = 10 ** (digits - 1)
    while value < power:
        digits -= 1
        power //= 10
    while value >= power * 10:
        power *= 10
        digits += 1
    return digits


def _trusted_slot_value(owner: type, instance: object, name: str):
    """Read a dataclass slot through its defining class, bypassing mutable dispatch.

    A frozen/slotted dataclass can still have its runtime class reassigned with
    object.__setattr__. The trusted base descriptor bypasses a hostile
    __getattribute__; if the instance's class changed to an incompatible layout,
    the descriptor rejects the read before executing replacement code.
    """
    try:
        return owner.__dict__[name].__get__(instance, owner)
    except TypeError:
        raise ResearchStatisticsError(
            f"{owner.__name__} identity changed during validation"
        ) from None


def _guarded_iter(
    values: Iterable[object], name: str, error_type: type[ValueError]
):
    """Normalize hostile iterator construction and advancement failures."""
    try:
        iterator = iter(values)
    except Exception:
        raise error_type(f"{name} must be iterable") from None
    while True:
        try:
            item = next(iterator)
        except StopIteration:
            return
        except Exception:
            raise error_type(f"{name} iteration failed") from None
        yield item


def _decimal_resource_cost(value: Decimal) -> int:
    parts = value.as_tuple()
    return len(parts.digits) + abs(parts.exponent)


def _decimal(
    value: object,
    name: str,
    *,
    max_scale: int | None = None,
    error_type: type[ValueError] | None = None,
) -> Decimal:
    scale_limit = MAX_EXACT_DECIMAL_SCALE if max_scale is None else max_scale
    validation_error = ResearchStatisticsError if error_type is None else error_type
    if type(value) is not Decimal or not value.is_finite():
        raise validation_error(f"{name} must be an exact finite Decimal")
    parts = value.as_tuple()
    if (
        len(parts.digits) > scale_limit
        or abs(parts.exponent) > scale_limit
        or abs(value.adjusted()) > scale_limit
    ):
        raise validation_error(
            f"{name} exceeds supported exact-decimal scale"
        )
    return value


@dataclass(frozen=True, slots=True)
class AdjustedPValue:
    hypothesis_id: str
    raw_p_value: Decimal
    adjusted_p_value: Decimal
    reject_null: bool


@dataclass(frozen=True, slots=True)
class MultipleTestingResult:
    method: str
    family_size: int
    alpha: Decimal
    tested_count: int
    unreported_count: int
    results: tuple[AdjustedPValue, ...]

    def _validated_copy(self) -> "MultipleTestingResult":
        """Recompute the correction before serializing mutable frozen evidence.

        Frozen dataclasses are shallow and can be altered with object.__setattr__.
        The raw p-values are retained, so the declared family correction and every
        reject/null decision can be independently recomputed at this boundary.
        """
        if type(self) is not MultipleTestingResult:
            raise ResearchStatisticsError(
                "multiple-testing result must be an exact MultipleTestingResult"
            )

        # Pin every field read to the original slot descriptors. A class can be
        # reassigned concurrently after the exact-type check; ordinary self.x
        # access would then dispatch through the hostile replacement class.
        method = _trusted_slot_value(MultipleTestingResult, self, "method")
        family_size = _trusted_slot_value(MultipleTestingResult, self, "family_size")
        alpha_value = _trusted_slot_value(MultipleTestingResult, self, "alpha")
        tested_count = _trusted_slot_value(MultipleTestingResult, self, "tested_count")
        unreported_count = _trusted_slot_value(
            MultipleTestingResult, self, "unreported_count"
        )
        results = _trusted_slot_value(MultipleTestingResult, self, "results")

        methods = {
            "bonferroni", "holm", "benjamini-hochberg", "benjamini-yekutieli"
        }
        if type(method) is not str or method not in methods:
            raise ResearchStatisticsError("multiple-testing result method is invalid")
        if type(family_size) is not int or family_size < 1:
            raise ResearchStatisticsError("multiple-testing result family_size is invalid")
        alpha = _decimal(alpha_value, "multiple-testing result alpha")
        if not Decimal(0) < alpha < Decimal(1):
            raise ResearchStatisticsError("multiple-testing result alpha is invalid")
        if type(tested_count) is not int or tested_count < 1:
            raise ResearchStatisticsError("multiple-testing result tested_count is invalid")
        if type(unreported_count) is not int or unreported_count < 0:
            raise ResearchStatisticsError("multiple-testing result unreported_count is invalid")
        if (
            type(results) is not tuple
            or len(results) > MAX_STATISTICAL_OBSERVATIONS
            or len(results) != tested_count
            or family_size < tested_count
            or unreported_count != family_size - tested_count
        ):
            raise ResearchStatisticsError(
                "multiple-testing result counts or result container are inconsistent"
            )

        raw_rows: list[tuple[str, Decimal]] = []
        observed_rows: list[tuple[str, Decimal, bool]] = []
        seen: set[str] = set()
        total_hypothesis_id_chars = 0
        for row in results:
            if type(row) is not AdjustedPValue:
                raise ResearchStatisticsError(
                    "multiple-testing result rows must be exact AdjustedPValue values"
                )
            # Row dataclasses are shallow-frozen too; pin their slot reads.
            hypothesis_id = _trusted_slot_value(AdjustedPValue, row, "hypothesis_id")
            raw_value = _trusted_slot_value(AdjustedPValue, row, "raw_p_value")
            adjusted_value = _trusted_slot_value(
                AdjustedPValue, row, "adjusted_p_value"
            )
            reject_null = _trusted_slot_value(AdjustedPValue, row, "reject_null")
            if (
                type(hypothesis_id) is not str
                or not hypothesis_id
                or hypothesis_id.isspace()
                or len(hypothesis_id) > MAX_HYPOTHESIS_ID_LENGTH
            ):
                raise ResearchStatisticsError(
                    "multiple-testing result hypothesis IDs are invalid"
                )
            total_hypothesis_id_chars += len(hypothesis_id)
            if total_hypothesis_id_chars > MAX_TOTAL_HYPOTHESIS_ID_CHARS:
                raise ResearchStatisticsError(
                    "multiple-testing result exceeds supported hypothesis ID character budget"
                )
            if hypothesis_id in seen:
                raise ResearchStatisticsError(
                    "multiple-testing result hypothesis IDs are not unique"
                )
            seen.add(hypothesis_id)
            raw = _decimal(raw_value, "multiple-testing result raw p-value")
            adjusted = _decimal(
                adjusted_value, "multiple-testing result adjusted p-value"
            )
            if (
                not Decimal(0) <= raw <= Decimal(1)
                or not Decimal(0) <= adjusted <= Decimal(1)
                or type(reject_null) is not bool
            ):
                raise ResearchStatisticsError(
                    "multiple-testing result row values are invalid"
                )
            raw_rows.append((hypothesis_id, raw))
            observed_rows.append((hypothesis_id, adjusted, reject_null))

        expected = adjust_p_values(
            raw_rows,
            method=method,
            family_size=family_size,
            alpha=alpha,
        )
        expected_by_id = {row.hypothesis_id: row for row in expected.results}
        for hypothesis_id, adjusted, reject_null in observed_rows:
            canonical = expected_by_id[hypothesis_id]
            if (
                adjusted != canonical.adjusted_p_value
                or reject_null is not canonical.reject_null
            ):
                raise ResearchStatisticsError(
                    "multiple-testing result does not match its declared correction"
                )
        if tuple(row[0] for row in observed_rows) != tuple(sorted(seen)):
            raise ResearchStatisticsError(
                "multiple-testing result rows are not in canonical ID order"
            )
        return expected

    def as_dict(self) -> dict:
        result = MultipleTestingResult._validated_copy(self)
        return {
            "method": result.method,
            "family_size": result.family_size,
            "alpha": str(result.alpha),
            "tested_count": result.tested_count,
            "unreported_count": result.unreported_count,
            "unreported_trials_assumed_p_value": "1",
            "results": [
                {
                    "hypothesis_id": row.hypothesis_id,
                    "raw_p_value": str(row.raw_p_value),
                    "adjusted_p_value": str(row.adjusted_p_value),
                    "reject_null": row.reject_null,
                }
                for row in result.results
            ],
            "interpretation": (
                "Adjustment applies to the declared family size. Unreported trials "
                "are conservatively assigned p=1. Benjamini-Hochberg requires "
                "independence or suitable positive dependence; Benjamini-Yekutieli "
                "controls FDR under arbitrary dependence. No adjustment repairs "
                "selection bias, invalid p-values, or data leakage."
            ),
        }


def adjust_p_values(
    p_values: Mapping[str, Decimal] | Iterable[tuple[str, Decimal]],
    *,
    method: str,
    family_size: int | None = None,
    alpha: Decimal = Decimal("0.05"),
) -> MultipleTestingResult:
    """Adjust a frozen family using Bonferroni, Holm, BH, or BY.

    family_size must include every hypothesis tried, including failed or
    unreported trials. Missing members are conservatively represented as p=1.
    Benjamini-Yekutieli (BY) controls FDR under arbitrary dependence and has a
    bounded exact harmonic-factor family size.
    """
    # Pin every resource ceiling and the domain exception before invoking any
    # caller-controlled iterator, mapping lookup, or nested pair iterator.
    # An input callback must not be able to widen the budget mid-validation.
    error_type = ResearchStatisticsError
    max_observations = MAX_STATISTICAL_OBSERVATIONS
    max_total_decimal_digits = MAX_TOTAL_EXACT_DECIMAL_DIGITS
    max_hypothesis_id_length = MAX_HYPOTHESIS_ID_LENGTH
    max_total_hypothesis_id_chars = MAX_TOTAL_HYPOTHESIS_ID_CHARS
    max_exact_decimal_scale = MAX_EXACT_DECIMAL_SCALE
    max_family_size = MAX_FAMILY_SIZE
    max_by_family_size = MAX_BENJAMINI_YEKUTIELI_FAMILY_SIZE

    mapping_input = isinstance(p_values, Mapping)
    # Stream mapping keys rather than calling an overridable .items(), which
    # may eagerly materialize an unbounded collection. Perform each lookup in
    # the consumer loop so lookup errors are not mistaken for iterator errors
    # by the outer guarded-iteration boundary.
    pairs = p_values
    if type(method) is not str or method not in {"bonferroni", "holm", "benjamini-hochberg", "benjamini-yekutieli"}:
        raise error_type("method must be bonferroni, holm, benjamini-hochberg, or benjamini-yekutieli")
    alpha = _decimal(
        alpha, "alpha", max_scale=max_exact_decimal_scale, error_type=error_type
    )
    if not Decimal(0) < alpha < Decimal(1):
        raise error_type("alpha must be strictly between 0 and 1")
    seen: set[str] = set()
    rows: list[tuple[str, Decimal]] = []
    total_decimal_cost = _decimal_resource_cost(alpha)
    total_hypothesis_id_chars = 0
    for pair in _guarded_iter(
        pairs, "p-value mapping keys" if mapping_input else "p-value input",
        error_type,
    ):
        if mapping_input:
            hypothesis_id = pair
            try:
                raw_value = p_values[hypothesis_id]
            except Exception:
                raise error_type(
                    "p-value mapping lookup failed"
                ) from None
            pair = (hypothesis_id, raw_value)
        if len(rows) >= max_observations:
            raise error_type(
                "multiple-testing input exceeds supported observation budget"
            )
        pair_error = "each p-value entry must be an ID/value pair"
        sentinel = object()
        try:
            pair_iterator = iter(pair)
            hypothesis_id = next(pair_iterator)
            raw = next(pair_iterator)
            extra = next(pair_iterator, sentinel)
        except Exception:
            raise error_type(pair_error) from None
        if extra is not sentinel:
            raise error_type(pair_error)
        if type(hypothesis_id) is not str:
            raise error_type("hypothesis IDs must be non-empty strings")
        if len(hypothesis_id) > max_hypothesis_id_length:
            raise error_type("hypothesis ID exceeds supported length budget")
        total_hypothesis_id_chars += len(hypothesis_id)
        if total_hypothesis_id_chars > max_total_hypothesis_id_chars:
            raise error_type(
                "multiple-testing input exceeds supported hypothesis ID character budget"
            )
        if not hypothesis_id or hypothesis_id.isspace():
            raise error_type("hypothesis IDs must be non-empty strings")
        if hypothesis_id in seen:
            raise error_type("hypothesis IDs must be unique")
        seen.add(hypothesis_id)
        p = _decimal(
            raw, f"p-value for {hypothesis_id}",
            max_scale=max_exact_decimal_scale, error_type=error_type,
        )
        if not Decimal(0) <= p <= Decimal(1):
            raise error_type("p-values must be within [0, 1]")
        total_decimal_cost += _decimal_resource_cost(p)
        if total_decimal_cost > max_total_decimal_digits:
            raise error_type(
                "multiple-testing input exceeds supported aggregate decimal budget"
            )
        rows.append((hypothesis_id, p))
    if not rows:
        raise error_type("at least one p-value is required")
    rows.sort(key=lambda item: (item[1], item[0]))
    n = len(rows)
    m = n if family_size is None else family_size
    if type(m) is not int or m < n:
        raise error_type("family_size must be an integer >= supplied p-value count")
    # Bound the integer before decimal conversion. The interpreter's global
    # conversion limit can be disabled by unrelated code; without this explicit
    # cap, an attacker-controlled family_size can trigger a huge temporary string
    # and exact-arithmetic expansion before the precision check below.
    if m > max_family_size:
        raise error_type(
            "family_size exceeds supported exact-arithmetic scale"
        ) from None
    family_size_digits = _integer_decimal_digits(m)

    # Keep correction arithmetic rational until the final display conversion.
    # Decimal's process-wide default precision (28) can otherwise round a value
    # just above alpha down to alpha and create a false-positive rejection.
    adjusted: dict[str, Fraction] = {}
    if method == "bonferroni":
        for key, p in rows:
            adjusted[key] = min(Fraction(1), Fraction(p) * m)
    elif method == "holm":
        running = Fraction(0)
        for index, (key, p) in enumerate(rows):
            candidate = min(Fraction(1), Fraction(p) * (m - index))
            running = max(running, candidate)
            adjusted[key] = running
    elif method == "benjamini-hochberg":
        running = Fraction(1)
        for index in range(n - 1, -1, -1):
            key, p = rows[index]
            rank = index + 1
            candidate = min(Fraction(1), Fraction(p) * m / rank)
            running = min(running, candidate)
            adjusted[key] = running
    else:
        if m > max_by_family_size:
            raise error_type(
                "Benjamini-Yekutieli family_size exceeds the exact harmonic-factor budget"
            )
        harmonic_factor = sum(
            (Fraction(1, divisor) for divisor in range(1, m + 1)),
            Fraction(0),
        )
        running = Fraction(1)
        for index in range(n - 1, -1, -1):
            key, p = rows[index]
            rank = index + 1
            candidate = min(
                Fraction(1), Fraction(p) * m * harmonic_factor / rank
            )
            running = min(running, candidate)
            adjusted[key] = running

    # Decimal output is rounded upward for conservative display. The reject
    # decision below uses the exact rational value, not this rounded display.
    precision = max(
        50,
        max(len(p.as_tuple().digits) for _, p in rows)
        + family_size_digits + len(alpha.as_tuple().digits) + 32,
    )
    if precision > max_exact_decimal_scale:
        raise error_type(
            "multiple-testing correction exceeds supported precision budget"
        )

    def display_upper_bound(value: Fraction) -> Decimal:
        with localcontext() as context:
            context.prec = precision
            context.rounding = ROUND_CEILING
            return Decimal(value.numerator) / Decimal(value.denominator)

    alpha_exact = Fraction(alpha)
    output = tuple(
        AdjustedPValue(
            key, p, display_upper_bound(adjusted[key]), adjusted[key] <= alpha_exact
        )
        for key, p in sorted(rows, key=lambda item: item[0])
    )
    return MultipleTestingResult(
        method=method, family_size=m, alpha=alpha, tested_count=n,
        unreported_count=m - n, results=output,
    )


@dataclass(frozen=True, slots=True)
class OOSRobustnessSummary:
    fold_count: int
    positive_fold_count: int
    positive_fold_fraction: Decimal
    mean_fold_return: Decimal
    median_fold_return: Decimal
    worst_fold_return: Decimal
    best_fold_return: Decimal
    compounded_return: Decimal
    leave_one_fold_out_min_compounded_return: Decimal | None
    leave_one_fold_out_max_compounded_return: Decimal | None
    # Retain immutable source observations so serialized diagnostics can be
    # recomputed rather than trusting shallow-frozen, caller-mutable summaries.
    _fold_returns: tuple[Decimal, ...] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def _validated_copy(self) -> "OOSRobustnessSummary":
        if type(self) is not OOSRobustnessSummary:
            raise ResearchStatisticsError(
                "OOS robustness result must be an exact OOSRobustnessSummary"
            )

        # Snapshot all values through the trusted slot descriptors before
        # invoking Decimal validation or recomputation. Those operations may
        # yield control to other threads; no subsequent read may dispatch via
        # a runtime class that was reassigned after this entry guard.
        fold_returns = _trusted_slot_value(
            OOSRobustnessSummary, self, "_fold_returns"
        )
        fold_count = _trusted_slot_value(OOSRobustnessSummary, self, "fold_count")
        positive_fold_count = _trusted_slot_value(
            OOSRobustnessSummary, self, "positive_fold_count"
        )
        positive_fold_fraction = _trusted_slot_value(
            OOSRobustnessSummary, self, "positive_fold_fraction"
        )
        mean_fold_return = _trusted_slot_value(
            OOSRobustnessSummary, self, "mean_fold_return"
        )
        median_fold_return = _trusted_slot_value(
            OOSRobustnessSummary, self, "median_fold_return"
        )
        worst_fold_return = _trusted_slot_value(
            OOSRobustnessSummary, self, "worst_fold_return"
        )
        best_fold_return = _trusted_slot_value(
            OOSRobustnessSummary, self, "best_fold_return"
        )
        compounded_return = _trusted_slot_value(
            OOSRobustnessSummary, self, "compounded_return"
        )
        leave_one_fold_out_min = _trusted_slot_value(
            OOSRobustnessSummary, self, "leave_one_fold_out_min_compounded_return"
        )
        leave_one_fold_out_max = _trusted_slot_value(
            OOSRobustnessSummary, self, "leave_one_fold_out_max_compounded_return"
        )

        if type(fold_returns) is not tuple:
            raise ResearchStatisticsError(
                "OOS robustness source fold returns are unavailable or malformed"
            )
        if type(fold_count) is not int or type(positive_fold_count) is not int:
            raise ResearchStatisticsError("OOS robustness fold counts are invalid")
        decimal_values = {
            "positive_fold_fraction": positive_fold_fraction,
            "mean_fold_return": mean_fold_return,
            "median_fold_return": median_fold_return,
            "worst_fold_return": worst_fold_return,
            "best_fold_return": best_fold_return,
            "compounded_return": compounded_return,
        }
        for name, value in decimal_values.items():
            _decimal(value, f"OOS robustness {name}")
        for name, value in (
            ("leave_one_fold_out_min_compounded_return", leave_one_fold_out_min),
            ("leave_one_fold_out_max_compounded_return", leave_one_fold_out_max),
        ):
            if value is not None:
                _decimal(value, f"OOS robustness {name}")
        expected = summarize_oos_robustness(fold_returns)
        observed = {
            "fold_count": fold_count,
            "positive_fold_count": positive_fold_count,
            **decimal_values,
            "leave_one_fold_out_min_compounded_return": leave_one_fold_out_min,
            "leave_one_fold_out_max_compounded_return": leave_one_fold_out_max,
        }
        for name, value in observed.items():
            if value != getattr(expected, name):
                raise ResearchStatisticsError(
                    f"OOS robustness {name} does not match retained fold returns"
                )
        return expected

    def as_dict(self) -> dict:
        result = OOSRobustnessSummary._validated_copy(self)
        return {
            "fold_count": result.fold_count,
            "positive_fold_count": result.positive_fold_count,
            "positive_fold_fraction": str(result.positive_fold_fraction),
            "mean_fold_return": str(result.mean_fold_return),
            "median_fold_return": str(result.median_fold_return),
            "worst_fold_return": str(result.worst_fold_return),
            "best_fold_return": str(result.best_fold_return),
            "compounded_return": str(result.compounded_return),
            "leave_one_fold_out_min_compounded_return": (
                None if result.leave_one_fold_out_min_compounded_return is None
                else str(result.leave_one_fold_out_min_compounded_return)
            ),
            "leave_one_fold_out_max_compounded_return": (
                None if result.leave_one_fold_out_max_compounded_return is None
                else str(result.leave_one_fold_out_max_compounded_return)
            ),
            "interpretation": (
                "Descriptive fold-stability diagnostics only. Folds may be dependent; "
                "these statistics are not confidence intervals, significance tests, "
                "or a promotion verdict."
            ),
        }


def summarize_oos_robustness(fold_returns: Iterable[Decimal]) -> OOSRobustnessSummary:
    """Summarize already-computed, chronological OOS fold net returns."""
    # Capture validation policy before invoking caller-controlled iteration.
    error_type = ResearchStatisticsError
    max_observations = MAX_STATISTICAL_OBSERVATIONS
    max_total_decimal_digits = MAX_TOTAL_EXACT_DECIMAL_DIGITS
    max_exact_decimal_scale = MAX_EXACT_DECIMAL_SCALE

    values_list: list[Decimal] = []
    total_decimal_cost = 0
    for raw_value in _guarded_iter(fold_returns, "OOS fold input", error_type):
        if len(values_list) >= max_observations:
            raise error_type(
                "OOS fold input exceeds supported observation budget"
            )
        value = _decimal(
            raw_value, "fold return",
            max_scale=max_exact_decimal_scale, error_type=error_type,
        )
        total_decimal_cost += _decimal_resource_cost(value)
        if total_decimal_cost > max_total_decimal_digits:
            raise error_type(
                "OOS fold input exceeds supported aggregate decimal budget"
            )
        values_list.append(value)
    values = tuple(values_list)
    if not values:
        raise error_type("at least one OOS fold return is required")
    if any(value < Decimal(-1) for value in values):
        raise error_type("a fold return cannot be below -100%")
    ordered = sorted(values)
    count = len(values)
    # Keep every derived diagnostic independent of the process-wide Decimal
    # context. Bound precision using each input's full decimal magnitude and
    # scale, not just coefficient length (for example, 1E+100 needs 101
    # significant places when added to one). This also preserves finite
    # products and sums; non-terminating divisions use a fixed rounding rule.
    nonzero = [value for value in values if value]
    # The compounded factor is (1 + return), whose exact coefficient may
    # gain a carry digit. Bound products from those factor widths, not from
    # the narrower input-return widths.
    factor_widths = [
        1 if value == 0 or value == Decimal(-1) else
        max(0, value.adjusted()) - min(0, value.as_tuple().exponent) + 2
        for value in values
    ]
    product_precision = sum(factor_widths) + 2
    sum_precision = (
        max([0, *(value.adjusted() for value in nonzero)])
        - min([0, *(value.as_tuple().exponent for value in nonzero)])
        + len(str(count)) + 2
    )
    precision = max(50, product_precision, sum_precision) + 32
    if precision > max_exact_decimal_scale:
        raise error_type(
            "OOS robustness diagnostics exceed supported precision budget"
        )
    with localcontext(Context(prec=precision, rounding=ROUND_HALF_EVEN)):
        middle = count // 2
        median = ordered[middle] if count % 2 else (
            ordered[middle - 1] + ordered[middle]
        ) / Decimal(2)
        factors = [Decimal(1) + value for value in values]
        prefix = [Decimal(1)]
        for factor in factors:
            prefix.append(prefix[-1] * factor)
        suffix = [Decimal(1)] * (count + 1)
        for index in range(count - 1, -1, -1):
            suffix[index] = factors[index] * suffix[index + 1]
        compounded_return = prefix[-1] - Decimal(1)
        loo = [
            prefix[index] * suffix[index + 1] - Decimal(1)
            for index in range(count)
        ] if count >= 2 else []
        positive = sum(value > 0 for value in values)
        total_return = sum(values, Decimal(0))
        # Preserve the established 50-digit HALF_EVEN contract for repeating
        # divisions, while allowing terminating divisions (notably halves)
        # to retain the expanded precision needed by extreme exponent spans.
        denominator = count
        while denominator % 2 == 0:
            denominator //= 2
        while denominator % 5 == 0:
            denominator //= 5
        division_precision = precision if denominator == 1 else 50
        with localcontext() as division_context:
            division_context.prec = division_precision
            division_context.rounding = ROUND_HALF_EVEN
            positive_fraction = Decimal(positive) / Decimal(count)
            mean = total_return / Decimal(count)
        loo_min = min(loo) if loo else None
        loo_max = max(loo) if loo else None
    summary = OOSRobustnessSummary(
        fold_count=count,
        positive_fold_count=positive,
        positive_fold_fraction=positive_fraction,
        mean_fold_return=mean,
        median_fold_return=median,
        worst_fold_return=min(values),
        best_fold_return=max(values),
        compounded_return=compounded_return,
        leave_one_fold_out_min_compounded_return=loo_min,
        leave_one_fold_out_max_compounded_return=loo_max,
    )
    object.__setattr__(summary, "_fold_returns", values)
    return summary
