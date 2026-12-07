#!/usr/bin/env python3
"""Update the sponsor sections in README.md and SPONSORS.md.

The workflow must provide a classic personal access token for the personal
account that owns the GitHub Sponsors profile as ``SPONSORS_TOKEN``. The
token needs the ``read:user`` and ``read:org`` scopes; GitHub returns an
``INSUFFICIENT_SCOPES`` error for sponsorship timestamps and payment sources
without ``read:user``, and for the organization branches of the sponsor
unions without ``read:org``.

The queries use ``viewer``, so the token must belong to the sponsored
personal account itself. Sponsorships received by an organization account
are not supported, but organization sponsors are.

GitHub sometimes returns null nodes from ``lifetimeReceivedSponsorshipValues``
even when the token has the required scopes. The script falls back to the
sponsor activity log to estimate lifetime totals in that case, and finally
ranks by earliest sponsorship if no totals are available at all.
"""

from __future__ import annotations

import html
import http.client
import json
import os
import re
import stat
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from calendar import monthrange
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
SPONSORS_MD = ROOT / "SPONSORS.md"
GRAPHQL_URL = "https://api.github.com/graphql"
API_TIMEOUT = 30
MAX_PAGES = 100
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_ERROR_DETAIL = 500
EXPECTED_LOGIN = "draphy"
START = "<!-- sponsors:start -->"
END = "<!-- sponsors:end -->"
SPONSOR_URL = "https://github.com/sponsors/draphy"
SPONSOR_LIMIT = 5
SPONSORS_PER_ROW = 5
RANK_LIMIT = 3
MISSING_DATE = "9999-12-31T23:59:59Z"
TOKEN_PATTERN = re.compile(r"(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]+")
SCOPE_DETAIL_PATTERN = re.compile(
    r"\s*but your token has only been granted.*",
    re.IGNORECASE | re.DOTALL,
)

# The logo is theme-specific: the circuit-board artwork is used on dark pages
# and the simple bright mark is used on light pages. Keep both names explicit
# so neither file is mistaken for a theme-neutral asset.
LOGO_DARK_IMAGE = "images/draphy-logo-dark.webp"
LOGO_LIGHT_IMAGE = "images/draphy-logo-light.webp"
LOGO_SIZE = 200
LOGO_ALT = "Draphy logo"
HEADING_IMAGE = "images/sponsors-heading.svg"
SPONSOR_BUTTON_IMAGE = "images/sponsor-button.svg"
ALL_SPONSORS_DARK_IMAGE = "images/all-sponsors-dark.svg"
ALL_SPONSORS_LIGHT_IMAGE = "images/all-sponsors-light.svg"
FOOTER_SEPARATOR = "images/footer-dot.svg"
RANK_BADGES = {
    1: ("images/rank-1.svg", "Top sponsor"),
    2: ("images/rank-2.svg", "Second sponsor"),
    3: ("images/rank-3.svg", "Third sponsor"),
}

GRATITUDE = "Thank you for keeping me building what I love."
CTA = "If my work genuinely helps you, show some love and join the family."
EMPTY = "No sponsors yet. You can be the first."
RANK_NOTE = "ⓘ Ranked by GitHub lifetime support."
FALLBACK_RANK_NOTE = "ⓘ Ranked by earliest GitHub support."
SOCIAL_LINKS = (
    ("draphy.org", "https://draphy.org/", "images/link-website"),
    ("david@draphy.org", "mailto:david@draphy.org", "images/link-email"),
    ("X", "https://x.com/draphyofficial", "images/link-x"),
    ("LinkedIn", "https://www.linkedin.com/in/draphy", "images/link-linkedin"),
)


@dataclass(frozen=True)
class Sponsor:
    id: str
    login: str
    lifetime_cents: int = 0
    first_sponsored_at: str = ""
    # Patreon payments are not included in lifetimeReceivedSponsorshipValues.
    # Track whether the sponsor has at least one GitHub-funded sponsorship so
    # an all-Patreon sponsor list is not mistaken for a missing-scope error.
    has_github_payment: bool = True


VIEWER_QUERY = """
query ViewerLogin {
  viewer {
    login
  }
}
"""

# activeOnly: false intentionally keeps former public sponsors on the wall.
# GitHub's default is true; change this to true to show only current sponsors.
# privacyLevel is requested as a second line of defense: merge_sponsors only
# accepts explicitly public nodes even though the query already filters them.
SPONSORSHIPS_QUERY = """
query SponsorshipsAsMaintainer($after: String) {
  viewer {
    sponsorshipsAsMaintainer(
      first: 100
      after: $after
      includePrivate: false
      activeOnly: false
    ) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes {
        createdAt
        paymentSource
        privacyLevel
        sponsorEntity {
          __typename
          ... on User { id login }
          ... on Organization { id login }
        }
      }
    }
  }
}
"""

LIFETIME_QUERY = """
query LifetimeSponsorshipValues($after: String) {
  viewer {
    lifetimeReceivedSponsorshipValues(first: 100, after: $after) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes {
        amountInCents
        sponsor {
          __typename
          ... on User { id login }
          ... on Organization { id login }
        }
      }
    }
  }
}
"""

# Fallback for lifetime totals. GitHub can return null nodes from
# lifetimeReceivedSponsorshipValues even with the correct scopes. The activity
# log lets us rebuild an estimate from tier prices and event timestamps.
ACTIVITIES_QUERY = """
query SponsorActivities($after: String) {
  viewer {
    sponsorsActivities(
      first: 100
      after: $after
      period: ALL
      includePrivate: true
      orderBy: { field: TIMESTAMP, direction: ASC }
    ) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes {
        action
        timestamp
        paymentSource
        sponsorsTier {
          monthlyPriceInDollars
          isOneTime
        }
        sponsor {
          __typename
          ... on User { id login }
          ... on Organization { id login }
        }
      }
    }
  }
}
"""


class SponsorsError(RuntimeError):
    """Raised when sponsor data cannot be fetched or rendered."""


def _safe_message(text: str, token: str) -> str:
    """Collapse and redact API details before they reach CI logs."""
    text = text[: MAX_ERROR_DETAIL * 4]
    text = SCOPE_DETAIL_PATTERN.sub(
        " but the token is missing a required scope.",
        text,
    )
    if token:
        text = text.replace(token, "[redacted]")
    text = TOKEN_PATTERN.sub("[redacted]", text)
    return " ".join(text.split())[:MAX_ERROR_DETAIL]


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so the PAT is never forwarded to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SponsorsError(
            f"GitHub GraphQL redirect blocked: HTTP {code}"
        )


def _open_graphql(request: urllib.request.Request) -> Any:
    opener = urllib.request.build_opener(_NoRedirectHandler)
    return opener.open(request, timeout=API_TIMEOUT)


def graphql(
    token: str,
    query: str,
    variables: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = json.dumps({"query": query, "variables": variables or {}}).encode()
    request = urllib.request.Request(
        GRAPHQL_URL,
        data=payload,
        headers={
            "Authorization": f"bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "draphy-sponsors",
        },
        method="POST",
    )
    try:
        with _open_graphql(request) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read(MAX_ERROR_DETAIL * 4 + 1).decode(
                "utf-8",
                errors="replace",
            )
        except (OSError, http.client.HTTPException):
            detail = ""
        message = _safe_message(detail, token)
        if exc.code in (401, 403):
            message = (
                f"{message} (check SPONSORS_TOKEN)"
                if message
                else "check SPONSORS_TOKEN"
            )
        raise SponsorsError(f"GitHub GraphQL HTTP {exc.code}: {message}") from exc
    except urllib.error.URLError as exc:
        reason = _safe_message(str(exc.reason), token)
        raise SponsorsError(f"GitHub GraphQL request failed: {reason}") from exc
    except (OSError, http.client.HTTPException) as exc:
        reason = _safe_message(str(exc), token)
        raise SponsorsError(f"GitHub GraphQL request failed: {reason}") from exc

    if len(raw) > MAX_RESPONSE_BYTES:
        raise SponsorsError("GitHub GraphQL response is too large")

    try:
        result = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise SponsorsError("GitHub GraphQL returned invalid JSON") from exc

    if not isinstance(result, dict):
        raise SponsorsError("GitHub GraphQL returned non-object JSON")

    errors = result.get("errors")
    if errors:
        if not isinstance(errors, list):
            raise SponsorsError("GitHub GraphQL returned malformed errors")
        messages = "; ".join(
            _safe_message(str(error.get("message", "unknown error")), token)
            for error in errors
            if isinstance(error, dict)
        )
        if not messages:
            messages = "unknown error"
        # Each message is already bounded, but the list itself can be large.
        messages = messages[:MAX_ERROR_DETAIL]
        raise SponsorsError(f"GitHub GraphQL error: {messages}")

    data = result.get("data")
    if not isinstance(data, dict):
        raise SponsorsError("GitHub GraphQL response has no data")
    return data


def fetch_viewer_login(token: str) -> str:
    data = graphql(token, VIEWER_QUERY)
    viewer = data.get("viewer")
    if not isinstance(viewer, dict):
        raise SponsorsError("Missing GraphQL field: viewer")
    login = viewer.get("login")
    if not isinstance(login, str) or not login:
        raise SponsorsError("GitHub GraphQL returned no viewer login")
    return login


def fetch_connection(
    token: str,
    query: str,
    path: tuple[str, ...],
    *,
    require_nodes: bool = False,
    require_usable: bool = True,
    usable: Callable[[dict[str, Any]], bool] | None = None,
) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    after: str | None = None
    seen_cursors: set[str] = set()
    page_count = 0
    total_count: int | None = None
    raw_count = 0
    usable_count = 0
    while True:
        page_count += 1
        if page_count > MAX_PAGES:
            raise SponsorsError(
                f"GraphQL pagination exceeded {MAX_PAGES} pages"
            )
        data = graphql(token, query, {"after": after})
        value: Any = data
        for key in path:
            if not isinstance(value, dict) or key not in value:
                raise SponsorsError(f"Missing GraphQL field: {'.'.join(path)}")
            value = value[key]
        if not isinstance(value, dict):
            raise SponsorsError(f"Unexpected GraphQL value: {'.'.join(path)}")

        page_nodes = value.get("nodes")
        page_info = value.get("pageInfo")
        if not isinstance(page_nodes, list) or not isinstance(page_info, dict):
            raise SponsorsError(f"Malformed GraphQL connection: {'.'.join(path)}")

        if require_nodes:
            page_total = value.get("totalCount")
            if type(page_total) is not int or page_total < 0:
                raise SponsorsError(
                    f"Malformed GraphQL totalCount: {'.'.join(path)}"
                )
            if total_count is None:
                total_count = page_total

        raw_count += len(page_nodes)
        for node in page_nodes:
            if not isinstance(node, dict):
                continue
            nodes.append(node)
            if usable is None or usable(node):
                usable_count += 1
        has_next_page = page_info.get("hasNextPage")
        if not isinstance(has_next_page, bool):
            raise SponsorsError(
                f"Malformed GraphQL pageInfo: {'.'.join(path)}"
            )
        if not has_next_page:
            break

        after = page_info.get("endCursor")
        if not isinstance(after, str) or not after:
            raise SponsorsError("GraphQL pagination is missing endCursor")
        if after in seen_cursors:
            raise SponsorsError("GraphQL pagination returned a repeated cursor")
        seen_cursors.add(after)

    # A positive count with zero usable nodes usually means the response was
    # filtered or malformed. Some connections (notably lifetime sponsorship
    # values) legitimately contain null nodes, so callers can opt out.
    if require_nodes and total_count is not None:
        if require_usable and total_count and not usable_count:
            raise SponsorsError(
                "GraphQL connection returned no usable nodes despite "
                f"totalCount: {'.'.join(path)}"
            )
        if raw_count < total_count:
            raise SponsorsError(
                "GraphQL connection returned fewer nodes than totalCount: "
                f"{'.'.join(path)}"
            )

    return nodes


def fetch_sponsorships(token: str) -> list[dict[str, Any]]:
    return fetch_connection(
        token,
        SPONSORSHIPS_QUERY,
        ("viewer", "sponsorshipsAsMaintainer"),
        require_nodes=True,
        usable=lambda node: (
            _is_public_sponsorship(node)
            and _entity(node, "sponsorEntity") is not None
        ),
    )


def fetch_lifetime_values(token: str) -> list[dict[str, Any]]:
    return fetch_connection(
        token,
        LIFETIME_QUERY,
        ("viewer", "lifetimeReceivedSponsorshipValues"),
        require_nodes=True,
        require_usable=False,
        usable=lambda node: (
            _entity(node, "sponsor") is not None
            and type(node.get("amountInCents")) is int
            and node["amountInCents"] >= 0
        ),
    )


def fetch_sponsor_activities(token: str) -> list[dict[str, Any]]:
    return fetch_connection(
        token,
        ACTIVITIES_QUERY,
        ("viewer", "sponsorsActivities"),
        require_nodes=True,
        require_usable=False,
    )


def _entity(node: Any, key: str) -> tuple[str, str] | None:
    if not isinstance(node, dict):
        return None
    entity = node.get(key)
    if not isinstance(entity, dict):
        return None
    sponsor_id = entity.get("id")
    login = entity.get("login")
    if not isinstance(sponsor_id, str) or not sponsor_id:
        return None
    if not isinstance(login, str) or not login:
        return None
    return sponsor_id, login


def _earlier(left: str, right: str) -> bool:
    return (left or MISSING_DATE) < (right or MISSING_DATE)


def _is_public_sponsorship(node: Any) -> bool:
    """Return True only for explicitly public sponsorships.

    The GraphQL query already asks GitHub to exclude private sponsorships.
    This check is a second line of defense so a private node can never reach
    the renderer if the API filter is ignored, changed, or bypassed.
    """
    return (
        isinstance(node, dict)
        and node.get("privacyLevel") == "PUBLIC"
    )


def _has_github_payment(node: dict[str, Any]) -> bool:
    """Return False only when every payment is explicitly Patreon-funded.

    Patreon payments are excluded from lifetimeReceivedSponsorshipValues, so a
    Patreon-only sponsor legitimately has no lifetime total. A null source is
    treated as GitHub-funded to preserve the missing-scope check for older
    sponsorships where the field is absent.
    """
    return node.get("paymentSource") != "PATREON"


def _sort_key(sponsor: Sponsor) -> tuple[int, str, str]:
    return (
        -sponsor.lifetime_cents,
        sponsor.first_sponsored_at or MISSING_DATE,
        sponsor.login.lower(),
    )


def _lifetime_totals(
    lifetime_values: Iterable[dict[str, Any]],
) -> dict[str, int]:
    totals: dict[str, int] = {}
    for node in lifetime_values:
        entity = _entity(node, "sponsor")
        if entity is None:
            continue
        sponsor_id, _login = entity
        amount = node.get("amountInCents")
        # bool is an int subclass, so use an exact type check.
        if type(amount) is int and amount >= 0:
            totals[sponsor_id] = amount
    return totals


def _public_github_sponsor_ids(
    sponsorships: Iterable[dict[str, Any]],
) -> set[str]:
    sponsor_ids: set[str] = set()
    for node in sponsorships:
        if not _is_public_sponsorship(node):
            continue
        entity = _entity(node, "sponsorEntity")
        if entity is not None and _has_github_payment(node):
            sponsor_ids.add(entity[0])
    return sponsor_ids


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _add_months(value: datetime, months: int) -> datetime:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def _monthly_charges(since: datetime, until: datetime) -> int:
    if until <= since:
        return 1
    months = (until.year - since.year) * 12 + (until.month - since.month)
    if _add_months(since, months) < until:
        months += 1
    return max(1, months)


def _activity_sort_key(node: Any) -> datetime:
    if isinstance(node, dict):
        timestamp = _parse_timestamp(node.get("timestamp"))
        if timestamp is not None:
            return timestamp
    return datetime.max.replace(tzinfo=timezone.utc)


def lifetime_values_from_activities(
    activities: Iterable[dict[str, Any]],
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Estimate lifetime totals from the GitHub sponsor activity log.

    The activity log is the fallback when lifetimeReceivedSponsorshipValues
    returns null nodes. A monthly tier is assumed to charge once per calendar
    month until a tier change or cancellation; a one-time tier charges once.
    Refunds subtract the tier price. The estimate is only used for ranking,
    never rendered as an amount.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    totals: dict[str, float] = {}
    monthly: dict[str, tuple[float, datetime]] = {}
    logins: dict[str, str] = {}

    def add(sponsor_id: str, dollars: float) -> None:
        totals[sponsor_id] = totals.get(sponsor_id, 0.0) + dollars

    def close(sponsor_id: str, at: datetime) -> None:
        held = monthly.pop(sponsor_id, None)
        if held is None:
            return
        dollars, since = held
        add(sponsor_id, dollars * _monthly_charges(since, at))

    for node in sorted(activities, key=_activity_sort_key):
        if not isinstance(node, dict):
            continue
        entity = _entity(node, "sponsor")
        if entity is None:
            continue
        sponsor_id, login = entity
        logins[sponsor_id] = login
        if node.get("paymentSource") == "PATREON":
            continue
        timestamp = _parse_timestamp(node.get("timestamp"))
        if timestamp is None:
            continue
        action = node.get("action")
        if action == "CANCELLED_SPONSORSHIP":
            # Cancellation nodes may omit the tier; closing only needs the
            # timestamp and the previously recorded monthly plan.
            close(sponsor_id, timestamp)
            continue
        tier = node.get("sponsorsTier")
        if not isinstance(tier, dict):
            continue
        price = tier.get("monthlyPriceInDollars")
        one_time = tier.get("isOneTime")
        if type(price) is not int or price < 0 or not isinstance(one_time, bool):
            continue
        if action in ("NEW_SPONSORSHIP", "TIER_CHANGE"):
            close(sponsor_id, timestamp)
            if one_time:
                add(sponsor_id, price)
            else:
                monthly[sponsor_id] = (float(price), timestamp)
        elif action == "REFUND":
            add(sponsor_id, -price)

    for sponsor_id in list(monthly):
        close(sponsor_id, now)

    return [
        {
            "amountInCents": round(max(0.0, dollars) * 100),
            "sponsor": {"id": sponsor_id, "login": logins[sponsor_id]},
        }
        for sponsor_id, dollars in totals.items()
    ]


def ensure_lifetime_values(
    token: str,
    sponsorships: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return lifetime totals, filling gaps from the activity log."""
    values = fetch_lifetime_values(token)
    missing = _public_github_sponsor_ids(sponsorships) - set(
        _lifetime_totals(values)
    )
    if not missing:
        return values
    try:
        activities = fetch_sponsor_activities(token)
    except SponsorsError as exc:
        # The lifetime query already succeeded, so a failure here must not
        # discard usable data. Ranking falls back to earliest support.
        print(f"warning: {exc}", file=sys.stderr)
        return values
    fallback = lifetime_values_from_activities(activities)
    values.extend(
        node
        for node in fallback
        if (entity := _entity(node, "sponsor")) is not None
        and entity[0] in missing
    )
    return values


def merge_sponsors(
    sponsorships: Iterable[dict[str, Any]],
    lifetime_values: Iterable[dict[str, Any]],
    *,
    require_lifetime: bool = True,
) -> list[Sponsor]:
    """Join public sponsorships with lifetime totals and rank the result.

    Private sponsors are excluded by the GraphQL query and by an explicit
    client-side privacy check. The join also ignores lifetime-only entries,
    which keeps private sponsors out even if the lifetime query returns them.

    GitHub has no privacy filter on lifetime totals. The activity fallback
    also includes private sponsorships. If a sponsor has both public and
    private sponsorships, the total used for ranking can include private
    amounts. Only the public login is rendered, never an amount.

    Patreon-only sponsors are kept even though GitHub excludes Patreon
    payments from lifetime totals. Their total is zero and they rank by the
    same earliest-sponsorship tie-breaker as other zero-total sponsors.

    Set ``require_lifetime=False`` to allow ranking by earliest sponsorship
    when neither the lifetime query nor the activity fallback has totals.
    """
    public: dict[str, Sponsor] = {}
    for node in sponsorships:
        if not _is_public_sponsorship(node):
            continue
        entity = _entity(node, "sponsorEntity")
        if entity is None:
            continue
        sponsor_id, login = entity
        created = node.get("createdAt")
        created_at = created if isinstance(created, str) else ""
        has_github_payment = _has_github_payment(node)
        current = public.get(sponsor_id)
        if current is None:
            public[sponsor_id] = Sponsor(
                sponsor_id,
                login,
                0,
                created_at,
                has_github_payment,
            )
            continue
        first = current.first_sponsored_at
        chosen_login = current.login
        if _earlier(created_at, first):
            first = created_at
            chosen_login = login
        public[sponsor_id] = Sponsor(
            sponsor_id,
            chosen_login,
            0,
            first,
            current.has_github_payment or has_github_payment,
        )

    totals = _lifetime_totals(lifetime_values)

    # Only GitHub-funded sponsors are expected in the lifetime query. An
    # all-Patreon sponsor list must not fail as if the token lacked scopes.
    github_sponsors = [
        sponsor for sponsor in public.values() if sponsor.has_github_payment
    ]
    if (
        require_lifetime
        and github_sponsors
        and not any(sponsor.id in totals for sponsor in github_sponsors)
    ):
        raise SponsorsError(
            "GitHub returned no lifetime sponsorship values for "
            "GitHub-funded sponsors. Check that SPONSORS_TOKEN has the "
            "read:user and read:org scopes."
        )

    merged = [
        replace(sponsor, lifetime_cents=totals.get(sponsor.id, 0))
        for sponsor in public.values()
    ]
    merged.sort(key=_sort_key)
    return merged


def avatar_url(login: str, size: int = 96) -> str:
    quoted = urllib.parse.quote(login, safe="")
    return (
        "https://wsrv.nl/?url=github.com/"
        f"{quoted}.png&w={size}&h={size}&fit=cover&mask=circle&output=png&maxage=1d"
    )


def profile_url(login: str) -> str:
    return f"https://github.com/{urllib.parse.quote(login, safe='')}"


def _attr(value: str) -> str:
    return html.escape(value, quote=True)


def render_image(path: str, attributes: str) -> str:
    """Render a single image inside a wrapper that GitHub will not auto-link."""
    return f'<picture><img src="{path}" {attributes}></picture>'


# GitHub's <picture> switch follows the OS color scheme, which can differ from
# the site theme. Native link text would follow the site theme, but GitHub
# always colors it blue, so the green labels are SVG images with separate
# light and dark variants. The 13px labels use #357a24 on white (5.3:1) and
# #8ad151 on #0d1117 (10.2:1), clearing WCAG AA. The heading is large text
# (28px bold) and its theme-neutral green clears the 3:1 large-text bar. The
# decorative separator dot uses GitHub's neutral grey.
def themed_image_pair(dark: str, light: str, attributes: str) -> str:
    """Render explicit dark/light assets with GitHub's theme switch."""
    return (
        '<picture><source media="(prefers-color-scheme: dark)" '
        f'srcset="{dark}"><source media="(prefers-color-scheme: light)" '
        f'srcset="{light}">'
        f'<img src="{dark}" {attributes}></picture>'
    )


def sponsor_button() -> str:
    return (
        f'<a href="{SPONSOR_URL}">'
        f'<img src="{SPONSOR_BUTTON_IMAGE}" width="220" alt="Sponsor me"></a>'
    )


def all_sponsors_link() -> str:
    image = themed_image_pair(
        ALL_SPONSORS_DARK_IMAGE,
        ALL_SPONSORS_LIGHT_IMAGE,
        'width="160" alt="See all sponsors"',
    )
    return f'<a href="SPONSORS.md">{image}</a>'


def social_footer() -> str:
    links: list[str] = []
    for label, url, stem in SOCIAL_LINKS:
        attributes = f'align="middle" alt="{_attr(label)}"'
        image = themed_image_pair(
            f"{stem}-dark.svg",
            f"{stem}-light.svg",
            attributes,
        )
        links.append(f'<a href="{_attr(url)}">{image}</a>')
    separator = render_image(
        FOOTER_SEPARATOR,
        'align="middle" alt=""',
    )
    return f" {separator} ".join(links)


def render_avatar_row(row: list[Sponsor], offset: int) -> str:
    links: list[str] = []
    for index, sponsor in enumerate(row, start=1):
        rank = offset + index
        login = _attr(sponsor.login)
        if rank <= RANK_LIMIT:
            badge_path, badge_label = RANK_BADGES[rank]
            title = _attr(f"{badge_label}: @{sponsor.login}")
            badge = (
                f'<img src="{badge_path}" width="22" align="middle" '
                f'alt="{_attr(badge_label)}">'
            )
        else:
            title = _attr(f"@{sponsor.login}")
            badge = ""

        links.append(
            f'  <a href="{_attr(profile_url(sponsor.login))}" title="{title}">'
            f'<img src="{_attr(avatar_url(sponsor.login))}" '
            f'width="48" alt="@{login}">'
            f"{badge}</a>"
        )

    return '<p align="center">\n' + "&nbsp;&nbsp;\n".join(links) + "\n</p>"


def render_sponsor_section(
    sponsors: list[Sponsor],
    *,
    limit: int | None,
    show_all_link: bool,
) -> str:
    heading = render_image(
        HEADING_IMAGE,
        'width="280" alt="House of Draphy"',
    )
    logo = themed_image_pair(
        LOGO_DARK_IMAGE,
        LOGO_LIGHT_IMAGE,
        f'width="{LOGO_SIZE}" height="{LOGO_SIZE}" alt="{LOGO_ALT}"',
    )
    lines = [
        f'<p align="center">{logo}</p>',
        "",
        f'<h3 align="center">{heading}</h3>',
        "",
    ]

    if sponsors:
        lines.extend(
            [
                f'<p align="center">{GRATITUDE}</p>',
                "",
            ]
        )
        visible = sponsors if limit is None else sponsors[:limit]
        for offset in range(0, len(visible), SPONSORS_PER_ROW):
            row = visible[offset : offset + SPONSORS_PER_ROW]
            lines.extend([render_avatar_row(row, offset), ""])
        note = (
            RANK_NOTE
            if any(item.lifetime_cents for item in sponsors)
            else FALLBACK_RANK_NOTE
        )
        lines.extend(
            [
                f'<p align="center"><sub><sub>{note}</sub></sub></p>',
                "",
            ]
        )
        if show_all_link:
            lines.extend([f'<p align="center">{all_sponsors_link()}</p>', ""])
    else:
        lines.extend(
            [
                f'<p align="center">{EMPTY}</p>',
                "",
            ]
        )

    lines.extend(
        [
            f'<p align="center">{sponsor_button()}</p>',
            "",
            f'<p align="center"><sub>{CTA}</sub></p>',
            "",
            f'<p align="center">{social_footer()}</p>',
        ]
    )
    return "\n".join(lines)


def render_readme_section(sponsors: list[Sponsor]) -> str:
    return render_sponsor_section(
        sponsors,
        limit=SPONSOR_LIMIT,
        show_all_link=True,
    )


def render_sponsors_md_block(sponsors: list[Sponsor]) -> str:
    return render_sponsor_section(
        sponsors,
        limit=None,
        show_all_link=False,
    )


def replace_marker_block(text: str, block: str) -> str:
    if text.count(START) != 1 or text.count(END) != 1:
        raise SponsorsError(f"Expected exactly one {START} ... {END} block")
    start = text.index(START)
    end = text.index(END)
    if end < start:
        raise SponsorsError(f"Expected {END} after {START}")

    replacement = f"{START}\n{block}\n{END}"
    updated = text[:start] + replacement + text[end + len(END) :]
    if not updated.endswith("\n"):
        updated += "\n"
    return updated


def _stage_write(path: Path, content: str) -> Path:
    """Write content to a temporary file in the destination directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o644

    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, mode)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return temp_path


def write_if_changed(path: Path, content: str) -> bool:
    try:
        if path.read_text(encoding="utf-8") == content:
            return False
    except FileNotFoundError:
        pass
    temp_path = _stage_write(path, content)
    try:
        os.replace(temp_path, path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return True


def update_files(sponsors: list[Sponsor]) -> tuple[bool, bool]:
    readme_text = README.read_text(encoding="utf-8")
    new_readme = replace_marker_block(
        readme_text,
        render_readme_section(sponsors),
    )

    if SPONSORS_MD.exists():
        sponsors_text = SPONSORS_MD.read_text(encoding="utf-8")
    else:
        sponsors_text = f"{START}\n{END}\n"
    new_sponsors = replace_marker_block(
        sponsors_text,
        render_sponsors_md_block(sponsors),
    )

    # Render both files before writing either one. A malformed marker block
    # can no longer leave README.md updated and SPONSORS.md untouched.
    readme_changed = write_if_changed(README, new_readme)
    sponsors_changed = write_if_changed(SPONSORS_MD, new_sponsors)
    return readme_changed, sponsors_changed


def main() -> int:
    token = os.environ.get("SPONSORS_TOKEN", "").strip()
    if not token:
        print(
            "error: SPONSORS_TOKEN is not set "
            f"(classic PAT with read:user and read:org for @{EXPECTED_LOGIN})",
            file=sys.stderr,
        )
        return 1

    # Reject control characters before they reach an HTTP header. Otherwise a
    # malformed secret could raise an uncaught urllib ValueError whose message
    # includes the token.
    if any(not 33 <= ord(char) <= 126 for char in token):
        print(
            "error: SPONSORS_TOKEN contains invalid characters",
            file=sys.stderr,
        )
        return 1

    try:
        # The PAT's viewer is the account whose sponsorships are queried.
        # Refuse a different account so a misconfigured secret cannot wipe
        # the sponsor section.
        viewer_login = fetch_viewer_login(token)
        if viewer_login.casefold() != EXPECTED_LOGIN.casefold():
            raise SponsorsError(
                "SPONSORS_TOKEN does not belong to the expected account "
                f"(@{EXPECTED_LOGIN})"
            )
        sponsorships = fetch_sponsorships(token)
        lifetime_values = ensure_lifetime_values(token, sponsorships)
        missing = _public_github_sponsor_ids(sponsorships) - set(
            _lifetime_totals(lifetime_values)
        )
        if missing:
            print(
                "warning: GitHub returned no lifetime values for "
                f"{len(missing)} sponsor(s); ranking by earliest support",
                file=sys.stderr,
            )
        sponsors = merge_sponsors(
            sponsorships,
            lifetime_values,
            require_lifetime=False,
        )
        readme_changed, sponsors_changed = update_files(sponsors)
    except SponsorsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (OSError, UnicodeError) as exc:
        print(f"error: could not update sponsor files: {exc}", file=sys.stderr)
        return 1

    print(f"{len(sponsors)} public sponsor(s)")
    print(f"README.md: {'updated' if readme_changed else 'unchanged'}")
    print(f"SPONSORS.md: {'updated' if sponsors_changed else 'unchanged'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
