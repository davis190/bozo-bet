import pytest

from bozo import analyst, matchup, odds


# ---------------- math
def test_novig_removes_juice():
    a, b = matchup.novig(-110, -110)
    assert a == pytest.approx(0.5) and b == pytest.approx(0.5)
    a, b = matchup.novig(-181, 151)
    assert a + b == pytest.approx(1)


def test_prob_at_moves_with_the_line():
    spread = {"z0": 0.0, "line0": 3.0, "sd": 13.5, "dir": 1}  # dog +3 at a coin flip
    assert matchup.prob_at(spread) == pytest.approx(0.5)
    assert matchup.prob_at(spread, 3.5) > 0.5 > matchup.prob_at(spread, 2.5)
    over = {"z0": 0.0, "line0": 45.0, "sd": 10.0, "dir": -1}
    assert matchup.prob_at(over, 44) > 0.5 > matchup.prob_at(over, 46)


def test_buy_point_clears_breakeven_plus_margin():
    over = {"z0": 0.0, "line0": 250.0, "sd": 70.0, "dir": -1}  # prop: projects 250
    bp = matchup.buy_point(over)
    assert bp < 250 and bp % 0.5 == 0
    assert matchup.prob_at(over, bp) >= matchup.target(-110)
    under = {**over, "dir": 1}
    bu = matchup.buy_point(under)
    assert bu > 250 and matchup.prob_at(under, bu) >= matchup.target(-110)


def test_poisson_prop():
    lv = {"lam": 2.7, "line0": 1.5, "dir": -1}
    p_over_15 = matchup.prob_at(lv, 1.5)  # P(X >= 2)
    assert p_over_15 == pytest.approx(1 - 2.718281828 ** -2.7 * (1 + 2.7), rel=1e-6)
    assert matchup.prob_at({**lv, "dir": 1}, 1.5) == pytest.approx(1 - p_over_15)
    assert matchup.buy_point(lv) == 1.5 and matchup.buy_point({**lv, "dir": 1}) == 3.5


def test_verdict_and_parlay():
    edge, ev, call = matchup.verdict(0.58, -115)
    assert call == "yes" and edge == pytest.approx(0.58 - odds.implied_prob(-115), abs=1e-4)
    assert matchup.verdict(0.5, -110)[2] == "pass"
    pl = matchup.parlay([{"fairProb": 0.55, "price": -110}, {"fairProb": 0.55, "price": -110}])
    assert pl["price"] == 264 and pl["fairProb"] == pytest.approx(0.3025)


def _game(espn=0.40, home_line=3.0):
    form = {"gp": 14, "pf": 24.0, "pa": 17.0, "pf5": 20.0, "pa5": 16.6}
    return {"id": "1", "league": "football/nfl", "name": "SF @ KC", "start": "2026-12-27T21:25Z", "neutral": False,
            "home": {"abbr": "KC", "id": "12"}, "away": {"abbr": "SF", "id": "25"}, "espnHomeWinPct": espn,
            "form": {"KC": form, "SF": {**form, "pf": 30.5, "pa": 19.9, "pf5": 29.2, "pa5": 16.6}},
            "market": {"homeLine": home_line, "spreadOdds": {"KC": -110, "SF": -110}, "ml": {"KC": 150, "SF": -180},
                       "total": 46.5, "overOdds": -110, "underOdds": -110}}


def test_candidates_anchor_on_market():
    cands = {c["id"]: c for c in matchup.candidates(_game())}
    kc, sf = cands["1:spread:KC"], cands["1:spread:SF"]
    assert kc["fairProb"] + sf["fairProb"] == pytest.approx(1, abs=1e-6)
    assert abs(kc["fairProb"] - 0.5) < 0.08  # the model only tilts the book; it never runs away from it
    assert cands["1:over"]["fairProb"] + cands["1:under"]["fairProb"] == pytest.approx(1, abs=1e-6)


def test_model_agreeing_with_market_means_no_edge():
    # ESPN's projection is exactly what a 3-point home dog implies, and there's no form to add: no tilt
    g = _game(espn=matchup.phi(-3 / 13.5))
    g["form"] = {"KC": None, "SF": None}
    kc = next(c for c in matchup.candidates(g) if c["id"] == "1:spread:KC")
    assert kc["fairProb"] == pytest.approx(0.5, abs=0.01)



def test_our_total_sits_between_book_and_model():
    c = next(c for c in matchup.candidates(_game()) if c["id"] == "1:over")
    m, book = c["model"], c["line"]
    assert m["ourTotal"] == pytest.approx(book + matchup.TOTAL_WEIGHT * (m["total"] - book), abs=0.1)
    assert "our total" in analyst._cand_line(c) and f"model total" not in analyst._cand_line(c)


def test_badge_never_outranks_the_edge():
    assert analyst.badge("strong", "yes") == "strong"
    assert analyst.badge("solid", "lean") == "lean"   # 1-3% edge can't wear a check mark
    assert analyst.badge("strong", "pass") == "pass"
    assert analyst.badge(None, "yes") == "solid"
    c = next(c for c in matchup.candidates(_game()) if c["id"] == "1:over")
    out = analyst.render_cand(1, {**c, "call": "lean"}, {"why": "w", "risk": "QB doubtful", "confidence": "strong"})
    assert ":thinking_face:" in out and ":warning: QB doubtful" in out

# ---------------- Slack gate
class Recorder:
    def __init__(self):
        self.posts, self.ops, self.invokes, self.claimed = [], [], [], set()


@pytest.fixture
def rec(monkeypatch):
    r = Recorder()
    monkeypatch.setattr(analyst.db, "get_settings", lambda: {"analystSlackUsers": "UCLAYTON"})

    def claim(key, ttl_days=1):
        if key in r.claimed:
            return False
        r.claimed.add(key)
        return True
    monkeypatch.setattr(analyst.db, "claim_event", claim)
    monkeypatch.setattr(analyst.db, "get_analyst_thread", lambda ch, ts: {"ask": "picks"} if ts == "9.9" else None)
    monkeypatch.setattr(analyst.slack, "post", lambda ch, text, thread_ts=None, **k: r.posts.append((ch, text)))
    monkeypatch.setattr(analyst.slack, "ops", lambda text, settings=None, **k: r.ops.append(text))

    class FakeLambda:
        def invoke(self, **kw):
            r.invokes.append(kw)
    monkeypatch.setattr(analyst.boto3, "client", lambda name: FakeLambda())
    return r


def _ev(user="UCLAYTON", **extra):
    return {"type": "event_callback", "event_id": f"Ev-{user}-{len(extra)}",
            "event": {"type": "app_mention", "user": user, "channel": "C1", "ts": "1.1", "text": "<@UBOT> bets for sunday", **extra}}


def test_only_allowlisted_user_gets_an_answer(rec):
    assert analyst.on_slack_event(_ev(), {}) is True
    assert len(rec.invokes) == 1 and not rec.posts
    assert analyst.on_slack_event(_ev("UFRIEND"), {}) is True
    assert len(rec.invokes) == 1  # never reaches the analyst
    assert rec.posts and "invite-only" in rec.posts[0][1] and "UFRIEND" in rec.ops[0]
    analyst.on_slack_event({**_ev("UFRIEND"), "event_id": "other"}, {})
    assert len(rec.posts) == 1  # one brush-off per person per day


def test_empty_allowlist_answers_nobody(rec, monkeypatch):
    monkeypatch.setattr(analyst.db, "get_settings", lambda: {"analystSlackUsers": ""})
    analyst.on_slack_event(_ev(), {})
    assert not rec.invokes


def test_ignores_bots_retries_and_duplicates(rec):
    assert analyst.on_slack_event(_ev(bot_id="B1"), {}) is True
    assert analyst.on_slack_event(_ev(), {"X-Slack-Retry-Num": "1"}) is True
    analyst.on_slack_event(_ev(), {})
    analyst.on_slack_event(_ev(), {})  # same event_id redelivered
    assert len(rec.invokes) == 1


def test_dms_count_but_other_events_pass_through(rec):
    dm = {"type": "event_callback", "event_id": "Ev9", "event": {"type": "message", "channel_type": "im", "user": "UCLAYTON",
                                                                  "channel": "D1", "ts": "2.2", "text": "help"}}
    assert analyst.on_slack_event(dm, {}) is True and len(rec.invokes) == 1
    reaction = {"type": "event_callback", "event": {"type": "reaction_added", "user": "UCLAYTON"}}
    assert analyst.on_slack_event(reaction, {}) is False


def test_clean_strips_mentions():
    assert analyst.clean("<@U0ABC123> give me bets") == "give me bets"


def test_leans_top_up_from_other_games():
    c = lambda eid, kind, edge: {"id": f"{eid}:{kind}", "eventId": eid, "edge": edge}
    cands = [c("1", "over", 0.04), c("2", "over", 0.005), c("2", "under", -0.02), c("3", "ml", -0.01), c("4", "ml", -0.03)]
    picks = [cands[0]]
    leans = analyst._leans(cands, picks, analyst.MIN_SHOWN - len(picks))
    assert [l["id"] for l in leans] == ["2:over", "3:ml"]  # best per game, never the pick's game, best first
    assert analyst._leans(cands, cands[:3], 0) == []



def _reply(user="UCLAYTON", thread="9.9", text="what about player props?"):
    return {"type": "event_callback", "event_id": f"Ev-r-{user}-{thread}-{len(text)}", "authorizations": [{"user_id": "UBOT"}],
            "event": {"type": "message", "channel_type": "channel", "user": user, "channel": "C1", "ts": "9.95", "thread_ts": thread, "text": text}}


def test_thread_followup_without_mention(rec):
    assert analyst.on_slack_event(_reply(), {}) and len(rec.invokes) == 1
    assert not analyst.on_slack_event(_reply(thread="1.0"), {})            # not an analyst thread: leave it for reactions
    assert not analyst.on_slack_event(_reply(user="USOMEONE"), {})        # other people's thread chatter
    assert not analyst.on_slack_event(_reply(text="<@UBOT> props?"), {})  # the app_mention copy answers that one
    assert len(rec.invokes) == 1 and not rec.posts


def test_fits_follow_the_script():
    d = {"id": "1"}
    p = lambda key, team="KC": {"eventId": "1", "key": key, "team": team}
    side, over, under = {"team": "KC"}, {"kind": "over"}, {"kind": "under"}
    props = [p("pass_yds"), p("rush_yds"), p("rush_yds", "SF"), p("rec_yds")]
    assert [(x["key"], s) for x, s in analyst._fits(d, props, side, over)] == [("pass_yds", "over"), ("rush_yds", "over"), ("rec_yds", "over")]
    assert [(x["key"], s) for x, s in analyst._fits(d, props, None, under)] == [("pass_yds", "under")]


def test_qb_change_drops_points_form():
    g = _game()
    base = matchup.model(g)
    assert "points form" in base["sources"]
    g["qbs"] = {"KC": {"change": True}, "SF": None}
    m = matchup.model(g)
    assert m["total"] is None and m["qbChange"] == ["KC"]
    assert any("QB change: KC" in s for s in m["sources"])
    assert not any(c["kind"] in ("over", "under") for c in matchup.candidates(g))  # no total opinion with a new QB


def test_team_abbreviation_beats_name_fragment(monkeypatch):
    t = lambda abbr, name: {"abbr": abbr, "name": name, "short": name.split()[-1]}
    pool = [{"id": "1", "state": "pre", "start": "a", "teams": [t("NO", "New Orleans Saints"), t("ARI", "Arizona Cardinals")]},
            {"id": "2", "state": "pre", "start": "b", "teams": [t("PIT", "Pittsburgh Steelers"), t("CAR", "Carolina Panthers")]}]
    monkeypatch.setattr(matchup.games, "find_games", lambda *a: pool)
    monkeypatch.setattr(matchup.games, "as_date", lambda x: x)
    assert [g["id"] for g in matchup.slate("NFL", "d", "d", ["CAR"])] == ["2"]
    assert [g["id"] for g in matchup.slate("NFL", "d", "d", ["Cardinals"])] == ["1"]


def test_expected_starter_is_top_healthy_qb_on_depth_chart(monkeypatch):
    monkeypatch.setattr(matchup, "_starter", lambda lg, eid, abbr: {"name": "Mason Rudolph", "line": "x"})
    form = {"recent": [{"id": str(i), "opp": "X", "pf": 10, "pa": 20} for i in range(3)]}
    leaders = [{"cat": "passingYards", "name": "Aaron Rodgers", "id": "1"}]
    depth = [{"id": "9", "name": "Mason Rudolph", "status": "Out"}, {"id": "7", "name": "Will Howard", "status": None}]
    q = matchup.qb_situation("football/nfl", "PIT", form, leaders, [], depth)
    assert q["expected"] == "Will Howard" and q["expectedId"] == "7" and q["expectedStarts"] == 0 and q["change"]
    # the season leader starting as usual is not a change
    q = matchup.qb_situation("football/nfl", "PIT", form, leaders, [], [{"id": "1", "name": "Aaron Rodgers", "status": None}])
    assert not q["change"]


def test_qb_prop_follows_the_expected_starter(monkeypatch):
    seen = []
    monkeypatch.setattr(matchup, "project_prop", lambda d, ath, key, opp: seen.append((ath["name"], key)) or None)
    d = {"id": "1", "home": {"abbr": "PIT"}, "away": {"abbr": "CAR"}, "stats": {},
         "leaders": {"PIT": [{"cat": "passingYards", "name": "Aaron Rodgers", "id": "1", "line": ""}]},
         "qbs": {"PIT": {"change": True, "expected": "Will Howard", "expectedId": "7"}}}
    analyst._leader_props(d, "NFL")
    assert seen == [("Will Howard", "pass_yds")]
    d["qbs"]["PIT"] = {"change": True}
    seen.clear(); analyst._leader_props(d, "NFL")
    assert seen == []  # can't name the starter: no QB prop at all


def test_log_a_bug_goes_to_feedback_for_anyone(rec):
    ev = _ev(user="USOMEONE", text="<@UBOT> log a bug. Same game parlays have to be the same game")
    assert analyst.on_slack_event(ev, {})
    assert len(rec.invokes) == 1 and not rec.posts  # no invite-only brush-off: filing bugs is open to everyone
    import json as _j
    body = _j.loads(rec.invokes[0]["Payload"])
    assert body["kind"] == "feedback" and body["threadTs"] is None


def test_file_feedback_reports_the_real_id_or_the_failure(monkeypatch):
    monkeypatch.setattr(analyst.slack, "_bot_token", lambda: "x")
    monkeypatch.setattr(analyst.apphub_feedback, "slack_context", lambda *a, **k: ({"channel": "C1", "messages": []}, [("s.png", b"1", "image/png")]))
    got = {}
    monkeypatch.setattr(analyst.apphub_feedback, "log", lambda **kw: got.update(kw) or "FB-ABC123")
    out = analyst.file_feedback({"channel": "C1", "ts": "1.1", "user": "U1", "text": "<@UBOT> log a bug: SGP leg in the wrong game"})
    assert "FB-ABC123" in out and "1 file" in out and got["text"] == "SGP leg in the wrong game" and got["app"] == "bozobet"

    def boom(**kw):
        raise RuntimeError("AccessDenied")
    monkeypatch.setattr(analyst.apphub_feedback, "log", boom)
    monkeypatch.setattr(analyst.slack, "ops_error", lambda *a, **k: None)
    assert "couldn't log" in analyst.file_feedback({"channel": "C1", "ts": "1.1", "user": "U1", "text": "log a bug: x"})
