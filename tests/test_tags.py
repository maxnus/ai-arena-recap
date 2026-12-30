"""Match tags: stored by the round sync, filled in by `backfill-tags`, shown on
the match page grouped by who tagged the match."""
import asyncio
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlmodel import select

from ai_arena_recap import db as db_module
from ai_arena_recap.config import settings
from ai_arena_recap.models import Bot, Competition, Match, MatchParticipation, MatchTag, Round
from ai_arena_recap.sync.common import upsert
from ai_arena_recap.sync.rounds import replace_match_tags, sync_rounds_and_matches
from ai_arena_recap.sync.tags import backfill_tags
from ai_arena_recap.web.app import SeasonMiddleware
from ai_arena_recap.web.routes import api as api_route
from ai_arena_recap.web.routes import match as match_route

NOW = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
CID = settings.competition_id
RESULT = {"type": "Player1Win", "winner": 100, "created": "2026-12-29T12:00:00Z", "game_steps": 100}


def _tags(session, match_id: int) -> list[tuple[int, str]]:
    return [
        (t.user_id, t.tag_name)
        for t in session.exec(select(MatchTag).where(MatchTag.match_id == match_id).order_by(MatchTag.id)).all()
    ]


def _seed_round(session, *, round_id: int = 1, number: int = 1, match_ids=(10,), tags_synced=None) -> None:
    upsert(session, Competition, {"id": CID, "name": "Live", "last_synced": NOW})
    upsert(session, Round, {"id": round_id, "number": number, "competition_id": CID,
                            "complete": True, "tags_synced": tags_synced, "last_synced": NOW})
    for mid in match_ids:
        upsert(session, Match, {"id": mid, "round_id": round_id, "result_type": "Player1Win",
                                "result_created": NOW, "last_synced": NOW})
    session.commit()


class _FakeClient:
    """The two calls the round sync and the tag backfill make."""

    def __init__(self, matches_by_round: dict[int, list[dict]], rounds: list[dict] | None = None,
                 failing_rounds: set[int] = frozenset()):
        self._matches_by_round = matches_by_round
        self._rounds = rounds or []
        self._failing = failing_rounds
        self.listed: list[int] = []
        self.rate: float | None = None

    def set_rate_per_minute(self, rate):
        self.rate = rate

    async def list_rounds(self, competition_id):
        for r in self._rounds:
            yield r

    async def list_matches_for_round(self, round_id):
        self.listed.append(round_id)
        if round_id in self._failing:
            raise RuntimeError("502")
        for m in self._matches_by_round.get(round_id, []):
            yield m

    async def list_match_participations(self, match_id):
        return
        yield


class TestReplaceMatchTags:
    def test_strips_names_and_drops_duplicates_and_blanks(self, session):
        _seed_round(session)
        replace_match_tags(session, {10: [
            {"user": 1, "tag_name": " plan_TwoGatePressure"},
            {"user": 1, "tag_name": "plan_TwoGatePressure"},
            {"user": 1, "tag_name": "   "},
            {"user": 2, "tag_name": "plan_TwoGatePressure"},
            {"user": None, "tag_name": "orphan"},
        ]})
        session.commit()
        assert _tags(session, 10) == [(1, "plan_TwoGatePressure"), (2, "plan_TwoGatePressure")]

    def test_relisting_replaces_rather_than_merges(self, session):
        _seed_round(session, match_ids=(10, 11))
        replace_match_tags(session, {10: [{"user": 1, "tag_name": "a"}, {"user": 1, "tag_name": "b"}],
                                     11: [{"user": 3, "tag_name": "kept"}]})
        replace_match_tags(session, {10: [{"user": 1, "tag_name": "b"}]})
        session.commit()
        assert _tags(session, 10) == [(1, "b")]
        assert _tags(session, 11) == [(3, "kept")]  # not in this call, so untouched

    def test_writes_rounds_bigger_than_one_statement(self, session):
        ids = list(range(1000, 3500))
        _seed_round(session, match_ids=ids)
        written = replace_match_tags(session, {mid: [{"user": 1, "tag_name": "x"}] for mid in ids})
        session.commit()
        assert written == len(ids)
        assert len(session.exec(select(MatchTag)).all()) == len(ids)


class TestRoundSyncStoresTags:
    def _run(self, session, matches) -> "_FakeClient":
        rounds = [{"id": 1, "number": 1, "competition": CID, "complete": False}]
        client = _FakeClient({1: matches}, rounds)
        asyncio.run(sync_rounds_and_matches(session, client, CID))
        return client

    def test_tags_come_with_the_match_listing(self, session):
        upsert(session, Competition, {"id": CID, "name": "Live", "last_synced": NOW})
        session.commit()
        self._run(session, [
            {"id": 10, "round": 1, "result": RESULT, "tags": [{"user": 7, "tag_name": "rushed"}]},
            {"id": 11, "round": 1, "result": None, "tags": []},
        ])
        assert _tags(session, 10) == [(7, "rushed")]
        assert _tags(session, 11) == []
        # Every match of the round came through this listing: nothing to backfill.
        assert session.get(Round, 1).tags_synced is not None

    def test_round_with_matches_stored_earlier_is_left_for_the_backfill(self, session):
        # Match 10 was finalised by a sync that predates tags, so this listing
        # skips it and the round's tags are not known to be complete.
        upsert(session, Competition, {"id": CID, "name": "Live", "last_synced": NOW})
        upsert(session, Round, {"id": 1, "number": 1, "competition_id": CID, "complete": False, "last_synced": NOW})
        upsert(session, Match, {"id": 10, "round_id": 1, "result_created": NOW, "last_synced": NOW})
        session.commit()
        self._run(session, [
            {"id": 10, "round": 1, "result": RESULT, "tags": [{"user": 7, "tag_name": "rushed"}]},
            {"id": 11, "round": 1, "result": RESULT, "tags": [{"user": 8, "tag_name": "macro"}]},
        ])
        assert _tags(session, 10) == []
        assert _tags(session, 11) == [(8, "macro")]
        assert session.get(Round, 1).tags_synced is None

    def test_listing_without_the_field_keeps_stored_tags(self, session):
        # An open round (a complete one is skipped before its matches are read).
        upsert(session, Competition, {"id": CID, "name": "Live", "last_synced": NOW})
        upsert(session, Round, {"id": 1, "number": 1, "competition_id": CID, "complete": False, "last_synced": NOW})
        upsert(session, Match, {"id": 11, "round_id": 1, "last_synced": NOW})
        replace_match_tags(session, {11: [{"user": 8, "tag_name": "macro"}]})
        session.commit()
        client = self._run(session, [{"id": 11, "round": 1, "result": None}])
        assert client.listed == [1]
        assert _tags(session, 11) == [(8, "macro")]


class TestBackfillTags:
    def test_fills_in_known_matches_and_marks_the_round(self, session):
        _seed_round(session, match_ids=(10, 11))
        client = _FakeClient({1: [
            {"id": 10, "result": RESULT, "tags": [{"user": 7, "tag_name": "rushed"}]},
            {"id": 11, "result": RESULT, "tags": []},
            {"id": 99, "result": RESULT, "tags": [{"user": 7, "tag_name": "not ours"}]},  # not in the DB
        ]})
        stats = asyncio.run(backfill_tags(session, client, [CID], api_rate_per_minute=10.0))

        assert client.rate == 10.0
        assert _tags(session, 10) == [(7, "rushed")]
        assert session.exec(select(MatchTag).where(MatchTag.match_id == 99)).all() == []
        assert (stats.rounds, stats.matches, stats.tagged_matches, stats.tags) == (1, 2, 1, 1)
        assert session.get(Round, 1).tags_synced is not None

    def test_rerun_skips_done_rounds_unless_forced(self, session):
        _seed_round(session, round_id=1, number=1, match_ids=(10,), tags_synced=NOW)
        _seed_round(session, round_id=2, number=2, match_ids=(20,))
        client = _FakeClient({1: [{"id": 10, "result": RESULT, "tags": []}],
                              2: [{"id": 20, "result": RESULT, "tags": []}]})

        asyncio.run(backfill_tags(session, client, [CID]))
        assert client.listed == [2]

        client.listed.clear()
        asyncio.run(backfill_tags(session, client, [CID], force=True))
        assert client.listed == [2, 1]  # newest first

    def test_failed_round_stays_unmarked_and_the_run_goes_on(self, session):
        _seed_round(session, round_id=1, number=1, match_ids=(10,))
        _seed_round(session, round_id=2, number=2, match_ids=(20,))
        client = _FakeClient({1: [{"id": 10, "result": RESULT, "tags": [{"user": 7, "tag_name": "x"}]}]},
                             failing_rounds={2})

        stats = asyncio.run(backfill_tags(session, client, [CID]))

        assert stats.failed_rounds == 1
        assert session.get(Round, 2).tags_synced is None
        assert session.get(Round, 1).tags_synced is not None
        assert _tags(session, 10) == [(7, "x")]

    def test_unfinished_match_is_left_to_the_live_sync(self, session):
        # The listing caught match 10 before it finished (tags []), and a live
        # tick has since finished it and stored its tags. Writing the stale
        # listing would wipe them for good: a final match is never re-listed.
        _seed_round(session, match_ids=(10, 11))
        replace_match_tags(session, {10: [{"user": 7, "tag_name": "rushed"}]})
        session.commit()
        client = _FakeClient({1: [
            {"id": 10, "result": None, "tags": []},
            {"id": 11, "result": RESULT, "tags": [{"user": 8, "tag_name": "macro"}]},
        ]})

        stats = asyncio.run(backfill_tags(session, client, [CID]))

        assert _tags(session, 10) == [(7, "rushed")]
        assert _tags(session, 11) == [(8, "macro")]
        assert stats.matches == 1

    def test_round_without_local_matches_costs_nothing(self, session):
        _seed_round(session, match_ids=())
        client = _FakeClient({})
        asyncio.run(backfill_tags(session, client, [CID]))
        assert client.listed == []

    def test_unimported_competition_is_reported_not_passed_off_as_done(self, session, caplog):
        _seed_round(session, round_id=1, number=1, match_ids=(10,), tags_synced=NOW)
        with caplog.at_level("INFO", logger="ai_arena_recap.sync.tags"):
            asyncio.run(backfill_tags(session, _FakeClient({}), [CID, 9999]))
        assert f"Competition {CID}: no rounds need tags" in caplog.text
        assert "Competition 9999 has no matches in the DB" in caplog.text
        assert [r.levelname for r in caplog.records if "9999 has no matches" in r.getMessage()] == ["WARNING"]


@pytest.fixture()
def client(engine):
    app = FastAPI()
    app.include_router(match_route.router)
    app.include_router(api_route.router)
    app.add_middleware(SeasonMiddleware)
    return TestClient(app)


def _seed_match_page(session) -> None:
    _seed_round(session, match_ids=(10,))
    for bot_id, name, user_id, user_name in [
        (100, "DoubleClicker", 1, "alice"),
        (101, "Creepy", 2, "bob"),
        (102, "OtherBot", 3, "carol"),   # carol wrote a bot, just not one in this match
    ]:
        upsert(session, Bot, {"id": bot_id, "name": name, "user_id": user_id, "user_name": user_name,
                              "last_synced": NOW})
    for seat, bot_id in [(1, 100), (2, 101)]:
        upsert(session, MatchParticipation, {"id": 200 + seat, "match_id": 10, "bot_id": bot_id,
                                             "participant_number": seat, "last_synced": NOW})
    session.commit()


class TestMatchPage:
    def test_tags_grouped_by_tagger_participants_first(self, client, session):
        _seed_match_page(session)
        replace_match_tags(session, {10: [
            {"user": 9, "tag_name": "mystery"},
            {"user": 3, "tag_name": "hand_tagged"},
            {"user": 2, "tag_name": "zerg_rush"},
            {"user": 1, "tag_name": "plan_TwoGatePressure"},
            {"user": 1, "tag_name": "TwoGatePressure"},
        ]})
        session.commit()

        html = client.get("/matches/10").text
        assert "Tagged by" in html
        # A tagger who wrote one of the bots is shown as that bot, linked.
        assert '<a href="/bots/100">DoubleClicker</a><span class="hint-inline">alice</span>' in html
        assert '<li class="tag">plan_TwoGatePressure</li><li class="tag">TwoGatePressure</li>' in html
        # Others by name, or by id when we know no bot of theirs.
        assert "carol" in html
        assert "user #9" in html
        # Seat order, then everyone else.
        order = [html.index(s) for s in ("DoubleClicker</a>", "Creepy</a>", "carol", "user #9")]
        assert order == sorted(order)

    def test_one_author_behind_both_bots_is_shown_by_name(self, client, session):
        _seed_match_page(session)
        upsert(session, Bot, {"id": 101, "name": "Creepy", "user_id": 1, "user_name": "alice", "last_synced": NOW})
        replace_match_tags(session, {10: [{"user": 1, "tag_name": "mirror"}]})
        session.commit()

        html = client.get("/matches/10").text
        assert "<td class=\"tagged-by\">alice</td>" in html

    def test_untagged_match_says_so(self, client, session):
        _seed_match_page(session)
        assert "No tags on this match." in client.get("/matches/10").text



class TestMatchHistoryTags:
    """The bot page's match history: its own tags and its opponent's, apart."""

    def _rows(self, client, bot_id):
        return {r["match_id"]: r for r in client.get(f"/api/bots/{bot_id}/matches.json?size=10000").json()["data"]}

    def test_own_and_opponent_tags_come_from_each_author(self, client, session):
        _seed_match_page(session)
        replace_match_tags(session, {10: [
            {"user": 1, "tag_name": "plan_TwoGatePressure"},
            {"user": 2, "tag_name": "zerg_rush"},
            {"user": 1, "tag_name": "TwoGatePressure"},
            {"user": 3, "tag_name": "hand_tagged"},   # neither author: match page only
        ]})
        session.commit()

        row = self._rows(client, 100)[10]
        assert row["tags"] == ["plan_TwoGatePressure", "TwoGatePressure"]
        assert row["opponent_tags"] == ["zerg_rush"]
        # The same match seen from the other side swaps them.
        other = self._rows(client, 101)[10]
        assert other["tags"] == ["zerg_rush"]
        assert other["opponent_tags"] == ["plan_TwoGatePressure", "TwoGatePressure"]

    def test_untagged_match_has_empty_lists(self, client, session):
        _seed_match_page(session)
        row = self._rows(client, 100)[10]
        assert row["tags"] == [] and row["opponent_tags"] == []

    def test_one_author_behind_both_bots_fills_both_columns(self, client, session):
        _seed_match_page(session)
        upsert(session, Bot, {"id": 101, "name": "Creepy", "user_id": 1, "user_name": "alice", "last_synced": NOW})
        replace_match_tags(session, {10: [{"user": 1, "tag_name": "mirror"}]})
        session.commit()
        row = self._rows(client, 100)[10]
        assert row["tags"] == ["mirror"] and row["opponent_tags"] == ["mirror"]


def test_migration_adds_tags_synced_to_an_existing_round_table(tmp_path, monkeypatch):
    old = create_engine(f"sqlite:///{tmp_path / 'old.sqlite'}")
    with old.begin() as conn:
        conn.execute(text("CREATE TABLE bot (id INTEGER PRIMARY KEY, name TEXT, bot_data_enabled BOOLEAN, "
                          "bot_zip_updated DATETIME)"))
        conn.execute(text("CREATE TABLE round (id INTEGER PRIMARY KEY, number INTEGER, competition_id INTEGER)"))
    monkeypatch.setattr(db_module, "engine", old)

    db_module._apply_lightweight_migrations()

    assert "tags_synced" in {c["name"] for c in inspect(old).get_columns("round")}
    old.dispose()
