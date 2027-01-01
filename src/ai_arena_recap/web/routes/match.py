import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlmodel import Session, func, select
from starlette.concurrency import run_in_threadpool

from ai_arena_recap.api_client import new_client
from ai_arena_recap.models import Bot, Map, Match, MatchParticipation, MatchTag
from ai_arena_recap.sync.replays import find_local_replay
from ai_arena_recap.web.deps import get_session, open_session, render

log = logging.getLogger(__name__)
router = APIRouter()


def _tag_groups(session: Session, match_id: int, participations: list) -> list[dict]:
    """The match's tags grouped by who tagged it, as aiarena's "Tagged by" table.

    Most tags come from a bot, filed under its author, so a tagger who wrote
    exactly one of the two bots is shown as that bot. Anyone else (a person
    tagging by hand, or one author behind both bots) is shown by name, which
    comes from the bots we know they wrote. Participants come first, in seat
    order, then everyone else by name, then taggers we have no name for.
    """
    rows = session.exec(
        select(MatchTag.user_id, MatchTag.tag_name)
        .where(MatchTag.match_id == match_id)
        .order_by(MatchTag.id)  # type: ignore[arg-type]
    ).all()
    if not rows:
        return []
    by_user: dict[int, list[str]] = {}
    for user_id, tag_name in rows:
        by_user.setdefault(user_id, []).append(tag_name)

    names = dict(session.exec(
        select(Bot.user_id, func.max(Bot.user_name))
        .where(Bot.user_id.in_(list(by_user)))  # type: ignore[union-attr]
        .where(Bot.user_name.is_not(None))  # type: ignore[union-attr]
        .group_by(Bot.user_id)  # type: ignore[arg-type]
    ).all())
    authored: dict[int, list[tuple[int, Bot]]] = {}
    for seat, (_mp, bot) in enumerate(participations):
        if bot.user_id is not None:
            authored.setdefault(bot.user_id, []).append((seat, bot))

    groups = []
    for user_id, tags in by_user.items():
        bots = authored.get(user_id, [])
        seat, bot = bots[0] if len(bots) == 1 else (None, None)
        groups.append({
            "user_id": user_id,
            "user_name": names.get(user_id),
            "bot": bot,
            "seat": seat,
            "tags": tags,
        })
    groups.sort(key=lambda g: (
        g["seat"] is None,
        g["seat"] if g["seat"] is not None else 0,
        g["user_name"] is None,
        (g["user_name"] or "").lower(),
        g["user_id"],
    ))
    return groups


@router.get("/matches/{match_id}")
def match_page(match_id: int, request: Request, session: Session = Depends(get_session)):
    match = session.get(Match, match_id)
    if match is None:
        raise HTTPException(status_code=404, detail="Match not found")

    parts = session.exec(
        select(MatchParticipation, Bot)
        .join(Bot, Bot.id == MatchParticipation.bot_id)
        .where(MatchParticipation.match_id == match_id)
        .order_by(MatchParticipation.participant_number.asc())
    ).all()

    map_obj = session.get(Map, match.map_id) if match.map_id else None

    return render(
        request,
        "match.html",
        match=match,
        participations=parts,
        map=map_obj,
        tag_groups=_tag_groups(session, match_id, parts),
    )


def _stored_replay(match_id: int) -> tuple[Path, str] | None:
    """(path, download filename) of our own copy of a match's replay, or None.

    Raises 404 for a match we don't know. Opens and closes its own session, so
    the caller holds no connection while it goes on to wait for aiarena."""
    with open_session() as session:
        match = session.get(Match, match_id)
        if match is None:
            raise HTTPException(status_code=404, detail="Match not found")

        # The archive is served whether or not the live rolling cache is enabled:
        # those are separate stores, and a season we deliberately kept should not
        # stop being served because the live cache is switched off.
        local_path = find_local_replay(session, match_id)
        if local_path is None:
            return None
        map_obj = session.get(Map, match.map_id) if match.map_id else None
        parts = [str(match_id)]
        if match.bot1_name:
            parts.append(match.bot1_name)
        if match.bot2_name:
            parts.append(match.bot2_name)
        if map_obj:
            parts.append(map_obj.name)
        return local_path, "_".join(parts) + ".SC2Replay"


@router.get("/matches/{match_id}/replay")
async def match_replay(match_id: int):
    """Serve our copy of the replay, or redirect to a fresh signed aiarena URL (they expire in 1h).

    The lookup runs in the threadpool because this handler is ``async``: a query
    made here directly would stall the event loop, and every other request with it."""
    stored = await run_in_threadpool(_stored_replay, match_id)
    if stored is not None:
        path, filename = stored
        return FileResponse(path=str(path), media_type="application/octet-stream", filename=filename)

    try:
        async with new_client() as client:
            data = await client.get_match(match_id)
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to fetch fresh replay URL for match %s: %s", match_id, exc)
        raise HTTPException(
            status_code=503,
            detail="aiarena.net is unreachable; cannot generate a replay download link right now.",
        ) from exc
    result = data.get("result") or {}
    url = result.get("replay_file")
    if not url:
        raise HTTPException(status_code=404, detail="No replay available for this match")
    return RedirectResponse(url, status_code=302)
