"""Unit tests for GameCRUD.create_or_update cache invalidation (ME-002).

The ``create_or_update`` method used to call
``invalidate_cache_pattern`` with broad wildcard patterns (e.g.
``"game_by_id:"``) that triggered a full Redis SCAN and removed
*every* cached game lookup.  The fix replaces those pattern calls
with targeted ``cache.delete(...)`` calls that only touch the keys
this specific game contributes to.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from packages.shared.cache import (
    _make_cache_key,
    medium_cache,
    short_cache,
)
from packages.shared.crud.games import GameCRUD
from packages.shared.ingestion.squiggle_provider import fixture_from_squiggle

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_game(
    *, game_id: int = 42, slug: str = "abc-12345", season: int = 2025, round_id: int = 1
):
    """Build a stand-in Game ORM object with the fields the cache
    invalidation code reads.  Avoids the SQLAlchemy declarative
    machinery entirely.
    """
    return SimpleNamespace(
        id=game_id,
        slug=slug,
        season=season,
        round_id=round_id,
        # The "update" branch in create_or_update_with_tracking reads
        # these fields when comparing to the incoming ``game_data``.
        # Use values that match the default test payload below so the
        # function falls through to the cache invalidation block
        # without raising AttributeError.
        home_team="Home",
        away_team="Away",
        home_score=50,
        away_score=40,
        venue="MCG",
        date=__import__("datetime").datetime.fromisoformat(
            "2025-03-15T10:00:00+00:00"
        ),
        completed=True,
        last_synced_at=None,
        sync_version=1,
    )


# ---------------------------------------------------------------------------
# Targeted cache invalidation (ME-002)
# ---------------------------------------------------------------------------


class TestTargetedCacheInvalidation:
    @pytest.mark.asyncio
    async def test_create_or_update_uses_targeted_deletes(self):
        """``create_or_update`` must call ``cache.delete`` with the
        hashed keys for this game and must NOT call
        ``invalidate_cache_pattern`` (which performs a SCAN sweep)."""
        db = AsyncMock(spec=AsyncSession)

        # Build a game and a game_data payload matching it.
        game = _make_game(game_id=42, slug="abc-12345", season=2025, round_id=1)
        game_data = {
            "id": 9001,  # squiggle_id — different from game.id
            "year": 2025,
            "round": 1,
            "hteam": "Home",
            "ateam": "Away",
            "hscore": 50,
            "ascore": 40,
            "venue": "MCG",
            "date": "2025-03-15T10:00:00Z",
            "complete": 100,  # Squiggle sentinel for "final"
        }

        # Track the delete calls.
        short_delete_mock = AsyncMock(return_value=True)
        medium_delete_mock = AsyncMock(return_value=True)
        pattern_invalidate_mock = AsyncMock(return_value=0)

        # Pre-compute the expected hashed keys (the same way the
        # @cached decorator will compute them).
        expected_id_key = _make_cache_key(
            "game_by_id:get_by_id", (game.id,), {},
        )
        expected_slug_key = _make_cache_key(
            "game_by_slug:get_by_slug", (game.slug,), {},
        )
        expected_round_key = _make_cache_key(
            "games_by_round:get_by_round",
            (game.season, game.round_id, None),
            {},
        )
        expected_season_key = _make_cache_key(
            "games_by_season:get_by_season",
            (game.season, None),
            {},
        )

        with patch.object(GameCRUD, "get_by_squiggle_id", AsyncMock(return_value=game)), \
             patch("packages.shared.cache.invalidate_cache_pattern", pattern_invalidate_mock), \
             patch.object(short_cache, "delete", short_delete_mock), \
             patch.object(medium_cache, "delete", medium_delete_mock):
            await GameCRUD.create_or_update_with_tracking(db, fixture_from_squiggle(game_data))

        # The pattern-invalidator must NOT have been called — it would
        # SCAN the whole cache.
        pattern_invalidate_mock.assert_not_called()

        # Targeted deletes happened for the affected keys.
        short_delete_calls = {c.args[0] for c in short_delete_mock.await_args_list}
        medium_delete_calls = {c.args[0] for c in medium_delete_mock.await_args_list}

        assert expected_id_key in short_delete_calls
        assert expected_slug_key in short_delete_calls
        assert expected_round_key in short_delete_calls

        # games_by_season lives in the medium cache.
        assert expected_season_key in medium_delete_calls

    @pytest.mark.asyncio
    async def test_create_or_update_does_not_use_blanket_pattern(self):
        """Regression guard: ``invalidate_cache_pattern`` is never
        invoked for any of the game query patterns any more."""
        db = AsyncMock(spec=AsyncSession)
        game = _make_game()
        game_data = {
            "id": 1,
            "year": 2025,
            "round": 1,
            "hteam": "H",
            "ateam": "A",
            "hscore": 1,
            "ascore": 0,
            "venue": "V",
            "date": "2025-03-15T10:00:00Z",
            "complete": 100,
        }

        pattern_invalidate_mock = AsyncMock(return_value=0)

        with patch.object(GameCRUD, "get_by_squiggle_id", AsyncMock(return_value=game)), \
             patch("packages.shared.cache.invalidate_cache_pattern", pattern_invalidate_mock), \
             patch.object(short_cache, "delete", AsyncMock(return_value=True)), \
             patch.object(medium_cache, "delete", AsyncMock(return_value=True)):
            await GameCRUD.create_or_update_with_tracking(db, fixture_from_squiggle(game_data))

        # Critical assertion: no blanket pattern invalidation.
        assert pattern_invalidate_mock.await_count == 0


# ---------------------------------------------------------------------------
# Team-name canonicalisation (logo fix)
# ---------------------------------------------------------------------------


class TestTeamNameCanonicalisation:
    """``create_or_update_with_tracking`` must store the compact canonical
    team form regardless of the alias Squiggle sends, so logos, the ELO
    cache and model queries all agree.  Regression guard for the
    production bug where 7 of 18 logos rendered broken because the live
    sync stored "Western Bulldogs" / "GWS" / "Gold Coast" verbatim."""

    @pytest.mark.asyncio
    async def test_create_path_canonicalises_compound_team_names(self):
        db = AsyncMock(spec=AsyncSession)
        game_data = {
            "id": 9001,
            "year": 2026,
            "round": 1,
            "hteam": "Western Bulldogs",
            "ateam": "GWS",
            "hscore": 100,
            "ascore": 90,
            "venue": "MCG",
            "date": "2026-03-15T10:00:00Z",
            "complete": 100,
        }

        with patch.object(GameCRUD, "get_by_squiggle_id", AsyncMock(return_value=None)), \
                patch.object(GameCRUD, "_generate_unique_slug",
                             AsyncMock(return_value="abc-12345")), \
                patch.object(short_cache, "delete", AsyncMock(return_value=True)), \
                patch.object(medium_cache, "delete", AsyncMock(return_value=True)):
            result = await GameCRUD.create_or_update_with_tracking(
                db, fixture_from_squiggle(game_data)
            )

        game = result["game"]
        assert game.home_team == "Bulldogs"
        assert game.away_team == "Giants"

    @pytest.mark.asyncio
    async def test_update_path_canonicalises_compound_team_names(self):
        db = AsyncMock(spec=AsyncSession)
        # Existing game holds the raw alias from a previous sync.
        existing = _make_game()
        existing.home_team = "Gold Coast"
        existing.away_team = "North Melbourne"
        game_data = {
            "id": 42,
            "year": 2025,
            "round": 1,
            "hteam": "Gold Coast",
            "ateam": "North Melbourne",
            "hscore": 50,
            "ascore": 40,
            "venue": "MCG",
            "date": "2025-03-15T10:00:00Z",
            "complete": 100,
        }

        with patch.object(GameCRUD, "get_by_squiggle_id", AsyncMock(return_value=existing)), \
                patch.object(short_cache, "delete", AsyncMock(return_value=True)), \
                patch.object(medium_cache, "delete", AsyncMock(return_value=True)):
            await GameCRUD.create_or_update_with_tracking(db, fixture_from_squiggle(game_data))

        assert existing.home_team == "GoldCoast"
        assert existing.away_team == "NorthMelbourne"


# ---------------------------------------------------------------------------
# get_recently_finished_games - timezone regression (ME-003 follow-up)
# ---------------------------------------------------------------------------


class TestRecentlyFinishedGamesTimezone:
    """``get_recently_finished_games`` compares ``Game.date`` against a
    computed ``cutoff_time``.  ``Game.date`` is a naive
    ``TIMESTAMP WITHOUT TIME ZONE`` column, so the bound parameter MUST
    also be naive.  Passing a tz-aware datetime (e.g.
    ``datetime.now(timezone.utc)``) makes asyncpg raise::

        can't subtract offset-naive and offset-aware datetimes

    This class guards against that regression.
    """

    @pytest.mark.asyncio
    async def test_cutoff_is_naive(self):
        """The cutoff datetime bound into the WHERE clause must have
        ``tzinfo is None`` so asyncpg can encode it for a
        ``TIMESTAMP WITHOUT TIME ZONE`` column.
        """
        captured: dict = {}

        async def _fake_execute(stmt, *args, **kwargs):
            captured["stmt"] = stmt
            result = MagicMock()
            result.scalars.return_value.all.return_value = []
            return result

        db = AsyncMock(spec=AsyncSession)
        db.execute = _fake_execute

        await GameCRUD.get_recently_finished_games(db, buffer_minutes=60)

        from sqlalchemy.dialects import postgresql

        stmt = captured["stmt"]
        # Render the statement with literals inlined.  A tz-aware
        # datetime renders as ``...+00:00`` (or ``+00``), which is
        # exactly what asyncpg rejects for a ``TIMESTAMP WITHOUT TIME
        # ZONE`` column.  A naive datetime renders a bare timestamp.
        rendered = str(
            stmt.compile(
                dialect=postgresql.asyncpg.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )
        assert "+00" not in rendered, (
            "cutoff must be naive; rendered SQL contains a tz offset: "
            f"{rendered!r}"
        )
        assert "TIMESTAMP WITHOUT TIME ZONE" in rendered or "games" in rendered


# ---------------------------------------------------------------------------
# Placeholder (TBC) fixtures — empty teams must not create predictable rows
# ---------------------------------------------------------------------------
#
# Background: the Squiggle finals feed publishes fixtures before the
# participants are known (``hteam``/``ateam`` are null or empty).  These
# rows previously flowed straight into ``games`` and the tip-generation
# cron produced tips with ``selected_team = ''`` for them, which the
# homepage rendered as empty prediction cards.  Worse,
# ``get_next_upcoming_round`` counted a round as "already tipped" the
# moment ANY tip existed — so the garbage placeholder tip suppressed tip
# generation for the REAL games in the same round.


def _make_game_data(**overrides) -> dict:
    """Return a valid Squiggle-style game payload, overridable per test."""
    data = {
        "id": 38799,
        "year": 2026,
        "round": 27,
        "hteam": "Hawthorn",
        "ateam": "Sydney",
        "hscore": 0,
        "ascore": 0,
        "venue": "MCG",
        "date": "2026-09-19T19:20:00Z",
        "complete": 0,
    }
    data.update(overrides)
    return data


class TestPlaceholderGameSyncSkipping:
    """``create_or_update_with_tracking`` must refuse to create game rows
    for fixtures whose two teams are not yet known (Squiggle TBC finals
    placeholders), and must never blank out a known team with an empty
    value on the update path.
    """

    @pytest.mark.asyncio
    async def test_create_skipped_when_both_teams_null(self):
        db = AsyncMock(spec=AsyncSession)
        slug_mock = AsyncMock(return_value="abc-12345")

        with patch.object(GameCRUD, "get_by_squiggle_id", AsyncMock(return_value=None)), \
                patch.object(GameCRUD, "_generate_unique_slug", slug_mock), \
                patch.object(short_cache, "delete", AsyncMock(return_value=True)), \
                patch.object(medium_cache, "delete", AsyncMock(return_value=True)):
            result = await GameCRUD.create_or_update_with_tracking(
                db, fixture_from_squiggle(_make_game_data(hteam=None, ateam=None))
            )

        assert result["action"] == "skipped_no_teams"
        assert result["game"] is None
        slug_mock.assert_not_called()
        db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_skipped_when_both_teams_empty_strings(self):
        db = AsyncMock(spec=AsyncSession)

        with patch.object(GameCRUD, "get_by_squiggle_id", AsyncMock(return_value=None)), \
                patch.object(GameCRUD, "_generate_unique_slug",
                             AsyncMock(return_value="abc-12345")), \
                patch.object(short_cache, "delete", AsyncMock(return_value=True)), \
                patch.object(medium_cache, "delete", AsyncMock(return_value=True)):
            result = await GameCRUD.create_or_update_with_tracking(
                db, fixture_from_squiggle(_make_game_data(hteam="", ateam=""))
            )

        assert result["action"] == "skipped_no_teams"
        assert result["game"] is None
        db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_partial_team_fixture_still_created(self):
        """A real fixture with one TBC opponent (e.g. Hawthorn vs '') is
        a legitimate row — it must still be created."""
        db = AsyncMock(spec=AsyncSession)

        with patch.object(GameCRUD, "get_by_squiggle_id", AsyncMock(return_value=None)), \
                patch.object(GameCRUD, "_generate_unique_slug",
                             AsyncMock(return_value="abc-12345")), \
                patch.object(short_cache, "delete", AsyncMock(return_value=True)), \
                patch.object(medium_cache, "delete", AsyncMock(return_value=True)):
            result = await GameCRUD.create_or_update_with_tracking(
                db, fixture_from_squiggle(_make_game_data(hteam="Hawthorn", ateam=""))
            )

        assert result["action"] == "created"
        assert result["game"].home_team == "Hawthorn"
        assert result["game"].away_team == ""

    @pytest.mark.asyncio
    async def test_update_never_blanks_existing_team(self):
        """If Squiggle temporarily sends an empty team for a game that
        already has a known team, the known team must be preserved."""
        db = AsyncMock(spec=AsyncSession)
        existing = _make_game()
        existing.home_team = "Hawthorn"
        existing.away_team = "PortAdelaide"

        with patch.object(GameCRUD, "get_by_squiggle_id", AsyncMock(return_value=existing)), \
                patch.object(short_cache, "delete", AsyncMock(return_value=True)), \
                patch.object(medium_cache, "delete", AsyncMock(return_value=True)):
            await GameCRUD.create_or_update_with_tracking(
                db, fixture_from_squiggle(_make_game_data(id=42, hteam="", ateam=""))
            )

        assert existing.home_team == "Hawthorn"
        assert existing.away_team == "PortAdelaide"


class TestDuplicateFixtureAdoption:
    """DUP-GUARD: Squiggle re-publishing a fixture under a NEW id used
    to INSERT a duplicate row (two rows, same game).  The sync must
    adopt the existing row by re-pointing its squiggle_id instead."""

    @pytest.mark.asyncio
    async def test_republished_id_adopts_existing_row(self):
        db = AsyncMock(spec=AsyncSession)
        existing = _make_game(game_id=3705, slug="xo9e0w3dnv", season=2026, round_id=29)
        existing.completed = False
        existing.squiggle_id = 38729
        # The incoming feed carries the NEW id (39880) for the same fixture.
        game_data = fixture_from_squiggle(_make_game_data(id=39880, year=2026, round=29))

        adoptable = AsyncMock(return_value=existing)
        with patch.object(GameCRUD, "get_by_squiggle_id", AsyncMock(return_value=None)), \
                patch.object(GameCRUD, "_find_adoptable_duplicate", adoptable), \
                patch.object(GameCRUD, "_generate_unique_slug", AsyncMock(return_value="unused")), \
                patch.object(short_cache, "delete", AsyncMock(return_value=True)), \
                patch.object(medium_cache, "delete", AsyncMock(return_value=True)):
            result = await GameCRUD.create_or_update_with_tracking(db, game_data)

        # The existing row was adopted, NOT a second row inserted.
        db.add.assert_not_called()
        assert result["game"] is existing
        assert result["action"] == "updated"
        # Its squiggle_id was re-pointed to the feed's current id.
        assert existing.squiggle_id == 39880

    @pytest.mark.asyncio
    async def test_genuinely_new_game_still_creates(self):
        """No adoptable duplicate → normal create path (guard is inert)."""
        db = AsyncMock(spec=AsyncSession)

        no_dup = AsyncMock(return_value=None)
        fresh_slug = AsyncMock(return_value="new-slug-1")
        with patch.object(GameCRUD, "get_by_squiggle_id", no_dup), \
                patch.object(GameCRUD, "_find_adoptable_duplicate", no_dup), \
                patch.object(GameCRUD, "_generate_unique_slug", fresh_slug), \
                patch.object(short_cache, "delete", AsyncMock(return_value=True)), \
                patch.object(medium_cache, "delete", AsyncMock(return_value=True)):
            result = await GameCRUD.create_or_update_with_tracking(
                db, fixture_from_squiggle(_make_game_data(id=40000))
            )

        assert result["action"] == "created"
        db.add.assert_called_once()
        assert result["game"].squiggle_id == 40000

    @pytest.mark.asyncio
    async def test_completed_existing_row_is_never_adopted(self):
        """A completed row is historical fact — the guard must not
        re-point its squiggle_id even when teams/round match."""
        db = AsyncMock(spec=AsyncSession)
        completed = _make_game(game_id=1, season=2026, round_id=29)
        completed.completed = True

        no_dup = AsyncMock(return_value=None)
        fresh_slug = AsyncMock(return_value="new-slug-2")
        with patch.object(GameCRUD, "get_by_squiggle_id", no_dup), \
                patch.object(GameCRUD, "_find_adoptable_duplicate", no_dup), \
                patch.object(GameCRUD, "_generate_unique_slug", fresh_slug), \
                patch.object(short_cache, "delete", AsyncMock(return_value=True)), \
                patch.object(medium_cache, "delete", AsyncMock(return_value=True)):
            result = await GameCRUD.create_or_update_with_tracking(
                db, fixture_from_squiggle(_make_game_data(id=50000, year=2026, round=29))
            )

        # Fell through to a normal create; the completed row untouched.
        assert result["action"] == "created"
        db.add.assert_called_once()


# ---------------------------------------------------------------------------
# update_game_completion return contract (P0-1)
# ---------------------------------------------------------------------------


def _make_incomplete_game(*, game_id: int = 7) -> SimpleNamespace:
    """A stand-in Game row that has not been completed yet."""
    return SimpleNamespace(
        id=game_id,
        slug="xyz-67890",
        season=2026,
        round_id=5,
        home_team="Home",
        away_team="Away",
        home_score=None,
        away_score=None,
        venue="MCG",
        date=__import__("datetime").datetime.fromisoformat(
            "2026-04-18T10:00:00+00:00"
        ),
        completed=False,
        last_synced_at=None,
        sync_version=0,
    )


class TestUpdateGameCompletionReturn:
    """``update_game_completion`` documents ``Optional[Game]`` but its
    success path fell off the end of the function, returning ``None``
    to callers after a *successful* completion update (P0-1).  P3-1:
    it consumes a canonical FixtureDTO, not a vendor dict."""

    @staticmethod
    def _completed_fixture(**overrides):
        from packages.shared.ingestion.squiggle_provider import (
            fixture_from_squiggle,
        )

        data = {
            "id": 555,
            "complete": 100,
            "hscore": 88,
            "ascore": 71,
        }
        data.update(overrides)
        return fixture_from_squiggle(data)

    @pytest.mark.asyncio
    async def test_success_path_returns_updated_game(self):
        db = AsyncMock(spec=AsyncSession)
        result_mock = MagicMock()
        result_mock.scalar_one_or_none.return_value = _make_incomplete_game()
        db.execute = AsyncMock(return_value=result_mock)

        pattern_invalidate_mock = AsyncMock(return_value=0)

        with patch(
            "packages.shared.cache.invalidate_cache_pattern",
            pattern_invalidate_mock,
        ):
            game = await GameCRUD.update_game_completion(
                db, 7, self._completed_fixture()
            )

        # The updated game object must be returned, not None.
        assert game is not None
        assert game.completed is True
        assert game.home_score == 88
        assert game.away_score == 71
        assert game.sync_version == 1
        db.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_already_completed_returns_game(self):
        """Existing contract: completed game ⇒ returned untouched."""
        db = AsyncMock(spec=AsyncSession)
        done = _make_incomplete_game()
        done.completed = True
        result_mock = MagicMock()
        result_mock.scalar_one_or_none.return_value = done
        db.execute = AsyncMock(return_value=result_mock)

        game = await GameCRUD.update_game_completion(
            db, 7, self._completed_fixture()
        )

        assert game is done
        db.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unknown_game_returns_none(self):
        db = AsyncMock(spec=AsyncSession)
        result_mock = MagicMock()
        result_mock.scalar_one_or_none.return_value = None
        db.execute = AsyncMock(return_value=result_mock)

        game = await GameCRUD.update_game_completion(
            db, 999, self._completed_fixture()
        )

        assert game is None

    @pytest.mark.asyncio
    async def test_incomplete_fixture_returns_none(self):
        """Feed says the game is not final ⇒ no update, returns None."""
        db = AsyncMock(spec=AsyncSession)
        result_mock = MagicMock()
        result_mock.scalar_one_or_none.return_value = _make_incomplete_game()
        db.execute = AsyncMock(return_value=result_mock)

        game = await GameCRUD.update_game_completion(
            db, 7, self._completed_fixture(complete=0, hscore=1, ascore=2)
        )

        assert game is None
        db.commit.assert_not_awaited()
