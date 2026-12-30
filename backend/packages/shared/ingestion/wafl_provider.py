"""WaflProvider — the WAFL FeedProvider (Phase 5 pilot).

A configured :class:`SportixProvider`: the official WAFL site
(wafl.com.au) tenant.  The WAFL seniors and the WAFLW both publish the
display name "League" on this tenant — the slug is the discriminator
("league" here, "waflw" for the WAFLW), so it is pinned by default.
WAFLW / Colts / Reserves on the same tenant are additional constructor
calls — see :class:`SportixProvider`.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Dict, Optional

from .sportix_provider import (
    SportixProvider,
)

_SOURCE = "sportix-wafl"


class WaflProvider(SportixProvider):
    """FeedProvider for the WAFL League competition."""

    sport_id = "afl"
    source = _SOURCE

    def __init__(
        self,
        competition_name: str = "League",
        competition_slug: Optional[str] = "league",
        fetch_json: Optional[Callable[[str, Dict[str, Any]], Awaitable[Any]]] = None,
    ):
        super().__init__(
            source=_SOURCE,
            competition_name=competition_name,
            competition_slug=competition_slug,
            fetch_json=fetch_json,
        )


__all__ = ["WaflProvider"]
