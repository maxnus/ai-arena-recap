"""Fill in match tags for matches the DB already holds.

The round sync stores tags as matches come in (`rounds.replace_match_tags`),
but it never lists a finished match twice. That leaves two gaps only a second
pass can close: every match stored before tags were kept at all, and tags
someone added by hand on aiarena.net after the match was final.

`/matches/?round=N` embeds each match's tags, so a round costs one request per
500 matches: a 240,000-match season is about 500 requests. Paced like the replay
archive's walk over the same listing, for the same reason (see AGENTS.md: a
backfill at ~26 requests/min degraded aiarena's API for two hours).

Safe to interrupt and re-run: a round is marked `tags_synced` once its tags are
stored, and a re-run skips it unless forced. Safe beside the live sync too: only
finished matches are written here, and unfinished ones are left to the live
sync, which stores their tags as they finish.
"""
import logging
import math
import time
from dataclasses import dataclass

from sqlalchemy import update
from sqlmodel import Session, func, select
from aiarena_api import AiArenaClient

from ai_arena_recap.config import settings
from ai_arena_recap.models import Match, Round
from ai_arena_recap.sync.common import utcnow
from ai_arena_recap.sync.rounds import replace_match_tags

log = logging.getLogger(__name__)


@dataclass
class TagBackfillStats:
    rounds: int = 0
    matches: int = 0
    tagged_matches: int = 0
    tags: int = 0
    failed_rounds: int = 0


def _rounds_to_do(session: Session, competition_id: int, *, force: bool) -> list[tuple[int, int, int]]:
    """(round id, round number, local match count) for each round still to list, newest first."""
    stmt = (
        select(Round.id, Round.number, func.count(Match.id))
        .join(Match, Match.round_id == Round.id, isouter=True)  # type: ignore[arg-type]
        .where(Round.competition_id == competition_id)
        .group_by(Round.id)  # type: ignore[arg-type]
        .order_by(Round.number.desc())  # type: ignore[attr-defined]
    )
    if not force:
        stmt = stmt.where(Round.tags_synced.is_(None))  # type: ignore[union-attr]
    return [(rid, number, count) for rid, number, count in session.exec(stmt).all() if count]


def _stored_matches(session: Session, competition_id: int) -> int:
    return session.exec(
        select(func.count())
        .select_from(Match)
        .join(Round, Match.round_id == Round.id)  # type: ignore[arg-type]
        .where(Round.competition_id == competition_id)
    ).one()


async def backfill_tags(
    session: Session,
    client: AiArenaClient,
    competition_ids: list[int],
    *,
    api_rate_per_minute: float | None = None,
    force: bool = False,
) -> TagBackfillStats:
    """List every round of ``competition_ids`` again and store its matches' tags.

    Only matches already in the DB get tags: import the season first
    (`sync --competition N` or `backfill -c N`). Rounds are walked newest first,
    so the matches people are looking at get their tags soonest.
    """
    stats = TagBackfillStats()
    if api_rate_per_minute:
        client.set_rate_per_minute(api_rate_per_minute)

    plan = {cid: _rounds_to_do(session, cid, force=force) for cid in competition_ids}
    pages = sum(max(1, math.ceil(n / settings.api_page_size)) for rounds in plan.values() for _, _, n in rounds)
    eta = f", ~{max(1, round(pages / api_rate_per_minute))} min" if api_rate_per_minute else ""
    log.info(
        "Backfilling tags for competitions %s: %d rounds, ~%d requests at %s req/min%s",
        competition_ids, sum(len(r) for r in plan.values()), pages,
        f"{api_rate_per_minute:.1f}" if api_rate_per_minute else "unpaced", eta,
    )

    t0 = time.monotonic()
    for competition_id, rounds in plan.items():
        if not rounds:
            if _stored_matches(session, competition_id):
                log.info("Competition %s: no rounds need tags", competition_id)
            else:
                # Only stored matches can take tags, so an unimported season
                # (or a mistyped id) would otherwise read as one already done.
                log.warning(
                    "Competition %s has no matches in the DB, so nothing to tag: import it first "
                    "(`sync --competition %s` or `backfill -c %s`)",
                    competition_id, competition_id, competition_id,
                )
            continue
        for done, (round_id, number, _) in enumerate(rounds, start=1):
            local = set(session.exec(select(Match.id).where(Match.round_id == round_id)).all())
            tags_by_match: dict[int, list[dict]] = {}
            try:
                async for m in client.list_matches_for_round(round_id):
                    # Matches the DB doesn't hold can't take tag rows (foreign
                    # key), and a listing without the field says nothing about
                    # tags, so it must not wipe the ones already stored.
                    if m["id"] not in local or "tags" not in m:
                        continue
                    # Nor may a match that hadn't finished when its page came
                    # back. Its tags arrive with its result, and the live sync
                    # stores them when it sees the match finish; pages here
                    # come seconds apart, so a live tick can finish and tag it
                    # before this round is written, and writing the stale []
                    # over that would stick: a final match is never re-listed.
                    if not (m.get("result") or {}).get("created"):
                        continue
                    tags_by_match[m["id"]] = m["tags"]
            except Exception as exc:  # noqa: BLE001
                # One round's failure costs that round, not the run; it stays
                # unmarked, so a re-run picks it up.
                stats.failed_rounds += 1
                log.warning("Competition %s round %s: listing failed: %s", competition_id, number, exc)
                continue
            stats.tags += replace_match_tags(session, tags_by_match)
            stats.matches += len(tags_by_match)
            stats.tagged_matches += sum(1 for tags in tags_by_match.values() if tags)
            session.exec(update(Round).where(Round.id == round_id).values(tags_synced=utcnow()))
            session.commit()
            stats.rounds += 1
            log.info(
                "Competition %s round %s (%d/%d): %d matches, %d tagged (%.0fs in)",
                competition_id, number, done, len(rounds), len(tags_by_match),
                sum(1 for tags in tags_by_match.values() if tags), time.monotonic() - t0,
            )

    log.info(
        "Tag backfill done: %d rounds, %d matches, %d tagged, %d tags%s",
        stats.rounds, stats.matches, stats.tagged_matches, stats.tags,
        f"; {stats.failed_rounds} rounds failed — re-run to retry them" if stats.failed_rounds else "",
    )
    return stats
