import pytest

from bozo import bets as rules
from bozo import odds, stats
from bozo.util import ApiError


class FakeDb:
    def __init__(self):
        self.bets, self.legs, self.votes = {}, {}, {}

    def list_bets(self):
        return sorted(self.bets.values(), key=lambda b: (b["date"], b["seq"]))

    def put_bet(self, b):
        self.bets[b["id"]] = dict(b)

    def put_leg(self, bet, leg):
        self.legs[(bet["id"], leg["playerId"])] = dict(leg)

    def put_vote(self, bet, v):
        self.votes[(bet["id"], v["voterId"])] = dict(v)


@pytest.fixture
def fake(monkeypatch):
    f = FakeDb()
    for name in ("list_bets", "put_bet", "put_leg", "put_vote"):
        monkeypatch.setattr(rules.db, name, getattr(f, name))
    return f


def _bet_with(legs, bozo="p1"):
    bet = rules.create_bet("bozo", "2026-11-20", 10, bozo_id=bozo)
    for pid, text, o in legs:
        rules.upsert_leg(bet, pid, {"text": text, "odds": o}, "app")
    rules.lock(bet)
    return bet


def test_odds_parsing():
    assert odds.parse_american("(-148)") == (-148, False)
    assert odds.parse_american("(SGP-118)") == (-118, True)
    assert odds.parse_american("(+125)") == (125, False)
    assert odds.parse_american(None) == (None, False)
    assert odds.to_american(odds.parlay_decimal([-110, -110])) == 264


def test_hit_keeps_bozo_and_splits_minus_next_wager(fake):
    bet = _bet_with([("p1", "a", 100), ("p2", "b", 100), ("p3", "c", -110)])
    for pid, r in (("p1", "W"), ("p2", "W"), ("p3", "P")):
        rules.upsert_leg(bet, pid, {"result": r}, "admin", admin=True)
    assert rules.settle(bet, next_wager=10) == "hit"
    assert bet["payout"] == 40.0  # push dropped: 10 * 2 * 2
    assert bet["perPerson"] == 10.0  # (40 - 10) / 3
    assert bet["nextBozoId"] == "p1" and bet["status"] == "CLOSED"


def test_side_bet_hit_splits_the_whole_payout(fake):
    bet = rules.create_bet("side", "2026-11-26", 10, title="Thanksgiving")
    for pid in ("p1", "p2"):
        rules.upsert_leg(bet, pid, {"text": pid, "odds": 100}, "app")
    rules.lock(bet)
    for pid in ("p1", "p2"):
        rules.upsert_leg(bet, pid, {"result": "W"}, "admin", admin=True)
    assert rules.settle(bet, next_wager=10) == "hit"
    assert bet["payout"] == 40.0 and bet["perPerson"] == 20.0  # no next bet to fund
    assert bet["status"] == "CLOSED" and not bet.get("nextBozoId")


def test_single_loser_is_auto_bozo_even_with_a_push(fake):
    bet = _bet_with([("p1", "a", 100), ("p2", "b", 100), ("p3", "c", 100)])
    for pid, r in (("p1", "W"), ("p2", "L"), ("p3", "P")):
        rules.upsert_leg(bet, pid, {"result": r}, "admin", admin=True)
    assert rules.settle(bet, 10) == "single"
    assert bet["nextBozoId"] == "p2" and bet["nextBozoMethod"] == "auto"


def test_no_vote_bet_keeps_the_bozo_on_a_miss(fake):
    bet = _bet_with([("p1", "a", 100), ("p2", "b", 100), ("p3", "c", 100)])
    bet["noVote"] = True
    for pid, r in (("p1", "W"), ("p2", "L"), ("p3", "L")):
        rules.upsert_leg(bet, pid, {"result": r}, "admin", admin=True)
    assert rules.settle(bet, 10) == "kept"
    assert bet["status"] == "CLOSED" and bet["nextBozoId"] == "p1" and bet["nextBozoMethod"] == "kept"
    assert rules.current_bet(fake.list_bets())["bozoId"] == "p1"  # next bet opened with the same bozo
    # still counts for stats, but nobody gets credited as bozo for it
    s = stats.compute([bet], [{"id": p, "name": p, "active": True, "slot": i} for i, p in enumerate(("p1", "p2", "p3"), 1)])
    assert s["group"]["parlays"] == 1


def test_ticking_no_vote_during_a_vote_calls_it_off(fake):
    bet = _bet_with([("p1", "a", 100), ("p2", "L", 100), ("p3", "c", 100)])
    for pid, r in (("p1", "W"), ("p2", "L"), ("p3", "L")):
        rules.upsert_leg(bet, pid, {"result": r}, "admin", admin=True)
    assert rules.settle(bet, 10) == "vote"
    rules.cast_vote(bet, "p1", "p2")
    rules.skip_vote(bet)
    assert bet["status"] == "CLOSED" and bet["nextBozoId"] == "p1" and bet["nextBozoMethod"] == "kept"


def test_vote_hidden_until_all_voted_then_auto_closes(fake):
    bet = _bet_with([("p1", "a", 100), ("p2", "b", 100), ("p3", "c", 100)])
    for pid, r in (("p1", "L"), ("p2", "L"), ("p3", "W")):
        rules.upsert_leg(bet, pid, {"result": r}, "admin", admin=True)
    assert rules.settle(bet, 10) == "vote"
    with pytest.raises(ApiError):
        rules.cast_vote(bet, "p3", "p3")  # p3 won, not a candidate
    rules.cast_vote(bet, "p1", "p1")  # self-vote allowed
    assert not rules.votes_revealed(bet)
    rules.cast_vote(bet, "p2", "p1")
    rules.cast_vote(bet, "p3", "p2")
    assert bet["status"] == "CLOSED" and bet["nextBozoId"] == "p1"


def test_tie_waits_for_admin(fake):
    bet = _bet_with([("p1", "a", 100), ("p2", "b", 100)])
    for pid in ("p1", "p2"):
        rules.upsert_leg(bet, pid, {"result": "L"}, "admin", admin=True)
    rules.settle(bet, 10)
    rules.cast_vote(bet, "p1", "p2")
    rules.cast_vote(bet, "p2", "p1")
    assert bet["status"] == "VOTING" and set(bet["tie"]) == {"p1", "p2"}
    rules.close_vote(bet, "p2")
    assert bet["nextBozoId"] == "p2"


def test_reload_carries_legs_and_marks_reload_bozo(fake):
    bet = _bet_with([("p1", "thursday leg", -110), ("p2", "b", 100), ("p3", "c", 100)])
    new = rules.reload(bet, "p1", 10, "2026-11-20")
    assert bet["nextBozoMethod"] == "reload" and bet["nextBozoId"] == "p1"
    assert new["id"] != bet["id"] and new["bozoId"] == "p1" and new["status"] == "OPEN"
    assert {l["playerId"] for l in new["legs"]} == {"p2", "p3"}
    assert [l["playerId"] for l in rules.counted_legs(bet)] == ["p1"]  # carried legs don't double count


def test_reload_only_rolls_unstarted_legs_and_no_vote_keeps_the_bozo(fake):
    bet = _bet_with([("p1", "won already", -110), ("p2", "lost already", 100), ("p3", "live", 100), ("p4", "thursday", 100)])
    bet.update(noVote=True, bozoId="p9")
    legs = {l["playerId"]: l for l in bet["legs"]}
    legs["p1"]["result"], legs["p2"]["result"] = "W", "L"
    legs["p3"]["live"], legs["p4"]["live"] = {"state": "in"}, {"state": "pre"}
    new = rules.reload(bet, None, 10, "2026-11-26")
    assert bet["nextBozoId"] == "p9" and bet["nextBozoMethod"] == "kept" and bet["outcome"] == "reload"
    assert new["bozoId"] == "p9" and new["noVote"] and [l["playerId"] for l in new["legs"]] == ["p4"]
    assert bet["repick"] == ["p1", "p2", "p3"] and bet["record"] == "1-1-0"
    # every game started: nothing to roll over, so no reload
    fake.bets.clear()
    bet2 = _bet_with([("p1", "a", 100), ("p2", "b", 100)])
    bet2["legs"][1]["result"] = "W"
    with pytest.raises(ApiError):
        rules.reload(bet2, "p1", 10, "2026-11-26")


def test_floor_warning():
    bet = {"bettingFloor": -115}
    assert rules.floor_warning(bet, -200)
    assert rules.floor_warning(bet, -110) is None
    assert rules.floor_warning(bet, 150) is None


def test_stats_luck_and_bozo_counts(fake):
    bet = _bet_with([("p1", "a", 100), ("p2", "b", 100)])
    for pid, r in (("p1", "W"), ("p2", "L")):
        rules.upsert_leg(bet, pid, {"result": r}, "admin", admin=True)
    rules.settle(bet, 10)
    players = [{"id": "p1", "slot": 1}, {"id": "p2", "slot": 2}]
    s = stats.compute([bet], players)
    p1 = next(p for p in s["players"] if p["playerId"] == "p1")
    p2 = next(p for p in s["players"] if p["playerId"] == "p2")
    assert p1["luck"] == 0.5 and p1["units"] == 1.0 and p1["bozoCount"] == 1
    assert p2["autoBozo"] == 1 and p2["soleKiller"] == 1


def test_llm_schema_repair_and_required():
    from bozo.llm import _validate
    schema = {"type": "object", "required": ["legs"], "properties": {"legs": {"type": "array", "items": {
        "type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}}}}}
    out = {"legs": '[{"text": "Bills ML"}]'}  # cheap models love stringified JSON
    assert _validate(out, schema) == [] and out["legs"][0]["text"] == "Bills ML"
    assert _validate({"legs": [{}]}, schema) == ["$.legs[0].text is required"]


def _game(state, scores, period=None, clock=None, players=None, league="football/nfl"):
    return {"league": league, "id": "1", "state": state, "period": period, "clock": clock, "detail": state,
            "teams": [{"abbr": a, "score": s} for a, s in scores.items()], "players": players or {}}


def test_tracker_evaluate_spreads_totals_props():
    from bozo.tracker import evaluate
    final = _game("post", {"KC": 34, "ARI": 7})
    assert evaluate({"kind": "spread", "team": "KC", "line": -16}, final)["result"] == "W"
    assert evaluate({"kind": "spread", "team": "KC", "line": -27}, final)["result"] == "P"
    assert evaluate({"kind": "moneyline", "team": "ARI"}, final)["result"] == "L"
    assert evaluate({"kind": "game_total", "line": 46, "direction": "over"}, _game("post", {"NYG": 23, "JAX": 18}))["result"] == "L"
    box = {"Josh Allen": {"_team": "BUF", "passing.TD": 1}}
    assert evaluate({"kind": "player_stat", "player": "Josh Allen", "stats": ["passing.TD"], "line": 1.5}, _game("post", {"BUF": 26, "MIA": 9}, players=box))["result"] == "L"
    # an over that's already cleared is won mid-game; an under that's blown is dead
    live = _game("in", {"A": 30, "B": 20}, period=3, clock="5:00")
    assert evaluate({"kind": "game_total", "line": 45.5, "direction": "over"}, live)["status"] == "WON"
    assert evaluate({"kind": "game_total", "line": 45.5, "direction": "under"}, live)["status"] == "LOST"
    # live moneyline up 18 at the half is on pace; down 3 is a sweat
    assert evaluate({"kind": "moneyline", "team": "A"}, _game("in", {"A": 28, "B": 10}, period=2, clock="0:00"))["status"] == "ON_PACE"
    assert evaluate({"kind": "moneyline", "team": "A"}, _game("in", {"A": 17, "B": 20}, period=4, clock="2:00"))["status"] == "IN_DOUBT"
    # a -8.5 favorite at 0-0 isn't off pace; down 8.5 late is
    assert evaluate({"kind": "spread", "team": "A", "line": -8.5}, _game("in", {"A": 0, "B": 0}, period=1, clock="14:00"))["status"] == "EARLY"
    assert evaluate({"kind": "spread", "team": "A", "line": -8.5}, _game("in", {"A": 7, "B": 7}, period=1, clock="2:00"))["status"] == "IN_DOUBT"
    assert evaluate({"kind": "spread", "team": "A", "line": -8.5}, _game("in", {"A": 14, "B": 14}, period=4, clock="5:00"))["status"] == "OFF_PACE"


def test_tracker_player_name_matching():
    from bozo.tracker import _find_player
    players = {"Kenneth Walker III": {"x": 1}, "Amon-Ra St. Brown": {"x": 2}}
    assert _find_player(players, "Kenneth Walker") == {"x": 1}
    assert _find_player(players, "Amon-Ra St Brown") == {"x": 2}


def test_tracker_normalize_fixes_known_mismatches():
    from bozo.tracker import normalize
    f = {"found": True, "eventId": "1"}
    assert normalize({**f, "kind": "game_total", "direction": "under", "line": 40.5}, "O40.5 Texans Rams (alt)")["direction"] == "over"
    assert normalize({**f, "kind": "player_stat", "direction": "under", "line": 225}, "Lamar O 225 passing")["direction"] == "over"
    assert normalize({**f, "kind": "player_stat", "direction": "over", "line": 207.5}, "Kyler Murray Under 207.5 Yards")["direction"] == "under"
    td = normalize({**f, "kind": "team_total", "team": "HOU", "line": 2.5}, "Texans O 2.5 TDs")
    assert td["kind"] == "team_stat" and td["stat"] == "TD"
    assert normalize({**f, "kind": "player_stat", "stats": ["passing.TD", "rushing.TD"]}, "Jordan Love 1.5 TD O")["stats"] == ["passing.TD"]
    assert normalize({**f, "kind": "player_stat", "stats": ["rushing.TD", "receiving.TD"]}, "J Allen anytime TD")["stats"] == ["rushing.TD", "receiving.TD"]
    assert normalize({**f, "kind": "moneyline", "league": "soccer/eng.1"}, "Arsenal ML v Brentford")["drawLoses"] is True
    for unsupported in ("Liverpool Arsenal both teams to score", "Brewers/cubs total runs even", "Crystal Palace or Tie"):
        assert normalize({**f, "kind": "player_stat"}, unsupported)["found"] is False, unsupported


def test_tracker_counts_touchdowns_not_points():
    from bozo.tracker import evaluate
    g = {**_game("post", {"HOU": 23, "DET": 26}), "scoring": {"HOU": {"TD": 2, "FG": 3}, "DET": {"TD": 3, "FG": 1}}}
    assert evaluate({"kind": "team_stat", "team": "HOU", "stat": "TD", "line": 2.5, "direction": "over"}, g)["result"] == "L"
    assert evaluate({"kind": "game_stat", "stat": "FG", "line": 3.5, "direction": "over"}, g)["result"] == "W"


def test_bozo_droughts():
    bets = [
        {"kind": "bozo", "status": "CLOSED", "date": "2026-10-01", "nextBozoId": "p1", "nextBozoMethod": "voted"},
        {"kind": "bozo", "status": "CLOSED", "date": "2026-10-08", "nextBozoId": "p2", "nextBozoMethod": "auto"},
        {"kind": "bozo", "status": "CLOSED", "date": "2026-10-15", "nextBozoId": "p2", "nextBozoMethod": "voted"},
        {"kind": "side", "status": "CLOSED", "date": "2026-10-16"},
        {"kind": "bozo", "status": "LOCKED", "date": "2026-10-22"},
    ]
    d = rules.bozo_droughts(bets, "2026-10-22")
    assert d["p1"] == {"lastDate": "2026-10-01", "betsSince": 2, "daysSince": 21, "how": "voted"}
    assert d["p2"]["betsSince"] == 0 and "p3" not in d


def test_tracker_normalize_ou_on_moneyline_becomes_total():
    from bozo.tracker import normalize
    out = normalize({"found": True, "eventId": "1", "kind": "spread", "team": "LAR", "line": 40.5}, "O40.5 Texans Rams (alt)")
    assert out["kind"] == "game_total" and out["direction"] == "over"
    assert normalize({"found": True, "kind": "moneyline"}, "Packers ML")["found"] is False  # no game chosen


def test_closing_opens_the_next_bet(fake):
    bet = _bet_with([("p1", "a", 100), ("p2", "b", 100), ("p3", "c", 100)])
    for pid, r in (("p1", "L"), ("p2", "L"), ("p3", "W")):
        rules.upsert_leg(bet, pid, {"result": r}, "admin", admin=True)
    rules.settle(bet, 15)
    assert rules.current_bet(fake.list_bets())["id"] == bet["id"]  # still voting, nothing new yet
    for v, c in (("p1", "p2"), ("p2", "p2"), ("p3", "p1")):
        rules.cast_vote(bet, v, c)
    nxt = rules.current_bet(fake.list_bets())
    assert nxt["id"] == bet["nextBetId"] and nxt["status"] == "OPEN"
    assert nxt["bozoId"] == "p2" and nxt["wager"] == 15


def test_slip_text_rewrites_the_leg_and_keeps_what_was_submitted(fake):
    bet = _bet_with([("p1", "James Cook O 89.5 rush yds", -115)])
    leg = bet["legs"][0]
    leg["track"] = {"found": True, "line": 89.5}
    assert rules.apply_slip_text(bet, "p1", "James Cook O 94.5 rush yds", {"sport": "NFL", "line": 94.5}) == "James Cook O 89.5 rush yds"
    leg = bet["legs"][0]
    assert leg["text"] == "James Cook O 94.5 rush yds" and leg["submittedText"] == "James Cook O 89.5 rush yds"
    assert leg["parsed"]["line"] == 94.5 and "track" not in leg  # the tracker re-finds it with the new line
    # a second slip read keeps the original submission, and the same text is a no-op
    rules.apply_slip_text(bet, "p1", "James Cook O 99.5 rush yds")
    assert bet["legs"][0]["submittedText"] == "James Cook O 89.5 rush yds"
    assert rules.apply_slip_text(bet, "p1", "James Cook O 99.5 rush yds") is None


def test_lock_dates_the_bet_and_ids_stay_unique(fake, monkeypatch):
    monkeypatch.setattr(rules, "today_ct", lambda: "2026-11-22")
    bet = _bet_with([("p1", "a", 100)])
    assert bet["date"] == "2026-11-22" and bet["id"] == "2026-11-20-1"
    rules.lock(bet)  # re-lock (slip numbers edit) keeps the date
    assert bet["date"] == "2026-11-22"
    side = rules.create_bet("side", "2026-11-22", 5)
    assert side["id"] == "2026-11-22-2"


def test_ballot_is_nameless_shuffled_and_drops_leaky_commentary(fake, monkeypatch):
    from bozo import commentary, llm
    bet = _bet_with([("p1", "Joe Burrow 2+ TD", -150), ("p2", "Bears ML", 180), ("p3", "c", 100)])
    for pid, r in (("p1", "L"), ("p2", "L"), ("p3", "W")):
        rules.upsert_leg(bet, pid, {"result": r}, "admin", admin=True)
    rules.settle(bet, 10)
    players = {"p1": {"name": "Joe Smith", "pseudonym": "Captain Chalk"}, "p2": {"name": "Devan Q"}, "p3": {"name": "Kurtz"}}
    seen = {}

    def fake_llm(system, prompt, schema, **kw):
        seen["prompt"] = prompt
        return {"takes": [{"label": "Bet A", "headline": "Burrow left it in the tunnel", "take": "Joe Burrow, -150, nothing. Pure chalk."},
                          {"label": "Bet B", "headline": "Classic Devan move", "take": "Bears."}]}
    monkeypatch.setattr(llm, "structured", fake_llm)
    monkeypatch.setattr(commentary.slack, "ops", lambda *a, **k: None)
    ballot = commentary.build(bet, players)
    assert [b["label"] for b in ballot] == ["Bet A", "Bet B"] and {b["playerId"] for b in ballot} == {"p1", "p2"}
    assert "Smith" not in seen["prompt"] and "Devan" not in seen["prompt"] and "Kurtz" not in seen["prompt"]
    by = {b["label"]: b for b in ballot}
    # "Joe" is fine (it's in the bet text) and so is "chalk" (one word of a pseudonym, not the pseudonym)
    assert by["Bet A"].get("headline") == "Burrow left it in the tunnel"
    assert "headline" not in by["Bet B"]  # named a group member -> dropped


def test_vote_grudges_hidden_while_vote_open(fake):
    bet = _bet_with([("p1", "a", 100), ("p2", "b", 100), ("p3", "c", 100)])
    for pid, r in (("p1", "L"), ("p2", "L"), ("p3", "W")):
        rules.upsert_leg(bet, pid, {"result": r}, "admin", admin=True)
    rules.settle(bet, 10)
    rules.cast_vote(bet, "p1", "p2")
    players = [{"id": p, "slot": i} for i, p in enumerate(("p1", "p2", "p3"))]
    assert stats.compute([bet], players)["votes"] == {}
    rules.cast_vote(bet, "p2", "p1")
    rules.cast_vote(bet, "p3", "p2")
    assert stats.compute([bet], players)["votes"] == {"p1": {"p2": 1}, "p2": {"p1": 1}, "p3": {"p2": 1}}


def test_same_game_parlay_priced_at_combined_odds(fake):
    bet = _bet_with([("p1", "Panthers ML", -150), ("p2", "Young O1.5 TD", -110), ("p3", "KC -16", -110)])
    assert rules.computed_odds(bet) == odds.to_american(odds.parlay_decimal([-150, -110, -110]))
    bet["sgpGroups"] = [{"playerIds": ["p1", "p2"], "odds": 143}]
    assert rules.computed_odds(bet) == odds.to_american(odds.parlay_decimal([143, -110]))
    rules.upsert_leg(bet, "p2", {"result": "P"}, "admin", admin=True)  # group broken by a push -> own odds
    assert rules.computed_odds(bet) == odds.to_american(odds.parlay_decimal([-150, -110]))


def test_hit_pays_what_the_slip_says(fake):
    bet = _bet_with([("p1", "a", 100), ("p2", "b", 100)])
    bet["toWin"] = 50.0  # boosted: legs alone say 40
    for pid in ("p1", "p2"):
        rules.upsert_leg(bet, pid, {"result": "W"}, "admin", admin=True)
    rules.settle(bet, 10)
    assert bet["payout"] == 50.0


def test_push_shrinks_slip_payout_but_keeps_boost(fake):
    bet = _bet_with([("p1", "a", 100), ("p2", "b", 100)])
    bet["toWin"] = 50.0
    rules.upsert_leg(bet, "p1", {"result": "W"}, "admin", admin=True)
    rules.upsert_leg(bet, "p2", {"result": "P"}, "admin", admin=True)
    rules.settle(bet, 10)
    assert bet["payout"] == 25.0  # push halves it, boost kept


def test_reactions_signature_and_summary(monkeypatch):
    import hashlib, hmac, time
    from bozo import reactions
    monkeypatch.setattr(reactions, "_signing_secret", lambda: "shh")
    raw, ts = '{"type":"event_callback"}', str(int(time.time()))
    sig = "v0=" + hmac.new(b"shh", f"v0:{ts}:{raw}".encode(), hashlib.sha256).hexdigest()
    assert reactions.verify({"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig}, raw)
    assert not reactions.verify({"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig}, raw + " ")
    old = str(int(time.time()) - 600)
    old_sig = "v0=" + hmac.new(b"shh", f"v0:{old}:{raw}".encode(), hashlib.sha256).hexdigest()
    assert not reactions.verify({"x-slack-request-timestamp": old, "x-slack-signature": old_sig}, raw)  # replay

    assert reactions.base("+1::skin-tone-3") == "+1"
    s = reactions.summarize({"fire": ["U1", "U2"], "skull": ["U3"], "partyparrot": ["U1"]}, {**reactions.DEFAULT_KINDS, "eyes": "neutral"})
    assert (s["up"], s["down"], s["neutral"], s["unknown"]) == (2, 1, 0, 1)
    assert s["emojis"][0] == ["fire", 2, "up"]


def test_scouting_uses_our_numbers_and_rejects_made_up_picks(monkeypatch):
    from bozo import llm, scouting
    legs = [{"playerId": "p1", "date": f"2026-10-{i:02d}", "text": f"leg {i}", "odds": -110, "result": r,
             "parsed": {"market": "Over" if i % 2 else "Spread"}} for i, r in enumerate("WWWLWLLLWLLL", start=1)]
    monkeypatch.setattr(llm, "structured", lambda *a, **k: {
        "headline": "h", "take": "t", "confidence": "lean", "nothingTrending": False,
        "ride": {"id": "market:Over", "why": "you're 99-0 on overs"},  # model's numbers are ignored; ours are attached
        "fade": {"id": "market:Parlays", "why": "made up"}})          # not a real split -> dropped
    r = scouting.build({"id": "p1"}, legs)
    assert r["ride"]["label"] == "Overs" and (r["ride"]["recent"]["w"], r["ride"]["recent"]["l"]) == (4, 2)
    assert "fade" not in r
    assert scouting.build({"id": "p1"}, legs[:4]) is None  # not enough history


def test_margins_are_whole_units():
    from bozo.enrich import whole_margin
    assert whole_margin(-0.5) == -1    # anytime TD, 0 TDs
    assert whole_margin(-64.5) == -65  # 185 yds vs O 249.5
    assert whole_margin(0.5) == 1      # cleared a .5 line by the minimum
    assert whole_margin(-3) == -3 and whole_margin(0) == 0


def test_yes_no_props_that_never_happened_are_not_heartbreaks():
    from bozo.stats import _never_happened
    assert _never_happened({"track": {"kind": "player_stat", "line": 0.5, "direction": "over"}})
    assert not _never_happened({"track": {"kind": "player_stat", "line": 1.5, "direction": "over"}})
    assert not _never_happened({"track": {"kind": "spread", "line": 0.5}})


def test_n_plus_means_over_n_minus_half(fake):
    assert rules.plus_to_over("Josh Allen 1+ Interceptions") == "Josh Allen O 0.5 Interceptions"
    assert rules.plus_to_over("herbert 2+ tuddies") == "herbert O 1.5 tuddies"
    assert rules.plus_to_over("Bills +3 (-110)") == "Bills +3 (-110)"  # spreads/odds untouched
    assert rules.plus_to_over("DET ML +120") == "DET ML +120"
    bet = rules.create_bet("bozo", "2026-11-23", 10, bozo_id="p1")
    leg = rules.upsert_leg(bet, "p4", {"text": "Allen 1+ INT", "parsed": {"line": 1, "market": "Over"}}, "app")
    assert leg["text"] == "Allen O 0.5 INT" and leg["parsed"]["line"] == 0.5


def test_pseudonym_context_names_the_opponent_and_how_it_ended():
    from bozo.pseudo import describe
    blowout = {"text": "Dolphins +15", "result": "L",
               "enrichment": {"game": "MIA vs DEN", "teams": ["MIA"], "homeAway": "Road", "margin": -18},
               "live": {"detail": "Final · DEN 34 – MIA 1"}}
    assert describe(blowout) == "Dolphins +15 (MIA @ DEN): lost, missed by 18, Final · DEN 34 – MIA 1"
    imported = {"text": "Bears/Jags O 47.5", "result": "W", "enrichment": {"game": "CHI vs JAX", "teams": ["CHI", "JAX"], "margin": 3}}
    assert describe(imported) == "Bears/Jags O 47.5 (CHI vs JAX): won, cleared by 3"
    assert describe({"text": "Eagles -3.5"}) == "Eagles -3.5: pending"


def test_pseudonyms_respect_real_names_and_banned_words():
    from bozo.pseudo import blocked
    real = {"chester"}
    assert blocked("Chester the Clown", real)
    assert blocked("Panther Prayer Circle", real, ["panther"])
    assert blocked("", real)
    assert not blocked("Sweaty Prop Goblin", real, ["panther", " "])


def test_same_bet_ignores_odds_only():
    from bozo.reactions import same_bet
    assert same_bet("DET ML", "DET ML (+120)")
    assert not same_bet("49ers ML", "D'Andre Swift O 12.5 Carries")


def test_market_prices_legs_the_slip_did_not():
    from bozo import tracker
    s = {"marketML": {"DET": 103, "CHI": -122}, "marketSpread": -8.5, "favorite": "DAL", "marketSpreadOdds": {"DAL": -111, "PHI": -108},
         "marketTotal": 47.5, "marketOverOdds": -116.0, "marketUnderOdds": -103.0}
    assert tracker.market_price({"kind": "spread", "team": "DAL", "line": -8.5}, s) == -111
    assert tracker.market_price({"kind": "spread", "team": "PHI", "line": 8.5}, s) == -108
    assert tracker.market_price({"kind": "game_total", "line": 45, "direction": "over"}, s) is None  # alt line: no price
    assert tracker.market_price({"kind": "player_stat", "line": 0.5}, s) is None
    off = {"playerId": "p6", "odds": 120}  # entered +120, market +103: too far off -> market
    assert tracker.price_leg(off, {"kind": "moneyline", "team": "DET"}, s) == "updated" and off["odds"] == 103
    close = {"playerId": "p1", "odds": -110}
    assert tracker.price_leg(close, {"kind": "spread", "team": "DAL", "line": -8.5}, s) == "kept" and close["odds"] == -110
    prop = {"playerId": "p5"}
    assert tracker.price_leg(prop, {"kind": "player_stat", "line": 1.5}, s) == "missing" and "odds" not in prop


def test_only_unpriced_legs_need_market_odds(fake):
    bet = _bet_with([("p1", "a", -110), ("p2", "b", -159), ("p3", "c", None)])
    rules.lock(bet, leg_odds={"p1": -105}, sgp_groups=[{"playerIds": ["p1", "p2"], "odds": 185}])
    legs = {l["playerId"]: l for l in bet["legs"]}
    assert not rules.needs_market_odds(bet, legs["p1"])  # slip printed its own price
    assert rules.needs_market_odds(bet, legs["p2"])  # inside the SGP
    assert rules.needs_market_odds(bet, legs["p3"])  # no odds at all


def test_tracker_rechecks_a_game_past_kickoff_that_still_reads_pre(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from bozo import tracker
    now = datetime(2026, 11, 26, 1, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(tracker.games, "utcnow", lambda: now)
    leg = lambda pid, start: {"playerId": pid, "text": "x", "live": {"state": "pre", "status": "PENDING", "start": start}}
    bet = {"legs": [leg("p04", "2026-11-26T01:00Z"), leg("p06", "2026-11-26T18:00Z")]}
    at, why = tracker._next_run(bet, {})
    assert at == now + timedelta(minutes=10) and "past kickoff" in why
    monkeypatch.setattr(tracker.games, "utcnow", lambda: now + timedelta(minutes=31))
    at, why = tracker._next_run({"legs": [leg("p04", "2026-11-26T01:00Z")]}, {})
    assert at == now + timedelta(minutes=61) and "30+ min" in why
    # 3h past kickoff and still not live: stop waiting on it, move on to the next game or hand it to the admin
    monkeypatch.setattr(tracker.games, "utcnow", lambda: now + timedelta(hours=3))
    at, why = tracker._next_run({"legs": [leg("p04", "2026-11-26T01:00Z")]}, {})
    assert at is None and "needs the admin" in why
    at, why = tracker._next_run({"legs": [leg("p04", "2026-11-26T01:00Z"), leg("p06", "2026-11-26T18:00Z")]}, {})
    assert at == datetime(2026, 11, 26, 18, 5, tzinfo=timezone.utc) and why == "waiting for kickoff"
    monkeypatch.setattr(tracker.games, "utcnow", lambda: now)
    bet = {"legs": [leg("p06", "2026-11-26T18:00Z")]}
    at, why = tracker._next_run(bet, {})
    assert at == datetime(2026, 11, 26, 18, 5, tzinfo=timezone.utc) and why == "waiting for kickoff"


def test_tracker_pace_judges_what_is_still_needed_against_time_left():
    from bozo.tracker import pace
    assert pace(0, 0.5, 0.05) == "EARLY"  # a minute in, nothing yet: too early to call
    assert pace(0, 0.5, 0.15) == "IN_DOUBT"  # anytime TD, 0 in the 1st: needs 1 in 85% of the game
    assert pace(0, 0.5, 0.9) == "OFF_PACE"
    assert pace(1, 1.5, 0.5) == "ON_PACE"  # 1 of 2 pass TDs at the half
    assert pace(0, 1.5, 0.5) == "OFF_PACE"
    assert pace(10, 47.5, 0.25) == "IN_DOUBT"  # 7-3 after one quarter on a 47.5 total
    assert pace(30, 47.5, 0.5) == "ON_PACE"
    assert pace(24, 47.5, 0.5, over=False) == "IN_DOUBT"  # under 47.5 at 24 at the half: coin flip
    assert pace(10, 47.5, 0.5, over=False) == "ON_PACE"
    assert pace(40, 47.5, 0.6, over=False) == "OFF_PACE"


def test_side_bets_reload_as_take_n_with_no_bozo(fake):
    bet = rules.create_bet("side", "2026-11-26", 10, title="ATD Parlay (take 2)")
    for pid in ("p1", "p2"):
        rules.upsert_leg(bet, pid, {"text": pid, "odds": 100}, "app")
    rules.lock(bet)
    bet["legs"][0]["result"] = "L"
    new = rules.reload(bet, None, 10, "2026-11-26", paid_by="p2")
    assert new["kind"] == "side" and new["title"] == "ATD Parlay (take 3)" and new["bozoId"] == "p2"
    assert "nextBozoId" not in bet and bet["repick"] == ["p1"] and [l["playerId"] for l in new["legs"]] == ["p2"]
    # the carried leg counts once (on the new bet); the re-picker's lost leg still counts on the old one
    assert [l["playerId"] for l in rules.counted_legs(bet)] == ["p1"]
    assert rules.take_next("Christmas Bets") == "Christmas Bets (take 2)"


def test_estimate_prices_alt_lines_off_the_main_one():
    from bozo.tracker import estimate_price
    s = {"league": "football/nfl", "marketSpread": 7.5, "favorite": "WSH", "marketSpreadOdds": {"WSH": -110, "ARI": -110},
         "marketTotal": 37.5, "marketOverOdds": -110, "marketUnderOdds": -110}
    assert estimate_price({"kind": "spread", "team": "WSH", "line": -7.5}, s) == -110  # main line: the market's own price
    assert -140 < estimate_price({"kind": "spread", "team": "WSH", "line": -7}, s) < -110  # half point better: pricier
    assert estimate_price({"kind": "spread", "team": "ARI", "line": 10.5}, s) < -110
    assert estimate_price({"kind": "game_total", "line": 35.5, "direction": "over"}, s) < -110
    assert estimate_price({"kind": "game_total", "line": 35.5, "direction": "under"}, s) > 100
    assert estimate_price({"kind": "player_stat", "line": 1.5}, s) is None
    assert estimate_price({"kind": "spread", "team": "X", "line": 1.5}, {**s, "league": "soccer/eng.1"}) is None


def test_editing_a_leg_drops_looked_up_odds(fake):
    bet = rules.create_bet("bozo", "2026-11-26", 10, bozo_id="p1")
    rules.upsert_leg(bet, "p2", {"text": "WSH -7"}, "app")
    leg = bet["legs"][0]
    leg.update(odds=-125, oddsSource="estimate", track={"found": True})
    leg = rules.upsert_leg(bet, "p2", {"text": "WSH -3"}, "app")
    assert leg.get("odds") is None and "track" not in leg and "oddsSource" not in leg
    leg.update(odds=-110, oddsSource="market")
    leg = rules.upsert_leg(bet, "p2", {"odds": -115}, "app")
    assert leg["odds"] == -115 and "oddsSource" not in leg
    assert rules.needs_market_odds(bet, {**leg, "oddsSource": "market"})


def test_side_stats_stay_separate_and_count_bets_played():
    def side(i, results, payer=None):
        return {"id": f"2026-01-0{i}-s1", "date": f"2026-01-0{i}", "kind": "side", "status": "CLOSED", "result": "L",
                "wager": 10, "bozoId": payer, "title": f"Side {i}",
                "legs": [{"playerId": p, "text": "x", "result": r} for p, r in results]}
    bozo = {"id": "2026-01-01-1", "date": "2026-01-01", "kind": "bozo", "status": "CLOSED", "result": "L",
            "legs": [{"playerId": "p3", "text": "y", "result": "L"}]}
    bets = [bozo, side(2, [("p1", "W"), ("p2", "L"), ("p3", "L")], "p1"), side(3, [("p1", "L"), ("p2", "W")])]
    s = stats.compute(bets, [{"id": p, "slot": i} for i, p in enumerate(("p1", "p2", "p3"), 1)], kind="side")
    by = {p["playerId"]: p for p in s["players"]}
    assert s["group"]["parlays"] == 2 and s["group"]["noPayer"] == 1
    assert by["p1"]["bets"] == 2 and by["p3"]["bets"] == 1 and by["p3"]["l"] == 1  # the bozo leg isn't counted
    assert s["group"]["closest"]["betId"] == "2026-01-03-s1" and s["group"]["closest"]["losers"] == 1


def test_windows_are_relative_to_the_bet_and_bozo_by_window_beats_random():
    def leg(pid, start, result):
        return {"playerId": pid, "text": pid, "result": result, "enrichment": {"start": start}}
    # nobody took the noon games: the 2:05 game is window 1, 3:05 is within the hour so it shares it, SNF is window 2
    legs = [leg("p1", "2026-11-01T20:05Z", "L"), leg("p2", "2026-11-01T21:05Z", "W"), leg("p3", "2026-11-02T01:20Z", "L")]
    assert stats.windows(legs) == {"p1": 1, "p2": 1, "p3": 2}
    bet = {"id": "2026-11-01-1", "date": "2026-11-01", "kind": "bozo", "status": "CLOSED", "result": "L",
           "record": "1-2", "nextBozoId": "p1", "nextBozoMethod": "voted", "legs": legs}
    g = stats.compute([bet], [{"id": p, "slot": i} for i, p in enumerate(("p1", "p2", "p3"), 1)])["group"]
    assert g["bozoByWindow"] == {"bets": 1, "rows": [{"key": 1, "losers": 1, "bozo": 1, "expected": 0.5},
                                                    {"key": 2, "losers": 1, "bozo": 0, "expected": 0.5}]}
    assert g["bozoByFirstLoss"]["rows"][0] == {"key": "First loss", "losers": 1, "bozo": 1, "expected": 0.5}
    assert g["records"] == {"3": {"1-2": 1}}


def test_bozo_drought_runs_match_the_drought_strip():
    def b(i, nb, players=("p1", "p2")):
        return {"id": f"2026-01-{i:02d}-1", "date": f"2026-01-{i:02d}", "kind": "bozo", "status": "CLOSED", "bozoId": "p1",
                "nextBozoId": nb, "legs": [{"playerId": p} for p in players]}
    bets = [b(1, "p2"), b(2, "p1"), b(3, "p1"), b(4, "p1"), b(5, "p2"), b(6, "p1", ("p1", "p2", "p3")), b(7, "p1")]
    runs = stats.bozo_drought_runs(bets)
    # p2: crowned on bet 1, bets 2-4 closed before bet 5 crowned them again; then 2 since
    # p3: joined on bet 6, never crowned, 2 bets so far
    assert [(r["playerId"], r["n"], r["from"], r["to"], r["active"]) for r in runs][:3] == [
        ("p2", 3, "2026-01-01", "2026-01-05", False), ("p2", 2, "2026-01-05", None, True), ("p3", 2, "2026-01-06", None, True)]
    assert rules.bozo_droughts(bets, "2026-01-07")["p2"]["betsSince"] == 2


def test_win_runs_skip_pushes_and_break_on_losses():
    def b(i, *results):
        return {"id": f"2026-01-{i:02d}-1", "date": f"2026-01-{i:02d}", "kind": "bozo", "status": "CLOSED",
                "legs": [{"playerId": f"p{n}", "result": r} for n, r in enumerate(results, 1) if r]}
    bets = [b(1, "W", "W"), b(2, "W", "L"), b(3, "P", "W"), b(4, "W", "W"), b(5, "L", "W")]
    runs = stats.win_runs(bets)
    assert [(r["playerId"], r["n"], r["from"], r["to"], r["active"]) for r in runs] == [
        ("p2", 3, "2026-01-03", "2026-01-05", True), ("p1", 3, "2026-01-01", "2026-01-04", False)]


def test_bozo_runs_count_turns_in_a_row_and_skip_same_bozo_reloads():
    def b(i, who, **kw):
        return {"id": f"2026-01-{i:02d}-1", "date": f"2026-01-{i:02d}", "kind": "bozo", "status": "CLOSED", "bozoId": who, **kw}
    bets = [b(1, "p1", nextBozoId="p1", nextBozoMethod="stays"), b(2, "p1", nextBozoId="p1", nextBozoMethod="kept", outcome="reload"),
            b(3, "p1", reloadOf="2026-01-02-1", nextBozoId="p1", nextBozoMethod="voted"), b(4, "p1", nextBozoId="p2"),
            b(5, "p2", nextBozoId="p3"), b(6, "p3", nextBozoId="p3"), {**b(7, "p3"), "status": "OPEN"}]
    runs = stats.bozo_runs(bets)
    assert [(r["playerId"], r["n"], r["stays"], r["active"]) for r in runs] == [("p1", 3, 1, False), ("p3", 2, 0, True)]


def test_slip_sgp_groups_across_games_or_that_multiply_out_are_dropped():
    from bozo import llm

    def slip(**kw):
        lines = [{"playerId": "a", "odds": -141, "printedOdds": -141, "game": "DET Lions @ ATL Falcons"},
                 {"playerId": "b", "odds": None, "printedOdds": 165, "game": "JAX Jaguars @ CHI Bears"},
                 {"playerId": "c", "odds": None, "printedOdds": 108, "game": "WAS Commanders @ TEN Titans"}]
        return {"legs": lines, "sgpGroups": [{"playerIds": ["b", "c"], "odds": 165}], **kw}
    # different games: never a same-game parlay
    out = llm.vet_sgp_groups(slip(totalOdds=None))
    assert out["sgpGroups"] == [] and [l["odds"] for l in out["legs"]] == [-141, 165, 108]
    # same game but the line prices multiply out to the ticket total: still no grouped price
    s = slip(totalOdds=odds.to_american(odds.parlay_decimal([-141, 165, 108])))
    for l in s["legs"]:
        l["game"] = "X @ Y"
    assert llm.vet_sgp_groups(s)["sgpGroups"] == []
    # a real SGP: same game, one shared price, no price on the other line
    real = {"legs": [{"playerId": "b", "odds": None, "printedOdds": 250, "game": "JAX Jaguars @ CHI Bears"},
                     {"playerId": "c", "odds": None, "printedOdds": None, "game": "CHI Bears @ JAX Jaguars"}],
            "sgpGroups": [{"playerIds": ["b", "c"], "odds": 250}], "totalOdds": 250}
    assert llm.vet_sgp_groups(real)["sgpGroups"] == [{"playerIds": ["b", "c"], "odds": 250}]


def test_slip_group_price_on_one_line_becomes_that_games_sgp():
    """2026-12-25 ticket: two 3-leg SGPs (+390, +265 = +1689). The reader put +265 on Casey's line and made up -106."""
    from bozo import llm
    gb, buf = "GB Packers @ CHI Bears", "BUF Bills @ DEN Broncos"
    res = {"totalOdds": 1689, "legs": [
        {"playerId": "devan", "odds": None, "printedOdds": None, "game": gb},
        {"playerId": "kurtz", "odds": None, "printedOdds": 390, "game": gb},
        {"playerId": "joe", "odds": None, "printedOdds": None, "game": gb},
        {"playerId": "casey", "odds": 265, "printedOdds": 265, "game": buf},
        {"playerId": "clayton", "odds": None, "printedOdds": None, "game": buf},
        {"playerId": "chester", "odds": None, "printedOdds": None, "game": buf}],
        "sgpGroups": [{"playerIds": ["devan", "kurtz", "joe"], "odds": 390}, {"playerIds": ["clayton", "chester"], "odds": -106}]}
    out = llm.vet_sgp_groups(res)
    assert sorted((tuple(g["playerIds"]), g["odds"]) for g in out["sgpGroups"]) == [
        (("casey", "clayton", "chester"), 265), (("devan", "kurtz", "joe"), 390)]
    assert all(l["odds"] is None for l in out["legs"])  # nobody's leg carries a group price
    assert out["oddsCheck"] == {"computed": 1689, "ticket": 1689, "ok": True}


def test_slip_odds_check_flags_a_ticket_that_does_not_multiply_out():
    from bozo import llm
    res = {"totalOdds": 1689, "legs": [{"playerId": "a", "odds": 390, "printedOdds": 390, "game": "A @ B"},
                                       {"playerId": "b", "odds": 150, "printedOdds": 150, "game": "C @ D"}], "sgpGroups": []}
    assert llm.vet_sgp_groups(res)["oddsCheck"]["ok"] is False


def test_an_alt_spread_tracks_the_next_game_not_next_weeks_with_a_closer_market(monkeypatch):
    from datetime import datetime, timezone

    from bozo import tracker
    teams = [{"abbr": "MIA", "home": False}, {"abbr": "DEN", "home": True}]
    games_ = {"today": {"start": "2026-12-06T21:05Z", "marketSpread": -9.5},  # main line DEN -9.5; the bet is an alt +15
              "next": {"start": "2026-12-13T18:00Z", "marketSpread": -14.5}}
    monkeypatch.setattr(tracker.games, "summary", lambda lg, i, cache=None: {"teams": teams, "favorite": "DEN", "players": [], **games_[i]})
    monkeypatch.setattr(tracker.games, "find_games", lambda *a, **k: [{"id": i, "league": "football/nfl", "teams": teams} for i in games_])
    spec = {"found": True, "league": "football/nfl", "eventId": "next", "kind": "spread", "team": "MIA", "line": 15}
    leg = {"text": "Dolphins +15", "odds": 118}
    assert tracker.choose_event(spec, leg, "2026-11-29", {})["eventId"] == "next"  # no time anchor: the market wins (old behaviour)
    locked = datetime(2026, 12, 6, 16, 0, tzinfo=timezone.utc)
    out = tracker.choose_event(spec, leg, "2026-11-29", {}, after=locked)
    assert out["eventId"] == "today" and out["chosenBy"] == "next game after the slip locked"


def test_milestone_lines_track_as_over_half_a_point_under():
    from bozo import tracker, views
    spec = {"found": True, "eventId": "1", "kind": "player_stat", "line": 90}
    assert tracker.normalize(dict(spec), "James Cook 90+ rush yds")["line"] == 89.5
    assert tracker.normalize({**spec, "kind": "team_stat", "line": 2}, "Bills 2+ TDs")["line"] == 1.5
    # odds and spreads aren't milestones
    assert tracker.normalize({**spec, "line": 94.5}, "James Cook O 94.5 rush yds +150")["line"] == 94.5
    leg = {"text": "James Cook 90+ rush yds", "parsed": {"market": "Over", "line": 89.5},
           "track": {"found": True, "kind": "player_stat", "line": 89.5, "direction": "over"}}
    assert views.tracks_as(leg) == "O 89.5"
    assert views.tracks_as({**leg, "text": "James Cook O 89.5 rush yds"}) is None  # already says it
    assert views.tracks_as({"text": "Bills -3.5", "parsed": {"market": "Spread", "line": -3.5}}) is None


def test_ballot_spells_out_the_result_and_rejects_invented_numbers(fake, monkeypatch):
    from bozo import commentary, llm
    bet = _bet_with([("p1", "DEN -3.5", 102), ("p2", "c", 100), ("p3", "d", 100)])
    for pid, r in (("p1", "L"), ("p2", "W"), ("p3", "L")):
        rules.upsert_leg(bet, pid, {"result": r}, "admin", admin=True)
    leg = next(l for l in bet["legs"] if l["playerId"] == "p1")
    leg.update(track={"found": True, "kind": "spread", "team": "DEN", "line": -3.5},
               live={"value": -1.5, "detail": "Final · NYJ 22 – DEN 24"}, enrichment={"margin": -2})
    assert commentary.result(leg) == "DEN won by 2. At -3.5 they needed to win by 4 or more."
    assert commentary._need(3.0) == "lose by 2 or less, or win" and commentary._need(-3.0).startswith("win by 3 or more")
    rules.settle(bet, 10)
    calls = []

    def fake_llm(system, prompt, schema, task=None, **kw):
        if task == "factcheck":  # a joke number is fine, a wrong margin isn't
            return {"ok": "1 job" in prompt, "problem": None if "1 job" in prompt else "Denver won by 2, not 0.5"}
        calls.append(prompt)
        if len(calls) == 1:
            t = {"headline": "Won by 0.5, still somehow a loss", "take": "The market laughed."}
        else:
            t = {"headline": "Won by 2, needed 4", "take": "Denver at +102. Close isn't a cover, they had 1 job."}
        return {"takes": [{"label": label, **t} for label in ("Bet A", "Bet B")]}
    monkeypatch.setattr(llm, "structured", fake_llm)
    monkeypatch.setattr(commentary.slack, "ops", lambda *a, **k: None)
    ballot = commentary.build(bet, {"p1": {"name": "Zed"}, "p2": {"name": "Yan"}, "p3": {"name": "Xi"}})
    den = next(b for b in ballot if b["playerId"] == "p1")
    assert "Result: DEN won by 2." in calls[0]
    assert len(calls) == 2 and "Denver won by 2, not 0.5" in calls[1] and "market" in calls[1]
    assert den["headline"] == "Won by 2, needed 4"
    # the other card's facts have no 2, 4 or 102, but the checker calls it a joke ("1 job") and lets it through
    assert next(b for b in ballot if b["playerId"] == "p3")["headline"] == "Won by 2, needed 4"


def test_tracker_first_half_is_tracked_not_unsupported():
    from bozo.tracker import normalize
    f = {"found": True, "eventId": "1", "league": "football/nfl"}
    s = normalize({**f, "kind": "player_stat", "line": 29.5}, "Tetairoa McMillan O 29.5 First Half Rec Yds - Yes")
    assert s["found"] and s["segment"] == "1H" and s["direction"] == "over"
    assert normalize({**f, "kind": "game_total", "line": 23.5}, "BUF / DEN 1H Under 23.5")["segment"] == "1H"
    assert normalize({**f, "kind": "spread", "team": "BUF", "line": -3.5}, "Bills 1st quarter -3.5")["segment"] == "1Q"
    assert "segment" not in normalize({**f, "kind": "moneyline", "team": "BUF", "segment": "1H"}, "Bills ML")  # text decides
    # player props by half only where there's play-by-play we trust
    assert normalize({**f, "league": "basketball/nba", "kind": "player_stat"}, "Jokic 1H O 14.5 pts")["found"] is False
    assert normalize({**f, "league": "hockey/nhl", "kind": "game_total"}, "Stars/Jets 1st half O 2.5")["found"] is False
    assert normalize({**f, "league": "baseball/mlb", "kind": "game_total"}, "Cubs/Brewers F5 O 4.5")["segment"] == "F5"
    assert normalize({**f, "kind": "game_total"}, "Bills halftime/fulltime")["found"] is False


def _half(state, period, clock, lines, detail="", league="football/nfl"):
    return {"league": league, "id": "1", "state": state, "period": period, "clock": clock, "detail": detail,
            "teams": [{"abbr": a, "score": sum(v)} for a, v in lines.items()], "players": {"Tetairoa McMillan": {"_team": "CAR"}},
            "linescores": lines, "scoringPlays": [(1, "CAR", "TD"), (3, "CAR", "TD"), (2, "CIN", "FG")]}


def test_tracker_grades_first_half_from_linescores():
    from bozo import games
    from bozo.tracker import evaluate
    final = _half("post", 4, "0:00", {"CAR": [14, 17, 7, 7], "CIN": [7, 6, 0, 7]})
    h = games.segment(final, "1H")
    assert [t["score"] for t in h["teams"]] == [31, 13]
    assert evaluate({"kind": "spread", "team": "CIN", "line": 10.5}, h)["result"] == "L"
    assert evaluate({"kind": "game_total", "line": 43.5, "direction": "over"}, h)["result"] == "W"
    assert evaluate({"kind": "team_stat", "team": "CAR", "stat": "TD", "line": 1.5, "direction": "over"}, h)["result"] == "L"
    assert evaluate({"kind": "game_total", "line": 12.5, "direction": "under"}, games.segment(final, "1Q"))["result"] == "L"
    # settles at halftime; mid-second-quarter it's live with half the half to go
    assert games.segment(_half("in", 2, "0:00", {"CAR": [14, 3], "CIN": [7, 0]}, "Halftime"), "1H")["state"] == "post"
    mid = games.segment(_half("in", 2, "7:30", {"CAR": [14, 3], "CIN": [7, 0]}), "1H")
    assert mid["state"] == "in" and mid["elapsed"] == 0.75
    assert games.segment(_half("in", 3, "14:00", {"CAR": [14, 3, 0], "CIN": [7, 0, 0]}), "1H")["state"] == "post"
    # college basketball halves are one period; soccer's first half ends at the break
    assert games.segment(_half("in", 2, "19:00", {"A": [30, 2], "B": [25, 0]}, league="basketball/mens-college-basketball"), "1H")["state"] == "post"
    assert games.segment(_half("in", 1, "45:00", {"A": [1], "B": [0]}, "Halftime", league="soccer/eng.1"), "1H")["state"] == "post"
    assert games.segment(final, "1P") is None


def test_play_stats_reads_text_not_espn_yardage(monkeypatch):
    from bozo import games
    from bozo.tracker import evaluate

    def play(period, kind, text, **roles):
        return {"period": {"number": period}, "type": {"text": kind}, "text": text, "statYardage": 999,
                "participants": [{"type": r, "athlete": {"$ref": f"http://x/athletes/{i}?lang=en"}} for r, i in roles.items()]}
    items = [
        play(1, "Passing Touchdown", "B.Young pass deep left to T.McMillan for 56 yards, TOUCHDOWN. TWO-POINT CONVERSION ATTEMPT. B.Young pass to X is intercepted.", passer="1", receiver="2"),
        play(1, "Pass Reception", "B.Young pass deep left to T.McMillan to CIN 43 for 19 yards (J.Newton). PENALTY on CIN-D.Lawrence, Roughing the Passer, 15 yards.", passer="1", receiver="2"),
        play(2, "Penalty", "B.Young pass short to T.McMillan for 30 yards. PENALTY on CAR-X, Holding, 10 yards - No Play.", passer="1", receiver="2"),
        play(2, "Pass Incompletion", "B.Young pass to T.McMillan for 12 yards. Cincinnati challenged, and the play was REVERSED. B.Young pass incomplete to T.McMillan.", passer="1", receiver="2"),
        play(2, "Fumble Recovery (Opponent)", "B.Young pass short to T.McMillan to CAR 40 for 4 yards. FUMBLES, RECOVERED by CIN-X. X for 30 yards, TOUCHDOWN.", passer="1", receiver="2"),
        play(2, "Fumble Recovery (Own)", "B.Young FUMBLES (Aborted) at CAR 30, and recovers at CAR 30.", rusher="1"),
        play(2, "Fumble Recovery (Own)", "C.Hubbard to CAR 30 for -5 yards. FUMBLES, and recovers at CAR 30. C.Hubbard to CAR 49 for 19 yards.", rusher="3"),
        play(3, "Pass Reception", "B.Young pass short to T.McMillan for 44 yards.", passer="1", receiver="2"),
    ]
    monkeypatch.setattr(games, "_get", lambda url, ttl_key=None: {"items": items})
    players = {"Bryce Young": {"_team": "CAR", "_id": "1"}, "Tetairoa McMillan": {"_team": "CAR", "_id": "2"},
               "Chuba Hubbard": {"_team": "CAR", "_id": "3"}}
    pp = games.play_stats("football/nfl", "1", players)
    s = {"league": "football/nfl", "id": "1", "state": "post", "period": 4, "clock": "0:00", "detail": "Final",
         "teams": [{"abbr": "CAR", "score": 0}, {"abbr": "CIN", "score": 0}], "players": players, "linescores": {}}
    h = games.segment(s, "1H", pp)
    mc = h["players"]["Tetairoa McMillan"]
    assert (mc["receiving.YDS"], mc["receiving.REC"], mc["receiving.TD"]) == (56 + 19 + 4, 3, 1)
    assert h["players"]["Bryce Young"]["passing.YDS"] == 79 and h["players"]["Bryce Young"]["rushing.CAR"] == 1
    assert (h["players"]["Chuba Hubbard"]["rushing.YDS"], h["players"]["Chuba Hubbard"]["rushing.CAR"]) == (14, 1)
    leg = {"kind": "player_stat", "player": "Tetairoa McMillan", "stats": ["receiving.YDS"], "line": 29.5, "direction": "over", "segment": "1H"}
    assert evaluate(leg, h)["result"] == "W"
    # in the box score but no first-half catches = 0, not "didn't play"
    assert games.segment(s, "1H", {})["players"]["Tetairoa McMillan"] == {"_team": "CAR"}


def test_a_bet_never_tracks_a_game_that_started_before_it(monkeypatch):
    from datetime import datetime, timezone

    from bozo import tracker
    teams = [{"abbr": "CIN", "home": False}, {"abbr": "CAR", "home": True}]
    pit = [{"abbr": "CAR", "home": False}, {"abbr": "PIT", "home": True}]
    games_ = {"cin": {"start": "2026-12-20T18:00Z", "teams": teams}, "pit": {"start": "2026-12-27T18:00Z", "teams": pit}}
    box = {"Tetairoa McMillan": {"_team": "CAR"}}
    monkeypatch.setattr(tracker.games, "summary", lambda lg, i, cache=None: {"players": box, **games_[i]})
    found = list(games_)
    monkeypatch.setattr(tracker.games, "find_games", lambda *a, **k: [{"id": i, "league": "football/nfl", "teams": games_[i]["teams"]} for i in found])
    spec = {"found": True, "league": "football/nfl", "eventId": "cin", "kind": "player_stat", "player": "Tetairoa McMillan"}
    leg = {"text": "Tetairoa McMillan O 29.5 First Half Rec Yds"}
    entered = datetime(2026, 12, 23, 3, 0, tzinfo=timezone.utc)
    assert tracker.choose_event(spec, leg, "2026-12-22", {}, after=entered)["eventId"] == "pit"
    # the agent picked last week's game and it's the only one in range: say so, don't grade a finished game
    found = ["cin"]
    out = tracker.choose_event(spec, leg, "2026-12-22", {}, after=entered)
    assert out["found"] is False and "no upcoming game" in out["reason"]
