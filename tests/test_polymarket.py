import json
import unittest
from datetime import datetime, timezone

from paper_factory.polymarket import (
    EventIdentity, GammaCheckpoint, GammaDiscoveryAdapter,
    GammaDiscoveryError, MarketIdentity,
)
from paper_factory.public_http import PublicResponseSizeLimitError


class FakeGammaClient:
    host = "gamma-api.polymarket.com"
    routes = {"events": "/events/keyset", "markets": "/markets/keyset"}

    def __init__(self, pages):
        self.pages = dict(pages)
        self.calls = []

    def get_json(self, route, params):
        self.calls.append((route, dict(params)))
        key = (route, params.get("version"), params.get("closed"), params.get("after_cursor"))
        if key not in self.pages:
            raise AssertionError(f"unexpected request: {key}")
        value = self.pages[key]
        if isinstance(value, Exception):
            raise value
        return value


def sample_market(market_id="m1", version="v1", tokens=None, outcomes=None):
    return {
        "id": market_id, "version": version, "slug": "event-market",
        "question": "Will it happen?", "conditionId": "0xcondition",
        "events": [{"id": "e1"}],
        "outcomes": outcomes if outcomes is not None else '["YES","NO"]',
        "clobTokenIds": tokens if tokens is not None else '["101","102"]',
        "active": True, "closed": False, "archived": False,
        "acceptingOrders": True, "enableOrderBook": True,
    }


class IdentityTests(unittest.TestCase):
    def test_event_preserves_market_mapping_and_raw_hash(self):
        item = EventIdentity.from_payload({
            "id": "e1", "slug": "event", "title": "Title",
            "markets": [
                {"id": "m1", "version": "v1"},
                {"id": "m2", "version": "v1"},
            ],
        }, requested_version="v1")
        self.assertEqual(item.market_ids, ("m1", "m2"))
        self.assertEqual(len(item.raw_sha256), 64)
        self.assertEqual(json.loads(item.raw_json)["id"], "e1")

    def test_event_rejects_embedded_markets_without_complete_typed_identity(self):
        invalid_markets = (
            {"id": "missing-version"},
            {"id": "null-version", "version": None},
            {"id": "wrong-version", "version": "v2"},
            {
                "id": "partial-outcomes", "version": "v1",
                "outcomes": {"YES": {"tokenId": "1"}},
            },
        )
        for market in invalid_markets:
            with self.subTest(market=market):
                with self.assertRaises(GammaDiscoveryError):
                    EventIdentity.from_payload(
                        {"id": "event", "markets": [market]},
                        requested_version="v1",
                    )

    def test_event_validates_embedded_v2_market_using_position_ids(self):
        market = {
            "id": "v2-market", "version": "v2",
            "outcomes": {
                "YES": {"positionId": "201", "tokenId": "101"},
                "NO": {"positionId": "202", "tokenId": "102"},
            },
        }
        event = EventIdentity.from_payload(
            {"id": "event", "markets": [market]},
            requested_version="v2",
        )
        self.assertEqual(event.market_ids, ("v2-market",))
        with self.assertRaises(GammaDiscoveryError):
            EventIdentity.from_payload(
                {"id": "event", "markets": [market]},
                requested_version="v1",
            )

        missing_selected_id = {
            "id": "missing-selected-v2-id", "version": "v2",
            "outcomes": {
                "YES": {"positionId": None, "tokenId": "201"},
                "NO": {"positionId": "202", "tokenId": "203"},
            },
        }
        with self.assertRaisesRegex(GammaDiscoveryError, "positionId"):
            EventIdentity.from_payload(
                {"id": "event", "markets": [missing_selected_id]},
                requested_version="v2",
            )

    def test_event_embedded_markets_still_require_object_entries_and_unique_ids(self):
        with self.assertRaisesRegex(GammaDiscoveryError, "entries must be objects"):
            EventIdentity.from_payload(
                {"id": "event", "markets": [{"id": "m1", "version": "v1"}, "m2"]},
                requested_version="v1",
            )
        with self.assertRaisesRegex(GammaDiscoveryError, "duplicate market IDs"):
            EventIdentity.from_payload(
                {"id": "event", "markets": [{"id": "m1", "version": "v1"}, {"id": "m1", "version": "v1"}]},
                requested_version="v1",
            )

    def test_multi_outcome_market_preserves_each_token(self):
        item = MarketIdentity.from_payload(
            sample_market(tokens='["1","2","3"]', outcomes='["A","B","C"]'),
            requested_version="v1",
        )
        self.assertEqual(
            tuple((x.outcome, x.token_id) for x in item.outcome_tokens),
            (("A", "1"), ("B", "2"), ("C", "3")),
        )
        self.assertTrue(item.token_mapping_complete)

    def test_v2_outcome_keyed_mapping_is_supported(self):
        item = MarketIdentity.from_payload({
            "id": "v2", "version": "v2",
            "outcomes": {"YES": {"positionId": "201", "tokenId": None}, "NO": {"positionId": "202", "tokenId": None}},
        }, requested_version="v2")
        self.assertEqual(tuple(x.identifier_value for x in item.outcome_tokens), ("201", "202"))
        self.assertEqual(tuple(x.identifier_kind for x in item.outcome_tokens), ("protocol_v2_position_id",) * 2)
        self.assertEqual(tuple(x.token_id for x in item.outcome_tokens), (None, None))

    def test_v2_market_shaped_position_ids_preserve_outcome_order(self):
        item = MarketIdentity.from_payload({
            "id": "v2-array", "version": "v2", "outcomes": '["YES","NO"]',
            "positionIds": ["pos-yes", "pos-no"], "clobTokenIds": None,
        }, requested_version="v2")
        self.assertEqual(tuple((x.outcome, x.identifier_kind, x.identifier_value)
                               for x in item.outcome_tokens),
                         (("YES", "protocol_v2_position_id", "pos-yes"),
                          ("NO", "protocol_v2_position_id", "pos-no")))

    def test_rejects_conflicting_v2_position_id_array_and_outcome_map(self):
        with self.assertRaisesRegex(GammaDiscoveryError, "conflicts"):
            MarketIdentity.from_payload({
                "id": "v2-conflict", "version": "v2",
                "outcomes": {"YES": {"positionId": "p1"}, "NO": {"positionId": "p2"}},
                "positionIds": ["p2", "p1"],
            }, requested_version="v2")

    def test_protocol_mismatch_rejects_v1_token_field_in_v2(self):
        with self.assertRaises(GammaDiscoveryError):
            MarketIdentity.from_payload({
                "id": "v2-bad", "version": "v2",
                "outcomes": {"YES": {"tokenId": "not-position"}},
            }, requested_version="v2")

    def test_missing_mapping_is_retained_as_non_complete(self):
        item = MarketIdentity.from_payload({"id": "m", "version": "v1"}, requested_version="v1")
        self.assertFalse(item.token_mapping_complete)

    def test_missing_or_null_market_version_fails_closed(self):
        for payload in ({"id": "missing-version"}, {"id": "null-version", "version": None}):
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(GammaDiscoveryError, "market.version"):
                    MarketIdentity.from_payload(payload, requested_version="v1")

    def test_named_event_outcomes_require_exact_yes_no_members(self):
        for outcomes in (
            {"YES": {"tokenId": "1"}},
            {"YES": {"tokenId": "1"}, "NO": {"tokenId": "2"}, "MAYBE": {"tokenId": "3"}},
            {"YES": {"tokenId": "1"}, "Y": {"tokenId": "2"}},
        ):
            with self.subTest(outcomes=outcomes):
                with self.assertRaisesRegex(GammaDiscoveryError, "exactly one YES and one NO"):
                    MarketIdentity.from_payload(
                        {"id": "bad-outcomes", "version": "v1", "outcomes": outcomes},
                        requested_version="v1",
                    )

    def test_named_event_outcomes_accept_case_insensitive_yes_no_labels(self):
        item = MarketIdentity.from_payload({
            "id": "case-insensitive-outcomes", "version": "v1",
            "outcomes": {"yes": {"tokenId": "101"}, "No": {"tokenId": "102"}},
        }, requested_version="v1")
        self.assertEqual(
            tuple((token.outcome, token.identifier_value) for token in item.outcome_tokens),
            (("yes", "101"), ("No", "102")),
        )

    def test_named_event_outcomes_reject_case_colliding_yes_labels(self):
        with self.assertRaisesRegex(GammaDiscoveryError, "exactly one YES and one NO"):
            MarketIdentity.from_payload({
                "id": "case-collision", "version": "v1",
                "outcomes": {
                    "YES": {"tokenId": "101"},
                    "yes": {"tokenId": "102"},
                    "NO": {"tokenId": "103"},
                },
            }, requested_version="v1")

    def test_malformed_mapping_lengths_duplicates_and_flags_fail_closed(self):
        with self.assertRaisesRegex(GammaDiscoveryError, "different lengths"):
            MarketIdentity.from_payload(
                sample_market(tokens='["1"]'), requested_version="v1"
            )
        with self.assertRaisesRegex(GammaDiscoveryError, "duplicate values"):
            MarketIdentity.from_payload(
                sample_market(tokens='["1","1"]'), requested_version="v1"
            )
        payload = sample_market()
        payload["closed"] = "false"
        with self.assertRaisesRegex(GammaDiscoveryError, "closed must be a boolean"):
            MarketIdentity.from_payload(payload, requested_version="v1")


class KeysetTests(unittest.TestCase):
    def adapter(self, pages, page_size=2, progress_callback=None):
        client = FakeGammaClient(pages)
        now = lambda: datetime(2026, 12, 23, tzinfo=timezone.utc)
        return client, GammaDiscoveryAdapter(
            client, page_size=page_size, clock=now, progress_callback=progress_callback,
        )

    def test_cursor_pagination_emits_provenance_and_completion(self):
        pages = {
            ("events", "v1", False, None): {
                "events": [{"id": "e1", "markets": [sample_market()]},
                           {"id": "e2", "markets": []}],
                "next_cursor": "next-1",
            },
            ("events", "v1", False, "next-1"): {
                "events": [{"id": "e3", "markets": []}], "next_cursor": None,
            },
        }
        client, adapter = self.adapter(pages)
        saved = []
        result = list(adapter.iter_keyset("events", "v1", closed=False, on_page=saved.append))
        self.assertEqual(client.calls[1][1]["after_cursor"], "next-1")
        self.assertEqual(result[-1].checkpoint.pages_completed, 2)
        self.assertTrue(result[-1].checkpoint.complete)
        self.assertFalse(result[-1].checkpoint.compact_storage)
        self.assertEqual(len(result[-1].checkpoint.page_hashes), 2)
        self.assertEqual(result[-1].checkpoint.pages_completed, 2)
        self.assertEqual(result[-1].receipt.unique_count, 1)
        self.assertEqual(saved, result)

    def test_compact_checkpoint_mode_requires_durable_page_callback(self):
        pages = {("events", "v1", False, None): {
            "events": [{"id": "e1", "markets": []}], "next_cursor": None,
        }}
        _, adapter = self.adapter(pages)
        with self.assertRaisesRegex(
            GammaDiscoveryError,
            "compact checkpoint storage requires a page persistence callback",
        ):
            next(adapter.iter_keyset(
                "events", "v1", closed=False, compact_checkpoint_storage=True,
            ))

        _, adapter = self.adapter(pages)
        saved = []
        result = list(adapter.iter_keyset(
            "events", "v1", closed=False, on_page=saved.append,
            compact_checkpoint_storage=True,
        ))
        self.assertTrue(result[0].checkpoint.compact_storage)
        self.assertEqual(result[0].checkpoint.page_hashes, ())
        self.assertEqual(saved, result)

    def test_checkpoint_round_trip_resumes_and_deduplicates(self):
        pages1 = {("markets", "v1", False, None): {
            "markets": [sample_market()], "next_cursor": "next-1",
        }}
        _, adapter1 = self.adapter(pages1)
        page1 = next(adapter1.iter_keyset("markets", "v1", closed=False))
        checkpoint = page1.checkpoint
        self.assertFalse(checkpoint.compact_storage)
        self.assertEqual(checkpoint.page_hashes, (page1.receipt.page_sha256,))
        pages2 = {("markets", "v1", False, "next-1"): {
            "markets": [sample_market(), sample_market("m2")], "next_cursor": None,
        }}
        client2, adapter2 = self.adapter(pages2)
        resumed = list(adapter2.iter_keyset(
            "markets", "v1", closed=False, checkpoint=checkpoint
        ))
        self.assertEqual([x.market_id for x in resumed[0].records], ["m2"])
        self.assertEqual(resumed[0].receipt.duplicate_count, 1)
        self.assertEqual(resumed[0].checkpoint.duplicate_records, 1)
        self.assertEqual(client2.calls[0][1]["after_cursor"], "next-1")

    def test_oversized_keyset_page_adapts_limit_and_preserves_cursor(self):
        class SizeLimitedClient:
            host = "gamma-api.polymarket.com"
            routes = {"events": "/events/keyset", "markets": "/markets/keyset"}

            def __init__(self):
                self.calls = []

            def get_json(self, route, params):
                self.calls.append(dict(params))
                if params["limit"] > 25:
                    raise PublicResponseSizeLimitError("decompressed response too large")
                if params.get("after_cursor") is None:
                    return {
                        "events": [{"id": "e1", "markets": []}],
                        "next_cursor": "cursor-1",
                    }
                return {
                    "events": [{"id": "e2", "markets": []}],
                    "next_cursor": None,
                }

        client = SizeLimitedClient()
        progress_events = []
        adapter = GammaDiscoveryAdapter(
            client, page_size=100, progress_callback=progress_events.append,
        )
        checkpoint_updates = []
        saved_pages = []
        pages = list(adapter.iter_keyset(
            "events", "v1", closed=False, on_checkpoint=checkpoint_updates.append,
            on_page=saved_pages.append,
        ))

        self.assertEqual([call["limit"] for call in client.calls], [100, 50, 25, 25])
        self.assertEqual(client.calls[3]["after_cursor"], "cursor-1")
        self.assertEqual([page.receipt.request_limit for page in pages], [25, 25])
        self.assertEqual(pages[0].receipt.request_attempts, (100, 50, 25))
        self.assertEqual(pages[0].receipt.size_limit_failures, 2)
        self.assertEqual(pages[1].receipt.request_attempts, (25,))
        self.assertEqual([page.checkpoint.page_size for page in pages], [100, 100])
        self.assertEqual(
            [item.effective_page_size for item in checkpoint_updates], [50, 25]
        )
        self.assertEqual(
            GammaCheckpoint.from_json(pages[-1].checkpoint.to_json()).effective_page_size,
            25,
        )
        self.assertEqual([page.checkpoint.pages_completed for page in pages], [1, 2])
        self.assertTrue(pages[-1].checkpoint.complete)
        page_events = [event for event in progress_events if event["event"] == "page_processed"]
        self.assertEqual(len(page_events), 2)
        self.assertEqual(page_events[0]["request_attempts"], [100, 50, 25])
        self.assertEqual(page_events[0]["size_limit_failures"], 2)
        self.assertTrue(page_events[0]["page_callback_completed"])
        self.assertEqual(len(saved_pages), 2)
        self.assertEqual(page_events[0]["response_items"], 1)
        self.assertEqual(page_events[0]["cumulative_unique_records"], 1)
        self.assertEqual(
            [event["event"] for event in progress_events if event["event"].startswith("partition_")],
            ["partition_start", "partition_complete"],
        )

    def test_legacy_checkpoints_default_effective_limit_to_scan_page_size(self):
        current = GammaCheckpoint("events", "v1", False, 100)
        payload = json.loads(current.to_json())
        payload.pop("effective_page_size")
        payload["schema_version"] = 2
        restored_v2 = GammaCheckpoint.from_json(json.dumps(payload))
        self.assertEqual(restored_v2.effective_page_size, 100)

        payload.pop("rejected_records")
        payload["schema_version"] = 1
        restored_v1 = GammaCheckpoint.from_json(json.dumps(payload))
        self.assertEqual(restored_v1.effective_page_size, 100)

    def test_request_error_includes_safe_cause_diagnostic(self):
        class FailingClient:
            host = "gamma-api.polymarket.com"
            routes = {"events": "/events/keyset", "markets": "/markets/keyset"}

            def get_json(self, route, params):
                raise RuntimeError("HTTP Error 403: Forbidden")

        adapter = GammaDiscoveryAdapter(FailingClient(), page_size=2)
        with self.assertRaisesRegex(
            GammaDiscoveryError,
            r"Gamma events keyset request failed: RuntimeError: HTTP Error 403: Forbidden",
        ) as caught:
            next(adapter.iter_keyset("events", "v1", closed=False))
        self.assertIsInstance(caught.exception.__cause__, RuntimeError)

    def test_repeated_cursor_and_conflicting_duplicate_are_rejected(self):
        pages = {
            ("events", "v2", True, None): {
                "events": [{"id": "e1"}], "next_cursor": "cursor",
            },
            ("events", "v2", True, "cursor"): {
                "events": [{"id": "e2"}], "next_cursor": "cursor",
            },
        }
        _, adapter = self.adapter(pages)
        it = adapter.iter_keyset("events", "v2", closed=True)
        next(it)
        with self.assertRaisesRegex(GammaDiscoveryError, "cursor repeated"):
            next(it)

        changed = {
            ("events", "v1", False, None): {
                "events": [{"id": "e1", "title": "old"}], "next_cursor": "c1",
            },
            ("events", "v1", False, "c1"): {
                "events": [{"id": "e1", "title": "new"}], "next_cursor": None,
            },
        }
        _, adapter = self.adapter(changed)
        it = adapter.iter_keyset("events", "v1", closed=False)
        next(it)
        conflict_page = next(it)
        self.assertEqual(len(conflict_page.records), 0)
        self.assertEqual(len(conflict_page.rejected_records), 1)
        self.assertIn("conflicting raw payload", conflict_page.rejected_records[0].reason)
        self.assertEqual(conflict_page.checkpoint.rejected_records, 1)

    def test_malformed_items_are_retained_and_make_checkpoint_data_incomplete(self):
        pages = {("events", "v1", False, None): {
            "events": [
                {"id": "valid-event", "markets": []},
                {"id": "", "markets": []},
                None,
            ],
            "next_cursor": None,
        }}
        progress_events = []
        _, adapter = self.adapter(pages, progress_callback=progress_events.append)
        pages_scanned = list(adapter.iter_keyset("events", "v1", closed=False))
        page = pages_scanned[0]
        page_processed = next(event for event in progress_events if event["event"] == "page_processed")
        partition_complete = next(event for event in progress_events if event["event"] == "partition_complete")
        for event in (page_processed, partition_complete):
            self.assertTrue(event["checkpoint_complete"])
            self.assertFalse(event["complete"])
            self.assertTrue(event["complete_with_rejections"])
        self.assertEqual(len(page.records), 1)
        self.assertEqual(len(page.rejected_records), 2)
        self.assertEqual(page.receipt.item_count, 3)
        self.assertEqual(page.receipt.unique_count, 1)
        self.assertEqual(page.receipt.rejected_count, 2)
        self.assertEqual(page.checkpoint.rejected_records, 2)
        self.assertTrue(page.checkpoint.complete)
        self.assertEqual(page.rejected_records[0].item_index, 1)
        self.assertIn("event.id", page.rejected_records[0].reason)
        self.assertEqual(json.loads(page.rejected_records[0].raw_json)["id"], "")
        restored = GammaCheckpoint.from_json(page.checkpoint.to_json())
        self.assertEqual(restored.rejected_records, 2)

    def test_skipped_terminal_checkpoint_distinguishes_rejections_from_completion(self):
        for rejected, expected_complete, expected_with_rejections in (
            (0, True, False),
            (2, False, True),
        ):
            with self.subTest(rejected=rejected):
                events = []
                _, adapter = self.adapter({}, progress_callback=events.append)
                checkpoint = GammaCheckpoint(
                    collection="events",
                    protocol_version="v1",
                    closed=False,
                    page_size=2,
                    pages_completed=1,
                    page_hashes=("a" * 64,),
                    complete=True,
                    rejected_records=rejected,
                    effective_page_size=2,
                )
                self.assertEqual(
                    list(adapter.iter_keyset(
                        "events", "v1", closed=False, checkpoint=checkpoint
                    )),
                    [],
                )
                self.assertEqual(len(events), 1)
                event = events[0]
                self.assertEqual(event["event"], "partition_skipped_complete")
                self.assertTrue(event["checkpoint_complete"])
                self.assertEqual(event["complete"], expected_complete)
                self.assertEqual(
                    event["complete_with_rejections"], expected_with_rejections
                )
                self.assertEqual(event["rejected"], rejected)

    def test_host_route_checkpoint_filter_and_bad_cursor_are_rejected(self):
        client = FakeGammaClient({})
        client.host = "gamma.invalid"
        with self.assertRaisesRegex(ValueError, "gamma-api.polymarket.com"):
            GammaDiscoveryAdapter(client)
        client.host = "gamma-api.polymarket.com"
        client.routes = {"events": "/events"}
        with self.assertRaisesRegex(ValueError, "Gamma route events must be explicitly allowlisted"):
            GammaDiscoveryAdapter(client)

        _, adapter = self.adapter({})
        checkpoint = GammaCheckpoint("events", "v1", False, 2)
        with self.assertRaisesRegex(GammaDiscoveryError, "does not match"):
            list(adapter.iter_keyset("events", "v2", closed=False, checkpoint=checkpoint))

        _, bad = self.adapter({("events", "v1", False, None): {
            "events": [], "next_cursor": "",
        }})
        with self.assertRaisesRegex(GammaDiscoveryError, "next_cursor"):
            next(bad.iter_keyset("events", "v1", closed=False))


if __name__ == "__main__":
    unittest.main()
