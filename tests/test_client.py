"""Offline tests: the client's request shapes and error handling, no network."""

import json

import pytest

from ufcalendar import FightAPI, FightAPIError


class _Resp:
    def __init__(self, status, body, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.text = json.dumps(body)

    def json(self):
        return self._body


class _Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw.get("params"), kw.get("json")))
        return self.responses.pop(0)


def test_requires_key(monkeypatch):
    monkeypatch.delenv("UFCALENDAR_API_KEY", raising=False)
    monkeypatch.delenv("UFCAL_API_KEY", raising=False)
    with pytest.raises(ValueError):
        FightAPI()


def test_reads_ufcalendar_api_key_env(monkeypatch):
    monkeypatch.delenv("UFCAL_API_KEY", raising=False)
    monkeypatch.setenv("UFCALENDAR_API_KEY", "ufcalendar_new")
    assert FightAPI().api_key == "ufcalendar_new"


def test_still_reads_legacy_env(monkeypatch):
    monkeypatch.delenv("UFCALENDAR_API_KEY", raising=False)
    monkeypatch.setenv("UFCAL_API_KEY", "ufcalendar_old")
    assert FightAPI().api_key == "ufcalendar_old"


def test_events_paginates_and_drops_none_params():
    s = _Session([
        _Resp(200, {"data": [{"slug": "a"}], "meta": {"pagination": {"next_cursor": "c2"}}}, {"X-RateLimit-Remaining": "99"}),
        _Resp(200, {"data": [{"slug": "b"}], "meta": {"pagination": {"next_cursor": None}}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    rows = list(api.events(org="ufc", status=None))
    assert [r["slug"] for r in rows] == ["a", "b"]
    assert s.calls[0][1].endswith("/v1/events")
    assert s.calls[0][2] == {"org": "ufc", "limit": 100}
    assert s.calls[1][2]["cursor"] == "c2"
    assert api.last_rate_limit["remaining"] is None  # last call carried no header


def test_plans_is_a_plain_get():
    """/v1/plans answers without a credential; the client still sends its key."""
    s = _Session([
        _Resp(200, {"data": {"currency": "USD", "plans": [{"key": "hobby"}],
                             "mcp": {"url": "https://api.ufcalendar.com/mcp"}}})
    ])
    api = FightAPI("ufcalendar_test", session=s)
    data = api.plans()
    assert s.calls[0][0] == "GET"
    assert s.calls[0][1].endswith("/v1/plans")
    assert data["plans"][0]["key"] == "hobby"
    assert data["mcp"]["url"].endswith("/mcp")


def test_rankings_date_param():
    s = _Session([_Resp(200, {"data": {"snapshot_date": "2016-11-07", "divisions": []}})])
    api = FightAPI("ufcalendar_test", session=s)
    board = api.rankings("ufc", date="2016-11-14")
    assert board["snapshot_date"] == "2016-11-07"
    assert s.calls[0][1].endswith("/v1/rankings/ufc")
    assert s.calls[0][2] == {"date": "2016-11-14"}


def test_error_envelope():
    s = _Session([_Resp(403, {"error": {"code": "subscription_required", "message": "no plan", "request_id": "req_1"}})])
    api = FightAPI("ufcalendar_test", session=s)
    with pytest.raises(FightAPIError) as ei:
        api.champions()
    assert ei.value.status == 403
    assert ei.value.code == "subscription_required"
    assert ei.value.request_id == "req_1"


def test_webhook_create_body():
    s = _Session([_Resp(201, {"data": {"id": 1, "secret": "whsec"}})])
    api = FightAPI("ufcalendar_test", session=s)
    ep = api.create_webhook_endpoint("https://example.com/h", ["fight.result"])
    assert ep["secret"] == "whsec"
    assert s.calls[0][0] == "POST"
    assert s.calls[0][3] == {"url": "https://example.com/h", "events": ["fight.result"]}


def test_ics_url_carries_key():
    api = FightAPI("ufcalendar_test", session=_Session([]))
    assert api.calendar_ics_url("ufc") == "https://api.ufcalendar.com/v1/calendar/ufc.ics?key=ufcalendar_test"


def test_fight_scorecards_unwraps_the_card():
    s = _Session([
        _Resp(200, {"data": {
            "fight_id": 83379, "fighter_a_id": 11402, "fighter_b_id": 9166,
            "decision_type": "split", "deductions": [],
            "cards": [{"judge_id": 36, "judge_name": "Vito Paolillo",
                       "total_a": 28, "total_b": 29, "winner_fighter_id": 9166,
                       "is_draw": False, "scores_known": True,
                       "rounds": [{"round": 1, "a": 9, "b": 10}]}],
        }}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    out = api.fight_scorecards(83379)
    assert s.calls[0][1].endswith("/v1/fights/83379/scorecards")
    assert out["decision_type"] == "split"
    assert out["cards"][0]["winner_fighter_id"] == 9166


def test_judges_paginates_and_drops_none_params():
    s = _Session([
        _Resp(200, {"data": [{"id": 5, "name": "Sal D'Amato"}],
                    "meta": {"pagination": {"next_cursor": "c2"}}}),
        _Resp(200, {"data": [{"id": 7, "name": "Derek Cleary"}],
                    "meta": {"pagination": {"next_cursor": None}}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    rows = list(api.judges(org="ufc", min_fights=10))
    assert [r["id"] for r in rows] == [5, 7]
    # q is None and must not be sent at all
    assert s.calls[0][2] == {"org": "ufc", "min_fights": 10, "limit": 100}
    assert s.calls[1][2]["cursor"] == "c2"


def test_judge_scorecards_path():
    s = _Session([
        _Resp(200, {"data": [{"fight_id": 1, "card": {"judge_id": 36}}],
                    "meta": {"pagination": {"next_cursor": None}}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    rows = list(api.judge_scorecards(36))
    assert s.calls[0][1].endswith("/v1/judges/36/scorecards")
    assert rows[0]["card"]["judge_id"] == 36


def test_referees_paginate_and_referee_paths():
    s = _Session([
        _Resp(200, {"data": [{"slug": "herb-dean", "bouts": 1383}],
                    "meta": {"pagination": {"next_cursor": None}}}),
        _Resp(200, {"data": {"slug": "herb-dean"}, "meta": {}}),
        _Resp(200, {"data": [{"id": 93271}], "meta": {"pagination": {"next_cursor": None}}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    rows = list(api.referees(org="ufc"))
    assert rows[0]["slug"] == "herb-dean"
    assert s.calls[0][1].endswith("/v1/referees")
    assert s.calls[0][2] == {"org": "ufc", "limit": 100}
    assert api.referee("herb-dean")["slug"] == "herb-dean"
    assert s.calls[1][1].endswith("/v1/referees/herb-dean")
    assert [r["id"] for r in api.referee_fights("herb-dean")] == [93271]
    assert s.calls[2][1].endswith("/v1/referees/herb-dean/fights")


def test_coverage_and_fight_stats_quality_meta():
    s = _Session([
        _Resp(200, {"data": [{"org": "bkfc", "years": []}], "meta": {"org": "bkfc"}}),
        _Resp(200, {"data": [{"corner": "a", "fantasy": {"points": 106.93}}],
                    "meta": {"fight_id": 60381, "quality": {"rounds_sum_matches_totals": True}}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    assert api.coverage("bkfc")[0]["org"] == "bkfc"
    assert s.calls[0][1].endswith("/v1/coverage")
    assert s.calls[0][2] == {"org": "bkfc"}
    lines = api.fight_stats(60381)
    assert lines[0]["fantasy"]["points"] == 106.93
    assert api.last_meta["quality"]["rounds_sum_matches_totals"] is True


def test_fighter_include_is_a_comma_list():
    s = _Session([_Resp(200, {"data": {"id": 2215, "next_fight": None,
                                       "bonuses": {"org": "ufc", "total": 6}}})])
    api = FightAPI("ufcalendar_test", session=s)
    f = api.fighter("charles-oliveira-3", include=["bonuses"])
    assert s.calls[0][1].endswith("/v1/fighters/charles-oliveira-3")
    assert s.calls[0][2] == {"include": "bonuses"}
    assert f["bonuses"]["total"] == 6


def test_fighter_without_include_sends_no_params():
    s = _Session([_Resp(200, {"data": {"id": 1}})])
    api = FightAPI("ufcalendar_test", session=s)
    api.fighter("1")
    assert s.calls[0][2] == {}


def test_rankings_meta_exposes_neighbour_snapshots():
    s = _Session([_Resp(200, {
        "data": {"snapshot_date": "2016-11-07", "divisions": [
            {"division": "lightweight", "entries": [{"rank": 1, "movement": 2, "is_new": False, "country_code": "US"}]}]},
        "meta": {"previous_snapshot_date": "2016-10-12", "next_snapshot_date": "2016-11-16"},
    })])
    api = FightAPI("ufcalendar_test", session=s)
    board = api.rankings("ufc", date="2016-11-14")
    assert board["divisions"][0]["entries"][0]["movement"] == 2
    assert api.last_meta == {"previous_snapshot_date": "2016-10-12", "next_snapshot_date": "2016-11-16"}


def test_power_index_sends_view_division_days():
    s = _Session([_Resp(200, {"data": [{"position": 1, "delta": 43, "division": "welterweight"}],
                              "meta": {"view": "movers", "days": 730}})])
    api = FightAPI("ufcalendar_test", session=s)
    rows = api.power_index("ufc", view="movers", division="welterweight", days=730, limit=5)
    assert s.calls[0][1].endswith("/v1/power-index/ufc")
    assert s.calls[0][2] == {"view": "movers", "division": "welterweight", "days": 730, "limit": 5}
    assert rows[0]["delta"] == 43
    assert api.last_meta["days"] == 730


def test_power_index_bare_call_sends_no_params():
    s = _Session([_Resp(200, {"data": []})])
    api = FightAPI("ufcalendar_test", session=s)
    api.power_index()
    assert s.calls[0][2] == {}


def test_predictions_upcoming_narrows_by_event():
    s = _Session([_Resp(200, {"data": [], "meta": {"event": {"id": 8, "slug": "ufc-320"}}})])
    api = FightAPI("ufcalendar_test", session=s)
    api.predictions_upcoming(event="ufc-320")
    assert s.calls[0][2] == {"event": "ufc-320"}


def test_events_title_card_ppv_and_headline():
    s = _Session([_Resp(200, {"data": [{"slug": "a", "headline": {"fight_id": 185}}],
                              "meta": {"pagination": {"next_cursor": None}}})])
    api = FightAPI("ufcalendar_test", session=s)
    rows = list(api.events(org="ufc", is_title_card=True, is_ppv=False, include=["headline"]))
    assert s.calls[0][2] == {"org": "ufc", "is_title_card": "true", "is_ppv": "false",
                             "include": "headline", "limit": 100}
    assert rows[0]["headline"]["fight_id"] == 185


def test_event_include_eta():
    s = _Session([_Resp(200, {"data": {"slug": "ufc-320", "card": [{"id": 1, "eta": "2026-10-05T02:00:00.000Z"}]}})])
    api = FightAPI("ufcalendar_test", session=s)
    e = api.event("ufc-320", include=["eta"])
    assert s.calls[0][2] == {"include": "eta"}
    assert e["card"][0]["eta"] == "2026-10-05T02:00:00.000Z"


def test_event_without_include_sends_no_params():
    s = _Session([_Resp(200, {"data": {"slug": "ufc-320"}})])
    api = FightAPI("ufcalendar_test", session=s)
    api.event("ufc-320")
    assert s.calls[0][2] == {}


def test_find_fights_maps_filters_to_query_params():
    s = _Session([_Resp(200, {"data": [{"id": 185, "event": {"slug": "ufc-2026-06-14"}}],
                              "meta": {"pagination": {"next_cursor": None}}})])
    api = FightAPI("ufcalendar_test", session=s)
    rows = list(api.find_fights(org="ufc", title_only=True, method="ko", winner=100,
                                from_date="2020-01-01", order="oldest"))
    assert s.calls[0][1].endswith("/v1/fights/search")
    assert s.calls[0][2] == {"org": "ufc", "title_only": "true", "method": "ko", "winner": "100",
                             "from": "2020-01-01", "order": "oldest", "limit": 100}
    assert rows[0]["event"]["slug"] == "ufc-2026-06-14"


def test_changes_paginates_the_feed():
    s = _Session([
        _Resp(200, {"data": [{"id": 9, "kind": "fight-added"}], "meta": {"pagination": {"next_cursor": "c2"}}}),
        _Resp(200, {"data": [{"id": 8, "kind": "time-changed"}], "meta": {"pagination": {"next_cursor": None}}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    rows = list(api.changes(org="ufc", since="2026-09-01"))
    assert [r["id"] for r in rows] == [9, 8]
    assert s.calls[0][1].endswith("/v1/changes")
    assert s.calls[0][2] == {"org": "ufc", "since": "2026-09-01", "limit": 100}
    assert s.calls[1][2]["cursor"] == "c2"


def test_event_watch_passes_country():
    s = _Session([_Resp(200, {"data": {"series": None, "countries": [{"country": "WORLD", "providers": []}]}})])
    api = FightAPI("ufcalendar_test", session=s)
    out = api.event_watch("ufc-320", country="US")
    assert s.calls[0][1].endswith("/v1/events/ufc-320/watch")
    assert s.calls[0][2] == {"country": "US"}
    assert out["countries"][0]["country"] == "WORLD"


def test_broadcast_rights_passes_series():
    s = _Session([_Resp(200, {"data": []})])
    api = FightAPI("ufcalendar_test", session=s)
    api.broadcast_rights("ufc", series="dwcs")
    assert s.calls[0][1].endswith("/v1/broadcast-rights/ufc")
    assert s.calls[0][2] == {"series": "dwcs"}


def test_venues_and_venue_events_paginate():
    s = _Session([
        _Resp(200, {"data": [{"id": 5, "name": "T-Mobile Arena"}], "meta": {"pagination": {"next_cursor": None}}}),
        _Resp(200, {"data": [{"id": 71, "slug": "ufc-326"}], "meta": {"pagination": {"next_cursor": None}}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    venues = list(api.venues("T-Mobile", country="US"))
    assert venues[0]["id"] == 5
    assert s.calls[0][1].endswith("/v1/venues")
    assert s.calls[0][2] == {"q": "T-Mobile", "country": "US", "limit": 100}
    events = list(api.venue_events(5, status="completed", from_date="2020-01-01"))
    assert events[0]["id"] == 71
    assert s.calls[1][1].endswith("/v1/venues/5/events")
    assert s.calls[1][2] == {"status": "completed", "from": "2020-01-01", "limit": 100}


def test_split_decisions_paginates():
    s = _Session([_Resp(200, {"data": [{"id": 184, "decision_type": "split", "dissenting_judges": [{"judge_id": 35}]}],
                              "meta": {"pagination": {"next_cursor": None}}})])
    api = FightAPI("ufcalendar_test", session=s)
    rows = list(api.split_decisions("ufc", to_date="2026-09-01"))
    assert s.calls[0][1].endswith("/v1/scorecards/splits")
    assert s.calls[0][2] == {"org": "ufc", "to": "2026-09-01", "limit": 100}
    assert rows[0]["dissenting_judges"][0]["judge_id"] == 35


def test_leaderboard_sends_org_and_metric():
    s = _Session([_Resp(200, {"data": [{"rank": 1, "value": 28, "tied": False}],
                              "meta": {"metric": {"slug": "wins", "unit": "count"}}})])
    api = FightAPI("ufcalendar_test", session=s)
    rows = api.leaderboard("ufc", "wins", division="lightweight", limit=5)
    assert s.calls[0][1].endswith("/v1/stats/leaders")
    assert s.calls[0][2] == {"org": "ufc", "metric": "wins", "division": "lightweight", "limit": 5}
    assert rows[0]["value"] == 28
    assert api.last_meta["metric"]["unit"] == "count"


def test_record_book_and_org_division():
    s = _Session([
        _Resp(200, {"data": [{"category": "records", "boards": []}]}),
        _Resp(200, {"data": {"org": "ufc", "division": {"slug": "lightweight"}, "rankings": None}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    book = api.record_book("ufc", scope="single_fight", top=3)
    assert s.calls[0][1].endswith("/v1/stats/record-book")
    assert s.calls[0][2] == {"org": "ufc", "scope": "single_fight", "top": 3}
    assert book[0]["category"] == "records"
    div = api.org_division("ufc", "lightweight")
    assert s.calls[1][1].endswith("/v1/orgs/ufc/divisions/lightweight")
    assert div["division"]["slug"] == "lightweight"


def test_compare_sends_both_fighters():
    s = _Session([_Resp(200, {"data": {"a": {"slug": "islam-makhachev"}, "b": {"slug": "charles-oliveira"},
                                       "win_streak": {"a": 16, "b": 1}, "prediction": None},
                              "meta": {"note": "not betting advice"}})])
    api = FightAPI("ufcalendar_test", session=s)
    cmp = api.compare("islam-makhachev", "charles-oliveira")
    assert s.calls[0][1].endswith("/v1/compare")
    assert s.calls[0][2] == {"a": "islam-makhachev", "b": "charles-oliveira"}
    assert cmp["win_streak"]["a"] == 16


def test_event_storylines_and_year_stats():
    s = _Session([
        _Resp(200, {"data": {"summary": {"title_fights": 2}, "fights": [], "card": {}}}),
        _Resp(200, {"data": {"year": 2025, "orgs_scope": ["ufc"], "events_completed": 47}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    st = api.event_storylines("ufc-322-2025-11-15")
    assert s.calls[0][1].endswith("/v1/events/ufc-322-2025-11-15/storylines")
    assert st["summary"]["title_fights"] == 2
    yr = api.year_stats(2025, org="ufc")
    assert s.calls[1][1].endswith("/v1/stats/years/2025")
    assert s.calls[1][2] == {"org": "ufc"}
    assert yr["orgs_scope"] == ["ufc"]


def test_event_pickem_and_fighter_credentials():
    s = _Session([
        _Resp(200, {"data": {"event": {"slug": "ufc-322-2025-11-15"},
                             "fights": [{"fight_id": 591, "picks_a": 3, "picks_b": 1, "total": 4, "pct_a": 75.0}]},
                    "meta": {"note": "crowd sentiment"}}),
        _Resp(200, {"data": {"slug": "islam-makhachev",
                             "credentials": {"credentials": [], "affiliations": [
                                 {"kind": "gym", "name": "AKA", "sources": ["https://x"], "confidence": "reported"}]}}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    pk = api.event_pickem("ufc-322-2025-11-15")
    assert s.calls[0][1].endswith("/v1/events/ufc-322-2025-11-15/pickem")
    assert pk["fights"][0]["pct_a"] == 75.0
    f = api.fighter("islam-makhachev", include=["bonuses", "credentials"])
    assert s.calls[1][2] == {"include": "bonuses,credentials"}
    assert f["credentials"]["affiliations"][0]["confidence"] == "reported"


def test_articles_pages_and_article_reads_one():
    s = _Session([
        _Resp(200, {"data": [{"slug": "a"}], "meta": {"pagination": {"next_cursor": "C2", "has_more": True}}}),
        _Resp(200, {"data": [{"slug": "b"}], "meta": {"pagination": {"next_cursor": None, "has_more": False}}}),
        _Resp(200, {"data": {"slug": "a", "body_md": "# A", "served_locale": "en"}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    rows = list(api.articles("title fight", locale="es"))
    assert [r["slug"] for r in rows] == ["a", "b"]
    assert s.calls[0][1].endswith("/v1/articles")
    assert s.calls[0][2]["q"] == "title fight" and s.calls[0][2]["locale"] == "es"
    assert s.calls[1][2]["cursor"] == "C2"
    art = api.article("a", locale="es")
    assert s.calls[2][1].endswith("/v1/articles/a")
    assert s.calls[2][2] == {"locale": "es"}
    assert art["served_locale"] == "en"


def test_matchmaker_and_whos_next():
    s = _Session([
        _Resp(200, {"data": [{"key": "1-2", "division": "lightweight", "score": 91, "win_probability_a": 0.61}],
                    "meta": {"org": "ufc", "division": "lightweight", "divisions": ["lightweight"]}}),
        _Resp(200, {"data": {"subject": {"slug": "islam-makhachev"}, "division": "welterweight",
                             "suggestions": [{"opponent": {"slug": "x"}, "win_probability_subject": 0.62, "score": 88}],
                             "booked_next": None}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    board = api.matchmaker("ufc", division="lightweight", limit=5)
    assert s.calls[0][1].endswith("/v1/matchmaker/ufc")
    assert s.calls[0][2] == {"division": "lightweight", "limit": 5}
    assert board[0]["score"] == 91
    assert api.last_meta["divisions"] == ["lightweight"]
    nxt = api.whos_next("islam-makhachev")
    assert s.calls[1][1].endswith("/v1/matchmaker/next/islam-makhachev")
    assert nxt["suggestions"][0]["score"] == 88


_PAIR = {
    "a": {"american": 131, "decimal": 2.31, "implied_probability": 0.4329},
    "b": {"american": -152, "decimal": 1.658, "implied_probability": 0.6032},
    "favourite": "b", "fair_probability_a": 0.4178, "sources": 24,
    "recorded_at": "2026-08-29T10:50:34.350Z",
}


def test_fight_odds_event_odds_and_include():
    s = _Session([
        _Resp(200, {"data": {"fight_id": 83379, "consensus": _PAIR, "opening": _PAIR, "closing": _PAIR,
                             "movement": {"delta_points_a": 9.28, "direction": "a", "since": "2026-08-18T22:50:43.418Z"},
                             "points": 57, "updated_at": "2026-08-29T10:50:34.350Z"},
                    "meta": {"note": "Information only, not betting advice.", "checked_at": None,
                             "history": "/v1/fights/83379/odds/history"}}),
        _Resp(200, {"data": {"event": {"slug": "ufc-2025-11-15"}, "fights": [{"fight_id": 1, "consensus": None, "points": 0}]},
                    "meta": {"priced": 0, "unpriced": 1}}),
        _Resp(200, {"data": {"id": 83379, "odds": _PAIR}}),
        _Resp(200, {"data": {"slug": "ufc-2025-11-15", "card": [{"id": 1, "odds": None}]}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    o = api.fight_odds(83379)
    assert s.calls[0][1].endswith("/v1/fights/83379/odds")
    assert o["consensus"]["sources"] == 24
    assert api.last_meta["history"] == "/v1/fights/83379/odds/history"
    e = api.event_odds("ufc-322-2025-11-15")
    assert s.calls[1][1].endswith("/v1/events/ufc-322-2025-11-15/odds")
    assert e["fights"][0]["points"] == 0
    f = api.fight(83379, include=["odds"])
    assert s.calls[2][1].endswith("/v1/fights/83379")
    assert s.calls[2][2] == {"include": "odds"}
    assert f["odds"]["favourite"] == "b"
    api.event("ufc-2025-11-15", include=["eta", "odds"])
    assert s.calls[3][2] == {"include": "eta,odds"}


def test_fight_without_include_sends_no_params():
    s = _Session([_Resp(200, {"data": {"id": 83379}})])
    FightAPI("ufcalendar_test", session=s).fight(83379)
    assert s.calls[0][2] == {}


def test_fight_odds_history_pages_oldest_first():
    s = _Session([
        _Resp(200, {"data": [{"id": 1, **_PAIR}], "meta": {"pagination": {"next_cursor": "C2", "has_more": True}}}),
        _Resp(200, {"data": [{"id": 2, **_PAIR}], "meta": {"pagination": {"next_cursor": None, "has_more": False}}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    rows = list(api.fight_odds_history(83379, from_date="2026-08-01", to_date="2026-08-31"))
    assert [r["id"] for r in rows] == [1, 2]
    assert s.calls[0][1].endswith("/v1/fights/83379/odds/history")
    assert s.calls[0][2] == {"from": "2026-08-01", "to": "2026-08-31", "limit": 100}
    assert s.calls[1][2]["cursor"] == "C2"


def test_fight_odds_history_below_pro_raises_tier_required():
    s = _Session([_Resp(403, {"error": {"code": "tier_required", "message": "Odds history needs a Pro plan or higher.", "request_id": "r1"}})])
    api = FightAPI("ufcalendar_test", session=s)
    with pytest.raises(FightAPIError) as exc:
        list(api.fight_odds_history(83379))
    assert exc.value.code == "tier_required"
    assert exc.value.status == 403


# ------------------------------------------------------------ 429 retries

def _rate_limited(retry_after="7"):
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return _Resp(429, {"error": {"code": "rate_limited", "message": "Per-minute limit of 10", "request_id": "req_rl"}}, headers)


@pytest.fixture
def sleeps(monkeypatch):
    waits = []
    monkeypatch.setattr("ufcalendar.client.time.sleep", waits.append)
    monkeypatch.setattr("ufcalendar.client.random.uniform", lambda a, b: 0.25)
    return waits


def test_get_waits_out_a_per_minute_429_and_retries(sleeps):
    s = _Session([_rate_limited("7"), _Resp(200, {"data": [{"slug": "ufc"}]})])
    api = FightAPI("ufcalendar_test", session=s)
    assert api.orgs() == [{"slug": "ufc"}]
    assert len(s.calls) == 2
    assert sleeps == [7.25]  # Retry-After + jitter


def test_paginated_get_retries_mid_walk(sleeps):
    s = _Session([
        _Resp(200, {"data": [{"slug": "a"}], "meta": {"pagination": {"next_cursor": "c2"}}}),
        _rate_limited("3"),
        _Resp(200, {"data": [{"slug": "b"}], "meta": {"pagination": {"next_cursor": None}}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    assert [r["slug"] for r in api.events(org="ufc")] == ["a", "b"]
    assert s.calls[2][2]["cursor"] == "c2"
    assert sleeps == [3.25]


def test_retries_are_bounded_then_raise(sleeps):
    s = _Session([_rate_limited("1") for _ in range(4)])
    api = FightAPI("ufcalendar_test", session=s)
    with pytest.raises(FightAPIError) as ei:
        api.orgs()
    assert ei.value.status == 429 and ei.value.code == "rate_limited"
    assert len(s.calls) == 4  # 1 + 3 retries
    assert len(sleeps) == 3


def test_max_retries_zero_disables(sleeps):
    s = _Session([_rate_limited("1")])
    api = FightAPI("ufcalendar_test", session=s, max_retries=0)
    with pytest.raises(FightAPIError):
        api.orgs()
    assert len(s.calls) == 1 and sleeps == []


def test_negative_max_retries_rejected():
    with pytest.raises(ValueError):
        FightAPI("ufcalendar_test", max_retries=-1)


def test_monthly_quota_raises_at_once_even_with_short_retry_after(sleeps):
    # Seconds before the month rolls over the quota's Retry-After is short —
    # the problem code, not the header, is what says "do not wait".
    s = _Session([_Resp(429, {"error": {"code": "quota_exceeded", "message": "Monthly quota", "request_id": "r"}}, {"Retry-After": "20"})])
    api = FightAPI("ufcalendar_test", session=s)
    with pytest.raises(FightAPIError) as ei:
        api.orgs()
    assert ei.value.code == "quota_exceeded"
    assert len(s.calls) == 1 and sleeps == []


@pytest.mark.parametrize("retry_after", [None, "3600", "soon"])
def test_long_absent_or_garbled_retry_after_raises_at_once(sleeps, retry_after):
    s = _Session([_rate_limited(retry_after)])
    api = FightAPI("ufcalendar_test", session=s)
    with pytest.raises(FightAPIError):
        api.orgs()
    assert len(s.calls) == 1 and sleeps == []


def test_post_is_never_retried(sleeps):
    s = _Session([_rate_limited("2")])
    api = FightAPI("ufcalendar_test", session=s)
    with pytest.raises(FightAPIError):
        api.create_webhook_endpoint("https://example.com/h", ["fight.result"])
    assert len(s.calls) == 1 and sleeps == []


def test_fight_timeline_and_positions_request_shapes():
    """The in-fight log and position stats: plain GETs, meta kept on last_meta."""
    timeline = {
        "round_seconds": 300,
        "actions": [],
        # The real stoppages of fight 59652 (UFC 286): a ``generic`` pause that
        # is no foul, a logged low blow, and a ``generic`` pause the
        # commission's point deduction confirms as a fence grab.
        "stoppages": [
            {"round": 1, "elapsed_sec": 246, "at": "2023-03-18T23:35:58.000Z", "resumed_at": "2023-03-18T23:36:11.000Z",
             "duration_sec": 13, "reason": "generic", "is_foul": False, "foul": None, "foul_basis": None,
             "committed_by": None, "points_deducted": 0, "ended_bout": False},
            {"round": 2, "elapsed_sec": 54, "at": "2023-03-18T23:39:06.000Z", "resumed_at": "2023-03-18T23:39:19.000Z",
             "duration_sec": 13, "reason": "low_blow", "is_foul": True, "foul": "low_blow", "foul_basis": "log",
             "committed_by": {"fighter_id": 401, "corner": "a"}, "points_deducted": 0, "ended_bout": False},
            {"round": 3, "elapsed_sec": 90, "at": "2023-03-18T23:46:06.000Z", "resumed_at": "2023-03-18T23:46:54.000Z",
             "duration_sec": 48, "reason": "generic", "is_foul": True, "foul": "fence", "foul_basis": "deduction",
             "committed_by": {"fighter_id": 401, "corner": "a"}, "points_deducted": 1, "ended_bout": False},
            {"round": 3, "elapsed_sec": 175, "at": "2023-03-18T23:48:19.000Z", "resumed_at": "2023-03-18T23:48:42.000Z",
             "duration_sec": 23, "reason": "low_blow", "is_foul": True, "foul": "low_blow", "foul_basis": "log",
             "committed_by": {"fighter_id": 401, "corner": "a"}, "points_deducted": 0, "ended_bout": False},
        ],
        "incidents": [
            {"foul": "low_blow", "basis": "log", "committed_by": {"fighter_id": 401, "corner": "a"}, "round": 2,
             "elapsed_sec": 54, "stoppage_sec": 13, "points_deducted": 0, "ended_bout": False},
            {"foul": "fence", "basis": "deduction", "committed_by": {"fighter_id": 401, "corner": "a"}, "round": 3,
             "elapsed_sec": 90, "stoppage_sec": 48, "points_deducted": 1, "ended_bout": False},
            {"foul": "low_blow", "basis": "log", "committed_by": {"fighter_id": 401, "corner": "a"}, "round": 3,
             "elapsed_sec": 175, "stoppage_sec": 23, "points_deducted": 0, "ended_bout": False},
        ],
        "fouls": {
            "a": {"fighter_id": 401, "eye_pokes": 0, "low_blows": 2, "other": 1, "total": 3,
                  "points_deducted": 1, "stoppage_sec": 84},
            "b": {"fighter_id": 1204, "eye_pokes": 0, "low_blows": 0, "other": 0, "total": 0,
                  "points_deducted": 0, "stoppage_sec": 0},
        },
    }
    s = _Session([
        _Resp(200, {"data": timeline, "meta": {"fight_id": 59652, "source": "ufc-official", "has_stoppage_reasons": True}}),
        _Resp(200, {"data": {"totals": [], "rounds": []}, "meta": {"fight_id": 59652, "source": "ufc-official", "official": None, "note": "n"}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    log = api.fight_timeline(59652)
    assert s.calls[0][0] == "GET"
    assert s.calls[0][1].endswith("/v1/fights/59652/timeline")
    assert s.calls[0][2] == {}
    assert log["fouls"]["a"]["low_blows"] == 2
    assert log["fouls"]["a"]["other"] == 1
    assert log["fouls"]["a"]["total"] == 3
    assert log["fouls"]["a"]["points_deducted"] == 1
    # A ``generic`` stoppage is a foul only when a record confirms it.
    assert log["stoppages"][0]["is_foul"] is False
    assert log["stoppages"][0]["foul"] is None
    assert log["stoppages"][1]["committed_by"]["fighter_id"] == 401
    fence = log["stoppages"][2]
    assert fence["reason"] == "generic"
    assert fence["is_foul"] is True
    assert fence["foul"] == "fence"
    assert fence["foul_basis"] == "deduction"
    assert fence["points_deducted"] == 1
    assert fence["ended_bout"] is False
    assert [(i["foul"], i["basis"]) for i in log["incidents"]] == [
        ("low_blow", "log"), ("fence", "deduction"), ("low_blow", "log"),
    ]
    assert api.last_meta["has_stoppage_reasons"] is True
    pos = api.fight_positions(59652)
    assert s.calls[1][1].endswith("/v1/fights/59652/positions")
    assert pos == {"totals": [], "rounds": []}
    assert api.last_meta["official"] is None


def test_fighter_discipline_and_positions_request_shapes():
    s = _Session([
        _Resp(200, {"data": {"tracked_fights": 10, "cage_seconds": 11549,
                             "committed": {"total": 7, "eye_pokes": 3, "low_blows": 3, "other": 1},
                             "drawn": {"total": 0, "eye_pokes": 0, "low_blows": 0, "other": 0},
                             "points_deducted": 1, "stoppage_sec": 166, "fouls_per_15": 0.546,
                             "incidents": [
                                 {"fight_id": 59652, "date": "2023-03-18",
                                  "event": {"slug": "ufc-286-2023-03-18", "title": "UFC 286: Edwards vs Usman 3"},
                                  "opponent": {"slug": "kamaru-usman", "name": "Kamaru Usman"},
                                  "role": "committed", "reason": "fence", "basis": "deduction", "round": 3,
                                  "elapsed_sec": 90, "stoppage_sec": 48, "points_deducted": 1, "ended_bout": False},
                                 {"fight_id": 66235, "date": "2021-03-13",
                                  "event": {"slug": "ufc-fight-night-2021-03-13", "title": "UFC Fight Night: Edwards vs Muhammad"},
                                  "opponent": {"slug": "belal-muhammad", "name": "Belal Muhammad"},
                                  "role": "committed", "reason": "eye_poke", "basis": "log", "round": 2,
                                  "elapsed_sec": 19, "stoppage_sec": None, "points_deducted": 0, "ended_bout": True},
                             ]},
                    "meta": {"fighter_id": 401, "source": "ufc-official", "coverage_since": "2018-12-08"}}),
        # Under 3 tracked bouts the API answers data: null with a note.
        _Resp(200, {"data": None, "meta": {"fighter_id": 401, "source": "ufc-official", "note": "Fewer than 3 bouts with tracked positions."}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    d = api.fighter_discipline("leon-edwards")
    assert s.calls[0][1].endswith("/v1/fighters/leon-edwards/discipline")
    assert d["committed"]["total"] == 7
    assert d["committed"]["other"] == 1
    assert d["points_deducted"] == 1
    assert [(i["reason"], i["basis"], i["points_deducted"], i["ended_bout"]) for i in d["incidents"]] == [
        ("fence", "deduction", 1, False),
        ("eye_poke", "log", 0, True),
    ]
    assert api.last_meta["coverage_since"] == "2018-12-08"
    assert api.fighter_positions("leon-edwards") is None
    assert s.calls[1][1].endswith("/v1/fighters/leon-edwards/positions")
    assert "Fewer than 3" in api.last_meta["note"]


@pytest.mark.parametrize("call", [
    lambda api: api.fight_timeline(59652),
    lambda api: api.fight_positions(59652),
    lambda api: api.fighter_discipline("leon-edwards"),
    lambda api: api.fighter_positions("leon-edwards"),
])
def test_feed_stats_below_pro_raises_tier_required(call):
    s = _Session([_Resp(403, {"error": {"code": "tier_required", "message": "Fight logs, discipline and position stats need a Pro plan or higher.", "request_id": "r1"}})])
    api = FightAPI("ufcalendar_test", session=s)
    with pytest.raises(FightAPIError) as exc:
        call(api)
    assert exc.value.status == 403
    assert exc.value.code == "tier_required"


def test_fighters_roster_status_and_roster_routes():
    s = _Session([
        _Resp(200, {"data": [{"id": 346, "roster": [{"org": "ufc", "status": "off_roster"}]}], "meta": {"pagination": {"next_cursor": None}}}),
        _Resp(200, {"data": [{"fighter": {"id": 1}}], "meta": {"pagination": {"next_cursor": "c2"}}}),
        _Resp(200, {"data": [{"fighter": {"id": 2}}], "meta": {"pagination": {"next_cursor": None}}}),
        _Resp(200, {"data": [{"id": 14, "kind": "left"}], "meta": {"pagination": {"next_cursor": None}}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    rows = list(api.fighters(org="ufc", roster_status="off_roster"))
    assert rows[0]["roster"][0]["status"] == "off_roster"
    assert s.calls[0][2] == {"org": "ufc", "roster_status": "off_roster", "limit": 100}
    assert [r["fighter"]["id"] for r in api.roster("ufc", division="featherweight")] == [1, 2]
    assert s.calls[1][1].endswith("/v1/rosters/ufc")
    assert s.calls[1][2] == {"division": "featherweight", "limit": 100}
    assert s.calls[2][2]["cursor"] == "c2"
    moves = list(api.roster_moves("ufc", since="2026-11-01", kind="left"))
    assert moves[0]["kind"] == "left"
    assert s.calls[3][1].endswith("/v1/rosters/ufc/moves")
    assert s.calls[3][2] == {"since": "2026-11-01", "kind": "left", "limit": 100}


_WEIGH_IN_BOUT = {
    "fight_id": 23411, "ordering": 6, "card_section": "prelims", "weight_class": "Welterweight",
    "is_title": False, "status": "completed", "catchweight_lbs": None,
    "fighters": [
        {"corner": "a", "fighter": {"id": 1722, "slug": "johny-hendricks", "name": "Johny Hendricks"},
         "weight_lbs": 173.5, "limit_lbs": 170, "allowance_lbs": 1, "missed_weight": True, "over_by_lbs": 2.5},
        {"corner": "b", "fighter": {"id": 1404, "slug": "neil-magny", "name": "Neil Magny"},
         "weight_lbs": 171, "limit_lbs": 170, "allowance_lbs": 1, "missed_weight": False, "over_by_lbs": 0},
    ],
}


def test_weigh_ins_request_shapes():
    """Official weigh-ins per card, per bout and per fighter: plain GETs, totals on last_meta."""
    event = {"id": 557, "slug": "ufc-207-2016-12-30", "title": "UFC 207: Nunes vs. Rousey", "org": "ufc"}
    s = _Session([
        _Resp(200, {"data": [_WEIGH_IN_BOUT],
                    "meta": {"event": {**event, "starts_at": "2016-12-31T00:30:00.000Z"}, "weighed": 20, "missed": 2, "note": "Official weigh-in weights."}}),
        _Resp(200, {"data": _WEIGH_IN_BOUT, "meta": {"event": event, "note": "Official weigh-in weights."}}),
        # No weight on record for the bout: data is null and the note says why.
        _Resp(200, {"data": None, "meta": {"event": event, "note": "No weigh-in on record for this bout yet. Weights appear once the promotion publishes them, which can be as late as the day of the card."}}),
        _Resp(200, {"data": [{
            "fight_id": 23411, "date": "2016-12-31", "event": event,
            "weight_class": "Welterweight", "is_title": False, "status": "completed", "corner": "a",
            "weight_lbs": 173.5, "limit_lbs": 170, "allowance_lbs": 1, "missed_weight": True, "over_by_lbs": 2.5,
            "opponent": {"id": 1404, "slug": "neil-magny", "name": "Neil Magny", "weight_lbs": 171, "missed_weight": False},
        }], "meta": {"fighter_id": 1722, "weigh_ins": 18, "missed": 3, "heaviest_lbs": 186, "lightest_lbs": 169.5, "note": "Official weigh-in weights."}}),
        # A fighter with nothing on record: an empty list, never None.
        _Resp(200, {"data": [], "meta": {"fighter_id": 9, "weigh_ins": 0, "missed": 0, "heaviest_lbs": None, "lightest_lbs": None,
                                         "note": "No weigh-ins on record for this fighter."}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)

    card = api.event_weigh_ins("ufc-207-2016-12-30")
    assert s.calls[0][0] == "GET"
    assert s.calls[0][1].endswith("/v1/events/ufc-207-2016-12-30/weigh-ins")
    assert s.calls[0][2] == {}
    missed = [f["fighter"]["slug"] for b in card for f in b["fighters"] if f["missed_weight"]]
    assert missed == ["johny-hendricks"]
    assert card[0]["fighters"][0]["over_by_lbs"] == 2.5
    assert (api.last_meta["weighed"], api.last_meta["missed"]) == (20, 2)

    bout = api.fight_weigh_ins(23411)
    assert s.calls[1][1].endswith("/v1/fights/23411/weigh-ins")
    assert [f["weight_lbs"] for f in bout["fighters"]] == [173.5, 171]
    assert bout["fighters"][1]["missed_weight"] is False

    assert api.fight_weigh_ins(99999) is None
    assert s.calls[2][1].endswith("/v1/fights/99999/weigh-ins")
    assert "No weigh-in on record" in api.last_meta["note"]

    history = api.fighter_weigh_ins("johny-hendricks")
    assert s.calls[3][1].endswith("/v1/fighters/johny-hendricks/weigh-ins")
    assert history[0]["missed_weight"] is True
    assert history[0]["opponent"]["weight_lbs"] == 171
    assert (api.last_meta["weigh_ins"], api.last_meta["missed"]) == (18, 3)
    assert (api.last_meta["heaviest_lbs"], api.last_meta["lightest_lbs"]) == (186, 169.5)

    assert api.fighter_weigh_ins("nobody-weighed") == []
    assert api.last_meta["heaviest_lbs"] is None


def test_fighter_style_request_shape_and_null_profile():
    profile = {
        "fighter": {"id": 397, "slug": "islam-makhachev", "name": "Islam Makhachev"},
        "sport": "mma", "primary_style": "wrestler", "secondary_style": "submission_grappler",
        "scores": {"striking": 61.3, "clinch": 58.2, "wrestling": 97.8, "submission": 93.1},
        "traits": {"volume": 22.4, "accuracy": 96.1, "power": 41.7, "striking_defense": 88.5, "takedown_defense": 93.2,
                   "control": 98.4, "pace": 30.1, "finishing": 71.6, "durability": 84.9},
        "division": {"weight_class": "Lightweight", "fighters": 312,
                     "scores": {"striking": 60.2, "clinch": 57.4, "wrestling": 98.1, "submission": 92.6}},
        "metrics": {"sig_strikes_landed_per_min": 2.46, "takedowns_per_15": 3.17, "control_share": 0.45},
        "sample": {"fights": 17, "seconds": 12930, "first_fight_at": "2015-05-23T00:00:00.000Z",
                   "last_fight_at": "2025-11-16T03:00:00.000Z", "orgs": ["ufc"]},
        "population": {"sport": "mma", "fighters": 4321, "min_fights": 3, "min_seconds": 900},
        "formula_version": "1", "computed_at": "2026-12-06T05:40:00.000Z",
    }
    s = _Session([
        _Resp(200, {"data": profile, "meta": {"fighter_id": 397, "note": "UFCalendar style profile: percentiles (0-100)."}}),
        # Under the sample floor the API answers data: null with a note.
        _Resp(200, {"data": None, "meta": {"fighter_id": 12, "note": "No style profile: it needs at least 3 professional bouts with statistics and 15 minutes of fight time."}}),
    ])
    api = FightAPI("ufcalendar_test", session=s)
    style = api.fighter_style("islam-makhachev")
    assert s.calls[0][0] == "GET"
    assert s.calls[0][1].endswith("/v1/fighters/islam-makhachev/style")
    assert s.calls[0][2] == {}
    assert (style["primary_style"], style["secondary_style"]) == ("wrestler", "submission_grappler")
    assert style["scores"]["wrestling"] == 97.8
    assert style["division"]["scores"]["wrestling"] == 98.1
    assert style["population"]["min_fights"] == 3
    assert api.last_meta["fighter_id"] == 397
    assert api.fighter_style("new-signing") is None
    assert s.calls[1][1].endswith("/v1/fighters/new-signing/style")
    assert "No style profile" in api.last_meta["note"]


@pytest.mark.parametrize("call", [
    lambda api: api.event_weigh_ins("ufc-207-2016-12-30"),
    lambda api: api.fight_weigh_ins(23411),
    lambda api: api.fighter_weigh_ins("johny-hendricks"),
    lambda api: api.fighter_style("islam-makhachev"),
])
def test_weigh_ins_and_style_on_the_free_plan_raise_tier_required(call):
    s = _Session([_Resp(403, {"error": {"code": "tier_required", "message": "Official weigh-ins need a Hobby plan or higher.", "request_id": "r2"}})])
    api = FightAPI("ufcalendar_test", session=s)
    with pytest.raises(FightAPIError) as exc:
        call(api)
    assert exc.value.status == 403
    assert exc.value.code == "tier_required"
    assert len(s.calls) == 1   # a 403 is never retried


def test_webhook_event_kinds_and_round_level_subscription():
    from ufcalendar import LIVE_WEBHOOK_EVENTS, WEBHOOK_EVENTS, __version__

    assert WEBHOOK_EVENTS == (
        "event.announced", "event.completed", "fight.result", "card.changed", "odds.moved", "roster.changed",
        "event.started", "fight.started", "round.started", "round.ended", "fight.ended", "fight.stats_ready",
    )
    assert set(LIVE_WEBHOOK_EVENTS) < set(WEBHOOK_EVENTS)
    assert "fight.stats_ready" not in LIVE_WEBHOOK_EVENTS and "fight.result" not in LIVE_WEBHOOK_EVENTS

    s = _Session([_Resp(201, {"data": {"id": 2, "events": list(LIVE_WEBHOOK_EVENTS), "secret": "whsec_x"}})])
    api = FightAPI("ufcalendar_test", session=s)
    ep = api.create_webhook_endpoint("https://example.com/h", LIVE_WEBHOOK_EVENTS)
    assert ep["secret"] == "whsec_x"
    assert s.calls[0][3] == {"url": "https://example.com/h", "events": ["event.started", "fight.started", "round.started", "round.ended", "fight.ended"]}
    assert __version__ == "0.13.1"
