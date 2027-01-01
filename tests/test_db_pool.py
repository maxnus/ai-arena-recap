"""The site must keep answering when many requests use the database at once.

On 2027-01-01 one visitor fetching a few dozen replays froze every page for half
an hour: each replay request kept a database connection while it waited for
aiarena, the pool ran out, and the next checkout blocked the event loop those
requests needed to finish. These run on a file database with the app's real pool;
the shared ``engine`` fixture has a single connection, so it can't run out.
"""
import asyncio
from datetime import datetime, timezone

import httpx
import pytest
from sqlmodel import Session, SQLModel, select

from ai_arena_recap import db as db_module
from ai_arena_recap.config import settings
from ai_arena_recap.models import Competition, Match

NOW = datetime(2026, 4, 25, 12, 0, 0, tzinfo=timezone.utc)
# More than SQLAlchemy's default limit of 15 connections.
BURST = 30


@pytest.fixture()
def file_engine(engine, tmp_path, monkeypatch):
    """The app on a file database. Depends on ``engine`` for its season reset."""
    from ai_arena_recap.web import app as app_module
    from ai_arena_recap.web import deps as deps_module

    eng = db_module.make_engine(f"sqlite:///{tmp_path / 'recap.sqlite'}")
    SQLModel.metadata.create_all(eng)
    for module in (db_module, app_module, deps_module):
        monkeypatch.setattr(module, "engine", eng)
    monkeypatch.setattr(settings, "replay_dir", tmp_path)
    with Session(eng) as session:
        session.add(Competition(id=settings.competition_id, name="Test Season", status="open", last_synced=NOW))
        for match_id in range(1, BURST + 1):
            session.add(Match(id=match_id, last_synced=NOW))
        session.commit()
    yield eng
    eng.dispose()


def _client() -> httpx.AsyncClient:
    from ai_arena_recap.web.app import app

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


def test_waiting_for_aiarena_holds_no_connection(file_engine, monkeypatch):
    from ai_arena_recap.web.routes import match as match_module

    held: list[int] = []

    async def scenario():
        waiting = 0
        all_waiting, release = asyncio.Event(), asyncio.Event()

        class SlowAiarena:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return None

            async def get_match(self, match_id):
                nonlocal waiting
                waiting += 1
                if waiting == BURST:
                    all_waiting.set()
                await release.wait()
                return {"result": {"replay_file": f"https://bucket.example.com/{match_id}"}}

        monkeypatch.setattr(match_module, "new_client", SlowAiarena)
        async with _client() as client:
            replays = [asyncio.create_task(client.get(f"/matches/{i}/replay")) for i in range(1, BURST + 1)]
            await asyncio.wait_for(all_waiting.wait(), timeout=10)
            held.append(file_engine.pool.checkedout())
            page = await asyncio.wait_for(client.get("/"), timeout=10)
            release.set()
            return page, await asyncio.gather(*replays)

    page, replays = asyncio.run(scenario())
    assert held == [0]
    assert page.status_code == 200
    assert {r.status_code for r in replays} == {302}


def test_pages_load_while_many_connections_are_in_use(file_engine):
    async def scenario():
        async with _client() as client:
            return [await client.get(path) for path in ("/", "/healthz", "/s/test-season/")]

    sessions = [Session(file_engine) for _ in range(BURST)]
    try:
        for session in sessions:
            session.exec(select(Competition)).all()
        assert file_engine.pool.checkedout() == BURST
        responses = asyncio.run(scenario())
    finally:
        for session in sessions:
            session.close()
    assert [r.status_code for r in responses] == [200, 200, 200]


def test_unknown_match_replay_is_404(file_engine):
    async def scenario():
        async with _client() as client:
            return await client.get(f"/matches/{BURST + 1}/replay")

    assert asyncio.run(scenario()).status_code == 404


def test_stored_replay_is_served_from_disk(file_engine, tmp_path):
    (tmp_path / "1.SC2Replay").write_bytes(b"replay bytes")

    async def scenario():
        async with _client() as client:
            return await client.get("/matches/1/replay")

    response = asyncio.run(scenario())
    assert response.status_code == 200
    assert response.content == b"replay bytes"
    assert 'filename="1.SC2Replay"' in response.headers["content-disposition"]
