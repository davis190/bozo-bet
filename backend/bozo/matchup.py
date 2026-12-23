"""Pregame matchup data and betting math for the analyst. All code, no LLM.

Everything starts from the market. A game's model margin/total (ESPN's win projection + points for/against form)
only *tilts* the market's no-vig probability by MODEL_WEIGHT, so edges stay modest and the books stay the anchor.
Each candidate carries a `lever`: enough to price the same bet at any other line, which is how buy points
("I'd take KC down to -2.5") and the confirm step ("225.5 -115?") work.

Sources (free, no key): ESPN site API summary (DraftKings line via pickcenter, injuries, ESPN predictor, team
season stats, leaders), team schedules (points for/against), athlete game logs (props)."""
import logging
import math
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from . import games, odds
from .tracker import SPREAD_SD, _name_score

log = logging.getLogger()
N = statistics.NormalDist()
phi, inv_phi = N.cdf, N.inv_cdf

MODEL_WEIGHT = 0.35   # how far the model may pull the market's side toward its own number
TOTAL_WEIGHT = 0.2    # totals tilt less: points form knows nothing about weather or pace
MIN_EDGE = 0.03       # buy point = where our probability beats the price's breakeven by this much
BREAKEVEN = odds.implied_prob(-110)
WEB = "https://site.web.api.espn.com/apis/common/v3/sports"

# (margin sd, total sd) for leagues the tracker doesn't already know
SDS = {**SPREAD_SD, "basketball/wnba": (11.0, 15.0), "hockey/nhl": (2.4, 2.3), "baseball/mlb": (4.3, 4.5)}
HOME_EDGE = {"football/nfl": 1.5, "football/college-football": 2.5, "basketball/nba": 2.0, "basketball/wnba": 2.0,
             "basketball/mens-college-basketball": 3.0, "hockey/nhl": 0.15, "baseball/mlb": 0.15}
# NFL league-average yards allowed per game, for scaling yardage props by the opponent
NFL_AVG_ALLOWED = {"passingYardsPerGameAllowed": 215.0, "rushingYardsPerGameAllowed": 115.0}

# prop key -> (label, ESPN game-log names summed, opponent stat that scales it (NFL))
PROPS = {
    "pass_yds": ("passing yards", ["passingYards"], "passingYardsPerGameAllowed"),
    "pass_tds": ("passing TDs", ["passingTouchdowns"], None),
    "completions": ("completions", ["completions"], None),
    "pass_att": ("pass attempts", ["passingAttempts"], None),
    "ints": ("interceptions", ["interceptions"], None),
    "rush_yds": ("rushing yards", ["rushingYards"], "rushingYardsPerGameAllowed"),
    "rush_att": ("rush attempts", ["rushingAttempts"], None),
    "rec_yds": ("receiving yards", ["receivingYards"], "passingYardsPerGameAllowed"),
    "receptions": ("receptions", ["receptions"], None),
    "rush_rec_yds": ("rush + rec yards", ["rushingYards", "receivingYards"], None),
    "points": ("points", ["points"], None),
    "rebounds": ("rebounds", ["totalRebounds"], None),
    "assists": ("assists", ["assists"], None),
    "threes": ("threes made", ["threePointFieldGoalsMade-threePointFieldGoalsAttempted"], None),
    "pra": ("pts + reb + ast", ["points", "totalRebounds", "assists"], None),
    "steals": ("steals", ["steals"], None),
    "blocks": ("blocks", ["blocks"], None),
    "shots": ("shots on goal", ["shotsTotal"], None),
    "goals": ("goals", ["goals"], None),
    "strikeouts": ("strikeouts", ["strikeouts"], None),
    "hits": ("hits", ["hits"], None),
    "home_runs": ("home runs", ["homeRuns"], None),
    "rbis": ("RBIs", ["RBIs"], None),
}
# low-count stats are Poisson, not normal (anytime TD-style lines live here)
POISSON = {"pass_tds", "ints", "goals", "home_runs", "rbis", "steals", "blocks", "threes"}


def _fresh(key, minutes):
    """games._get caches forever in a warm Lambda; bucket the key by time so lines and injuries stay current."""
    return f"{key}@{int(time.time() // (minutes * 60))}"


# ---------------------------------------------------------------- small math
def novig(a, b):
    """Two American prices for the two sides -> their no-vig probabilities (None if either is missing)."""
    pa, pb = odds.implied_prob(a), odds.implied_prob(b)
    if not pa or not pb:
        return None, None
    return pa / (pa + pb), pb / (pa + pb)


def american(p):
    p = min(max(p, 0.01), 0.99)
    return int(round(-100 * p / (1 - p))) if p >= 0.5 else int(round(100 * (1 - p) / p))


def prob_at(lever, line=None):
    """P(bet wins) for this candidate at `line` (its own line when None)."""
    if lever.get("lam") is not None:  # Poisson count: over L wins when X >= floor(L)+1
        k = math.floor(lever["line0"] if line is None else line) + 1
        p_over = 1 - sum(math.exp(-lever["lam"]) * lever["lam"] ** i / math.factorial(i) for i in range(max(k, 0)))
        return p_over if lever["dir"] < 0 else 1 - p_over
    if lever.get("sd") is None or line is None:
        return phi(lever["z0"])
    return phi(lever["z0"] + lever["dir"] * (float(line) - lever["line0"]) / lever["sd"])


def target(price=-110):
    return (odds.implied_prob(price) or BREAKEVEN) + MIN_EDGE


def buy_point(lever, price=-110):
    """The worst line still worth betting at `price`. dir=+1 bets (dog/fav spread, unders) want a higher line;
    dir=-1 (overs) want a lower one. Rounded to the half point on the safe side."""
    t = target(price)
    if lever.get("lam") is not None:
        lines = [k + 0.5 for k in range(0, 60)]
        ok = [l for l in lines if prob_at(lever, l) >= t]
        if not ok:
            return None
        return max(ok) if lever["dir"] < 0 else min(ok)
    if lever.get("sd") is None:
        return None
    raw = lever["line0"] + lever["dir"] * (inv_phi(t) - lever["z0"]) * lever["sd"]
    return math.ceil(raw * 2) / 2 if lever["dir"] > 0 else math.floor(raw * 2) / 2


def verdict(p, price):
    """Our probability vs a price -> (edge, ev per $1, call)."""
    implied = odds.implied_prob(price)
    edge = p - implied
    ev = p * odds.to_decimal(price) - 1
    call = "yes" if edge >= MIN_EDGE else "lean" if edge >= 0.01 else "pass"
    return round(edge, 4), round(ev, 4), call


def fmt_line(x):
    if x is None:
        return "?"
    s = f"{x:+.1f}".replace(".0", "")
    return "PK" if x == 0 else s


# ---------------------------------------------------------------- data
def _f(v):
    try:
        return float(str(v).replace(",", "").split("-")[0]) if v not in (None, "", "--") else None
    except ValueError:
        return None


def team_form(league, team_id):
    """Completed games this season -> points for/against per game, season and last 5."""
    try:
        data = games._get(f"{games.BASE}/{league}/teams/{team_id}/schedule", ttl_key=_fresh(f"sched:{league}:{team_id}", 60))
    except Exception:
        log.exception("schedule failed %s %s", league, team_id)
        return None
    rows = []
    for e in data.get("events") or []:
        c = (e.get("competitions") or [{}])[0]
        if not ((c.get("status") or {}).get("type") or {}).get("completed"):
            continue
        me = next((x for x in c.get("competitors", []) if str(x["team"].get("id")) == str(team_id)), None)
        opp = next((x for x in c.get("competitors", []) if str(x["team"].get("id")) != str(team_id)), None)
        if not me or not opp:
            continue
        score = lambda x: _f(x.get("score", {}).get("value") if isinstance(x.get("score"), dict) else x.get("score"))
        pf, pa = score(me), score(opp)
        if pf is None or pa is None:
            continue
        rows.append({"id": str(e.get("id")), "date": e.get("date"), "pf": pf, "pa": pa, "opp": opp["team"].get("abbreviation"), "home": me.get("homeAway") == "home"})
    if not rows:
        return None
    rows.sort(key=lambda r: r["date"] or "")
    last = rows[-5:]
    mean = lambda xs: sum(xs) / len(xs)
    w = sum(1 for r in rows if r["pf"] > r["pa"])
    return {"gp": len(rows), "record": f"{w}-{len(rows) - w}", "pf": round(mean([r["pf"] for r in rows]), 2),
            "pa": round(mean([r["pa"] for r in rows]), 2), "pf5": round(mean([r["pf"] for r in last]), 2),
            "pa5": round(mean([r["pa"] for r in last]), 2),
            "last5": [f"{'W' if r['pf'] > r['pa'] else 'L'} {int(r['pf'])}-{int(r['pa'])} {'vs' if r['home'] else '@'} {r['opp']}" for r in last],
            "recent": [{"id": r["id"], "opp": r["opp"], "pf": r["pf"], "pa": r["pa"]} for r in reversed(rows[-QB_LOOKBACK:])]}


QB_LOOKBACK = 3  # completed games we open box scores for to see who actually started at QB
QB_LEAGUES = ("football/nfl", "football/college-football")


def _starter(league, event_id, abbr):
    """-> {name, line} for the passer with the most attempts for `abbr` in a finished game."""
    data = games._get(f"{games.BASE}/{league}/summary?event={event_id}", ttl_key=_fresh(f"final:{league}:{event_id}", 720))
    for t in (data.get("boxscore") or {}).get("players") or []:
        if (t.get("team") or {}).get("abbreviation") != abbr:
            continue
        st = next((x for x in t.get("statistics") or [] if x.get("name") == "passing"), None)
        if not st:
            return None
        lab = st.get("labels") or []
        best = None
        for a in st.get("athletes") or []:
            row = dict(zip(lab, a.get("stats") or []))
            att = _f((row.get("C/ATT") or "0/0").split("/")[-1]) or 0
            if not best or att > best[0]:
                best = (att, a["athlete"].get("displayName"), row, a["athlete"].get("id"))
        if best:
            r = best[2]
            return {"name": best[1], "athleteId": str(best[3]), "line": f"{r.get('C/ATT')}, {r.get('YDS')} yds, {r.get('TD')} TD, {r.get('INT')} INT"}
    return None


CORE = "https://sports.core.api.espn.com/v2/sports"
BENCHED = ("out", "doubtful", "injured reserve", "ir", "suspension")


def depth_qbs(league, team_id, season):
    """-> [{id, name, status}] QBs in depth-chart order (falls back to roster order), with injury status from the roster."""
    sport, lg = league.split("/")
    try:
        roster = games._get(f"{games.BASE}/{league}/teams/{team_id}/roster", ttl_key=_fresh(f"rosterids:{league}:{team_id}", 360))
    except Exception:
        log.exception("roster failed %s", team_id)
        return []
    qbs = {}
    for grp in roster.get("athletes") or []:
        for a in grp.get("items", [grp]):
            if (a.get("position") or {}).get("abbreviation") == "QB":
                inj = next((i.get("status") for i in a.get("injuries") or [] if i.get("status")), None)
                qbs[str(a["id"])] = {"id": str(a["id"]), "name": a.get("displayName"), "status": inj}
    order = []
    try:
        dc = games._get(f"{CORE}/{sport}/leagues/{lg}/seasons/{season}/teams/{team_id}/depthcharts",
                        ttl_key=_fresh(f"depth:{league}:{team_id}", 360))
        for it in dc.get("items") or []:
            for a in sorted(((it.get("positions") or {}).get("qb") or {}).get("athletes") or [], key=lambda x: x.get("rank", 99)):
                aid = ((a.get("athlete") or {}).get("$ref") or "").split("/athletes/")[-1].split("?")[0]
                if aid in qbs and aid not in order:
                    order.append(aid)
    except Exception:
        log.exception("depth chart failed %s", team_id)
    return [qbs[i] for i in order] + [q for i, q in qbs.items() if i not in order]


def qb_situation(league, abbr, form, leaders, injuries, depth=None):
    """Who's been starting at QB vs the season's passing leader. change=True means season scoring form is stale."""
    if league not in QB_LEAGUES or not form or not form.get("recent"):
        return None
    starts = []
    for g in form["recent"]:
        try:
            st = _starter(league, g["id"], abbr)
        except Exception:
            log.exception("box score failed %s %s", league, g["id"])
            st = None
        starts.append({**g, **(st or {})})
    leader = next((l["name"] for l in leaders or [] if l["cat"] == "passingYards"), None)
    last = starts[0].get("name")
    streak = 0
    for g in starts:
        if g.get("name") != last:
            break
        streak += 1
    hurt = next((i for i in injuries or [] if leader and _name_score(leader, i["name"]) >= 0.9), None)
    out = {"seasonLeader": leader, "lastStarter": last, "streak": streak,
           "recent": [f"{g.get('name') or '?'} vs {g['opp']}: {g.get('line') or '?'} ({'W' if g['pf'] > g['pa'] else 'L'} {int(g['pf'])}-{int(g['pa'])})"
                      for g in starts],
           "leaderStatus": hurt["status"] if hurt else None}
    # Who plays Sunday: the top healthy QB on the depth chart (ESPN doesn't name starters; this is the best free signal)
    healthy = [q for q in depth or [] if (q.get("status") or "").lower() not in BENCHED]
    exp = healthy[0] if healthy else None
    if exp:
        out["expected"] = exp["name"]
        out["expectedId"] = exp["id"]
        out["expectedStarts"] = sum(1 for g in starts if g.get("name") and _name_score(exp["name"], g["name"]) >= 0.9)
    out["depth"] = [f"{q['name']}" + (f" ({q['status']})" if q.get("status") else "") for q in (depth or [])[:4]]
    if exp:
        out["change"] = not (leader and _name_score(leader, exp["name"]) >= 0.9)
    else:
        out["change"] = bool(leader and last and _name_score(leader, last) < 0.9) or (out["leaderStatus"] in ("Out", "Doubtful"))
    return out


def _market(pc, home, away):
    if not pc:
        return None
    h, a = pc.get("homeTeamOdds") or {}, pc.get("awayTeamOdds") or {}
    spread = pc.get("spread")
    home_line = None
    if spread is not None:
        home_line = 0.0 if float(spread) == 0 else (-abs(float(spread)) if h.get("favorite") else abs(float(spread)))
    return {"book": (pc.get("provider") or {}).get("name"), "details": pc.get("details"), "homeLine": home_line,
            "spreadOdds": {home: h.get("spreadOdds"), away: a.get("spreadOdds")},
            "ml": {home: h.get("moneyLine"), away: a.get("moneyLine")},
            "total": pc.get("overUnder"), "overOdds": pc.get("overOdds"), "underOdds": pc.get("underOdds"),
            "favoriteAtOpen": home if h.get("favoriteAtOpen") else away if a.get("favoriteAtOpen") else None}


def _nfl_units(team_id):
    """Season pass-protection / pass-rush numbers from ESPN's core team stats (the OL-vs-DL proxy)."""
    try:
        now = games.utcnow()
        season = now.year if now.month >= 3 else now.year - 1
        d = games._get(f"https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons/{season}/types/2/teams/{team_id}/statistics",
                       ttl_key=_fresh(f"nflunits:{team_id}", 360))
    except Exception:
        log.exception("core stats failed %s", team_id)
        return None
    cats = {c["name"]: {s["name"]: s.get("value") for s in c.get("stats", [])} for c in (d.get("splits") or {}).get("categories", [])}
    p, df, misc = cats.get("passing", {}), cats.get("defensive", {}), cats.get("miscellaneous", {})
    gp = (cats.get("general", {}).get("gamesPlayed") or 0) or 1
    att, sacked = p.get("passingAttempts") or 0, p.get("sacks") or 0
    return {"sackRateAllowed": round(sacked / (att + sacked), 3) if att else None, "sacksPerGame": round((df.get("sacks") or 0) / gp, 2),
            "thirdDownPct": misc.get("thirdDownConvPct"), "redZoneTDPct": misc.get("redzoneTouchdownPct"),
            "turnoverDiff": misc.get("turnOverDifferential"), "yardsPerPass": p.get("yardsPerPassAttempt")}


def dossier(league, event_id):
    """Everything code knows about one upcoming game."""
    data = games._get(f"{games.BASE}/{league}/summary?event={event_id}", ttl_key=_fresh(f"summary:{league}:{event_id}", 10))
    comp = data["header"]["competitions"][0]
    side = lambda x: {"id": x["team"].get("id"), "abbr": x["team"].get("abbreviation"), "name": x["team"].get("displayName")}
    home = next(side(x) for x in comp["competitors"] if x.get("homeAway") == "home")
    away = next(side(x) for x in comp["competitors"] if x.get("homeAway") != "home")
    state = ((comp.get("status") or {}).get("type") or {}).get("state")
    out = {"id": str(event_id), "league": league, "name": f"{away['abbr']} @ {home['abbr']}", "start": comp.get("date"), "state": state,
           "home": home, "away": away, "neutral": comp.get("neutralSite"),
           "market": _market((data.get("pickcenter") or [None])[0], home["abbr"], away["abbr"])}
    gi = data.get("gameInfo") or {}
    out["venue"] = (gi.get("venue") or {}).get("fullName")
    if gi.get("weather"):
        w = gi["weather"]
        out["weather"] = {"temp": w.get("temperature"), "conditions": w.get("displayValue"), "wind": w.get("windSpeed")}
    pred = data.get("predictor") or {}
    hp = _f((pred.get("homeTeam") or {}).get("gameProjection"))
    out["espnHomeWinPct"] = hp / 100 if hp is not None else None
    out["injuries"] = {}
    for t in data.get("injuries") or []:
        rows = [{"name": i["athlete"].get("displayName"), "pos": ((i["athlete"].get("position") or {}).get("abbreviation")),
                 "status": i.get("status"), "detail": (i.get("details") or {}).get("type")}
                for i in t.get("injuries", []) if i.get("status") in ("Out", "Doubtful", "Questionable", "Day-To-Day")]
        out["injuries"][t["team"].get("abbreviation")] = rows[:10]
    out["stats"] = {}
    if state == "pre":  # before kickoff ESPN's boxscore holds season per-game averages (incl. allowed, for football)
        for t in (data.get("boxscore") or {}).get("teams", []):
            out["stats"][t["team"].get("abbreviation")] = {s["name"]: _f(s.get("displayValue")) for s in t.get("statistics", [])
                                                         if "-" not in s["name"]}
    out["leaders"] = {}
    for t in data.get("leaders") or []:
        out["leaders"][t["team"].get("abbreviation")] = [
            {"cat": c["name"], "name": c["leaders"][0]["athlete"]["displayName"], "id": c["leaders"][0]["athlete"]["id"],
             "line": c["leaders"][0].get("displayValue")} for c in t.get("leaders", []) if c.get("leaders")]
    with ThreadPoolExecutor(4) as ex:
        forms = list(ex.map(lambda t: team_form(league, t["id"]), (home, away)))
        units = list(ex.map(lambda t: _nfl_units(t["id"]), (home, away))) if league == "football/nfl" else [None, None]
    out["form"] = {home["abbr"]: forms[0], away["abbr"]: forms[1]}
    if league in QB_LEAGUES:
        season = (data.get("header") or {}).get("season", {}).get("year")
        with ThreadPoolExecutor(2) as ex:
            depths = list(ex.map(lambda t: depth_qbs(league, t["id"], season) if season else [], (home, away)))
            qbs = list(ex.map(lambda t, f, dp: qb_situation(league, t["abbr"], f, out["leaders"].get(t["abbr"]), out["injuries"].get(t["abbr"]), dp),
                              (home, away), forms, depths))
        out["qbs"] = {home["abbr"]: qbs[0], away["abbr"]: qbs[1]}
    if any(units):
        out["units"] = {home["abbr"]: units[0], away["abbr"]: units[1]}
    return out


def _team_hit(q, g, pool):
    """'CAR' means Carolina, not the Cardinals: an exact abbreviation anywhere in the pool beats a name fragment."""
    abbr = lambda t: (t.get("abbr") or "").lower()
    if any(q == abbr(t) for x in pool for t in x["teams"]):
        return any(q == abbr(t) for t in g["teams"])
    return any(q in (t.get("name") or "").lower() or q in (t.get("short") or "").lower() for t in g["teams"])


def slate(sport, date_from, date_to, teams=None, limit=16):
    """Upcoming games (not started) for a sport in a date window, optionally only those involving `teams`."""
    found = games.find_games(sport, games.as_date(date_from), games.as_date(date_to))
    found = [g for g in found if g.get("state") == "pre"]
    if teams:
        found = [g for g in found if any(_team_hit(q, g, found) for q in (t.lower() for t in teams if t))]
    found.sort(key=lambda g: g.get("start") or "")
    return found[:limit]


def dossiers(found):
    with ThreadPoolExecutor(8) as ex:
        out = list(ex.map(lambda g: _safe_dossier(g["league"], g["id"]), found))
    return [d for d in out if d]


def _safe_dossier(league, eid):
    try:
        return dossier(league, eid)
    except Exception:
        log.exception("dossier failed %s %s", league, eid)
        return None


# ---------------------------------------------------------------- game model
def model(d):
    """-> {margin, total, sd, sdTotal, sources} from the home team's view, or None when there's nothing to go on."""
    sds = SDS.get(d["league"])
    if not sds:
        return None
    hf, af = d["form"].get(d["home"]["abbr"]), d["form"].get(d["away"]["abbr"])
    edge = 0 if d.get("neutral") else HOME_EDGE.get(d["league"], 0)
    margins, sources, total = [], [], None
    # A new QB makes season scoring form stale: lean on ESPN's projection (which rates QBs) and take no total opinion
    qb_change = [t for t, q in (d.get("qbs") or {}).items() if q and q.get("change")]
    if qb_change:
        sources.append(f"points form dropped (QB change: {', '.join(qb_change)})")
    elif hf and af and hf["gp"] >= 3 and af["gp"] >= 3:
        pf = lambda f: 0.7 * f["pf"] + 0.3 * f["pf5"]
        pa = lambda f: 0.7 * f["pa"] + 0.3 * f["pa5"]
        hp, ap = (pf(hf) + pa(af)) / 2 + edge / 2, (pf(af) + pa(hf)) / 2 - edge / 2
        margins.append((hp - ap, 0.4, "points form"))
        total = hp + ap
        sources.append("points form")
    if d.get("espnHomeWinPct") and 0.01 < d["espnHomeWinPct"] < 0.99:
        margins.append((sds[0] * inv_phi(d["espnHomeWinPct"]), 0.6, "ESPN projection"))
        sources.append("ESPN projection")
    if not margins:
        return None
    wsum = sum(w for _, w, _ in margins)
    return {"margin": sum(m * w for m, w, _ in margins) / wsum,
            "parts": [{"source": src, "margin": round(m, 1), "weight": round(w / wsum, 2)} for m, w, src in margins], "total": total, "sd": sds[0], "sdTotal": sds[1], "sources": sources,
            "qbChange": qb_change}


def candidates(d):
    """Every main-market bet on this game with our fair probability, edge and a lever for other lines."""
    m, mk = model(d), d.get("market")
    if not m or not mk:
        return []
    home, away = d["home"]["abbr"], d["away"]["abbr"]
    out = []
    base = {"eventId": d["id"], "league": d["league"], "game": d["name"], "start": d["start"]}

    def add(kind, team, label, line, price, lever):
        if price is None:
            return
        p = prob_at(lever)
        edge, ev, call = verdict(p, price)
        out.append({**base, "id": f"{d['id']}:{kind}" + (f":{team}" if team else ""), "kind": kind, "team": team, "label": label, "line": line,
                    "price": int(price), "fairProb": round(p, 4), "fairPrice": american(p), "impliedProb": round(odds.implied_prob(price), 4),
                    "edge": edge, "ev": ev, "call": call, "lever": lever, "buyPoint": buy_point(lever)})

    if mk.get("homeLine") is not None:
        mkt_margin = -mk["homeLine"]
        shift = MODEL_WEIGHT * (m["margin"] - mkt_margin) / m["sd"]
        ph, pa_ = novig(mk["spreadOdds"].get(home), mk["spreadOdds"].get(away))
        if ph:
            for team, p0, line, sgn in ((home, ph, mk["homeLine"], 1), (away, pa_, -mk["homeLine"], -1)):
                add("spread", team, f"{team} {fmt_line(line)}", line, mk["spreadOdds"].get(team),
                    {"z0": inv_phi(p0) + sgn * shift, "line0": line, "sd": m["sd"], "dir": 1})
        ph, pa_ = novig(mk["ml"].get(home), mk["ml"].get(away))
        if ph:
            for team, p0, sgn in ((home, ph, 1), (away, pa_, -1)):
                add("ml", team, f"{team} ML", None, mk["ml"].get(team), {"z0": inv_phi(p0) + sgn * shift})
    if mk.get("total") is not None and m.get("total") is not None:
        po, pu = novig(mk.get("overOdds"), mk.get("underOdds"))
        if po:
            shift = TOTAL_WEIGHT * (m["total"] - float(mk["total"])) / m["sdTotal"]
            add("over", None, f"{d['name']} O {mk['total']}", float(mk["total"]), mk.get("overOdds"),
                {"z0": inv_phi(po) + shift, "line0": float(mk["total"]), "sd": m["sdTotal"], "dir": -1})
            add("under", None, f"{d['name']} U {mk['total']}", float(mk["total"]), mk.get("underOdds"),
                {"z0": inv_phi(pu) - shift, "line0": float(mk["total"]), "sd": m["sdTotal"], "dir": 1})
    mkt_margin = -mk["homeLine"] if mk.get("homeLine") is not None else None
    mkt_total = float(mk["total"]) if mk.get("total") is not None else None
    for c in out:
        # raw model numbers stay for the SGP script; 'our' numbers are what the probabilities actually believe
        c["model"] = {"margin": round(m["margin"], 1), "total": round(m["total"], 1) if m.get("total") else None,
                      "marketMargin": mkt_margin, "sources": m["sources"], "parts": m.get("parts"), "qbChange": m.get("qbChange"),
                      "ourMargin": round(mkt_margin + MODEL_WEIGHT * (m["margin"] - mkt_margin), 1) if mkt_margin is not None else None,
                      "ourTotal": round(mkt_total + TOTAL_WEIGHT * (m["total"] - mkt_total), 1)
                      if mkt_total is not None and m.get("total") is not None else None}
    return out


def ranks(ds):
    """Rank each team's per-game stats among the teams on this slate (1 = best). Lower is better for anything 'allowed'."""
    table = {}
    for d in ds:
        for abbr, st in (d.get("stats") or {}).items():
            table[abbr] = st
        for abbr, u in (d.get("units") or {}).items():
            if u:
                table.setdefault(abbr, {}).update({"sackRateAllowed": u.get("sackRateAllowed"), "sacksPerGame": u.get("sacksPerGame")})
    lower_better = lambda k: "Allowed" in k or k in ("sackRateAllowed", "turnovers")
    out = {abbr: {} for abbr in table}
    keys = {k for st in table.values() for k in st}
    for k in keys:
        vals = sorted([(st[k], a) for a, st in table.items() if st.get(k) is not None], reverse=not lower_better(k))
        for i, (_, a) in enumerate(vals):
            out[a][k] = f"{i + 1}/{len(vals)}"
    return out


# ---------------------------------------------------------------- props
def find_athlete(league, d, name):
    """Best roster match for a typed name across both teams -> {id, name, team, pos} or None."""
    best, best_score = None, 0.0
    for t in (d["home"], d["away"]):
        try:
            data = games._get(f"{games.BASE}/{league}/teams/{t['id']}/roster", ttl_key=_fresh(f"rosterids:{league}:{t['id']}", 360))
        except Exception:
            log.exception("roster failed")
            continue
        for grp in data.get("athletes") or []:
            for a in grp.get("items", [grp]):
                nm = a.get("displayName") or a.get("fullName")
                if not nm:
                    continue
                s = _name_score(name, nm)
                if s > best_score:
                    best, best_score = {"id": a["id"], "name": nm, "team": t["abbr"], "pos": (a.get("position") or {}).get("abbreviation"), "score": s}, s
    return best if best_score >= 0.75 else None


def gamelog(league, athlete_id):
    """This season's games (regular + postseason, oldest first) as [{name: value}]."""
    data = games._get(f"{WEB}/{league}/athletes/{athlete_id}/gamelog", ttl_key=_fresh(f"gamelog:{league}:{athlete_id}", 120))
    names, meta = data.get("names") or [], data.get("events") or {}
    rows = []
    types = [st for st in data.get("seasonTypes") or [] if "Preseason" not in (st.get("displayName") or "")]
    season = (types[0].get("displayName") or "").split(" ")[0] if types else None
    for st in types:
        if (st.get("displayName") or "").split(" ")[0] != season:
            continue  # ESPN lists newest first; keep only the latest season (regular + postseason)
        for cat in st.get("categories") or []:
            for e in cat.get("events") or []:
                vals = {n: _f(v) for n, v in zip(names, e.get("stats") or [])}
                info = meta.get(e.get("eventId"), {})
                rows.append({"_date": info.get("gameDate"), "_opp": (info.get("opponent") or {}).get("abbreviation"), **vals})
    rows.sort(key=lambda r: r["_date"] or "")
    return rows


def project_prop(d, athlete, key, opp_stats=None):
    """Projection for one player stat in this game -> dict with mu/sd (or Poisson lam), recent games and a lever."""
    label, names, opp_key = PROPS[key]
    rows = gamelog(d["league"], athlete["id"])
    vals = [sum(r.get(n) or 0 for n in names) for r in rows if any(r.get(n) is not None for n in names)]
    if len(vals) < 3:
        return None
    season = sum(vals) / len(vals)
    last5 = vals[-5:]
    mu = 0.6 * season + 0.4 * (sum(last5) / len(last5))
    adj = None
    if d["league"] == "football/nfl" and opp_key and opp_stats and opp_stats.get(opp_key):
        factor = 1 + 0.5 * (opp_stats[opp_key] / NFL_AVG_ALLOWED[opp_key] - 1)  # half-weight the matchup
        adj = {"stat": opp_key, "oppValue": opp_stats[opp_key], "factor": round(factor, 3)}
        mu *= factor
    out = {"player": athlete["name"], "athleteId": athlete["id"], "team": athlete["team"], "pos": athlete.get("pos"),
           "key": key, "label": label, "games": len(vals), "seasonAvg": round(season, 1), "last5": [round(v, 1) for v in last5],
           "mu": round(mu, 1), "oppAdj": adj, "eventId": d["id"], "league": d["league"], "game": d["name"]}
    if key in POISSON or mu < 3:
        out["lever"] = {"lam": mu, "line0": max(math.floor(mu) - 0.5, 0.5), "dir": -1}
        out["sd"] = round(math.sqrt(mu), 1)
    else:
        sd = max(statistics.pstdev(vals), 0.25 * mu, 1.0)
        out["sd"] = round(sd, 1)
        out["lever"] = {"z0": 0.0, "line0": mu, "sd": sd, "dir": -1}  # P(over L) = phi((mu - L)/sd)
    out["buyOver"] = buy_point(out["lever"])
    out["buyUnder"] = buy_point({**out["lever"], "dir": 1})
    return out


def prop_prob(prop, line, side):
    lv = {**prop["lever"], "dir": -1 if side == "over" else 1}
    return prob_at(lv, line)


# ---------------------------------------------------------------- parlays
def parlay(legs):
    """legs: [{fairProb, price}] -> combined fair prob, book price, EV (treats legs as independent)."""
    p = 1.0
    for l in legs:
        p *= l["fairProb"]
    dec = odds.parlay_decimal([l["price"] for l in legs])
    if dec is None:
        return {"fairProb": round(p, 4), "price": None, "ev": None}
    return {"fairProb": round(p, 4), "price": odds.to_american(dec), "fairPrice": american(p), "ev": round(p * dec - 1, 4)}


def window(day, ask_sport):
    """Default date window when the request doesn't say: NFL = the next 7 days, everything else = today."""
    return (day, day + timedelta(days=6)) if ask_sport in ("NFL", "NCAAF") else (day, day)
