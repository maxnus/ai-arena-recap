from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case
from sqlalchemy.orm import aliased
from sqlmodel import Session, func, select

from ai_arena_recap.models import Bot, CompetitionParticipation, Map, Match, MatchParticipation, MatchTag, Round
from ai_arena_recap.web import season as season_mod
from ai_arena_recap.web.deps import get_session
from ai_arena_recap.web.queries import (
    MATCHUP_MIN_GAMES,
    MATCHUP_WINDOW_DAYS,
    STEPS_PER_SECOND,
    WLT_RESULTS,
    bot_race_elo_history,
    bot_rank_history,
    recent_matchups,
)

router = APIRouter(prefix="/api")


@router.get("/ladder.json")
def ladder_json(session: Session = Depends(get_session)) -> dict[str, Any]:
    rows = session.exec(
        select(CompetitionParticipation, Bot)
        .join(Bot, CompetitionParticipation.bot_id == Bot.id)
        .where(CompetitionParticipation.competition_id == season_mod.cid())
        .where(season_mod.ladder_filter())
        .order_by(
            CompetitionParticipation.division_num.asc().nullslast(),
            CompetitionParticipation.elo.desc().nullslast(),
        )
    ).all()

    # Per-bot avg step time and avg in-game duration across the current
    # competition. Restricted to matches with a recorded W/L/T result —
    # excludes errors / crashes that skew the averages.
    stat_rows = session.exec(
        select(
            MatchParticipation.bot_id,
            func.avg(MatchParticipation.avg_step_time),
            func.avg(Match.result_game_steps),
        )
        .join(Match, Match.id == MatchParticipation.match_id)
        .join(Round, Round.id == Match.round_id)
        .where(Round.competition_id == season_mod.cid())
        .where(MatchParticipation.result.in_(WLT_RESULTS))
        .group_by(MatchParticipation.bot_id)
    ).all()
    avg_step_by_bot = {bot_id: float(s) for bot_id, s, _ in stat_rows if s is not None}
    avg_duration_by_bot = {
        bot_id: float(steps) / STEPS_PER_SECOND for bot_id, _, steps in stat_rows if steps is not None
    }

    data: list[dict[str, Any]] = []
    awaiting: list[dict[str, Any]] = []
    for cp, bot in rows:
        # division_num is 0 (or null) for bots accepted into the competition
        # but not yet placed into a division — they have no meaningful ELO,
        # match count, or rank. Surface them in a separate "Awaiting Entry"
        # list so they don't pollute the live standings.
        if not cp.division_num:
            awaiting.append({
                "bot_id": bot.id,
                "name": bot.name,
                "author": bot.user_name,
                "race": bot.plays_race,
                "type": bot.type,
            })
            continue
        data.append({
            "rank": len(data) + 1,
            "bot_id": bot.id,
            "name": bot.name,
            "author": bot.user_name,
            "race": bot.plays_race,
            "type": bot.type,
            "division": cp.division_num,
            "elo": cp.elo,
            "highest_elo": cp.highest_elo,
            "match_count": cp.match_count,
            "win_count": cp.win_count,
            "loss_count": cp.loss_count,
            "tie_count": cp.tie_count,
            "crash_count": cp.crash_count,
            "win_perc": round(cp.win_perc, 2) if cp.win_perc is not None else None,
            "avg_step_time": avg_step_by_bot.get(bot.id),
            "avg_duration_s": avg_duration_by_bot.get(bot.id),
        })

    return {"data": data, "awaiting": awaiting}


@router.get("/bots/search.json")
def bot_search_json(
    q: str = Query("", max_length=100),
    limit: int = Query(20, ge=1, le=100),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Substring search over Bot.name. Includes bots no longer active on the
    current ladder (LEFT JOIN on CompetitionParticipation). Ordered by match
    quality (exact > prefix > contains), then active-before-inactive, then
    ELO desc, then name."""
    needle = q.strip().lower()
    if not needle:
        return {"data": []}

    # Escape LIKE wildcards so a user typing % or _ doesn't get unexpected matches.
    safe = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    contains_pattern = f"%{safe}%"
    prefix_pattern = f"{safe}%"

    name_lower = func.lower(Bot.name)
    tier = case(
        (name_lower == needle, 0),
        (name_lower.like(prefix_pattern, escape="\\"), 1),
        else_=2,
    )

    rows = session.exec(
        select(Bot, CompetitionParticipation)
        .outerjoin(
            CompetitionParticipation,
            (CompetitionParticipation.bot_id == Bot.id)
            & (CompetitionParticipation.competition_id == season_mod.cid()),
        )
        .where(name_lower.like(contains_pattern, escape="\\"))
        .order_by(
            tier.asc(),
            CompetitionParticipation.active.desc().nullslast(),
            CompetitionParticipation.elo.desc().nullslast(),
            Bot.name.asc(),
        )
        .limit(limit)
    ).all()

    data = []
    for bot, cp in rows:
        data.append({
            "bot_id": bot.id,
            "name": bot.name,
            "race": bot.plays_race,
            "author": bot.user_name,
            "type": bot.type,
            "active": bool(cp.active) if cp else False,
            "in_competition": cp is not None,
            "elo": cp.elo if cp else None,
            "highest_elo": cp.highest_elo if cp else None,
        })
    return {"data": data}


def _tags_by_match(session: Session, match_ids: list[int]) -> dict[int, dict[int, list[str]]]:
    """{match id: {tagger's user id: [tag names]}} for these matches, in aiarena's order.

    One query for the whole page. The id list is at most the endpoint's page
    cap (10,000), inside SQLite's 32,766 bound-parameter limit."""
    out: dict[int, dict[int, list[str]]] = {}
    if not match_ids:
        return out
    rows = session.exec(
        select(MatchTag.match_id, MatchTag.user_id, MatchTag.tag_name)
        .where(MatchTag.match_id.in_(match_ids))  # type: ignore[attr-defined]
        .order_by(MatchTag.id)  # type: ignore[arg-type]
    ).all()
    for match_id, user_id, tag_name in rows:
        out.setdefault(match_id, {}).setdefault(user_id, []).append(tag_name)
    return out


@router.get("/bots/{bot_id}/matches.json")
def bot_matches_json(
    bot_id: int,
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=10000),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    bot = session.get(Bot, bot_id)
    if bot is None:
        raise HTTPException(status_code=404, detail="Bot not found")

    Opp = aliased(MatchParticipation)
    OppBot = aliased(Bot)

    # Matches belong to a season through their round, and this page is always
    # being viewed inside one. Without the filter a bot's history is its whole
    # career: an archived season's page listed matches played after it closed,
    # and every season would blend into every other as the archive grows.
    base = (
        select(MatchParticipation, Match, Opp, OppBot, Map, Round)
        .join(Match, Match.id == MatchParticipation.match_id)
        .join(Round, Round.id == Match.round_id)
        .outerjoin(Opp, (Opp.match_id == Match.id) & (Opp.bot_id != bot_id))
        .outerjoin(OppBot, OppBot.id == Opp.bot_id)
        .outerjoin(Map, Map.id == Match.map_id)
        .where(MatchParticipation.bot_id == bot_id)
        .where(Round.competition_id == season_mod.cid())
    )

    total = session.exec(
        select(func.count())
        .select_from(MatchParticipation)
        .join(Match, Match.id == MatchParticipation.match_id)
        .join(Round, Round.id == Match.round_id)
        .where(MatchParticipation.bot_id == bot_id)
        .where(Round.competition_id == season_mod.cid())
    ).one()
    last_page = max(1, (total + size - 1) // size)

    rows = session.exec(
        base.order_by(Match.started.desc().nullslast(), Match.id.desc())
        .limit(size)
        .offset((page - 1) * size)
    ).all()

    # A bot reports its tags under its author's account, so "this bot's tags"
    # are the ones its author filed and the opponent's are its author's. When
    # one author wrote both bots the two can't be told apart, and the tags show
    # in both columns. Tags by anyone else are on the match page only.
    tags = _tags_by_match(session, [match.id for _mp, match, *_ in rows])

    data = []
    for mp, match, opp_mp, opp_bot, mp_map, round_row in rows:
        by_user = tags.get(match.id, {})
        opp_author = opp_bot.user_id if opp_bot else None
        data.append({
            "match_id": match.id,
            "round_number": round_row.number if round_row else None,
            "started": match.started.isoformat() if match.started else None,
            "ended": match.result_created.isoformat() if match.result_created else None,
            "game_steps": match.result_game_steps,
            "map": mp_map.name if mp_map else None,
            "opponent_id": opp_bot.id if opp_bot else None,
            "opponent_name": opp_bot.name if opp_bot else None,
            "opponent_race": opp_bot.plays_race if opp_bot else None,
            "result": mp.result,
            "result_cause": mp.result_cause,
            "result_type": match.result_type,
            "starting_elo": mp.starting_elo,
            "resultant_elo": mp.resultant_elo,
            "elo_change": mp.elo_change,
            "avg_step_time": mp.avg_step_time,
            "tags": by_user.get(bot.user_id, []) if bot.user_id is not None else [],
            "opponent_tags": by_user.get(opp_author, []) if opp_author is not None else [],
        })

    return {"data": data, "last_page": last_page, "total": total}


@router.get("/matches/{match_id}/recent-vs.json")
def match_recent_vs_json(
    match_id: int,
    days: int = Query(30, ge=1, le=365),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """All matches between the same two bots in the last `days` days, newest first."""
    if session.get(Match, match_id) is None:
        raise HTTPException(status_code=404, detail="Match not found")

    bot_ids = list(session.exec(
        select(MatchParticipation.bot_id).where(MatchParticipation.match_id == match_id)
    ).all())
    if len(bot_ids) != 2:
        return {"data": [], "days": days}

    # Same anchoring as the matchup window: on an archived season, count back
    # from when it closed rather than from today.
    cutoff = season_mod.window_anchor() - timedelta(days=days)

    # Match IDs that have both of these bots as participants.
    head_to_head_match_ids = session.exec(
        select(MatchParticipation.match_id)
        .where(MatchParticipation.bot_id.in_(bot_ids))
        .group_by(MatchParticipation.match_id)
        .having(func.count(func.distinct(MatchParticipation.bot_id)) == 2)
    ).all()

    rows = session.exec(
        select(Match, Map)
        .join(Round, Round.id == Match.round_id)
        .outerjoin(Map, Map.id == Match.map_id)
        .where(Match.id.in_(head_to_head_match_ids))
        .where(Match.started >= cutoff)
        .where(Round.competition_id == season_mod.cid())
        .order_by(Match.started.desc())
    ).all()

    bot_name_by_id = {
        b.id: b.name for b in session.exec(select(Bot).where(Bot.id.in_(bot_ids))).all()
    }

    data = []
    for m, mp in rows:
        winner_name = bot_name_by_id.get(m.result_winner_bot_id) if m.result_winner_bot_id else None
        data.append({
            "match_id": m.id,
            "started": m.started.isoformat() if m.started else None,
            "ended": m.result_created.isoformat() if m.result_created else None,
            "game_steps": m.result_game_steps,
            "map": mp.name if mp else None,
            "result_type": m.result_type,
            "winner_name": winner_name,
        })

    return {
        "data": data,
        "days": days,
        "bot_ids": bot_ids,
        "bot_names": [bot_name_by_id.get(b) for b in bot_ids],
    }


@router.get("/bots/{bot_id}/matchups.json")
def bot_matchups_json(
    bot_id: int,
    window_days: int = Query(MATCHUP_WINDOW_DAYS, ge=1, le=365),
    min_games: int = Query(MATCHUP_MIN_GAMES, ge=1, le=1000),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    if session.get(Bot, bot_id) is None:
        raise HTTPException(status_code=404, detail="Bot not found")
    return {
        "data": recent_matchups(session, bot_id, window_days=window_days, min_games=min_games),
        "window_days": window_days,
        "min_games": min_games,
    }


@router.get("/bots/{bot_id}/rank-history.json")
def bot_rank_history_json(bot_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    """For each round in the current competition, return the bot's rank
    (1 = best) based on mean resultant_elo across that round's matches."""
    if session.get(Bot, bot_id) is None:
        raise HTTPException(status_code=404, detail="Bot not found")
    return {"data": bot_rank_history(session, bot_id)}


@router.get("/bots/{bot_id}/race-elo-history.json")
def bot_race_elo_history_json(bot_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    """Per-round per-opponent-race ELO, simulated forward with K=16 against
    the opponent's overall ELO."""
    if session.get(Bot, bot_id) is None:
        raise HTTPException(status_code=404, detail="Bot not found")
    return {"data": bot_race_elo_history(session, bot_id)}
