from datetime import date, datetime

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, SQLModel


class Competition(SQLModel, table=True):
    id: int = Field(primary_key=True)
    name: str
    status: str | None = None
    date_opened: datetime | None = None
    date_closed: datetime | None = None
    last_synced: datetime


class Bot(SQLModel, table=True):
    id: int = Field(primary_key=True)
    name: str
    user_id: int | None = None
    user_name: str | None = None
    plays_race: str | None = None
    type: str | None = None
    created: datetime | None = None
    game_display_id: str | None = None
    wiki_article_content: str | None = None
    bot_data_enabled: bool | None = None
    bot_zip_updated: datetime | None = None
    last_synced: datetime


class CompetitionParticipation(SQLModel, table=True):
    __tablename__ = "competition_participation"
    __table_args__ = (UniqueConstraint("competition_id", "bot_id", name="uq_compbot"),)

    id: int = Field(primary_key=True)
    competition_id: int = Field(foreign_key="competition.id", index=True)
    bot_id: int = Field(foreign_key="bot.id", index=True)
    elo: int | None = None
    highest_elo: int | None = None
    division_num: int | None = None
    in_placements: bool = False
    active: bool = True
    match_count: int = 0
    win_count: int = 0
    loss_count: int = 0
    tie_count: int = 0
    crash_count: int = 0
    win_perc: float | None = None
    loss_perc: float | None = None
    tie_perc: float | None = None
    crash_perc: float | None = None
    slug: str | None = None
    last_synced: datetime


class Round(SQLModel, table=True):
    __tablename__ = "round"
    __table_args__ = (UniqueConstraint("competition_id", "number", name="uq_compround"),)

    id: int = Field(primary_key=True)
    number: int = Field(index=True)
    competition_id: int = Field(foreign_key="competition.id", index=True)
    started: datetime | None = None
    finished: datetime | None = None
    complete: bool = False
    # When every match of the round was last listed with its tags: set by
    # `backfill-tags`, and by the round sync when no match of the round was
    # already final locally (the sync skips final matches, so then every match
    # came through a listing that saves tags; unfinished ones are listed again
    # until they finish). Only `backfill-tags` reads it, to skip rounds that
    # need nothing.
    tags_synced: datetime | None = None
    last_synced: datetime


class Map(SQLModel, table=True):
    __tablename__ = "map"

    id: int = Field(primary_key=True)
    name: str
    enabled: bool = True
    last_synced: datetime


class Match(SQLModel, table=True):
    id: int = Field(primary_key=True)
    round_id: int | None = Field(default=None, foreign_key="round.id", index=True)
    map_id: int | None = Field(default=None, foreign_key="map.id", index=True)
    created: datetime | None = None
    started: datetime | None = None
    result_type: str | None = None
    result_winner_bot_id: int | None = None
    result_created: datetime | None = None
    result_game_steps: int | None = None
    bot1_name: str | None = None
    bot2_name: str | None = None
    last_synced: datetime


class MatchParticipation(SQLModel, table=True):
    __tablename__ = "match_participation"

    id: int = Field(primary_key=True)
    match_id: int = Field(foreign_key="match.id", index=True)
    bot_id: int = Field(foreign_key="bot.id", index=True)
    participant_number: int
    starting_elo: int | None = None
    resultant_elo: int | None = None
    elo_change: int | None = None
    avg_step_time: float | None = None
    result: str | None = None
    result_cause: str | None = None
    last_synced: datetime


class MatchTag(SQLModel, table=True):
    """One tag on a match, as aiarena lists it under the match's ``tags``.

    Mostly set by the bots themselves: a bot reports tags during the game and
    aiarena files them under the bot's author. People can also tag any match by
    hand on aiarena.net. ``user_id`` is an aiarena user, the same id space as
    ``Bot.user_id``, which is where the tagger's name comes from."""
    __tablename__ = "match_tag"
    __table_args__ = (UniqueConstraint("match_id", "user_id", "tag_name", name="uq_matchtag"),)

    id: int | None = Field(default=None, primary_key=True)
    # No index of its own: uq_matchtag leads with match_id, so its index already
    # serves every lookup by match.
    match_id: int = Field(foreign_key="match.id")
    user_id: int
    tag_name: str


class PageView(SQLModel, table=True):
    """One daily hit counter per request path.

    Generic by design — keyed on the raw URL path (``/bots/123``, ``/rankings``,
    ``/``), so every page is tracked without per-page wiring. One row per
    (path, day) keeps the table tiny while still supporting both all-time totals
    and time-windowed queries. Written by the page-view middleware (crawlers and
    non-HTML responses excluded); see ``web/app.py``."""
    __tablename__ = "page_view"
    __table_args__ = (UniqueConstraint("path", "day", name="uq_pageview_path_day"),)

    id: int = Field(primary_key=True)
    path: str
    day: date
    count: int = 0
