from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from market_radar.app import create_app
from market_radar.brain.committee import run_committee_decision
from market_radar.config import Config
from market_radar.experience import ai_lessons, recall, research
from market_radar.forward import refresh_tracking
from market_radar.providers import Bar, CN_TZ


def series(count=120):
    prices = [100] * 119 + [110] + list(range(111, 132))
    return [Bar((date(2025, 1, 1) + timedelta(days=i)).isoformat(), v, v, v, v, 1000)
            for i, v in enumerate(prices[:count])]


@pytest.fixture
def client(tmp_path):
    async def fetch(*args, **kwargs):
        return series()
    app = create_app(Config(data_dir=tmp_path), worker=False, bars_fetcher=fetch)
    with TestClient(app) as c:
        yield c


@pytest.mark.asyncio
async def test_background_research_needs_no_rule_or_paper_account(client):
    store = client.app.state.store
    store.create_item(dict(symbol="510300", market="cn"))
    store.create_item(dict(symbol="600000", market="cn", enabled=False))
    store.create_holding(dict(symbol="510300", market="cn", shares=10, avg_cost=9))
    store.create_holding(dict(symbol="510500", market="cn", shares=10, avg_cost=9))
    now = datetime(2025, 4, 30, 17, tzinfo=CN_TZ)
    await refresh_tracking(client.app, 1, now, True)
    await refresh_tracking(client.app, 1, now, True)
    payload = client.get("/api/tracking").json()
    assert not payload["accounts"] and not payload["choices"]
    assert [r["symbol"] for r in payload["journal"]] == ["510300", "510500"]
    item = payload["journal"][0]
    assert len(item["studies"]) == 3
    assert len(item["history"]) == 1
    assert item["direction"] == "buy"
    assert item["history"][0]["change5"] is None
    assert not item["lessons"]

    store.upsert_bars("510300", "cn", series(125))
    await research(store, 1, "510300", "cn", now + timedelta(days=5))
    first = recall(store.db, 1, "510300", "cn")
    assert len(first) == 1 and first[0]["mean_change_pct"] == 4.55
    fresh = series(140)
    fresh[124] = Bar(fresh[124].date, 80, 80, 80, 80)
    store.upsert_bars("510300", "cn", fresh)
    await research(store, 1, "510300", "cn", now + timedelta(days=20))
    lessons = recall(store.db, 1, "510300", "cn")
    assert lessons[0] == first[0]
    assert lessons[1]["mean_change_pct"] == 18.18
    assert recall(store.db, 2, "510300", "cn") == []
    assert recall(store.db, 1, "510300", "hk") == []


@pytest.mark.asyncio
async def test_incomplete_stale_and_short_data_do_not_create_judgments(client):
    store = client.app.state.store
    store.upsert_bars("X", "cn", series())
    for now in (datetime(2025, 4, 30, 14, tzinfo=CN_TZ), datetime(2025, 5, 20, 18, tzinfo=CN_TZ)):
        await research(store, 1, "X", "cn", now)
    assert not store.db.execute("SELECT * FROM research_days").fetchall()


def test_ai_experience_counts_first_same_day_direction_once():
    row = dict(symbol="X", market="cn", day="2025-04-30", direction="sell")
    early = {**row, "5": dict(hit=1, change=-2)}
    late = {**row, "5": dict(hit=0, change=1)}
    result = ai_lessons([late, early])[("X", "cn")][0]
    assert result["source"] == "ai" and result["hits"] == result["samples"] == 1


@pytest.mark.asyncio
async def test_existing_committee_prompt_only_recalls_mature_matching_experience(client):
    state = client.app.state
    db = state.store.db
    with db:
        for symbol, count in (("X", 10), ("Y", 9), ("Z", 20)):
            db.executemany("""INSERT INTO research_days(uid,symbol,market,day,direction,change5)
                              VALUES(1,?,'cn',?,'buy',1)""",
                           [(symbol, f"2025-01-{i+1:02d}") for i in range(count)])
    prompts = []

    async def inspect_prompt(system, prompt):
        prompts.append(prompt)
        raise RuntimeError("captured")

    context = dict(assets=[dict(symbol=s, market="cn") for s in ("X", "Y")])
    with pytest.raises(RuntimeError, match="captured"):
        await run_committee_decision(llm_client=SimpleNamespace(complete_json=inspect_prompt),
            brain_store=state.brain_store, radar_store=state.store, radar_engine=state.engine,
            user_id=1, brain_cfg={}, precomputed_context=(context, {}))
    assert len(prompts) == 3
    assert all('"samples": 10' in p and '"samples": 9' not in p and '"samples": 20' not in p
               for p in prompts)
