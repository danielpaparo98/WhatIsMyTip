"""SportixProvider — generic client for leagues hosted on the Sportix
platform (Phase 5).

The official WAFL site is one tenant of this platform; other
competitions on the same tenant (WAFLW, Colts, Reserves) — or other
leagues' tenants — are constructor calls, not new code:

    SportixProvider(
        source="sportix-waflw", competition_name="League", competition_slug="waflw"
    )

Competition identity: ``competition_slug`` when configured, else the
``competition_name`` (legacy fallback).  The slug is the truth on
shared tenants — the WAFL and WAFLW seasons BOTH publish the display
name "League" and only the slug distinguishes them (GlitchTip issue
401: name-only matching raised "Competition 'WAFLW' not found" for
every waflw sync, and a "League" rename would have resolved the WAFL
seniors' id instead).

API shape (verified against the live WAFL tenant):

* ``GET seasons``                                  → [{id, name, active}]
* ``GET matches?season_slug=<year>``               → competition discovery
* ``GET matches?competition=&season=&round=all``   → full season

Round mapping: ``Round N`` → N; finals map past the home-and-away
rounds (``finals-week-1`` → 101, …, ``grand-final`` → 104) so the
max(round) grand-final heuristic keeps working.  UTC datetimes are
converted to venue-local naive form by the sync service, not here.

Team identity (migration 0011 follow-up, verified live 2026-09-24):
the matches payload carries NO club crests — ``home``/``away`` carry
only id/name/slug — but ``GET /public/clubs/{id}`` returns a ``logo``
path (e.g. ``"clubs/peel-thunder-145-LCdnaJ.png"``) resolved against
the S3 base ``https://storage-cdn.sportix.cloud``.  The filename is
content-hashed, but per-club-asset: the hash captured in the original
recon is still the one served today, and because crests are captured
at EVERY sync via :meth:`get_team_metadata` (not stored as constants),
a platform redeploy that rehashes self-heals on the next pass.
``get_team_metadata`` costs 1 discovery call + ≤1 call per distinct
club, all through the retrying ``_fetch_json``.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional

from ..logger import get_logger
from .dto import FixtureDTO

logger = get_logger(__name__)

_ROUND_NUM_RE = re.compile(r"round-(\d+)$")

# Finals round numbering — past any plausible home-and-away length.
FINALS_ROUND_MAP = {
    "finals-week-1": 101,
    "finals-week-2": 102,
    "preliminary-final": 103,
    "grand-final": 104,
    "elimination-final": 101,
    "qualifying-final": 101,
    "semi-final": 102,
}


def round_id_from_slug(slug: Optional[str]) -> Optional[int]:
    if not slug:
        return None
    m = _ROUND_NUM_RE.match(slug)
    if m:
        return int(m.group(1))
    return FINALS_ROUND_MAP.get(slug)


class SportixProvider:
    """FeedProvider for a competition on a Sportix-platform tenant."""

    sport_id = "afl"

    #: Base for the club-scoped logo paths the ``/public/clubs/{id}``
    #: payload carries (verified live 2026-09-24, HTTP 200 on the PNG).
    TEAM_LOGO_BASE_URL = "https://storage-cdn.sportix.cloud"

    def __init__(
        self,
        *,
        source: str,
        competition_name: str,
        competition_slug: Optional[str] = None,
        season_name: Optional[str] = None,
        api_url: str = "https://api.sportix.cloud/public",
        api_key: Optional[str] = None,
        tenant_id: str = "3b47430d-e8a4-4f13-bc22-1b622d4e9bda",
        fetch_json: Optional[Callable[[str, Dict[str, Any]], Awaitable[Any]]] = None,
    ):
        self.source = source
        self.competition_name = competition_name
        # Competition identity (see _competition_matches): the tenant's
        # slug when configured — WAFL and WAFLW both publish the display
        # name "League" on this tenant, so the name is NOT an identity.
        self.competition_slug = competition_slug
        self._season_name = season_name
        self._api_url = api_url.rstrip("/")
        self._api_key = api_key or _default_api_key()
        self._tenant_id = tenant_id
        self._fetch_json = fetch_json or self._default_fetch

    # ------------------------------------------------------------------

    def _competition_matches(self, competition: Dict[str, Any]) -> bool:
        """Whether a payload competition entry is the configured one.

        The tenant slug when configured (stable and unique per
        tenant-season — WAFL and WAFLW BOTH publish name "League"), else
        the display name (legacy callers and tests).
        """
        if self.competition_slug is not None:
            return competition.get("slug") == self.competition_slug
        return competition.get("name") == self.competition_name

    def _headers(self) -> Dict[str, str]:
        return {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._api_key}",
            "tenant-id": self._tenant_id,
            # Identify our bot per the platform's expectations.
            "User-Agent": "WhatIsMyTip (contact@whatismytip.com)",
        }

    async def _default_fetch(self, path: str, params: Dict[str, Any]) -> Any:
        import asyncio

        import httpx

        # The Sportix edge is flaky under load (30s read timeouts,
        # Cloudflare 522s, dropped connections ~1-in-3 observed during
        # the 8-league seeding): retry with backoff.
        last_error: Optional[Exception] = None
        for attempt in range(3):
            try:
                async with httpx.AsyncClient(
                    timeout=30.0, verify=True, headers=self._headers()
                ) as client:
                    response = await client.get(
                        f"{self._api_url}/{path}", params=params
                    )
                    response.raise_for_status()
                    return response.json()
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last_error = e
                await asyncio.sleep(1.5 * (attempt + 1))
        raise last_error  # type: ignore[misc]

    # ------------------------------------------------------------------

    async def get_seasons(self) -> List[Dict[str, Any]]:
        """Available seasons (newest first), e.g. ``[{'id': …, 'name': '2026'}]``."""
        return await self._fetch_json("seasons", {})

    async def get_fixtures(
        self,
        season: int,
        *,
        round: Optional[int] = None,
        complete: Optional[bool] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> List[FixtureDTO]:
        """Full season of fixtures for the configured competition."""
        season_id = await self._resolve_season_id(season)
        competition_id = await self._resolve_competition_id(str(season))

        payload = await self._fetch_json(
            "matches",
            {"competition": competition_id, "season": season_id, "round": "all"},
        )

        fixtures: List[FixtureDTO] = []
        for competition in payload.get("competitions", []):
            if not self._competition_matches(competition):
                continue
            for match in competition.get("matches", []):
                if match.get("bye"):
                    continue
                # PLACEHOLDER finals (e.g. AFLW "1st Semi Final" TBC
                # teams) share one natural key — venue "To Be
                # Confirmed" at a nominal time — which collides in the
                # events natural-key upsert. Skip them; they arrive
                # for real once teams are confirmed.
                venue_name = (match.get("venue") or {}).get("name") or ""
                if venue_name.strip().lower() == "to be confirmed":
                    continue
                fixtures.append(self._match_to_fixture(match, season))
        return fixtures

    async def get_fixture(self, external_id: int) -> Optional[FixtureDTO]:
        raise NotImplementedError(
            "Single-fixture lookup is not part of the Sportix public surface; "
            "completion is detected by batch season re-sync."
        )

    async def get_team_metadata(self, season: int) -> Dict[str, Dict[str, str]]:
        """Club crests for the configured competition, as
        ``{club_name: {logo_url}}`` (migration 0011 shape).

        One ``matches?season_slug=`` discovery call collects the
        distinct ``home``/``away`` club ids for THIS competition (other
        competitions sharing the tenant-season are ignored), then one
        ``clubs/{id}`` call per distinct club — request count is 1 + ≤
        club count.  Clubs without a ``logo`` (or whose fetch fails —
        the edge 522s under load) are simply left out: identity capture
        is best-effort and must never break a sync.
        """
        payload = await self._fetch_json("matches", {"season_slug": str(season)})
        clubs: Dict[str, str] = {}  # club id → club name
        for competition in payload.get("competitions", []):
            if not self._competition_matches(competition):
                continue
            for match in competition.get("matches", []):
                for side in ("home", "away"):
                    team = match.get(side) or {}
                    club_id, name = team.get("id"), team.get("name")
                    if club_id and name:
                        clubs[str(club_id)] = name

        metadata: Dict[str, Dict[str, str]] = {}
        for club_id, name in clubs.items():
            try:
                club = await self._fetch_json(f"clubs/{club_id}", {})
            except Exception as e:  # noqa: BLE001 — best-effort enrichment
                logger.warning(
                    "Sportix club crest fetch failed for %s (%s): %s",
                    name,
                    club_id,
                    e,
                )
                continue
            logo_path = club.get("logo")
            if logo_path:
                metadata[name] = {
                    "logo_url": f"{self.TEAM_LOGO_BASE_URL}/{str(logo_path).lstrip('/')}"
                }
        return metadata

    # ------------------------------------------------------------------

    async def _resolve_season_id(self, season: int) -> str:
        wanted = self._season_name or str(season)
        for entry in await self.get_seasons():
            if entry.get("name") == wanted:
                return entry["id"]
        raise ValueError(f"Season {wanted} not found at the provider")

    async def _resolve_competition_id(self, season_slug: str) -> str:
        payload = await self._fetch_json("matches", {"season_slug": season_slug})
        for competition in payload.get("competitions", []):
            if self._competition_matches(competition):
                return competition["id"]
        wanted = self.competition_slug or self.competition_name
        raise ValueError(
            f"Competition {wanted!r} not found for season {season_slug}"
        )

    def _match_to_fixture(self, match: Dict[str, Any], season: int) -> FixtureDTO:
        home = (match.get("home") or {}).get("name")
        away = (match.get("away") or {}).get("name")
        starts_at: Optional[datetime] = None
        raw_start = match.get("start_datetime")
        if raw_start:
            # "2026-04-03T05:10:00.000000Z"
            starts_at = datetime.fromisoformat(
                str(raw_start).replace("Z", "+00:00")
            )

        return FixtureDTO(
            source=self.source,
            external_id=match.get("id"),
            season=season,
            round_id=round_id_from_slug((match.get("round") or {}).get("slug")),
            home_participant=home or None,
            away_participant=away or None,
            home_score=match.get("home_4_total"),
            away_score=match.get("away_4_total"),
            venue=(match.get("venue") or {}).get("name"),
            starts_at=starts_at,
            completed=bool(match.get("completed")),
        )


__all__ = ["SportixProvider", "round_id_from_slug", "FINALS_ROUND_MAP"]



def _default_api_key() -> str:
    from ..config import settings

    return settings.sportix_api_key
