"""Game rules: legs, slip lock, settle, reload, voting.

Bet lifecycle (bozo bets):
  OPEN     collecting legs
  LOCKED   slip uploaded; legs frozen, live tracking runs; date becomes the lock date
  VOTING   2+ losers; everyone with a leg votes for a loser
  CLOSED   nextBozoId decided (hit -> same bozo again, 1 loser -> auto, reload -> reloader, else vote);
           the next OPEN bet is created right away with that bozo and the carried-over wager

Side bets skip VOTING: OPEN -> LOCKED -> CLOSED.
No-vote bozo bets (bet["noVote"], an admin checkbox) count for stats like any bozo bet, but a miss never
goes to a vote or crowns the loser: the current bozo keeps the job (nextBozoMethod "kept").
"""
import re
from collections import Counter
from datetime import date

from . import db, odds
from .util import ApiError, now_iso, today_ct

RESULTS = {"W", "L", "P"}


def counted_legs(bet):
    """Legs that count toward this bet (legs carried into a reload count on the reload instead)."""
    return [l for l in bet.get("legs", []) if not l.get("carriedOver")]


def parlay_decimal(bet, legs):
    """Decimal odds for these legs. A same-game parlay inside the bet (bet["sgpGroups"]: [{"playerIds", "odds"}])
    is priced at its combined slip price, not the product of its legs. If one of its legs is missing
    (pushed), the rest fall back to their own odds."""
    ids = {l["playerId"] for l in legs}
    prices, grouped = [], set()
    for g in bet.get("sgpGroups") or []:
        members = set(g.get("playerIds") or [])
        if members and members <= ids and g.get("odds") is not None:
            prices.append(g["odds"])
            grouped |= members
    prices += [l.get("odds") for l in legs if l["playerId"] not in grouped]
    return odds.parlay_decimal(prices)


def slip_payout(bet, legs):
    """What the casino pays on a hit. The slip's to-win is the truth (it includes boosts the leg odds can't see);
    a pushed leg shrinks it by that leg's share. Leg math only when there's no slip number."""
    kept = parlay_decimal(bet, [l for l in legs if l.get("result") != "P"])
    full = parlay_decimal(bet, legs)
    wager, slip = bet.get("wager"), bet.get("toWin")
    leg_math = wager * odds.to_decimal(odds.to_american(full)) if wager and full else None  # what lock() would fill in
    if slip and not (leg_math and abs(slip - leg_math) < 0.02):  # a real slip number (boosts etc.)
        return round(slip * kept / full, 2) if kept and full and kept != full else slip
    return round(wager * kept, 2) if kept and wager else slip


def computed_odds(bet):
    """Parlay odds from leg odds, with pushes dropped (standard book behaviour)."""
    legs = [l for l in counted_legs(bet) if l.get("result") != "P"]
    if not legs:
        return None
    d = parlay_decimal(bet, legs)
    return odds.to_american(d) if d else None


def current_bozo_id(bets):
    for b in reversed(bets):
        if b.get("kind") == "bozo" and b.get("status") == "CLOSED" and b.get("nextBozoId"):
            return b["nextBozoId"]
    return None


def bozo_droughts(bets, today):
    """{playerId: {lastDate, betsSince, daysSince}} - how long since each player last became the bozo.
    betsSince counts closed bozo bets after the one that crowned them (reload bets included)."""
    closed = [b for b in bets if b.get("kind") == "bozo" and b.get("status") == "CLOSED"]
    out = {}
    for i, b in enumerate(closed):
        if b.get("nextBozoId"):
            out[b["nextBozoId"]] = {"lastDate": b["date"], "betsSince": len(closed) - i - 1,
                                    "daysSince": (date.fromisoformat(today) - date.fromisoformat(b["date"])).days,
                                    "how": b.get("nextBozoMethod")}
    return out


def current_bet(bets):
    """Latest bozo bet that isn't closed (there should only ever be one)."""
    open_ = [b for b in bets if b.get("kind") == "bozo" and b.get("status") != "CLOSED"]
    return open_[-1] if open_ else None


def _require(bet, *statuses):
    if bet["status"] not in statuses:
        raise ApiError(409, f"Bet is {bet['status']}; needs to be {' or '.join(statuses)}")


def _touch(bet):
    bet["updatedAt"] = now_iso()


def _save_meta(bet):
    db.put_bet({k: v for k, v in bet.items() if k not in ("legs", "votes")})


def create_bet(kind, date, wager, bozo_id=None, title=None, betting_floor=None, seq=None, existing=None):
    if kind not in ("bozo", "side"):
        raise ApiError(400, "kind must be bozo or side")
    existing = existing if existing is not None else db.list_bets()
    if kind == "bozo" and current_bet(existing):
        raise ApiError(409, "There's already an active bozo bet. Close it first, bozo.")
    if seq is None:
        # dates move at lock, so pick the first id that's actually free
        ids = {b["id"] for b in existing}
        seq = len([b for b in existing if b["date"] == date]) + 1
        while f"{date}-{seq}" in ids:
            seq += 1
    bet = {
        "id": f"{date}-{seq}",
        "date": date,
        "seq": seq,
        "kind": kind,
        "title": title,
        "status": "OPEN",
        "wager": wager,
        "bettingFloor": betting_floor,
        "bozoId": bozo_id if bozo_id is not None else (current_bozo_id(existing) if kind == "bozo" else None),
        "createdAt": now_iso(),
    }
    _touch(bet)
    _save_meta(bet)
    bet["legs"], bet["votes"] = [], []
    return bet


PLUS = re.compile(r"(?<![\w.+-])(\d+)\s*\+(?!\d)")


def plus_to_over(text):
    """'Josh Allen 1+ INTs' -> 'Josh Allen O 0.5 INTs'. N+ means at least N, i.e. over N-0.5 (O N would push on exactly N)."""
    return PLUS.sub(lambda m: f"O {int(m.group(1)) - 0.5:g}", text or "")


def _fix_plus(fields):
    """Apply plus_to_over to a leg's text, and make its parsed line agree."""
    m = PLUS.search(fields.get("text") or "")
    if not m:
        return fields
    fields = {**fields, "text": plus_to_over(fields["text"])}
    if isinstance(fields.get("parsed"), dict):
        fields["parsed"] = {**fields["parsed"], "line": int(m.group(1)) - 0.5, "market": "Over"}
    return fields


def upsert_leg(bet, player_id, fields, source, admin=False):
    fields = _fix_plus(fields)
    if not admin:  # admins can correct anything, any time
        _require(bet, "OPEN")
    leg = next((l for l in bet["legs"] if l["playerId"] == player_id), None) or {"playerId": player_id}
    if "text" in fields and fields["text"] != leg.get("text"):
        # a different bet: the old game match and any looked-up odds were for the old words
        for k in ("track", "oddsCheck", "check"):
            leg.pop(k, None)
        if leg.pop("oddsSource", None) in ("market", "estimate") and "odds" not in fields:
            leg.pop("odds", None)
    elif "odds" in fields and fields["odds"] != leg.get("odds"):
        leg.pop("oddsSource", None)  # someone typed real odds over the looked-up ones
    allowed = {"text", "odds", "sgp", "parsed", "result", "live", "notes", "enrichment"} if admin else {"text", "odds", "sgp", "parsed"}
    for k, v in fields.items():
        if k in allowed:
            leg[k] = v
    if "result" in leg and leg["result"] not in RESULTS and leg["result"] is not None:
        raise ApiError(400, "result must be W, L, P or null")
    if not leg.get("text"):
        raise ApiError(400, "A leg needs words. Even bozos can type.")
    leg["source"] = leg.get("source") or source
    leg["updatedAt"] = now_iso()
    leg.setdefault("submittedAt", leg["updatedAt"])
    db.put_leg(bet, leg)
    bet["legs"] = [l for l in bet["legs"] if l["playerId"] != player_id] + [leg]
    return leg


def apply_slip_text(bet, player_id, text, parsed=None):
    """The casino took a different bet than was submitted (the line moved, the book didn't have it): the slip
    is the bet. Keeps what was submitted in submittedText. Returns the old text, or None when nothing changed."""
    leg = next((l for l in bet["legs"] if l["playerId"] == player_id), None)
    text = (text or "").strip()
    if not leg or not text or text == leg.get("text"):
        return None
    before = leg["text"]
    leg.setdefault("submittedText", before)
    upsert_leg(bet, player_id, {"text": text, **({"parsed": parsed} if parsed else {})}, "slip", admin=True)
    return before


def needs_market_odds(bet, leg):
    """The slip didn't price this leg on its own: it's inside a same-game group, has no odds, or its odds were
    looked up before lock (the market moves)."""
    grouped = any(leg["playerId"] in (g.get("playerIds") or []) for g in bet.get("sgpGroups") or [])
    return leg.get("oddsSource") != "slip" and (grouped or leg.get("odds") is None or leg.get("oddsSource") in ("market", "estimate"))


def floor_warning(bet, american):
    floor = bet.get("bettingFloor")
    if floor is None or american is None:
        return None
    # "Floor" = shortest odds allowed: -115 floor means -200 is too chalky; +odds always pass a minus floor.
    if odds.to_decimal(american) < odds.to_decimal(floor):
        return f"Below the betting floor of {floor:+d}. The bozo will judge you."
    return None


def lock(bet, slip_key=None, total_odds=None, leg_odds=None, sgp_groups=None):
    _require(bet, "OPEN", "LOCKED")
    if sgp_groups is not None:  # the slip's same-game prices (boosts included) beat the product of leg odds
        bet["sgpGroups"] = [g for g in sgp_groups if len(g.get("playerIds") or []) >= 2 and g.get("odds") is not None]
    if leg_odds:
        for leg in bet["legs"]:
            if leg["playerId"] in leg_odds and leg_odds[leg["playerId"]] is not None:
                leg["odds"], leg["oddsSource"] = leg_odds[leg["playerId"]], "slip"
                db.put_leg(bet, leg)
    if slip_key:
        bet["slipKey"] = slip_key
    bet["totalOdds"] = total_odds or computed_odds(bet)
    if bet.get("wager") and bet.get("totalOdds"):
        bet["toWin"] = round(bet["wager"] * odds.to_decimal(bet["totalOdds"]), 2)
    if bet["status"] == "OPEN":
        bet["date"] = today_ct()  # the bet's date is when betting closed, closest to the games on it
    bet["status"] = "LOCKED"
    bet["lockedAt"] = now_iso()
    _touch(bet)
    _save_meta(bet)
    return bet


def settle(bet, next_wager, payout=None):
    """All results in -> decide what happens. Returns the outcome string."""
    _require(bet, "LOCKED")
    legs = counted_legs(bet)
    if any(l.get("result") not in RESULTS for l in legs):
        raise ApiError(409, "Every leg needs a W/L/P before settling")
    losers = [l["playerId"] for l in legs if l["result"] == "L"]
    bet["settledAt"] = now_iso()
    bet["nextWager"] = next_wager
    bet["record"] = f"{sum(l['result'] == 'W' for l in legs)}-{len(losers)}-{sum(l['result'] == 'P' for l in legs)}"

    if not losers:
        bet["result"] = "W"
        bet["payout"] = payout if payout is not None else slip_payout(bet, legs)
        # side bets don't fund a next bet, so the whole payout is split
        bet["perPerson"] = round(odds.split_winnings(bet["payout"], 0 if bet["kind"] == "side" else next_wager, len(legs)), 2)
    else:
        bet["result"] = "L"

    if bet["kind"] == "side":
        bet["outcome"] = "hit" if not losers else "miss"
        bet["status"] = "CLOSED"
    elif not losers:
        bet.update(outcome="hit", nextBozoId=bet.get("bozoId"), nextBozoMethod="stays", status="CLOSED")
    elif bet.get("noVote"):
        bet.update(outcome="kept", nextBozoId=bet.get("bozoId"), nextBozoMethod="kept", status="CLOSED")
    elif len(losers) == 1:
        bet.update(outcome="single", nextBozoId=losers[0], nextBozoMethod="auto", status="CLOSED")
    else:
        bet.update(outcome="vote", candidates=losers, status="VOTING", voteOpenedAt=now_iso())
    _touch(bet)
    _save_meta(bet)
    open_next(bet)
    return bet["outcome"]


def skip_vote(bet):
    """The admin ticked no-vote after the vote already opened: call it off, the bozo keeps the job."""
    _require(bet, "VOTING")
    bet.update(outcome="kept", nextBozoId=bet.get("bozoId"), nextBozoMethod="kept", status="CLOSED", voteClosedAt=now_iso())
    bet.pop("tie", None)
    _touch(bet)
    _save_meta(bet)
    open_next(bet)
    return bet


def open_next(bet):
    """A bozo bet just closed -> open the books for the next one so legs can roll in without the admin."""
    if bet["kind"] != "bozo" or bet["status"] != "CLOSED" or bet.get("nextBetId"):
        return None
    existing = db.list_bets()
    if current_bet(existing):
        return None
    new = create_bet("bozo", today_ct(), bet.get("nextWager") or bet.get("wager"), bozo_id=bet.get("nextBozoId"), existing=existing)
    bet["nextBetId"] = new["id"]
    _save_meta(bet)
    return new


def rolls_over(leg):
    """A leg rolls into a reload only if its game hasn't started: a decided or live leg can't be re-bet at its odds."""
    return not leg.get("result") and (leg.get("live") or {}).get("state", "pre") == "pre"


def take_next(title):
    """'ATD Parlay' -> 'ATD Parlay (take 2)' -> 'ATD Parlay (take 3)'."""
    m = re.match(r"^(.*) \(take (\d+)\)$", title or "")
    return f"{m[1]} (take {int(m[2]) + 1})" if m else f"{title or 'Side bet'} (take 2)"


def reload(bet, player_id, wager, date, paid_by=None):
    """An early leg lost -> fire a new parlay instead of riding the rest. Legs whose games haven't started carry over
    (and can be edited); everyone whose leg already lost, won or is live picks a new one.
    Normal bet: player_id took the L and self-proclaims bozo. No-vote bet: there's no vote to skip, so the bozo stays.
    Side bet: no bozo at all; the new one is "<title> (take N)", paid for by paid_by (stored as its bozoId, like any side bet).
    Carried legs only count on the new bet; a re-picker's old and new legs both count."""
    _require(bet, "LOCKED")
    legs = counted_legs(bet)
    side = bet["kind"] == "side"
    if side:
        player_id, bozo, how = None, None, None
    elif bet.get("noVote"):
        player_id, bozo, how = None, bet.get("bozoId"), "kept"
    else:
        mine = next((l for l in legs if l["playerId"] == player_id), None)
        if not mine:
            raise ApiError(400, "That player has no leg on this bet")
        if mine.get("result") == "W":
            raise ApiError(400, "That leg already won")
        mine["result"] = "L"
        db.put_leg(bet, mine)
        bozo, how = player_id, "reload"
    carry = [l for l in legs if l["playerId"] != player_id and rolls_over(l)]
    if not carry:
        raise ApiError(400, "Every game has started: nothing left to roll over")
    for leg in carry:
        leg["carriedOver"] = True
        db.put_leg(bet, leg)
    done = [l for l in counted_legs(bet) if l.get("result")]
    rec = {r: sum(l["result"] == r for l in done) for r in "WLP"}
    bet.update(status="CLOSED", result="L", outcome="reload", settledAt=now_iso(), record=f"{rec['W']}-{rec['L']}-{rec['P']}",
               repick=[l["playerId"] for l in legs if l not in carry])
    if not side:
        bet.update(nextBozoId=bozo, nextBozoMethod=how, reloadPlayerId=player_id)
    _touch(bet)
    _save_meta(bet)  # must be CLOSED before the new bet is created

    new = create_bet("side", date, wager, bozo_id=paid_by, title=take_next(bet.get("title"))) if side else create_bet("bozo", date, wager, bozo_id=bozo)
    new["reloadOf"] = bet["id"]
    if bet.get("noVote"):
        new["noVote"] = True  # same week, same deal
    bet["reloadedInto"] = new["id"]
    _save_meta(bet)
    _save_meta(new)
    for leg in carry:
        carried = {k: leg[k] for k in ("playerId", "text", "odds", "parsed") if k in leg}
        carried["source"] = "carried"
        upsert_leg(new, leg["playerId"], carried, "carried", admin=True)
    return new


def voters(bet):
    return [l["playerId"] for l in counted_legs(bet)]


def tally(bet):
    return Counter(v["candidateId"] for v in bet.get("votes", []))


def votes_revealed(bet):
    return bet["status"] == "CLOSED" or set(voters(bet)) <= {v["voterId"] for v in bet.get("votes", [])}


def cast_vote(bet, voter_id, candidate_id):
    _require(bet, "VOTING")
    if voter_id not in voters(bet):
        raise ApiError(403, "No leg, no vote")
    if candidate_id not in bet.get("candidates", []):
        raise ApiError(400, "You can only vote for someone whose leg lost")
    if any(v["voterId"] == voter_id for v in bet["votes"]):
        raise ApiError(409, "Already voted. No take-backs.")
    vote = {"voterId": voter_id, "candidateId": candidate_id, "at": now_iso()}
    db.put_vote(bet, vote)
    bet["votes"].append(vote)
    if votes_revealed(bet):
        return close_vote(bet, None, auto=True)
    return bet


def close_vote(bet, choice, auto=False):
    """Everyone voted (auto) or admin closes early. Ties stay open unless admin picks."""
    _require(bet, "VOTING")
    counts = tally(bet)
    top = max(counts.values()) if counts else 0
    leaders = [c for c, n in counts.items() if n == top]
    if choice:
        if choice not in bet["candidates"]:
            raise ApiError(400, "Choice must be a candidate")
        winner = choice
    elif len(leaders) == 1:
        winner = leaders[0]
    else:
        bet["tie"] = leaders or bet["candidates"]
        _touch(bet)
        _save_meta(bet)
        if auto:
            return bet
        raise ApiError(409, "It's a tie - admin has to pick the bozo")
    bet.update(nextBozoId=winner, nextBozoMethod="voted", status="CLOSED", voteClosedAt=now_iso(),
               tally=dict(counts))
    bet.pop("tie", None)
    _touch(bet)
    _save_meta(bet)
    open_next(bet)
    return bet
