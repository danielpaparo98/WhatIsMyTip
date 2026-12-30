"""State-league rollout registry (Phase 5 — local AFL competitions).

The manifest for expanding across the state leagues: each entry names
the authoritative source and its integration status.  Adding a league
that is already supported = a config entry; a league on a NEW platform
needs a FeedProvider first (the QAFL/TSL pattern: probe, capture a
payload, write the provider).

Source findings (2026-09-24):

* **WAFL** — wafl.com.au runs on the Sportix platform; the site's own
  public client credentials expose a clean JSON API. LIVE.
* **WAFLW / Colts / Reserves** — same Sportix tenant as the WAFL
  (competition slug is the only difference — WAFL and WAFLW BOTH
  publish the display name "League", resolved by slug; see the
  SportixProvider). LIVE.
* **VFL / VFLW / SANFL / AFLW** — the AFL platform's open v2 match API
  (``aflapi.afl.com.au/afl/v2``) serves ``competitions/{id}/compseasons``
  and ``matches`` without auth (VFL=7, AFLW=3, VFLW=11, SANFL=14). LIVE
  via ``AflPlatformProvider`` (supersedes the earlier ``cfs/afl`` token
  dead-end noted below).
* **QAFL / QAFLW** — ``stats.isports.net.au/api`` exposes seasons,
  matches and teams without auth (QAFL=1, QAFLW=4). Scores arrive only
  in per-match ``teamReports``; completion is picked up by batch
  season re-sync. LIVE via ``ISportsProvider``.
* **NWFL / SFL (Tasmania)** — both run on PlayHQ
  (``api.playhq.com/graphql``, open, public discover API — recipe
  verified live 2026-09-24, full NWFL 2026 season captured). LIVE via
  ``PlayHQProvider``.
* **TSL** — AFL Tasmania not yet probed.
* **VFL legacy note** — vfl.com.au no longer resolves; the VFL lives
  inside afl.com.au/vfl.

Historical note: the older ``api.afl.com.au/cfs/afl`` surface decoded
on 2026-09-24 (``POST /WMCTok`` → ``x-media-mis-token``) still 403s on
``/matches``; the open v2 API above made that path moot.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ..logger import get_logger
from ..models import Season
from ..services.local_competition_sync import LocalCompetitionSyncService
from . import FeedProvider
from .league_config import LeagueConfig

logger = get_logger(__name__)


STATE_LEAGUES: Dict[str, LeagueConfig] = {
    "wafl": LeagueConfig(
        name="West Australian Football League",
        timezone="Australia/Perth",
        provider_factory=lambda: _sportix("sportix-wafl", "League", "league"),
        status="live",
        source_note="wafl.com.au (Sportix public API)",
    ),
    "waflw": LeagueConfig(
        name="Western Australian Women's Football League",
        timezone="Australia/Perth",
        # NOT competition_name "WAFLW" — no competition on the tenant
        # carries that name; WAFL and WAFLW are both published as
        # "League" and the slug is the discriminator (GlitchTip 401).
        provider_factory=lambda: _sportix("sportix-waflw", "League", "waflw"),
        status="live-same-tenant",
        source_note=(
            "Same Sportix tenant as the WAFL; both publish name 'League' "
            "— resolved by slug 'waflw'"
        ),
    ),
    "sanfl": LeagueConfig(
        name="South Australian National Football League",
        timezone="Australia/Adelaide",
        provider_factory=lambda: _afl_platform(14, "SANFL"),
        status="live",
        source_note="aflapi.afl.com.au/afl/v2 (open)",
    ),
    "vfl": LeagueConfig(
        name="Victorian Football League",
        timezone="Australia/Melbourne",
        provider_factory=lambda: _afl_platform(7, "VFL"),
        status="live",
        source_note="aflapi.afl.com.au/afl/v2 (open)",
    ),
    "vflw": LeagueConfig(
        name="Victorian Women's Football League",
        timezone="Australia/Melbourne",
        provider_factory=lambda: _afl_platform(11, "VFLW"),
        status="live",
        source_note="aflapi.afl.com.au/afl/v2 (open)",
    ),
    "aflw": LeagueConfig(
        name="AFL Women's",
        timezone="Australia/Melbourne",
        provider_factory=lambda: _afl_platform(3, "AFLW"),
        status="live",
        source_note="aflapi.afl.com.au/afl/v2 (open)",
    ),
    "qafl": LeagueConfig(
        name="Queensland Australian Football League",
        timezone="Australia/Brisbane",
        provider_factory=lambda: _isports(1),
        status="live",
        source_note="stats.isports.net.au/api (open)",
    ),
    "qaflw": LeagueConfig(
        name="Queensland Australian Football League Women's",
        timezone="Australia/Brisbane",
        provider_factory=lambda: _isports(4),
        status="live",
        source_note="stats.isports.net.au/api (open)",
    ),
    "tsl": LeagueConfig(
        name="Tasmanian State League",
        timezone="Australia/Hobart",
        provider_factory=None,
        status="source-unknown",
        source_note="AFL Tasmania — platform not yet probed",
    ),
    "nwfl": LeagueConfig(
        name="North West Football League",
        timezone="Australia/Hobart",
        provider_factory=lambda: _playhq("nwfl"),
        status="live",
        source_note="playhq.com GraphQL (open, public discover API)",
    ),
    "sfl": LeagueConfig(
        name="Southern Football League",
        timezone="Australia/Hobart",
        provider_factory=lambda: _playhq("sfl"),
        status="live",
        source_note="playhq.com GraphQL (open, public discover API)",
    ),
}


def _sportix(
    source: str, competition_name: str, competition_slug: Optional[str] = None
) -> FeedProvider:
    from .sportix_provider import SportixProvider

    return SportixProvider(
        source=source,
        competition_name=competition_name,
        competition_slug=competition_slug,
    )


def _afl_platform(competition_id: int, competition_name: str) -> FeedProvider:
    from .afl_platform_provider import AflPlatformProvider

    return AflPlatformProvider(
        competition_id=competition_id, competition_name=competition_name
    )


def _isports(league_id: int) -> FeedProvider:
    from .isports_provider import ISportsProvider

    return ISportsProvider(league_id=league_id)


def _playhq(league: str) -> FeedProvider:
    from ..config import settings
    from .playhq_provider import (
        NWFL_GRADE_IDS,
        NWFL_ROUTING_CODE,
        SFL_GRADE_IDS,
        SFL_ROUTING_CODE,
        PlayHQProvider,
    )

    routing_code, grade_ids = {
        "nwfl": (NWFL_ROUTING_CODE, NWFL_GRADE_IDS),
        "sfl": (SFL_ROUTING_CODE, SFL_GRADE_IDS),
    }[league]
    return PlayHQProvider(
        organisation_routing_code=routing_code,
        grade_ids=grade_ids,
        api_url=settings.playhq_graphql_base,
        proxy_token=settings.playhq_proxy_token or None,
    )


def get_league(key: str) -> LeagueConfig:
    if key not in STATE_LEAGUES:
        raise ValueError(
            f"Unknown league {key!r} — available: {sorted(STATE_LEAGUES)}"
        )
    return STATE_LEAGUES[key]


async def build_team_metadata_lookup(
    provider: FeedProvider, season: int
) -> Optional[Callable[[str], Optional[Dict[str, Any]]]]:
    """Wrap an optional provider ``get_team_metadata`` (migration 0011)
    into the sync service's per-name identity lookup.

    Returns ``None`` — the service's no-identity default — when the
    provider does not expose team metadata (e.g. the AFL platform; the
    Sportix providers DO since the club-crest verification) or the
    fetch fails/comes back empty: identity capture is best-effort and
    must never break a fixture sync.  Mapping keys are the provider's
    raw team names, matching the fixture sides.
    """
    getter = getattr(provider, "get_team_metadata", None)
    if not callable(getter):
        return None
    try:
        mapping = await getter(season)
    except Exception as e:  # noqa: BLE001 — metadata is best-effort
        logger.warning(
            "Team metadata fetch failed for %s: %s",
            getattr(provider, "source", type(provider).__name__),
            e,
        )
        return None
    if not mapping:
        return None
    return lambda name: mapping.get(name)


async def run_league_sync(
    session: AsyncSession, league_key: str, season: int, *, mark_current: bool = True
) -> Dict[str, Any]:
    """Sync one league-season via the registry. Raises for leagues
    whose provider is not yet implemented."""
    config = get_league(league_key)
    if config.provider_factory is None:
        raise NotImplementedError(
            f"{config.name}: no provider yet — {config.source_note}"
        )
    provider = config.provider_factory()
    service = LocalCompetitionSyncService(
        session,
        provider=provider,
        competition_name=config.name,
        season=season,
        competition_timezone=config.timezone,
        team_metadata=await build_team_metadata_lookup(provider, season),
    )
    stats = await service.sync()
    if not mark_current:
        await session.execute(
            update(Season)
            .where(
                Season.competition_id == stats["competition_id"],
                Season.label == str(season),
            )
            .values(is_current=False)
        )
        await session.commit()
    stats["league"] = league_key
    stats["status"] = "success"
    return stats


__all__ = ["LeagueConfig", "STATE_LEAGUES", "get_league", "run_league_sync"]
