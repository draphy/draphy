#!/usr/bin/env python3
"""Tests for the sponsor section renderer."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import re
import sys
import tempfile
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import update_sponsors as sponsors  # noqa: E402

FAKE_TOKEN = "ghp_" + "x" * 36


def sponsorship(
    sponsor_id: str,
    login: str,
    created_at: str,
    payment_source: str | None = "GITHUB",
    privacy_level: str = "PUBLIC",
) -> dict:
    return {
        "createdAt": created_at,
        "paymentSource": payment_source,
        "privacyLevel": privacy_level,
        "sponsorEntity": {"id": sponsor_id, "login": login},
    }


def lifetime(sponsor_id: str, login: str, amount: int | None) -> dict:
    return {
        "amountInCents": amount,
        "sponsor": {"id": sponsor_id, "login": login},
    }


def activity(
    sponsor_id: str,
    login: str,
    action: str,
    timestamp: str,
    price: int,
    *,
    one_time: bool = False,
    payment_source: str | None = "GITHUB",
) -> dict:
    return {
        "action": action,
        "timestamp": timestamp,
        "paymentSource": payment_source,
        "sponsorsTier": {
            "monthlyPriceInDollars": price,
            "isOneTime": one_time,
        },
        "sponsor": {"id": sponsor_id, "login": login},
    }


def sponsor(
    login: str,
    lifetime_cents: int,
    created_at: str = "2024-01-01T00:00:00Z",
) -> sponsors.Sponsor:
    return sponsors.Sponsor(
        id=f"id-{login}",
        login=login,
        lifetime_cents=lifetime_cents,
        first_sponsored_at=created_at,
    )


def relative_luminance(color: str) -> float:
    channels = [
        int(color[index : index + 2], 16) / 255 for index in (1, 3, 5)
    ]
    linear = [
        value / 12.92
        if value <= 0.04045
        else ((value + 0.055) / 1.055) ** 2.4
        for value in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast_ratio(first: str, second: str) -> float:
    lighter, darker = sorted(
        (relative_luminance(first), relative_luminance(second)),
        reverse=True,
    )
    return (lighter + 0.05) / (darker + 0.05)


class RankingTests(unittest.TestCase):
    def test_ranks_by_lifetime_then_earliest_then_login(self) -> None:
        result = sponsors.merge_sponsors(
            [
                sponsorship("1", "alpha", "2024-01-01T00:00:00Z"),
                sponsorship("2", "bravo", "2024-05-01T00:00:00Z"),
                sponsorship("3", "charlie", "2023-01-01T00:00:00Z"),
                sponsorship("4", "delta", "2023-01-01T00:00:00Z"),
            ],
            [
                lifetime("1", "alpha", 500),
                lifetime("2", "bravo", 1000),
                lifetime("3", "charlie", 500),
                lifetime("4", "delta", 500),
            ],
        )

        self.assertEqual(
            [item.login for item in result],
            ["bravo", "charlie", "delta", "alpha"],
        )

    def test_missing_date_sorts_after_known_dates(self) -> None:
        result = sponsors.merge_sponsors(
            [
                sponsorship("1", "unknown", ""),
                sponsorship("2", "known", "2024-01-01T00:00:00Z"),
            ],
            [lifetime("1", "unknown", 100), lifetime("2", "known", 100)],
        )

        self.assertEqual([item.login for item in result], ["known", "unknown"])

    def test_deduplicates_by_immutable_id_and_keeps_earliest_date(self) -> None:
        result = sponsors.merge_sponsors(
            [
                sponsorship("1", "old-handle", "2024-05-01T00:00:00Z"),
                sponsorship("1", "new-handle", "2024-02-01T00:00:00Z"),
            ],
            [lifetime("1", "new-handle", 900)],
        )

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].id, "1")
        self.assertEqual(result[0].login, "new-handle")
        self.assertEqual(result[0].lifetime_cents, 900)
        self.assertEqual(result[0].first_sponsored_at, "2024-02-01T00:00:00Z")

    def test_ignores_lifetime_only_and_private_sponsors(self) -> None:
        result = sponsors.merge_sponsors(
            [sponsorship("1", "public", "2024-01-01T00:00:00Z")],
            [
                lifetime("1", "public", 500),
                lifetime("2", "private", 999999),
            ],
        )

        self.assertEqual([item.login for item in result], ["public"])
        self.assertEqual(result[0].lifetime_cents, 500)

    def test_ignores_invalid_lifetime_amounts(self) -> None:
        result = sponsors.merge_sponsors(
            [
                sponsorship("1", "invalid", "2024-01-01T00:00:00Z"),
                sponsorship("2", "valid", "2024-01-01T00:00:00Z"),
            ],
            [
                lifetime("1", "invalid", -1),
                lifetime("2", "valid", 500),
            ],
        )

        by_login = {item.login: item for item in result}
        self.assertEqual(by_login["invalid"].lifetime_cents, 0)
        self.assertEqual(by_login["valid"].lifetime_cents, 500)

    def test_ignores_boolean_lifetime_amounts(self) -> None:
        result = sponsors.merge_sponsors(
            [
                sponsorship("1", "boolean", "2024-01-01T00:00:00Z"),
                sponsorship("2", "valid", "2024-01-01T00:00:00Z"),
            ],
            [
                lifetime("1", "boolean", True),
                lifetime("2", "valid", 500),
            ],
        )

        by_login = {item.login: item for item in result}
        self.assertEqual(by_login["boolean"].lifetime_cents, 0)
        self.assertEqual(by_login["valid"].lifetime_cents, 500)

    def test_keeps_the_login_from_the_earliest_sponsorship(self) -> None:
        result = sponsors.merge_sponsors(
            [
                sponsorship("1", "new-handle", "2024-02-01T00:00:00Z"),
                sponsorship("1", "old-handle", "2024-05-01T00:00:00Z"),
            ],
            [lifetime("1", "new-handle", 900)],
        )

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].login, "new-handle")
        self.assertEqual(result[0].first_sponsored_at, "2024-02-01T00:00:00Z")

    def test_requires_lifetime_values_for_github_sponsors(self) -> None:
        with self.assertRaisesRegex(
            sponsors.SponsorsError,
            "GitHub-funded sponsors",
        ):
            sponsors.merge_sponsors(
                [sponsorship("1", "sponsor", "2024-01-01T00:00:00Z")],
                [],
            )

    def test_missing_payment_source_still_requires_lifetime_values(self) -> None:
        with self.assertRaises(sponsors.SponsorsError):
            sponsors.merge_sponsors(
                [
                    sponsorship(
                        "1",
                        "legacy",
                        "2024-01-01T00:00:00Z",
                        payment_source=None,
                    )
                ],
                [],
            )

    def test_private_sponsorships_are_never_rendered(self) -> None:
        result = sponsors.merge_sponsors(
            [
                sponsorship(
                    "1",
                    "private",
                    "2023-01-01T00:00:00Z",
                    privacy_level="PRIVATE",
                ),
                sponsorship(
                    "2",
                    "public",
                    "2024-01-01T00:00:00Z",
                ),
            ],
            [
                lifetime("1", "private", 9000),
                lifetime("2", "public", 100),
            ],
        )

        self.assertEqual([item.login for item in result], ["public"])
        self.assertEqual([item.lifetime_cents for item in result], [100])

    def test_private_only_sponsorships_do_not_require_lifetime(self) -> None:
        result = sponsors.merge_sponsors(
            [
                sponsorship(
                    "1",
                    "private",
                    "2023-01-01T00:00:00Z",
                    privacy_level="PRIVATE",
                )
            ],
            [],
        )

        self.assertEqual(result, [])

    def test_missing_privacy_level_is_not_treated_as_public(self) -> None:
        node = sponsorship("1", "unknown", "2024-01-01T00:00:00Z")
        node.pop("privacyLevel")

        self.assertEqual(sponsors.merge_sponsors([node], []), [])

    def test_can_rank_by_earliest_when_lifetime_is_unavailable(self) -> None:
        result = sponsors.merge_sponsors(
            [
                sponsorship("1", "late", "2024-05-01T00:00:00Z"),
                sponsorship("2", "early", "2023-01-01T00:00:00Z"),
            ],
            [],
            require_lifetime=False,
        )

        self.assertEqual([item.login for item in result], ["early", "late"])
        self.assertEqual([item.lifetime_cents for item in result], [0, 0])

    def test_patreon_only_sponsors_do_not_require_lifetime_values(self) -> None:
        result = sponsors.merge_sponsors(
            [
                sponsorship(
                    "1",
                    "patreon",
                    "2024-01-01T00:00:00Z",
                    payment_source="PATREON",
                )
            ],
            [],
        )

        self.assertEqual([item.login for item in result], ["patreon"])
        self.assertEqual(result[0].lifetime_cents, 0)
        self.assertFalse(result[0].has_github_payment)

    def test_mixed_patreon_and_github_sponsors_still_require_totals(self) -> None:
        with self.assertRaises(sponsors.SponsorsError):
            sponsors.merge_sponsors(
                [
                    sponsorship(
                        "1",
                        "patreon",
                        "2024-01-01T00:00:00Z",
                        payment_source="PATREON",
                    ),
                    sponsorship(
                        "2",
                        "github",
                        "2024-01-01T00:00:00Z",
                        payment_source="GITHUB",
                    ),
                ],
                [],
            )

    def test_any_github_payment_keeps_the_missing_totals_check(self) -> None:
        with self.assertRaises(sponsors.SponsorsError):
            sponsors.merge_sponsors(
                [
                    sponsorship(
                        "1",
                        "mixed",
                        "2024-05-01T00:00:00Z",
                        payment_source="PATREON",
                    ),
                    sponsorship(
                        "1",
                        "mixed",
                        "2024-02-01T00:00:00Z",
                        payment_source="GITHUB",
                    ),
                ],
                [],
            )

    def test_patreon_only_sponsor_ranks_after_github_support(self) -> None:
        result = sponsors.merge_sponsors(
            [
                sponsorship(
                    "1",
                    "patreon",
                    "2023-01-01T00:00:00Z",
                    payment_source="PATREON",
                ),
                sponsorship(
                    "2",
                    "github",
                    "2024-01-01T00:00:00Z",
                    payment_source="GITHUB",
                ),
            ],
            [lifetime("2", "github", 100)],
        )

        self.assertEqual(
            [item.login for item in result],
            ["github", "patreon"],
        )

    def test_ignores_malformed_entities(self) -> None:
        result = sponsors.merge_sponsors(
            [
                {"createdAt": "2024-01-01T00:00:00Z", "sponsorEntity": None},
                {"createdAt": "2024-01-01T00:00:00Z", "sponsorEntity": {"id": "1"}},
            ],
            [{"amountInCents": 100, "sponsor": None}],
        )

        self.assertEqual(result, [])

    def test_ignores_non_dict_lifetime_entries(self) -> None:
        result = sponsors.merge_sponsors(
            [sponsorship("1", "alpha", "2024-01-01T00:00:00Z")],
            [
                None,
                1,
                "junk",
                {"amountInCents": 100, "sponsor": None},
                lifetime("1", "alpha", 500),
            ],
        )

        self.assertEqual(
            [(item.login, item.lifetime_cents) for item in result],
            [("alpha", 500)],
        )

    def test_empty_state(self) -> None:
        self.assertEqual(sponsors.merge_sponsors([], []), [])


class ActivityLifetimeTests(unittest.TestCase):
    NOW = datetime(2024, 3, 15, tzinfo=timezone.utc)

    def test_one_time_sponsorship_counts_once(self) -> None:
        values = sponsors.lifetime_values_from_activities(
            [
                activity(
                    "1",
                    "one-time",
                    "NEW_SPONSORSHIP",
                    "2024-01-01T00:00:00Z",
                    20,
                    one_time=True,
                )
            ],
            now=self.NOW,
        )

        self.assertEqual(values[0]["amountInCents"], 2000)
        self.assertEqual(values[0]["sponsor"]["login"], "one-time")

    def test_monthly_sponsorship_counts_calendar_months(self) -> None:
        values = sponsors.lifetime_values_from_activities(
            [
                activity(
                    "1",
                    "monthly",
                    "NEW_SPONSORSHIP",
                    "2024-01-01T00:00:00Z",
                    5,
                )
            ],
            now=self.NOW,
        )

        # January, February, and March.
        self.assertEqual(values[0]["amountInCents"], 1500)

    def test_monthly_charges_handle_month_and_year_boundaries(self) -> None:
        values = sponsors.lifetime_values_from_activities(
            [
                activity(
                    "1",
                    "month-end",
                    "NEW_SPONSORSHIP",
                    "2023-01-31T00:00:00Z",
                    5,
                ),
                activity(
                    "1",
                    "month-end",
                    "CANCELLED_SPONSORSHIP",
                    "2023-03-01T00:00:00Z",
                    5,
                ),
                activity(
                    "2",
                    "leap-day",
                    "NEW_SPONSORSHIP",
                    "2024-01-31T00:00:00Z",
                    5,
                ),
                activity(
                    "2",
                    "leap-day",
                    "CANCELLED_SPONSORSHIP",
                    "2024-03-01T00:00:00Z",
                    5,
                ),
                activity(
                    "3",
                    "year-end",
                    "NEW_SPONSORSHIP",
                    "2023-12-31T00:00:00Z",
                    5,
                ),
                activity(
                    "3",
                    "year-end",
                    "CANCELLED_SPONSORSHIP",
                    "2024-01-01T00:00:00Z",
                    5,
                ),
            ],
            now=self.NOW,
        )

        totals = {
            value["sponsor"]["login"]: value["amountInCents"] for value in values
        }
        self.assertEqual(
            totals,
            {
                "month-end": 1000,  # January and February.
                "leap-day": 1000,  # January and February across the leap day.
                "year-end": 500,  # December only.
            },
        )

    def test_tier_change_closes_the_previous_monthly_plan(self) -> None:
        values = sponsors.lifetime_values_from_activities(
            [
                activity(
                    "1",
                    "monthly",
                    "NEW_SPONSORSHIP",
                    "2024-01-01T00:00:00Z",
                    5,
                ),
                activity(
                    "1",
                    "monthly",
                    "TIER_CHANGE",
                    "2024-02-01T00:00:00Z",
                    10,
                ),
                activity(
                    "1",
                    "monthly",
                    "CANCELLED_SPONSORSHIP",
                    "2024-03-01T00:00:00Z",
                    10,
                ),
            ],
            now=self.NOW,
        )

        self.assertEqual(values[0]["amountInCents"], 1500)

    def test_cancellation_without_a_tier_still_closes_the_plan(self) -> None:
        cancellation = activity(
            "1",
            "monthly",
            "CANCELLED_SPONSORSHIP",
            "2024-03-01T00:00:00Z",
            5,
        )
        cancellation["sponsorsTier"] = None

        values = sponsors.lifetime_values_from_activities(
            [
                activity(
                    "1",
                    "monthly",
                    "NEW_SPONSORSHIP",
                    "2024-01-01T00:00:00Z",
                    5,
                ),
                cancellation,
            ],
            now=self.NOW,
        )

        # January and February; the cancellation month is not charged.
        self.assertEqual(values[0]["amountInCents"], 1000)

    def test_tier_change_to_one_time_closes_the_monthly_plan(self) -> None:
        values = sponsors.lifetime_values_from_activities(
            [
                activity(
                    "1",
                    "monthly",
                    "NEW_SPONSORSHIP",
                    "2024-01-01T00:00:00Z",
                    5,
                ),
                activity(
                    "1",
                    "monthly",
                    "TIER_CHANGE",
                    "2024-02-01T00:00:00Z",
                    20,
                    one_time=True,
                ),
            ],
            now=self.NOW,
        )

        # January's monthly charge plus the one-time change.
        self.assertEqual(values[0]["amountInCents"], 2500)

    def test_refund_subtracts_the_tier_price(self) -> None:
        values = sponsors.lifetime_values_from_activities(
            [
                activity(
                    "1",
                    "refunded",
                    "NEW_SPONSORSHIP",
                    "2024-01-01T00:00:00Z",
                    20,
                    one_time=True,
                ),
                activity(
                    "1",
                    "refunded",
                    "REFUND",
                    "2024-01-02T00:00:00Z",
                    20,
                    one_time=True,
                ),
                activity(
                    "1",
                    "refunded",
                    "NEW_SPONSORSHIP",
                    "2024-01-03T00:00:00Z",
                    5,
                    one_time=True,
                ),
            ],
            now=self.NOW,
        )

        self.assertEqual(values[0]["amountInCents"], 500)

    def test_ignores_patreon_null_and_unknown_activities(self) -> None:
        values = sponsors.lifetime_values_from_activities(
            [
                None,
                activity(
                    "1",
                    "patreon",
                    "NEW_SPONSORSHIP",
                    "2024-01-01T00:00:00Z",
                    50,
                    one_time=True,
                    payment_source="PATREON",
                ),
                activity(
                    "2",
                    "unknown",
                    "PENDING_CHANGE",
                    "2024-01-01T00:00:00Z",
                    50,
                    one_time=True,
                ),
                {
                    "action": "NEW_SPONSORSHIP",
                    "timestamp": "2024-01-01T00:00:00Z",
                    "sponsor": None,
                    "sponsorsTier": {
                        "monthlyPriceInDollars": 50,
                        "isOneTime": True,
                    },
                },
            ],
            now=self.NOW,
        )

        self.assertEqual(values, [])

    def test_negative_totals_are_clamped_to_zero(self) -> None:
        values = sponsors.lifetime_values_from_activities(
            [
                activity(
                    "1",
                    "refund-only",
                    "REFUND",
                    "2024-01-01T00:00:00Z",
                    20,
                    one_time=True,
                )
            ],
            now=self.NOW,
        )

        self.assertEqual(values[0]["amountInCents"], 0)

    def test_activities_are_processed_in_timestamp_order(self) -> None:
        values = sponsors.lifetime_values_from_activities(
            [
                activity(
                    "1",
                    "monthly",
                    "TIER_CHANGE",
                    "2024-03-01T00:00:00Z",
                    20,
                ),
                activity(
                    "1",
                    "monthly",
                    "NEW_SPONSORSHIP",
                    "2024-01-01T00:00:00Z",
                    5,
                ),
            ],
            now=datetime(2024, 5, 15, tzinfo=timezone.utc),
        )

        # January and February at $5, then March through May at $20.
        self.assertEqual(values[0]["amountInCents"], 7000)

    def test_naive_now_is_treated_as_utc(self) -> None:
        values = sponsors.lifetime_values_from_activities(
            [
                activity(
                    "1",
                    "monthly",
                    "NEW_SPONSORSHIP",
                    "2024-01-01T00:00:00Z",
                    5,
                )
            ],
            now=datetime(2024, 3, 15),
        )

        self.assertEqual(values[0]["amountInCents"], 1500)

    def test_activities_without_a_valid_timestamp_are_skipped(self) -> None:
        values = sponsors.lifetime_values_from_activities(
            [
                activity(
                    "1",
                    "monthly",
                    "NEW_SPONSORSHIP",
                    "not-a-timestamp",
                    50,
                ),
                activity(
                    "2",
                    "valid",
                    "NEW_SPONSORSHIP",
                    "2024-01-01T00:00:00Z",
                    5,
                ),
            ],
            now=self.NOW,
        )

        self.assertEqual(len(values), 1)
        self.assertEqual(values[0]["sponsor"]["login"], "valid")
        self.assertEqual(values[0]["amountInCents"], 1500)


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self.body
        return self.body[:size]


class GraphQLTests(unittest.TestCase):
    def test_returns_data(self) -> None:
        body = json.dumps({"data": {"viewer": {"login": "draphy"}}}).encode()

        with mock.patch.object(
            sponsors,
            "_open_graphql",
            return_value=FakeResponse(body),
        ):
            data = sponsors.graphql("token", "query")

        self.assertEqual(data, {"viewer": {"login": "draphy"}})

    def test_redirects_are_blocked_without_leaking_the_target(self) -> None:
        handler = sponsors._NoRedirectHandler()
        request = sponsors.urllib.request.Request(
            sponsors.GRAPHQL_URL,
            method="POST",
        )

        with self.assertRaises(sponsors.SponsorsError) as caught:
            handler.redirect_request(
                request,
                None,
                302,
                "Found",
                {},
                "https://example.invalid/collect",
            )

        message = str(caught.exception)
        self.assertIn("redirect blocked", message)
        self.assertIn("302", message)
        self.assertNotIn("example.invalid", message)

    def test_http_error_is_truncated_and_redacted(self) -> None:
        token = FAKE_TOKEN
        body = (token + " " + "x" * 2000).encode()
        error = urllib.error.HTTPError(
            sponsors.GRAPHQL_URL,
            401,
            "Unauthorized",
            None,
            io.BytesIO(body),
        )

        with mock.patch.object(
            sponsors,
            "_open_graphql",
            side_effect=error,
        ):
            with self.assertRaises(sponsors.SponsorsError) as caught:
                sponsors.graphql(token, "query")

        message = str(caught.exception)
        self.assertNotIn(token, message)
        self.assertIn("401", message)
        self.assertIn("check SPONSORS_TOKEN", message)
        self.assertLessEqual(len(message), 600)

    def test_http_error_with_truncated_body_fails_cleanly(self) -> None:
        class BrokenBody:
            def read(self, size: int = -1) -> bytes:
                raise http.client.IncompleteRead(b"partial")

            def close(self) -> None:
                pass

        error = urllib.error.HTTPError(
            sponsors.GRAPHQL_URL,
            502,
            "Bad Gateway",
            None,
            BrokenBody(),
        )

        with mock.patch.object(
            sponsors,
            "_open_graphql",
            side_effect=error,
        ):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "HTTP 502",
            ):
                sponsors.graphql("token", "query")

    def test_truncated_response_fails_cleanly(self) -> None:
        class TruncatedResponse:
            def __enter__(self) -> "TruncatedResponse":
                return self

            def __exit__(self, *args: object) -> bool:
                return False

            def read(self, size: int = -1) -> bytes:
                raise http.client.IncompleteRead(b"partial")

        with mock.patch.object(
            sponsors,
            "_open_graphql",
            return_value=TruncatedResponse(),
        ):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "request failed",
            ):
                sponsors.graphql("token", "query")

    def test_url_error_is_reported(self) -> None:
        error = urllib.error.URLError("timed out")

        with mock.patch.object(
            sponsors,
            "_open_graphql",
            side_effect=error,
        ):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "timed out",
            ):
                sponsors.graphql("token", "query")

    def test_invalid_json_fails(self) -> None:
        with mock.patch.object(
            sponsors,
            "_open_graphql",
            return_value=FakeResponse(b"<html>not json</html>"),
        ):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "invalid JSON",
            ):
                sponsors.graphql("token", "query")

    def test_non_object_json_fails(self) -> None:
        with mock.patch.object(
            sponsors,
            "_open_graphql",
            return_value=FakeResponse(b"[]"),
        ):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "non-object JSON",
            ):
                sponsors.graphql("token", "query")

    def test_graphql_errors_are_reported(self) -> None:
        body = json.dumps(
            {"errors": [{"message": "Something went wrong"}]}
        ).encode()

        with mock.patch.object(
            sponsors,
            "_open_graphql",
            return_value=FakeResponse(body),
        ):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "Something went wrong",
            ):
                sponsors.graphql("token", "query")

    def test_graphql_error_does_not_echo_granted_scopes(self) -> None:
        body = json.dumps(
            {
                "errors": [
                    {
                        "message": (
                            "The 'createdAt' field requires one of the "
                            "following scopes: ['read:user'], but your token "
                            "has only been granted the: ['repo', "
                            "'admin:public_key'] scopes."
                        )
                    }
                ]
            }
        ).encode()

        with mock.patch.object(
            sponsors,
            "_open_graphql",
            return_value=FakeResponse(body),
        ):
            with self.assertRaises(sponsors.SponsorsError) as caught:
                sponsors.graphql("token", "query")

        message = str(caught.exception)
        self.assertIn("read:user", message)
        self.assertNotIn("admin:public_key", message)
        self.assertNotIn("'repo'", message)

    def test_graphql_error_redacts_the_token(self) -> None:
        token = FAKE_TOKEN
        body = json.dumps(
            {"errors": [{"message": f"bad token {token}"}]}
        ).encode()

        with mock.patch.object(
            sponsors,
            "_open_graphql",
            return_value=FakeResponse(body),
        ):
            with self.assertRaises(sponsors.SponsorsError) as caught:
                sponsors.graphql(token, "query")

        self.assertNotIn(token, str(caught.exception))

    def test_graphql_errors_are_bounded(self) -> None:
        body = json.dumps(
            {"errors": [{"message": "x" * 500} for _ in range(200)]}
        ).encode()

        with mock.patch.object(
            sponsors,
            "_open_graphql",
            return_value=FakeResponse(body),
        ):
            with self.assertRaises(sponsors.SponsorsError) as caught:
                sponsors.graphql("token", "query")

        self.assertLessEqual(
            len(str(caught.exception)),
            len("GitHub GraphQL error: ") + sponsors.MAX_ERROR_DETAIL,
        )

    def test_oversized_response_fails(self) -> None:
        with (
            mock.patch.object(sponsors, "MAX_RESPONSE_BYTES", 10),
            mock.patch.object(
                sponsors,
                "_open_graphql",
                return_value=FakeResponse(b"x" * 11),
            ),
        ):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "too large",
            ):
                sponsors.graphql("token", "query")


class FetchConnectionTests(unittest.TestCase):
    def test_paginates_until_done(self) -> None:
        pages = [
            {
                "viewer": {
                    "sponsorshipsAsMaintainer": {
                        "pageInfo": {"hasNextPage": True, "endCursor": "one"},
                        "nodes": [{"id": "1"}],
                    }
                }
            },
            {
                "viewer": {
                    "sponsorshipsAsMaintainer": {
                        "pageInfo": {"hasNextPage": False, "endCursor": "two"},
                        "nodes": [{"id": "2"}],
                    }
                }
            },
        ]
        calls: list[dict | None] = []

        def fake_graphql(token: str, query: str, variables: dict | None = None):
            calls.append(variables)
            return pages[len(calls) - 1]

        with mock.patch.object(sponsors, "graphql", side_effect=fake_graphql):
            nodes = sponsors.fetch_connection(
                "token",
                "query",
                ("viewer", "sponsorshipsAsMaintainer"),
            )

        self.assertEqual(nodes, [{"id": "1"}, {"id": "2"}])
        self.assertEqual(calls, [{"after": None}, {"after": "one"}])

    def test_positive_total_count_with_empty_nodes_fails(self) -> None:
        page = {
            "viewer": {
                "sponsorshipsAsMaintainer": {
                    "totalCount": 1,
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [],
                }
            }
        }

        with mock.patch.object(sponsors, "graphql", return_value=page):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "no usable nodes despite totalCount",
            ):
                sponsors.fetch_connection(
                    "token",
                    "query",
                    ("viewer", "sponsorshipsAsMaintainer"),
                    require_nodes=True,
                )

    def test_zero_total_count_allows_empty_nodes(self) -> None:
        page = {
            "viewer": {
                "sponsorshipsAsMaintainer": {
                    "totalCount": 0,
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [],
                }
            }
        }

        with mock.patch.object(sponsors, "graphql", return_value=page):
            nodes = sponsors.fetch_connection(
                "token",
                "query",
                ("viewer", "sponsorshipsAsMaintainer"),
                require_nodes=True,
            )

        self.assertEqual(nodes, [])

    def test_positive_total_count_with_only_null_nodes_fails(self) -> None:
        page = {
            "viewer": {
                "sponsorshipsAsMaintainer": {
                    "totalCount": 1,
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [None],
                }
            }
        }

        with mock.patch.object(sponsors, "graphql", return_value=page):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "no usable nodes despite totalCount",
            ):
                sponsors.fetch_connection(
                    "token",
                    "query",
                    ("viewer", "sponsorshipsAsMaintainer"),
                    require_nodes=True,
                )

    def test_null_nodes_can_be_allowed_for_connections_that_use_them(self) -> None:
        page = {
            "viewer": {
                "lifetimeReceivedSponsorshipValues": {
                    "totalCount": 2,
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [None, None],
                }
            }
        }

        with mock.patch.object(sponsors, "graphql", return_value=page):
            nodes = sponsors.fetch_connection(
                "token",
                "query",
                ("viewer", "lifetimeReceivedSponsorshipValues"),
                require_nodes=True,
                require_usable=False,
            )

        self.assertEqual(nodes, [])

    def test_null_nodes_still_fail_when_the_connection_is_truncated(self) -> None:
        page = {
            "viewer": {
                "lifetimeReceivedSponsorshipValues": {
                    "totalCount": 2,
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [None],
                }
            }
        }

        with mock.patch.object(sponsors, "graphql", return_value=page):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "fewer nodes than totalCount",
            ):
                sponsors.fetch_connection(
                    "token",
                    "query",
                    ("viewer", "lifetimeReceivedSponsorshipValues"),
                    require_nodes=True,
                    require_usable=False,
                )

    def test_positive_total_count_with_only_unusable_entities_fails(self) -> None:
        page = {
            "viewer": {
                "sponsorshipsAsMaintainer": {
                    "totalCount": 2,
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        {"createdAt": "2024-01-01T00:00:00Z", "sponsorEntity": None},
                        {"createdAt": "2024-01-01T00:00:00Z", "sponsorEntity": {"id": "1"}},
                    ],
                }
            }
        }

        with mock.patch.object(sponsors, "graphql", return_value=page):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "no usable nodes despite totalCount",
            ):
                sponsors.fetch_connection(
                    "token",
                    "query",
                    ("viewer", "sponsorshipsAsMaintainer"),
                    require_nodes=True,
                    usable=lambda node: (
                        sponsors._entity(node, "sponsorEntity") is not None
                    ),
                )

    def test_truncated_connection_fails(self) -> None:
        page = {
            "viewer": {
                "sponsorshipsAsMaintainer": {
                    "totalCount": 2,
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{"id": "1"}],
                }
            }
        }

        with mock.patch.object(sponsors, "graphql", return_value=page):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "fewer nodes than totalCount",
            ):
                sponsors.fetch_connection(
                    "token",
                    "query",
                    ("viewer", "sponsorshipsAsMaintainer"),
                    require_nodes=True,
                    usable=lambda node: True,
                )

    def test_negative_total_count_fails(self) -> None:
        page = {
            "viewer": {
                "sponsorshipsAsMaintainer": {
                    "totalCount": -1,
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [],
                }
            }
        }

        with mock.patch.object(sponsors, "graphql", return_value=page):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "Malformed GraphQL totalCount",
            ):
                sponsors.fetch_connection(
                    "token",
                    "query",
                    ("viewer", "sponsorshipsAsMaintainer"),
                    require_nodes=True,
                )

    def test_malformed_total_count_fails(self) -> None:
        page = {
            "viewer": {
                "sponsorshipsAsMaintainer": {
                    "totalCount": "1",
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{"id": "1"}],
                }
            }
        }

        with mock.patch.object(sponsors, "graphql", return_value=page):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "Malformed GraphQL totalCount",
            ):
                sponsors.fetch_connection(
                    "token",
                    "query",
                    ("viewer", "sponsorshipsAsMaintainer"),
                    require_nodes=True,
                )

    def test_missing_cursor_fails_instead_of_looping(self) -> None:
        page = {
            "viewer": {
                "sponsorshipsAsMaintainer": {
                    "pageInfo": {"hasNextPage": True, "endCursor": None},
                    "nodes": [],
                }
            }
        }

        with mock.patch.object(sponsors, "graphql", return_value=page):
            with self.assertRaises(sponsors.SponsorsError):
                sponsors.fetch_connection(
                    "token",
                    "query",
                    ("viewer", "sponsorshipsAsMaintainer"),
                )

    def test_repeated_cursor_fails_instead_of_looping(self) -> None:
        page = {
            "viewer": {
                "sponsorshipsAsMaintainer": {
                    "pageInfo": {"hasNextPage": True, "endCursor": "same"},
                    "nodes": [],
                }
            }
        }

        with mock.patch.object(sponsors, "graphql", return_value=page):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "repeated cursor",
            ):
                sponsors.fetch_connection(
                    "token",
                    "query",
                    ("viewer", "sponsorshipsAsMaintainer"),
                )

    def test_page_limit_fails_instead_of_looping(self) -> None:
        cursors = iter(["one", "two", "three"])

        def fake_graphql(token: str, query: str, variables: dict | None = None):
            return {
                "viewer": {
                    "sponsorshipsAsMaintainer": {
                        "pageInfo": {
                            "hasNextPage": True,
                            "endCursor": next(cursors),
                        },
                        "nodes": [],
                    }
                }
            }

        with (
            mock.patch.object(sponsors, "MAX_PAGES", 2),
            mock.patch.object(sponsors, "graphql", side_effect=fake_graphql),
        ):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "exceeded 2 pages",
            ):
                sponsors.fetch_connection(
                    "token",
                    "query",
                    ("viewer", "sponsorshipsAsMaintainer"),
                )

    def test_non_boolean_has_next_page_fails(self) -> None:
        page = {
            "viewer": {
                "sponsorshipsAsMaintainer": {
                    "pageInfo": {"hasNextPage": "yes", "endCursor": "one"},
                    "nodes": [],
                }
            }
        }

        with mock.patch.object(sponsors, "graphql", return_value=page):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "Malformed GraphQL pageInfo",
            ):
                sponsors.fetch_connection(
                    "token",
                    "query",
                    ("viewer", "sponsorshipsAsMaintainer"),
                )

    def test_malformed_connection_fails(self) -> None:
        with mock.patch.object(
            sponsors,
            "graphql",
            return_value={"viewer": {"sponsorshipsAsMaintainer": None}},
        ):
            with self.assertRaises(sponsors.SponsorsError):
                sponsors.fetch_connection(
                    "token",
                    "query",
                    ("viewer", "sponsorshipsAsMaintainer"),
                )


class QueryTests(unittest.TestCase):
    def test_sponsorships_are_public_and_include_former_sponsors(self) -> None:
        self.assertIn("includePrivate: false", sponsors.SPONSORSHIPS_QUERY)
        self.assertIn("activeOnly: false", sponsors.SPONSORSHIPS_QUERY)
        self.assertIn("privacyLevel", sponsors.SPONSORSHIPS_QUERY)
        self.assertIn("paymentSource", sponsors.SPONSORSHIPS_QUERY)

    def test_lifetime_query_requests_total_count(self) -> None:
        self.assertIn("totalCount", sponsors.LIFETIME_QUERY)

    def test_activity_query_can_rebuild_lifetime_values(self) -> None:
        self.assertIn("totalCount", sponsors.ACTIVITIES_QUERY)
        self.assertIn("period: ALL", sponsors.ACTIVITIES_QUERY)
        self.assertIn("includePrivate: true", sponsors.ACTIVITIES_QUERY)
        self.assertIn("field: TIMESTAMP", sponsors.ACTIVITIES_QUERY)
        self.assertIn("monthlyPriceInDollars", sponsors.ACTIVITIES_QUERY)
        self.assertIn("isOneTime", sponsors.ACTIVITIES_QUERY)
        self.assertIn("paymentSource", sponsors.ACTIVITIES_QUERY)


class SponsorshipFetchTests(unittest.TestCase):
    def test_fetch_sponsorships_only_accepts_usable_entities(self) -> None:
        with mock.patch.object(
            sponsors,
            "fetch_connection",
            return_value=[],
        ) as fetch:
            sponsors.fetch_sponsorships("token")

        kwargs = fetch.call_args.kwargs
        self.assertTrue(kwargs["require_nodes"])
        usable = kwargs["usable"]
        self.assertFalse(
            usable({"privacyLevel": "PUBLIC", "sponsorEntity": None})
        )
        self.assertFalse(
            usable({
                "privacyLevel": "PUBLIC",
                "sponsorEntity": {"id": "1"},
            })
        )
        self.assertFalse(
            usable({
                "privacyLevel": "PRIVATE",
                "sponsorEntity": {"id": "1", "login": "octocat"},
            })
        )
        self.assertFalse(
            usable({"sponsorEntity": {"id": "1", "login": "octocat"}})
        )
        self.assertTrue(
            usable({
                "privacyLevel": "PUBLIC",
                "sponsorEntity": {"id": "1", "login": "octocat"},
            })
        )


class LifetimeFetchTests(unittest.TestCase):
    def test_fetch_lifetime_values_only_accepts_usable_amounts(self) -> None:
        with mock.patch.object(
            sponsors,
            "fetch_connection",
            return_value=[],
        ) as fetch:
            sponsors.fetch_lifetime_values("token")

        kwargs = fetch.call_args.kwargs
        self.assertTrue(kwargs["require_nodes"])
        self.assertFalse(kwargs["require_usable"])
        usable = kwargs["usable"]
        self.assertFalse(usable({"sponsor": None, "amountInCents": 100}))
        self.assertFalse(
            usable({"sponsor": {"id": "1", "login": "x"}, "amountInCents": None})
        )
        self.assertFalse(
            usable({"sponsor": {"id": "1", "login": "x"}, "amountInCents": True})
        )
        self.assertFalse(
            usable({"sponsor": {"id": "1", "login": "x"}, "amountInCents": -1})
        )
        self.assertTrue(
            usable({"sponsor": {"id": "1", "login": "x"}, "amountInCents": 0})
        )

    def test_fetch_sponsor_activities_allows_null_nodes(self) -> None:
        with mock.patch.object(
            sponsors,
            "fetch_connection",
            return_value=[],
        ) as fetch:
            sponsors.fetch_sponsor_activities("token")

        kwargs = fetch.call_args.kwargs
        self.assertTrue(kwargs["require_nodes"])
        self.assertFalse(kwargs["require_usable"])
        self.assertEqual(
            fetch.call_args.args[2],
            ("viewer", "sponsorsActivities"),
        )


class LifetimeFallbackTests(unittest.TestCase):
    def test_uses_lifetime_values_when_they_are_available(self) -> None:
        with (
            mock.patch.object(
                sponsors,
                "fetch_lifetime_values",
                return_value=[lifetime("1", "sponsor", 500)],
            ) as fetch_lifetime,
            mock.patch.object(
                sponsors,
                "fetch_sponsor_activities",
            ) as fetch_activities,
        ):
            values = sponsors.ensure_lifetime_values(
                "token",
                [sponsorship("1", "sponsor", "2024-01-01T00:00:00Z")],
            )

        self.assertEqual(values, [lifetime("1", "sponsor", 500)])
        fetch_lifetime.assert_called_once_with("token")
        fetch_activities.assert_not_called()

    def test_fills_missing_values_from_the_activity_log(self) -> None:
        fallback = lifetime("1", "sponsor", 1200)
        with (
            mock.patch.object(
                sponsors,
                "fetch_lifetime_values",
                return_value=[],
            ),
            mock.patch.object(
                sponsors,
                "fetch_sponsor_activities",
                return_value=[activity(
                    "1",
                    "sponsor",
                    "NEW_SPONSORSHIP",
                    "2024-01-01T00:00:00Z",
                    12,
                )],
            ) as fetch_activities,
            mock.patch.object(
                sponsors,
                "lifetime_values_from_activities",
                return_value=[fallback],
            ),
        ):
            values = sponsors.ensure_lifetime_values(
                "token",
                [sponsorship("1", "sponsor", "2024-01-01T00:00:00Z")],
            )

        self.assertEqual(values, [fallback])
        fetch_activities.assert_called_once_with("token")

    def test_does_not_fetch_activities_for_patreon_only_sponsors(self) -> None:
        with (
            mock.patch.object(
                sponsors,
                "fetch_lifetime_values",
                return_value=[],
            ),
            mock.patch.object(
                sponsors,
                "fetch_sponsor_activities",
            ) as fetch_activities,
        ):
            values = sponsors.ensure_lifetime_values(
                "token",
                [
                    sponsorship(
                        "1",
                        "patreon",
                        "2024-01-01T00:00:00Z",
                        payment_source="PATREON",
                    )
                ],
            )

        self.assertEqual(values, [])
        fetch_activities.assert_not_called()

    def test_does_not_fetch_activities_for_private_sponsors(self) -> None:
        with (
            mock.patch.object(
                sponsors,
                "fetch_lifetime_values",
                return_value=[],
            ),
            mock.patch.object(
                sponsors,
                "fetch_sponsor_activities",
            ) as fetch_activities,
        ):
            values = sponsors.ensure_lifetime_values(
                "token",
                [
                    sponsorship(
                        "1",
                        "private",
                        "2024-01-01T00:00:00Z",
                        privacy_level="PRIVATE",
                    )
                ],
            )

        self.assertEqual(values, [])
        fetch_activities.assert_not_called()

    def test_keeps_only_fallback_values_for_missing_sponsors(self) -> None:
        with (
            mock.patch.object(
                sponsors,
                "fetch_lifetime_values",
                return_value=[lifetime("1", "known", 500)],
            ),
            mock.patch.object(
                sponsors,
                "fetch_sponsor_activities",
                return_value=[activity(
                    "2",
                    "missing",
                    "NEW_SPONSORSHIP",
                    "2024-01-01T00:00:00Z",
                    10,
                )],
            ),
            mock.patch.object(
                sponsors,
                "lifetime_values_from_activities",
                return_value=[
                    lifetime("1", "known", 999),
                    lifetime("2", "missing", 1000),
                ],
            ),
        ):
            values = sponsors.ensure_lifetime_values(
                "token",
                [
                    sponsorship("1", "known", "2024-01-01T00:00:00Z"),
                    sponsorship("2", "missing", "2024-01-01T00:00:00Z"),
                ],
            )

        self.assertEqual(
            values,
            [lifetime("1", "known", 500), lifetime("2", "missing", 1000)],
        )

    def test_keeps_lifetime_values_when_the_activity_log_fails(self) -> None:
        with (
            mock.patch.object(
                sponsors,
                "fetch_lifetime_values",
                return_value=[lifetime("1", "known", 500)],
            ),
            mock.patch.object(
                sponsors,
                "fetch_sponsor_activities",
                side_effect=sponsors.SponsorsError("activity log unavailable"),
            ),
            mock.patch.object(
                sponsors,
                "lifetime_values_from_activities",
            ) as from_activities,
            mock.patch.object(
                sponsors.sys,
                "stderr",
                new_callable=io.StringIO,
            ) as stderr,
        ):
            values = sponsors.ensure_lifetime_values(
                "token",
                [
                    sponsorship("1", "known", "2024-01-01T00:00:00Z"),
                    sponsorship("2", "missing", "2024-01-01T00:00:00Z"),
                ],
            )

        self.assertEqual(values, [lifetime("1", "known", 500)])
        self.assertIn("activity log unavailable", stderr.getvalue())
        from_activities.assert_not_called()


class ViewerTests(unittest.TestCase):
    def test_returns_the_viewer_login(self) -> None:
        with mock.patch.object(
            sponsors,
            "graphql",
            return_value={"viewer": {"login": "draphy"}},
        ):
            self.assertEqual(sponsors.fetch_viewer_login("token"), "draphy")

    def test_missing_login_fails(self) -> None:
        with mock.patch.object(
            sponsors,
            "graphql",
            return_value={"viewer": {}},
        ):
            with self.assertRaisesRegex(
                sponsors.SponsorsError,
                "no viewer login",
            ):
                sponsors.fetch_viewer_login("token")


class MainTests(unittest.TestCase):
    def test_missing_token_fails(self) -> None:
        with mock.patch.dict(sponsors.os.environ, {}, clear=True):
            with mock.patch.object(
                sponsors.sys,
                "stderr",
                new_callable=io.StringIO,
            ) as stderr:
                self.assertEqual(sponsors.main(), 1)

        self.assertIn("SPONSORS_TOKEN is not set", stderr.getvalue())
        self.assertIn("read:user and read:org", stderr.getvalue())

    def test_malformed_token_is_rejected_without_echoing_it(self) -> None:
        token = "ghp_" + "x" * 18 + "\n" + "x" * 18
        with mock.patch.dict(
            sponsors.os.environ,
            {"SPONSORS_TOKEN": token},
            clear=True,
        ):
            with mock.patch.object(
                sponsors,
                "fetch_viewer_login",
            ) as fetch_viewer_login:
                with mock.patch.object(
                    sponsors.sys,
                    "stderr",
                    new_callable=io.StringIO,
                ) as stderr:
                    self.assertEqual(sponsors.main(), 1)

        output = stderr.getvalue()
        self.assertIn("invalid characters", output)
        self.assertNotIn(token, output)
        self.assertNotIn("ghp_", output)
        fetch_viewer_login.assert_not_called()

    def test_refuses_a_different_account(self) -> None:
        token = FAKE_TOKEN
        with mock.patch.dict(
            sponsors.os.environ,
            {"SPONSORS_TOKEN": token},
            clear=True,
        ):
            with mock.patch.object(
                sponsors,
                "fetch_viewer_login",
                return_value="someone-else",
            ):
                with mock.patch.object(
                    sponsors,
                    "fetch_sponsorships",
                ) as fetch_sponsorships:
                    with mock.patch.object(
                        sponsors.sys,
                        "stderr",
                        new_callable=io.StringIO,
                    ) as stderr:
                        self.assertEqual(sponsors.main(), 1)

        self.assertNotIn(token, stderr.getvalue())
        self.assertIn("expected account", stderr.getvalue())
        fetch_sponsorships.assert_not_called()

    def test_success_does_not_print_the_token(self) -> None:
        token = FAKE_TOKEN
        with mock.patch.dict(
            sponsors.os.environ,
            {"SPONSORS_TOKEN": token},
            clear=True,
        ):
            with mock.patch.object(
                sponsors,
                "fetch_viewer_login",
                return_value="draphy",
            ):
                with mock.patch.object(
                    sponsors,
                    "fetch_sponsorships",
                    return_value=[],
                ):
                    with mock.patch.object(
                        sponsors,
                        "fetch_lifetime_values",
                        return_value=[],
                    ):
                        with mock.patch.object(
                            sponsors,
                            "update_files",
                            return_value=(False, False),
                        ):
                            with mock.patch.object(
                                sponsors.sys,
                                "stdout",
                                new_callable=io.StringIO,
                            ) as stdout:
                                with mock.patch.object(
                                    sponsors.sys,
                                    "stderr",
                                    new_callable=io.StringIO,
                                ) as stderr:
                                    self.assertEqual(sponsors.main(), 0)

        output = stdout.getvalue() + stderr.getvalue()
        self.assertNotIn(token, output)
        self.assertIn("0 public sponsor(s)", stdout.getvalue())

    def test_success_warns_when_lifetime_values_are_unavailable(self) -> None:
        token = FAKE_TOKEN
        with mock.patch.dict(
            sponsors.os.environ,
            {"SPONSORS_TOKEN": token},
            clear=True,
        ):
            with (
                mock.patch.object(
                    sponsors,
                    "fetch_viewer_login",
                    return_value="draphy",
                ),
                mock.patch.object(
                    sponsors,
                    "fetch_sponsorships",
                    return_value=[
                        sponsorship("1", "sponsor", "2024-01-01T00:00:00Z")
                    ],
                ),
                mock.patch.object(
                    sponsors,
                    "ensure_lifetime_values",
                    return_value=[],
                ),
                mock.patch.object(
                    sponsors,
                    "update_files",
                    return_value=(False, False),
                ),
                mock.patch.object(
                    sponsors.sys,
                    "stdout",
                    new_callable=io.StringIO,
                ) as stdout,
                mock.patch.object(
                    sponsors.sys,
                    "stderr",
                    new_callable=io.StringIO,
                ) as stderr,
            ):
                self.assertEqual(sponsors.main(), 0)

        self.assertNotIn(token, stdout.getvalue() + stderr.getvalue())
        self.assertIn("1 public sponsor(s)", stdout.getvalue())
        self.assertIn("ranking by earliest support", stderr.getvalue())

    def test_unencodable_sponsor_data_fails_cleanly(self) -> None:
        token = FAKE_TOKEN
        unencodable = UnicodeEncodeError(
            "utf-8",
            "\ud800",
            0,
            1,
            "surrogates not allowed",
        )
        with mock.patch.dict(
            sponsors.os.environ,
            {"SPONSORS_TOKEN": token},
            clear=True,
        ):
            with (
                mock.patch.object(
                    sponsors,
                    "fetch_viewer_login",
                    return_value="draphy",
                ),
                mock.patch.object(
                    sponsors,
                    "fetch_sponsorships",
                    return_value=[],
                ),
                mock.patch.object(
                    sponsors,
                    "fetch_lifetime_values",
                    return_value=[],
                ),
                mock.patch.object(
                    sponsors,
                    "update_files",
                    side_effect=unencodable,
                ),
                mock.patch.object(
                    sponsors.sys,
                    "stderr",
                    new_callable=io.StringIO,
                ) as stderr,
            ):
                self.assertEqual(sponsors.main(), 1)

        output = stderr.getvalue()
        self.assertIn("could not update sponsor files", output)
        self.assertNotIn(token, output)

    def test_success_does_not_warn_when_lifetime_values_are_present(self) -> None:
        token = FAKE_TOKEN
        with mock.patch.dict(
            sponsors.os.environ,
            {"SPONSORS_TOKEN": token},
            clear=True,
        ):
            with (
                mock.patch.object(
                    sponsors,
                    "fetch_viewer_login",
                    return_value="draphy",
                ),
                mock.patch.object(
                    sponsors,
                    "fetch_sponsorships",
                    return_value=[
                        sponsorship("1", "sponsor", "2024-01-01T00:00:00Z")
                    ],
                ),
                mock.patch.object(
                    sponsors,
                    "ensure_lifetime_values",
                    return_value=[lifetime("1", "sponsor", 500)],
                ),
                mock.patch.object(
                    sponsors,
                    "update_files",
                    return_value=(False, False),
                ),
                mock.patch.object(
                    sponsors.sys,
                    "stdout",
                    new_callable=io.StringIO,
                ),
                mock.patch.object(
                    sponsors.sys,
                    "stderr",
                    new_callable=io.StringIO,
                ) as stderr,
            ):
                self.assertEqual(sponsors.main(), 0)

        self.assertNotIn("ranking by earliest support", stderr.getvalue())


class FallbackFlowTests(unittest.TestCase):
    def test_main_survives_null_lifetime_nodes_and_ranks_by_activity(self) -> None:
        token = FAKE_TOKEN

        def fake_graphql(
            token_arg: str,
            query: str,
            variables: dict | None = None,
        ) -> dict:
            self.assertEqual(token_arg, token)
            if "ViewerLogin" in query:
                return {"viewer": {"login": "draphy"}}
            if "SponsorshipsAsMaintainer" in query:
                return {
                    "viewer": {
                        "sponsorshipsAsMaintainer": {
                            "totalCount": 2,
                            "pageInfo": {
                                "hasNextPage": False,
                                "endCursor": None,
                            },
                            "nodes": [
                                sponsorship(
                                    "1",
                                    "pablogpz",
                                    "2023-01-01T00:00:00Z",
                                ),
                                sponsorship(
                                    "2",
                                    "EA-Williams",
                                    "2024-01-01T00:00:00Z",
                                ),
                            ],
                        }
                    }
                }
            if "LifetimeSponsorshipValues" in query:
                return {
                    "viewer": {
                        "lifetimeReceivedSponsorshipValues": {
                            "totalCount": 2,
                            "pageInfo": {
                                "hasNextPage": False,
                                "endCursor": None,
                            },
                            "nodes": [None, None],
                        }
                    }
                }
            if "SponsorActivities" in query:
                return {
                    "viewer": {
                        "sponsorsActivities": {
                            "totalCount": 2,
                            "pageInfo": {
                                "hasNextPage": False,
                                "endCursor": None,
                            },
                            "nodes": [
                                activity(
                                    "1",
                                    "pablogpz",
                                    "NEW_SPONSORSHIP",
                                    "2023-01-01T00:00:00Z",
                                    50,
                                    one_time=True,
                                ),
                                activity(
                                    "2",
                                    "EA-Williams",
                                    "NEW_SPONSORSHIP",
                                    "2024-01-01T00:00:00Z",
                                    10,
                                    one_time=True,
                                ),
                            ],
                        }
                    }
                }
            raise AssertionError(f"unexpected query: {query}")

        with mock.patch.dict(
            sponsors.os.environ,
            {"SPONSORS_TOKEN": token},
            clear=True,
        ):
            with (
                mock.patch.object(
                    sponsors,
                    "graphql",
                    side_effect=fake_graphql,
                ),
                mock.patch.object(
                    sponsors,
                    "update_files",
                    return_value=(False, False),
                ) as update_files,
                mock.patch.object(
                    sponsors.sys,
                    "stdout",
                    new_callable=io.StringIO,
                ) as stdout,
                mock.patch.object(
                    sponsors.sys,
                    "stderr",
                    new_callable=io.StringIO,
                ) as stderr,
            ):
                self.assertEqual(sponsors.main(), 0)

        merged = update_files.call_args.args[0]
        self.assertEqual(
            [item.login for item in merged],
            ["pablogpz", "EA-Williams"],
        )
        self.assertEqual(
            [item.lifetime_cents for item in merged],
            [5000, 1000],
        )
        self.assertNotIn("ranking by earliest support", stderr.getvalue())
        self.assertNotIn(token, stdout.getvalue() + stderr.getvalue())


class RenderingTests(unittest.TestCase):
    def test_logo_sits_top_center_above_heading(self) -> None:
        section = sponsors.render_readme_section([sponsor("octocat", 1)])
        logo = (
            '<p align="center"><picture>'
            '<source media="(prefers-color-scheme: dark)" '
            f'srcset="{sponsors.LOGO_DARK_IMAGE}">'
            '<source media="(prefers-color-scheme: light)" '
            f'srcset="{sponsors.LOGO_LIGHT_IMAGE}">'
            f'<img src="{sponsors.LOGO_DARK_IMAGE}" '
            'width="200" height="200" alt="Draphy logo"></picture></p>'
        )

        self.assertTrue(section.startswith(f"{logo}\n\n"))
        self.assertLess(section.index(logo), section.index(sponsors.HEADING_IMAGE))

    def test_logo_uses_explicit_light_and_dark_assets(self) -> None:
        section = sponsors.render_readme_section([sponsor("octocat", 1)])

        self.assertIn(
            f'srcset="{sponsors.LOGO_DARK_IMAGE}"',
            section,
        )
        self.assertIn(
            f'srcset="{sponsors.LOGO_LIGHT_IMAGE}"',
            section,
        )
        self.assertIn(
            f'<img src="{sponsors.LOGO_DARK_IMAGE}"',
            section,
        )
        self.assertTrue((ROOT / sponsors.LOGO_DARK_IMAGE).is_file())
        self.assertTrue((ROOT / sponsors.LOGO_LIGHT_IMAGE).is_file())

    def test_readme_shows_only_top_five_with_three_rank_badges(self) -> None:
        people = [sponsor(f"user{index}", 1000 - index) for index in range(7)]

        section = sponsors.render_readme_section(people)

        for index in range(5):
            self.assertIn(f"https://github.com/user{index}", section)
            self.assertIn(f"github.com/user{index}.png", section)
        self.assertNotIn("https://github.com/user5", section)
        self.assertNotIn("https://github.com/user6", section)
        self.assertEqual(section.count('src="images/rank-'), 3)
        for rank in (1, 2, 3):
            self.assertIn(f'src="images/rank-{rank}.svg"', section)
        self.assertNotIn("rank-4.svg", section)
        self.assertNotIn("<kbd>", section)

    def test_rank_badges_use_words_instead_of_digits(self) -> None:
        people = [sponsor(f"user{index}", 1000 - index) for index in range(4)]

        section = sponsors.render_readme_section(people)

        self.assertIn('alt="Top sponsor"', section)
        self.assertIn('alt="Second sponsor"', section)
        self.assertIn('alt="Third sponsor"', section)
        self.assertNotIn('<kbd>', section)
        self.assertNotIn(">1<", section)

    def test_readme_avatar_is_live_circular_github_image(self) -> None:
        section = sponsors.render_readme_section([sponsor("octocat", 1)])

        self.assertIn("https://wsrv.nl/?url=github.com/octocat.png", section)
        self.assertIn("mask=circle", section)
        self.assertIn('width="48"', section)
        self.assertNotIn('height="48"', section)
        self.assertIn('alt="@octocat"', section)

    def test_heading_uses_one_theme_neutral_asset(self) -> None:
        section = sponsors.render_readme_section([sponsor("octocat", 1)])

        self.assertIn(
            f'<h3 align="center"><picture><img '
            f'src="{sponsors.HEADING_IMAGE}" width="280" '
            'alt="House of Draphy"></picture></h3>',
            section,
        )
        self.assertNotIn("sponsors-heading-light.svg", section)

    def test_readme_has_full_list_link_sponsor_button_and_cta(self) -> None:
        section = sponsors.render_readme_section([sponsor("octocat", 1)])

        self.assertIn(
            '<p align="center"><a href="SPONSORS.md"><picture>'
            '<source media="(prefers-color-scheme: dark)" '
            f'srcset="{sponsors.ALL_SPONSORS_DARK_IMAGE}">'
            '<source media="(prefers-color-scheme: light)" '
            f'srcset="{sponsors.ALL_SPONSORS_LIGHT_IMAGE}">'
            f'<img src="{sponsors.ALL_SPONSORS_DARK_IMAGE}" width="160" '
            'alt="See all sponsors"></picture></a></p>',
            section,
        )
        self.assertIn('src="images/sponsor-button.svg"', section)
        self.assertIn(sponsors.SPONSOR_URL, section)
        self.assertIn("If my work genuinely helps you, show some love and join the family.", section)
        self.assertIn("Thank you for keeping me building what I love.", section)
        self.assertNotIn("<table", section)
        self.assertNotIn("iframe", section)

    def test_copy_is_plain_text_for_vs_code_preview(self) -> None:
        section = sponsors.render_readme_section([sponsor("octocat", 1)])

        self.assertIn(
            '<p align="center">Thank you for keeping me building what I love.</p>',
            section,
        )
        self.assertIn(
            '<p align="center"><sub>If my work genuinely helps you, show some love and join the family.</sub></p>',
            section,
        )
        self.assertNotIn("<br>", section)
        self.assertNotIn(r"$\color", section)
        self.assertNotIn(r"\textsf", section)
        self.assertNotIn("<math", section)

    def test_ranking_note_sits_under_the_avatars(self) -> None:
        section = sponsors.render_readme_section([sponsor("octocat", 1)])

        self.assertIn(
            '<p align="center"><sub><sub>'
            "ⓘ Ranked by GitHub lifetime support.</sub></sub></p>",
            section,
        )
        self.assertLess(
            section.index(sponsors.RANK_NOTE),
            section.index(sponsors.ALL_SPONSORS_DARK_IMAGE),
        )

    def test_ranking_note_falls_back_to_earliest_support(self) -> None:
        section = sponsors.render_readme_section([sponsor("octocat", 0)])

        self.assertIn(sponsors.FALLBACK_RANK_NOTE, section)
        self.assertNotIn(sponsors.RANK_NOTE, section)

    def test_ranking_note_uses_lifetime_when_any_total_is_known(self) -> None:
        section = sponsors.render_readme_section(
            [sponsor("octocat", 0), sponsor("hubot", 1)]
        )

        self.assertIn(sponsors.RANK_NOTE, section)
        self.assertNotIn(sponsors.FALLBACK_RANK_NOTE, section)

    def test_social_footer_has_clickable_profile_links(self) -> None:
        section = sponsors.render_readme_section([sponsor("octocat", 1)])

        for label, url, stem in sponsors.SOCIAL_LINKS:
            self.assertIn(
                f'<a href="{url}"><picture>'
                '<source media="(prefers-color-scheme: dark)" '
                f'srcset="{stem}-dark.svg">'
                '<source media="(prefers-color-scheme: light)" '
                f'srcset="{stem}-light.svg">'
                f'<img src="{stem}-dark.svg" align="middle" '
                f'alt="{label}"></picture></a>',
                section,
            )
        separator = (
            f'<picture><img src="{sponsors.FOOTER_SEPARATOR}" '
            'align="middle" alt=""></picture>'
        )
        self.assertEqual(
            section.count(separator),
            len(sponsors.SOCIAL_LINKS) - 1,
        )
        self.assertIn('<p align="center"><a href="https://draphy.org/">', section)
        self.assertNotIn("·", section)
        self.assertNotIn(" | ", section)
        self.assertNotIn("npm", section)

        full = sponsors.render_sponsors_md_block([sponsor("octocat", 1)])
        for _, url, _ in sponsors.SOCIAL_LINKS:
            self.assertIn(f'href="{url}"', full)

    def test_footer_separator_is_an_aligned_svg(self) -> None:
        path = ROOT / sponsors.FOOTER_SEPARATOR
        root = ET.parse(path).getroot()
        circle = root.find("{http://www.w3.org/2000/svg}circle")

        self.assertEqual(root.get("width"), "8")
        self.assertEqual(root.get("height"), "20")
        self.assertIsNotNone(circle)
        assert circle is not None
        self.assertEqual(circle.get("cx"), "4")
        self.assertEqual(circle.get("cy"), "11")
        self.assertEqual(circle.get("r"), "2.5")
        self.assertEqual(circle.get("fill"), "#8b949e")

    def test_small_text_assets_are_theme_specific_green(self) -> None:
        section = sponsors.render_readme_section([sponsor("octocat", 1)])
        stems = [
            "images/all-sponsors",
            *(stem for _, _, stem in sponsors.SOCIAL_LINKS),
        ]

        for stem in stems:
            with self.subTest(stem=stem):
                light_path = ROOT / f"{stem}-light.svg"
                dark_path = ROOT / f"{stem}-dark.svg"
                self.assertTrue(light_path.is_file())
                self.assertTrue(dark_path.is_file())
                self.assertIn("#357a24", light_path.read_text(encoding="utf-8"))
                self.assertIn("#8ad151", dark_path.read_text(encoding="utf-8"))
                self.assertIn(f'srcset="{stem}-dark.svg"', section)
                self.assertIn(f'srcset="{stem}-light.svg"', section)
                self.assertNotIn(f'src="{stem}.svg"', section)

        # 13px labels need WCAG AA normal-text contrast in their own theme.
        self.assertGreaterEqual(
            contrast_ratio("#357a24", "#ffffff"),
            4.5,
        )
        self.assertGreaterEqual(
            contrast_ratio("#8ad151", "#0d1117"),
            4.5,
        )

    def test_empty_readme_state_still_shows_sponsor_button(self) -> None:
        section = sponsors.render_readme_section([])

        self.assertIn(
            '<p align="center">No sponsors yet. You can be the first.</p>',
            section,
        )
        self.assertIn(sponsors.SPONSOR_URL, section)
        self.assertNotIn("rank-", section)
        self.assertNotIn(sponsors.RANK_NOTE, section)
        self.assertNotIn("See all sponsors", section)

    def test_sponsors_md_lists_everyone_with_avatar_and_link(self) -> None:
        people = [sponsor("user0", 300), sponsor("user1", 200)]

        block = sponsors.render_sponsors_md_block(people)

        self.assertIn('href="https://github.com/user0"', block)
        self.assertIn('href="https://github.com/user1"', block)
        self.assertNotIn("1. <a", block)
        self.assertNotIn("[@user0]", block)
        self.assertNotIn("See all sponsors", block)
        self.assertIn("mask=circle", block)
        self.assertIn('width="48"', block)
        self.assertNotIn('height="48"', block)
        self.assertEqual(block.count('src="images/rank-'), 2)

    def test_sponsors_md_chunks_the_full_list_into_rows(self) -> None:
        people = [sponsor(f"user{index}", 1000 - index) for index in range(13)]

        block = sponsors.render_sponsors_md_block(people)

        self.assertEqual(block.count('<p align="center">\n'), 3)
        self.assertIn("https://github.com/user12", block)

    def test_sponsors_md_uses_the_same_design_as_readme(self) -> None:
        people = [sponsor("user0", 300), sponsor("user1", 200)]
        readme = sponsors.render_readme_section(people)
        full = sponsors.render_sponsors_md_block(people)

        for shared in (
            sponsors.LOGO_DARK_IMAGE,
            sponsors.LOGO_LIGHT_IMAGE,
            sponsors.HEADING_IMAGE,
            sponsors.SPONSOR_BUTTON_IMAGE,
            "Thank you for keeping me building what I love.",
            sponsors.RANK_NOTE,
            "If my work genuinely helps you, show some love and join the family.",
        ):
            self.assertIn(shared, readme)
            self.assertIn(shared, full)
        self.assertIn(sponsors.ALL_SPONSORS_DARK_IMAGE, readme)
        self.assertIn(sponsors.ALL_SPONSORS_LIGHT_IMAGE, readme)
        self.assertNotIn(sponsors.ALL_SPONSORS_DARK_IMAGE, full)
        self.assertNotIn(sponsors.ALL_SPONSORS_LIGHT_IMAGE, full)

    def test_empty_sponsors_md_state_matches_the_design(self) -> None:
        block = sponsors.render_sponsors_md_block([])

        self.assertIn(
            '<p align="center">No sponsors yet. You can be the first.</p>',
            block,
        )
        self.assertIn(sponsors.SPONSOR_BUTTON_IMAGE, block)
        self.assertNotIn("rank-", block)
        self.assertNotIn(sponsors.RANK_NOTE, block)
        self.assertNotIn("See all sponsors", block)

    def test_rendered_image_assets_exist(self) -> None:
        section = sponsors.render_readme_section([sponsor("octocat", 1)])
        paths = re.findall(r'(?:src|srcset)="(images/[^"]+)"', section)

        self.assertTrue(paths)
        for path in paths:
            self.assertTrue((ROOT / path).is_file(), path)

    def test_heading_asset_is_large_text_with_contrast_safe_green(self) -> None:
        text = (ROOT / sponsors.HEADING_IMAGE).read_text(encoding="utf-8")

        self.assertIn('font-size="28"', text)
        self.assertIn('font-weight="700"', text)
        self.assertIn("#478728", text)
        self.assertIn("#579b30", text)
        self.assertNotIn("-light.svg", text)

        # 28px bold qualifies as WCAG large text, so 3:1 is the AA threshold.
        for color in ("#478728", "#579b30"):
            with self.subTest(color=color):
                self.assertGreaterEqual(
                    contrast_ratio(color, "#ffffff"),
                    3.0,
                )
                self.assertGreaterEqual(
                    contrast_ratio(color, "#0d1117"),
                    3.0,
                )

    def test_obsolete_text_images_are_gone(self) -> None:
        for name in (
            "all-sponsors.svg",
            "link-email.svg",
            "link-linkedin.svg",
            "link-website.svg",
            "link-x.svg",
            "sponsors-heading-light.svg",
        ):
            with self.subTest(name=name):
                self.assertFalse((ROOT / "images" / name).exists())

    def test_avatar_url_escapes_login(self) -> None:
        url = sponsors.avatar_url("foo&bar")

        self.assertIn("github.com/foo%26bar.png", url)

    def test_profile_url_escapes_login(self) -> None:
        self.assertEqual(
            sponsors.profile_url("foo&bar"),
            "https://github.com/foo%26bar",
        )

    def test_sponsor_login_is_html_escaped(self) -> None:
        login = 'a" onmouseover="alert(1)'

        section = sponsors.render_readme_section([sponsor(login, 1)])

        self.assertNotIn('onmouseover="', section)
        self.assertIn("onmouseover=&quot;", section)
        self.assertIn("&quot;", section)


class SvgAssetTests(unittest.TestCase):
    def test_svg_assets_are_static_and_use_internal_references(self) -> None:
        paths = sorted((ROOT / "images").glob("*.svg"))
        self.assertTrue(paths)

        for path in paths:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                ET.fromstring(text)
                self.assertIn('xmlns="http://www.w3.org/2000/svg"', text)

                for pattern in (
                    r"<script\b",
                    r"<style\b",
                    r"<foreignObject\b",
                    r"<image\b",
                    r"<animate\b",
                    r"<animateTransform\b",
                    r"<animateMotion\b",
                    r"<set\b",
                ):
                    self.assertIsNone(
                        re.search(pattern, text, re.IGNORECASE),
                        f"{path.name}: {pattern}",
                    )

                self.assertIsNone(
                    re.search(r"\bon[a-z]+\s*=", text, re.IGNORECASE),
                    f"{path.name}: event handler",
                )

                for match in re.finditer(
                    r'(?:href|xlink:href)\s*=\s*"([^"]*)"',
                    text,
                    re.IGNORECASE,
                ):
                    self.assertTrue(
                        match.group(1).startswith("#"),
                        f"{path.name}: external reference",
                    )

                for match in re.finditer(
                    r"url\(\s*['\"]?([^'\")]+)",
                    text,
                    re.IGNORECASE,
                ):
                    self.assertTrue(
                        match.group(1).startswith("#"),
                        f"{path.name}: external url()",
                    )

    def test_lucide_license_notice_is_present(self) -> None:
        license_text = (ROOT / "LICENSES/Lucide.txt").read_text(
            encoding="utf-8"
        )
        self.assertIn("ISC License", license_text)
        self.assertIn(
            "Copyright (c) 2026 Lucide Icons and Contributors",
            license_text,
        )

        for name in ("rank-1.svg", "rank-3.svg"):
            svg = (ROOT / "images" / name).read_text(encoding="utf-8")
            self.assertIn("LICENSES/Lucide.txt", svg)


class LogoImageTests(unittest.TestCase):
    EXPECTED_CHUNKS = (
        b"VP8X",
        b"ALPH",
        b"VP8 ",
    )
    EXPECTED_IMAGES = {
        sponsors.LOGO_DARK_IMAGE: (
            (1080, 1080),
            {
                b"VP8X": "1530ef1cd4ee5ef4ced6fffb4102e524011884d95b61d430303e726f5c05088f",
                b"ALPH": "aec1b20438e436c6a46716c7429ad3b789852e1dac8551787d9bded9c66ad160",
                b"VP8 ": "afa58e3fc88c6a4161328e3b3a6e64fd97ebef7331a67a9fc88d5ab6a26c8d00",
            },
        ),
        sponsors.LOGO_LIGHT_IMAGE: (
            (506, 506),
            {
                b"VP8X": "5a3d11f86a441ec27543bcf5a650e758b9edad33fbd00031f02a778ee2c297bf",
                b"ALPH": "0a74e46fb312ac254e4782fee7b932f2582710546779dd571f012ddc8c2e7be7",
                b"VP8 ": "3dcc99ed5c0dc1e9859035cc7879029323efeefae4f69c9ef36558220973d346",
            },
        ),
    }

    def test_logo_images_are_clean_webp(self) -> None:
        for image, (size, hashes) in self.EXPECTED_IMAGES.items():
            data = (ROOT / image).read_bytes()
            with self.subTest(image=image):
                self.assertEqual(data[:4], b"RIFF")
                self.assertEqual(data[8:12], b"WEBP")
                self.assertEqual(
                    int.from_bytes(data[4:8], "little"),
                    len(data) - 8,
                )

                chunks: list[tuple[bytes, bytes]] = []
                position = 12
                while position + 8 <= len(data):
                    fourcc = data[position : position + 4]
                    chunk_size = int.from_bytes(
                        data[position + 4 : position + 8],
                        "little",
                    )
                    payload = data[position + 8 : position + 8 + chunk_size]
                    chunks.append((fourcc, payload))
                    position += 8 + chunk_size + (chunk_size & 1)

                self.assertEqual(position, len(data))
                self.assertEqual(
                    tuple(fourcc for fourcc, _ in chunks),
                    self.EXPECTED_CHUNKS,
                )

                vp8x = dict(chunks)[b"VP8X"]
                self.assertEqual(len(vp8x), 10)
                self.assertEqual(
                    vp8x[0],
                    0x10,
                )  # alpha only; no ICC, EXIF, or XMP
                self.assertEqual(
                    (
                        int.from_bytes(vp8x[4:7], "little") + 1,
                        int.from_bytes(vp8x[7:10], "little") + 1,
                    ),
                    size,
                )
                self.assertGreaterEqual(
                    min(size),
                    sponsors.LOGO_SIZE * 2,
                    "logo must stay sharp on HiDPI displays",
                )

                for fourcc, payload in chunks:
                    self.assertEqual(
                        hashlib.sha256(payload).hexdigest(),
                        hashes[fourcc],
                    )


class MarkerTests(unittest.TestCase):
    def test_replaces_only_the_marker_block(self) -> None:
        text = (
            "# Title\n\n"
            f"{sponsors.START}\nold\n{sponsors.END}\n\n"
            "Footer\n"
        )

        updated = sponsors.replace_marker_block(text, "new")

        self.assertTrue(updated.startswith("# Title\n\n"))
        self.assertTrue(updated.endswith("Footer\n"))
        self.assertIn(f"{sponsors.START}\nnew\n{sponsors.END}", updated)
        self.assertNotIn("old", updated)

    def test_requires_exactly_one_marker_pair(self) -> None:
        text = f"{sponsors.START}\nold\n{sponsors.END}\n"

        with self.assertRaises(sponsors.SponsorsError):
            sponsors.replace_marker_block("# No markers\n", "new")
        with self.assertRaises(sponsors.SponsorsError):
            sponsors.replace_marker_block(
                text + f"{sponsors.START}\n{sponsors.END}\n",
                "new",
            )
        with self.assertRaises(sponsors.SponsorsError):
            sponsors.replace_marker_block(
                f"{sponsors.END}\nold\n{sponsors.START}\n",
                "new",
            )

    def test_adds_trailing_newline(self) -> None:
        text = f"{sponsors.START}\nold\n{sponsors.END}"

        updated = sponsors.replace_marker_block(text, "new")

        self.assertTrue(updated.endswith("\n"))


class UpdateFilesTests(unittest.TestCase):
    def test_updates_both_files_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            readme = root / "README.md"
            sponsors_md = root / "SPONSORS.md"
            readme.write_text(
                "# Profile\n\n"
                f"{sponsors.START}\nold\n{sponsors.END}\n",
                encoding="utf-8",
            )

            with (
                mock.patch.object(sponsors, "README", readme),
                mock.patch.object(sponsors, "SPONSORS_MD", sponsors_md),
            ):
                changed = sponsors.update_files([sponsor("octocat", 100)])
                second = sponsors.update_files([sponsor("octocat", 100)])

            self.assertEqual(changed, (True, True))
            self.assertEqual(second, (False, False))
            readme_text = readme.read_text(encoding="utf-8")
            self.assertIn(sponsors.HEADING_IMAGE, readme_text)
            self.assertIn("@octocat", readme_text)
            sponsors_text = sponsors_md.read_text(encoding="utf-8")
            self.assertTrue(sponsors_text.startswith(f"{sponsors.START}\n"))
            self.assertIn(sponsors.HEADING_IMAGE, sponsors_text)
            self.assertIn("@octocat", sponsors_text)
            self.assertNotIn("[@octocat]", sponsors_text)
            self.assertTrue(sponsors_text.endswith("\n"))

    def test_invalid_sponsors_markers_do_not_touch_readme(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            readme = root / "README.md"
            sponsors_md = root / "SPONSORS.md"
            original = f"# Profile\n\n{sponsors.START}\nold\n{sponsors.END}\n"
            readme.write_text(original, encoding="utf-8")
            sponsors_md.write_text("# Missing markers\n", encoding="utf-8")

            with (
                mock.patch.object(sponsors, "README", readme),
                mock.patch.object(sponsors, "SPONSORS_MD", sponsors_md),
            ):
                with self.assertRaises(sponsors.SponsorsError):
                    sponsors.update_files([sponsor("octocat", 100)])

            self.assertEqual(
                readme.read_text(encoding="utf-8"),
                original,
            )

    def test_atomic_write_preserves_file_mode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "README.md"
            path.write_text("old", encoding="utf-8")
            path.chmod(0o640)

            self.assertTrue(sponsors.write_if_changed(path, "new"))

            self.assertEqual(path.read_text(encoding="utf-8"), "new")
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)


class GeneratedFileTests(unittest.TestCase):
    def test_generated_files_use_the_theme_specific_logo(self) -> None:
        for name in ("README.md", "SPONSORS.md"):
            text = (ROOT / name).read_text(encoding="utf-8")
            with self.subTest(path=name):
                self.assertIn(sponsors.LOGO_DARK_IMAGE, text)
                self.assertIn(sponsors.LOGO_LIGHT_IMAGE, text)
                self.assertLess(
                    text.index(sponsors.LOGO_DARK_IMAGE),
                    text.index(sponsors.HEADING_IMAGE),
                )
                self.assertIn(sponsors.FOOTER_SEPARATOR, text)
                self.assertIn(
                    f'<picture><img src="{sponsors.FOOTER_SEPARATOR}" '
                    'align="middle" alt=""></picture>',
                    text,
                )
                self.assertNotIn("·", text)
                self.assertNotIn("sponsors-heading-light.svg", text)

    def test_checked_in_files_contain_no_secrets_or_amounts(self) -> None:
        for name in ("README.md", "SPONSORS.md"):
            text = (ROOT / name).read_text(encoding="utf-8")
            with self.subTest(path=name):
                self.assertEqual(text.count(sponsors.START), 1)
                self.assertEqual(text.count(sponsors.END), 1)
                self.assertNotIn("SPONSORS_TOKEN", text)
                self.assertNotIn("ghp_", text)
                self.assertNotIn("github_pat_", text)
                self.assertNotIn("amountInCents", text)
                self.assertNotIn("lifetime_cents", text)


class WorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = (
            ROOT / ".github/workflows/sponsors.yml"
        ).read_text(encoding="utf-8")

    def test_actions_are_pinned_to_full_commit_shas(self) -> None:
        uses = re.findall(
            r"^\s*-?\s*uses:\s*(\S+)",
            self.workflow,
            re.MULTILINE,
        )

        self.assertTrue(uses)
        for action in uses:
            self.assertRegex(action, r"^[^@\s]+@[0-9a-f]{40}$")

    def test_only_schedule_and_manual_triggers(self) -> None:
        self.assertIn("schedule:", self.workflow)
        self.assertIn("workflow_dispatch:", self.workflow)
        self.assertNotIn("pull_request", self.workflow)

    def test_sponsors_token_is_only_passed_once(self) -> None:
        self.assertEqual(
            self.workflow.count("${{ secrets.SPONSORS_TOKEN }}"),
            1,
        )
        self.assertIn(
            "SPONSORS_TOKEN: ${{ secrets.SPONSORS_TOKEN }}",
            self.workflow,
        )

    def test_workflow_runs_tests_and_has_a_timeout(self) -> None:
        self.assertIn(
            "python -m unittest discover -s tests",
            self.workflow,
        )
        self.assertIn("timeout-minutes:", self.workflow)

    def test_workflow_has_minimal_write_permission(self) -> None:
        self.assertIn("permissions:\n  contents: read\n", self.workflow)
        self.assertIn(
            "permissions:\n      contents: write # required",
            self.workflow,
        )
        self.assertNotIn("write-all", self.workflow)

    def test_commit_only_stages_generated_files(self) -> None:
        self.assertIn("git add -- README.md SPONSORS.md", self.workflow)
        self.assertIn("git diff --cached --check", self.workflow)
        self.assertLess(
            self.workflow.index("git add -- README.md SPONSORS.md"),
            self.workflow.index("git diff --cached --check"),
        )
        self.assertNotIn("git add -A", self.workflow)
        self.assertNotIn("git add .", self.workflow)

    def test_read_only_tests_run_before_the_write_job(self) -> None:
        self.assertIn("  test:\n", self.workflow)
        self.assertIn("needs: test", self.workflow)
        self.assertIn("persist-credentials: false", self.workflow)

    def test_job_allows_schedule_and_default_branch_dispatch(self) -> None:
        self.assertIn(
            "if: github.event_name == 'schedule' || "
            "(github.ref_type == 'branch' && "
            "github.ref_name == github.event.repository.default_branch)",
            self.workflow,
        )


class TestsWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = (
            ROOT / ".github/workflows/tests.yml"
        ).read_text(encoding="utf-8")

    def test_runs_on_pull_request_and_push(self) -> None:
        self.assertIn("pull_request:", self.workflow)
        self.assertIn("push:", self.workflow)
        self.assertIn("- main", self.workflow)

    def test_uses_read_only_permissions(self) -> None:
        self.assertIn("permissions:\n  contents: read\n", self.workflow)
        self.assertNotIn("contents: write", self.workflow)

    def test_actions_are_pinned_to_full_commit_shas(self) -> None:
        uses = re.findall(
            r"^\s*-?\s*uses:\s*(\S+)",
            self.workflow,
            re.MULTILINE,
        )

        self.assertTrue(uses)
        for action in uses:
            self.assertRegex(action, r"^[^@\s]+@[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
