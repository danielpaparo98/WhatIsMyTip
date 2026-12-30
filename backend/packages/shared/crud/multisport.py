"""Sport-generic CRUD + participant identity (P1-5 / P1-6, ADR 0001).

The defining property of this layer: **scoping is mandatory**.  Every
multi-row lookup takes ``season_id`` as a required keyword-only
argument — an unscoped query is a ``TypeError`` at the call site
(compile-time-visible), never silent cross-sport row mixing at runtime.
The legacy AFL CRUD keeps its legacy signatures until the cutover.

``ParticipantResolver`` replaces ``canonical_team()`` on write paths:
identity is resolved against the ``participants``/``team_aliases``
tables, with the teams.py canonical map as a transitional AFL fallback
until aliases are fully seeded (ADR 0001 / P1-6).
"""

from typing import TYPE_CHECKING, Any, Dict, Iterable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..logger import get_logger
from ..models import (
    DERIVED_EVENT_TABLES,
    Event,
    EventParticipant,
    EventSourceRef,
    Participant,
    Team,
    TeamAlias,
)
from ..services.placeholders import is_placeholder_venue

if TYPE_CHECKING:
    # Runtime-safe forward reference: upsert_fixture's annotation is a
    # string and the DTO is only needed by type checkers (review F821).
    from ..ingestion import FixtureDTO

logger = get_logger(__name__)


class EventCRUD:
    """Read access to ``events`` — every multi-row lookup is scoped."""

    @staticmethod
    async def get_by_season(
        db: AsyncSession, *, season_id: int, limit: Optional[int] = None
    ) -> list[Event]:
        stmt = select(Event).where(Event.season_id == season_id).order_by(Event.starts_at)
        if limit is not None:
            stmt = stmt.limit(limit)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def get_by_round(
        db: AsyncSession, *, season_id: int, round_id: int
    ) -> list[Event]:
        result = await db.execute(
            select(Event)
            .where(Event.season_id == season_id, Event.round_id == round_id)
            .order_by(Event.starts_at)
        )
        return list(result.scalars().all())

    @staticmethod
    async def get_upcoming(
        db: AsyncSession, *, season_id: int, limit: int = 50
    ) -> list[Event]:
        result = await db.execute(
            select(Event)
            .where(
                Event.season_id == season_id,
                Event.completed.is_(False),
                Event.status == "scheduled",
            )
            .order_by(Event.starts_at)
            .limit(limit)
        )
        return list(result.scalars().all())

    @staticmethod
    async def get_by_slug(db: AsyncSession, slug: str) -> Optional[Event]:
        result = await db.execute(select(Event).where(Event.slug == slug))
        return result.scalar_one_or_none()

    @staticmethod
    async def get_participants(
        db: AsyncSession, *, event_id: int
    ) -> list["EventParticipantRow"]:  # noqa: F821 - forward typing hint only

        result = await db.execute(
            select(EventParticipant).where(EventParticipant.event_id == event_id)
        )
        return list(result.scalars().all())  # type: ignore[return-value]

    @staticmethod
    async def upsert_fixture(
        db: AsyncSession,
        *,
        season_id: int,
        fixture: "FixtureDTO",
        home_participant_id: Optional[int],
        away_participant_id: Optional[int],
    ) -> Optional[Event]:
        """Insert or update an event from a canonical fixture DTO.

        Phase 5: the FIRST write path onto the events tables — used by
        the local-competition sync (WAFL pilot).

        Resolution order:
          1. source ref ``(fixture.source, fixture.external_id)``;
          2. natural key ``(season_id, 'match', round_id, starts_at, venue)``;
          3. create new.

        ``fixture.starts_at`` must already be converted to the
        competition's venue-local naive form (the sync service does the
        tz conversion — this layer stays tz-agnostic).  Idempotent:
        re-syncing updates in place and never duplicates.
        """
        import hashlib
        from datetime import datetime, timezone


        now = datetime.now(timezone.utc)
        event: Optional[Event] = None
        # Set in the update path (AFLW-2026 identity refresh); the
        # sides/cleanup block below runs for creates too.
        identity_refresh_applied = False

        # 1. source ref (fast path on re-sync)
        if fixture.external_id is not None:
            ref = (
                await db.execute(
                    select(EventSourceRef).where(
                        EventSourceRef.source == fixture.source,
                        EventSourceRef.external_id == str(fixture.external_id),
                    )
                )
            ).scalar_one_or_none()
            if ref is not None:
                event = (
                    await db.execute(select(Event).where(Event.id == ref.event_id))
                ).scalar_one_or_none()

        # 2. natural key
        if event is None:
            event = (
                await db.execute(
                    select(Event).where(
                        Event.season_id == season_id,
                        Event.event_type == "match",
                        Event.round_id == fixture.round_id,
                        Event.starts_at == fixture.starts_at,
                        Event.venue == fixture.venue,
                    )
                )
            ).scalar_one_or_none()

        has_result = (
            fixture.home_score is not None
            and fixture.away_score is not None
            and fixture.home_score != fixture.away_score
        )
        winning_side = None
        if has_result:
            winning_side = (
                "home" if fixture.home_score > fixture.away_score else "away"
            )

        if event is not None:
            # ---- update in place -----------------------------------
            # NOTE: scores live on EventParticipant sides, never on the
            # event row (ADR 0001).
            changed = False
            new_completed = bool(fixture.completed)
            if event.completed != new_completed:
                event.completed = new_completed
                changed = True
            new_status = "completed" if fixture.completed else "scheduled"
            if event.status != new_status:
                event.status = new_status
                changed = True

            # AFLW-2026 REGRESSION (2026-11-12, prod): the feed resolves
            # finals brackets IN PLACE — the same external_id flips from
            # a placeholder fixture ("1st" vs "4th", venue "To Be
            # Confirmed", nominal time) to the real one. Refresh the
            # event's identity (venue/starts_at/round) so the real
            # fixture is not trapped in placeholder clothing. Guarded by
            # the natural key: if another event already holds the
            # target slot, leave the identity alone (the sides block
            # below still re-points the teams).
            stored_is_placeholder = is_placeholder_venue(event.venue)
            incoming_is_real = (
                bool(fixture.venue)
                and bool(fixture.starts_at)
                and not is_placeholder_venue(fixture.venue)
                and fixture.home_participant is not None
                and fixture.away_participant is not None
            )
            identity_changed = (
                stored_is_placeholder
                and incoming_is_real
                and (
                    event.venue != fixture.venue
                    or event.starts_at != fixture.starts_at
                    or event.round_id != fixture.round_id
                )
            )
            if identity_changed:
                key_clash = (
                    await db.execute(
                        select(Event.id).where(
                            Event.season_id == season_id,
                            Event.event_type == "match",
                            Event.round_id == fixture.round_id,
                            Event.starts_at == fixture.starts_at,
                            Event.venue == fixture.venue,
                            Event.id != event.id,
                        )
                    )
                ).scalar_one_or_none()
                if key_clash is None:
                    event.venue = fixture.venue
                    event.starts_at = fixture.starts_at
                    event.round_id = fixture.round_id
                    identity_refresh_applied = True
                    changed = True

            if changed:
                event.sync_version = (event.sync_version or 0) + 1
            event.last_synced_at = now
        else:
            # ---- create --------------------------------------------
            digest = hashlib.sha1(
                f"{fixture.source}:{fixture.external_id}".encode()
            ).hexdigest()[:8]
            slug = f"{fixture.source[:4]}-{digest}"
            event = Event(
                season_id=season_id,
                event_type="match",
                round_id=fixture.round_id,
                venue=fixture.venue,
                starts_at=fixture.starts_at,
                status="completed" if fixture.completed else "scheduled",
                completed=bool(fixture.completed),
                slug=slug,
                last_synced_at=now,
                sync_version=1,
            )
            db.add(event)
            await db.flush()

            if fixture.external_id is not None:
                db.add(
                    EventSourceRef(
                        event_id=event.id,
                        source=fixture.source,
                        external_id=str(fixture.external_id),
                    )
                )

        # ---- event participants (sides) ----------------------------
        # AFLW-2026 REGRESSION (2026-11-12): key rows by SIDE, not by
        # participant_id — a placeholder resolution RENAMES the sides
        # ("1st"→"Carlton"), and a participant_id-keyed merge cannot see
        # that; it would insert second home/away rows and blow the
        # unique (event_id, side) constraint, rolling the whole fixture
        # back every sync.
        existing_sides = (
            await db.execute(
                select(EventParticipant).where(
                    EventParticipant.event_id == event.id
                )
            )
        ).scalars().all()
        sides_by_side = {s.side: s for s in existing_sides}
        rows_by_pid = {
            s.participant_id: s
            for s in existing_sides
            if s.participant_id is not None
        }

        # A genuine home/away SWAP (finals venue assignment can flip the
        # nominal home team when a bracket resolves) cannot be expressed
        # as two in-place participant_id updates: either intermediate
        # state violates unique (event_id, participant_id) because the
        # constraint is non-deferrable and enforced per-row. Replace
        # both side rows instead — deletes are flushed BEFORE the
        # inserts below (SQLAlchemy emits same-table deletes last in a
        # combined flush).
        swap_detected = (
            home_participant_id is not None
            and away_participant_id is not None
            and home_participant_id != away_participant_id
            and (
                (
                    rows_by_pid.get(home_participant_id) is not None
                    and rows_by_pid[home_participant_id].side != "home"
                )
                or (
                    rows_by_pid.get(away_participant_id) is not None
                    and rows_by_pid[away_participant_id].side != "away"
                )
            )
        )
        if swap_detected:
            for s in existing_sides:
                if s.side in ("home", "away"):
                    db.delete(s)
            sides_by_side = {}
            existing_sides = []
            await db.flush()  # deletes land before the new inserts

        reidentified = False
        for side, name, score, pid in (
            ("home", fixture.home_participant, fixture.home_score, home_participant_id),
            ("away", fixture.away_participant, fixture.away_score, away_participant_id),
        ):
            if pid is None:
                continue  # TBC side — no participant identity yet
            is_winner = (side == winning_side) if has_result else None
            row = sides_by_side.get(side)
            if row is not None:
                if row.participant_id != pid:
                    row.participant_id = pid
                    reidentified = True
                row.score = score
                row.is_winner = is_winner
            else:
                db.add(
                    EventParticipant(
                        event_id=event.id,
                        participant_id=pid,
                        side=side,
                        score=score,
                        is_winner=is_winner,
                    )
                )
                if swap_detected:
                    reidentified = True

        if reidentified or identity_refresh_applied:
            # The matchup (or its identity) changed under this event id:
            # every derived row (tips, picks, AI copy, weather snapshot)
            # may describe the OLD placeholder matchup. Clear them — the
            # sync's tip refresh regenerates tips/predictions
            # immediately, and the nightly NLP sweep + supplementary
            # sync rewrite explanations/analyses/reports/weather against
            # the real fixture (all are skip-if-exists, so they MUST be
            # gone).
            from sqlalchemy import delete

            for model in DERIVED_EVENT_TABLES:
                await db.execute(
                    delete(model).where(model.event_id == event.id)
                )

        await db.flush()
        return event


# TEAM-IDENTITY (2026-09-30, user request): public identity read over
# the teams extension rows the ingestion already captured (migration 0011).
class ParticipantCRUD:
    """Read access to ``participants`` rows for public surfaces."""

    @staticmethod
    async def list_team_identities(
        db: AsyncSession, sport_id: Optional[str] = None
    ) -> list[dict[str, Any]]:
        """Team-kind participants with their club identity, name-ordered.

        ``Participant`` rows LEFT JOINed to their ``teams`` extension so
        clubs captured without identity data still appear (identity
        fields then ``None`` — the frontend falls back to its badge
        renderer).  Only the five identity columns are selected.  An
        unknown ``sport_id`` simply matches no rows — a filter, never an
        error.
        """
        stmt = (
            select(
                Participant.name,
                Team.abbreviation,
                Team.logo_url,
                Team.primary_color,
                Team.secondary_color,
            )
            .outerjoin(Team, Team.participant_id == Participant.id)
            .where(Participant.kind == "team")
            .order_by(Participant.name.asc())
        )
        if sport_id is not None:
            stmt = stmt.where(Participant.sport_id == sport_id)
        rows = (await db.execute(stmt)).all()
        return [
            {
                "name": row.name,
                "abbreviation": row.abbreviation,
                "logo_url": row.logo_url,
                "primary_color": row.primary_color,
                "secondary_color": row.secondary_color,
            }
            for row in rows
        ]


class ParticipantResolver:
    """Resolve raw feed/source names to ``participants`` rows.

    Resolution order:
      1. exact (sport, kind='team', name) match;
      2. ``team_aliases`` lookup scoped to the sport;
      3. ``canonical_team()`` AFL fallback → retry step 1 (transitional
         safety net until aliases are seeded — see ADR 0001 / P1-6).
    """

    def __init__(self, db: AsyncSession, sport_id: str):
        self.db = db
        self.sport_id = sport_id

    async def resolve(self, name: Optional[str]) -> Optional[Participant]:
        from ..teams import canonical_team

        if not name or not name.strip():
            return None
        stripped = name.strip()

        # 1. exact name
        result = await self.db.execute(
            select(Participant).where(
                Participant.sport_id == self.sport_id,
                Participant.kind == "team",
                Participant.name == stripped,
            )
        )
        participant = result.scalar_one_or_none()
        if participant is not None:
            return participant

        # 2. alias table
        result = await self.db.execute(
            select(Participant)
            .join(TeamAlias, TeamAlias.team_participant_id == Participant.id)
            .where(
                Participant.sport_id == self.sport_id,
                TeamAlias.alias == stripped,
            )
        )
        participant = result.scalar_one_or_none()
        if participant is not None:
            return participant

        # 3. AFL canonical fallback (transitional)
        canonical = canonical_team(stripped)
        if canonical and canonical != stripped:
            result = await self.db.execute(
                select(Participant).where(
                    Participant.sport_id == self.sport_id,
                    Participant.kind == "team",
                    Participant.name == canonical,
                )
            )
            return result.scalar_one_or_none()

        return None

    async def ensure_team(
        self,
        name: str,
        *,
        aliases: Iterable[str] = (),
        logo_url: Optional[str] = None,
        primary_color: Optional[str] = None,
        secondary_color: Optional[str] = None,
    ) -> Participant:
        """Resolve or create a team participant, registering aliases.

        Identity kwargs (logo URL / colours, migration 0011) are written
        onto the Team row on create; on an EXISTING team they only
        backfill fields still NULL — a value already on file is never
        clobbered by a later sync.
        """
        identity: Dict[str, str] = {}
        for field, value in (
            ("logo_url", logo_url),
            ("primary_color", primary_color),
            ("secondary_color", secondary_color),
        ):
            if value:
                identity[field] = value

        existing = await self.resolve(name)
        if existing is not None:
            if identity:
                await self._backfill_team_identity(
                    int(existing.id), identity
                )
            return existing

        from ..teams import canonical_team

        canonical = canonical_team(name) or name.strip()
        participant = Participant(sport_id=self.sport_id, kind="team", name=canonical)
        self.db.add(participant)
        await self.db.flush()  # assign id

        team = Team(participant_id=participant.id, **identity)
        self.db.add(team)

        for alias in aliases:
            alias_value = (alias or "").strip()
            if not alias_value or alias_value == canonical:
                continue
            self.db.add(
                TeamAlias(team_participant_id=participant.id, alias=alias_value)
            )

        logger.debug(
            "ParticipantResolver: created team participant %s (sport=%s)",
            canonical,
            self.sport_id,
        )
        return participant

    async def _backfill_team_identity(
        self, participant_id: int, identity: Dict[str, str]
    ) -> None:
        """Fill NULL identity fields on an existing team's Team row."""
        result = await self.db.execute(
            select(Team).where(Team.participant_id == participant_id)
        )
        team = result.scalar_one_or_none()
        if team is None:
            # Data drift: a team participant without its extension row.
            self.db.add(Team(participant_id=participant_id, **identity))
            await self.db.flush()
            return
        changed = False
        for field, value in identity.items():
            if getattr(team, field) is None:
                setattr(team, field, value)
                changed = True
        if changed:
            await self.db.flush()


__all__ = ["EventCRUD", "ParticipantCRUD", "ParticipantResolver"]
