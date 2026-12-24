"""Free game data from ESPN's public site API (no key). Normalized so the tracker never sees ESPN's shapes."""
import json
import logging
import re
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

log = logging.getLogger()
BASE = "https://site.api.espn.com/apis/site/v2/sports"

# sport -> ESPN league paths (soccer spans several competitions)
LEAGUES = {
    "NFL": ["football/nfl"],
    "NCAAF": ["football/college-football"],
    "NBA": ["basketball/nba"],
    "NCAAB": ["basketball/mens-college-basketball"],
    "MLB": ["baseball/mlb"],
    "NHL": ["hockey/nhl"],
    "WNBA": ["basketball/wnba"],
    "Soccer": ["soccer/eng.1", "soccer/usa.1", "soccer/uefa.champions", "soccer/esp.1", "soccer/ger.1", "soccer/ita.1", "soccer/fra.1",
               "soccer/fifa.world", "soccer/fifa.friendly", "soccer/fifa.cwc", "soccer/uefa.nations", "soccer/concacaf.gold",
               "soccer/bra.1", "soccer/mex.1", "soccer/eng.fa", "soccer/uefa.europa"],
}
# college scoreboards default to "top 25" games; these groups widen to all of D-I
GROUPS = {"football/college-football": "80", "basketball/mens-college-basketball": "50"}
# regulation length, for "how much of the game is left"
PERIODS = {"football": (4, 15), "basketball/nba": (4, 12), "basketball/mens-college-basketball": (2, 20),
           "baseball": (9, None), "hockey": (3, 20), "soccer": (2, 45)}

_cache = {}


def _get(url, ttl_key=None):
    if ttl_key and ttl_key in _cache:
        return _cache[ttl_key]
    req = urllib.request.Request(url, headers={"user-agent": "bozo-bet/1.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.loads(r.read())
    if ttl_key:
        _cache[ttl_key] = data
    return data


def _status(s):
    t = s.get("type", {})
    return {"state": t.get("state"), "completed": bool(t.get("completed")), "detail": t.get("shortDetail") or t.get("detail"),
            "period": s.get("period"), "clock": s.get("displayClock")}


def _event(league, e):
    c = e["competitions"][0]
    teams = [{
        "id": x["team"].get("id"), "abbr": x["team"].get("abbreviation"), "name": x["team"].get("displayName"), "short": x["team"].get("shortDisplayName"),
        "home": x.get("homeAway") == "home", "score": int(x["score"]) if str(x.get("score", "")).isdigit() else None,
    } for x in c["competitors"]]
    return {"id": e["id"], "league": league, "name": e.get("shortName") or e.get("name"), "start": e.get("date"),
            "teams": teams, **_status(e.get("status") or c.get("status") or {})}


def scoreboard(league, day):
    q = {"dates": day.strftime("%Y%m%d"), "limit": "400"}
    if league in GROUPS:
        q["groups"] = GROUPS[league]
    try:
        data = _get(f"{BASE}/{league}/scoreboard?{urllib.parse.urlencode(q)}")
    except Exception:
        log.exception("scoreboard failed %s %s", league, day)
        return []
    return [_event(league, e) for e in data.get("events", [])]


def find_games(sport, start, end, query=None):
    """All games for a sport between two dates (inclusive), optionally filtered by team text."""
    out = []
    d = start
    while d <= end:
        for league in LEAGUES.get(sport, []):
            out += scoreboard(league, d)
        d += timedelta(days=1)
    if query:
        q = query.lower()
        out = [g for g in out if any(q in (t[k] or "").lower() for t in g["teams"] for k in ("abbr", "name", "short"))]
    return out


def roster(league, team_id):
    """Every player on a team's current roster (display names). Box scores are empty before kickoff; rosters aren't."""
    try:
        data = _get(f"{BASE}/{league}/teams/{team_id}/roster", ttl_key=f"roster:{league}:{team_id}")
    except Exception:
        log.exception("roster failed %s %s", league, team_id)
        return []
    out = []
    for a in data.get("athletes") or []:  # football groups by unit ({position, items}); other sports are flat
        for x in a.get("items", [a]):
            if x.get("displayName") or x.get("fullName"):
                out.append(x.get("displayName") or x["fullName"])
    return out


def summary(league, event_id, cache=None):
    """Score, status and every player's box-score stats as {"Name": {"passing.TD": 2, ...}}."""
    key = f"{league}:{event_id}"
    if cache is not None and key in cache:
        return cache[key]
    data = _get(f"{BASE}/{league}/summary?event={event_id}")
    comp = data["header"]["competitions"][0]
    teams = [{"abbr": x["team"].get("abbreviation"), "name": x["team"].get("displayName"), "home": x.get("homeAway") == "home",
              "score": int(x["score"]) if str(x.get("score", "")).isdigit() else None} for x in comp["competitors"]]
    players = {}
    for team in (data.get("boxscore") or {}).get("players", []):
        abbr = team["team"].get("abbreviation")
        for cat in team.get("statistics", []):
            labels = cat.get("labels") or cat.get("keys") or []
            prefix = _category(cat, labels)
            for a in cat.get("athletes", []):
                name = a["athlete"]["displayName"]
                p = players.setdefault(name, {"_team": abbr, "_id": str(a["athlete"].get("id") or "")})
                for label, val in zip(labels, a.get("stats", [])):
                    p[f"{prefix}.{label}"] = _num(val)
    scoring = {t["abbr"]: {"TD": 0, "FG": 0} for t in teams}
    scoring_plays = []  # (period, team, "TD"/"FG"), for first-half/quarter TD and FG counts
    for sp in data.get("scoringPlays") or []:
        abbr = (sp.get("team") or {}).get("abbreviation")
        kind = {"touchdown": "TD", "field-goal": "FG"}.get((sp.get("scoringType") or {}).get("name"))
        if abbr in scoring and kind:
            scoring[abbr][kind] += 1
            scoring_plays.append(((sp.get("period") or {}).get("number"), abbr, kind))
    # points per period, for first-half/quarter/inning lines
    linescores = {x["team"].get("abbreviation"): [_num(l.get("displayValue", l.get("value"))) or 0 for l in x.get("linescores") or []]
                  for x in comp["competitors"]}
    pick = (data.get("pickcenter") or [{}])[0]
    home = next((t["abbr"] for t in teams if t["home"]), None)
    away = next((t["abbr"] for t in teams if not t["home"]), None)
    favorite = home if (pick.get("homeTeamOdds") or {}).get("favorite") else away if (pick.get("awayTeamOdds") or {}).get("favorite") else None
    venue = (data.get("gameInfo") or {}).get("venue") or {}
    out = {"league": league, "id": event_id, "teams": teams, "players": players, "start": comp.get("date"),
           "week": data["header"].get("week"), "seasonType": (data["header"].get("season") or {}).get("type"),
           "neutral": comp.get("neutralSite"), "indoor": venue.get("indoor"), "venue": venue.get("fullName"),
           "favorite": favorite, "scoring": scoring,
           # closing moneyline per team, used to tell apart back-to-back games in a series
           "marketML": {k: v for k, v in ((home, (pick.get("homeTeamOdds") or {}).get("moneyLine")),
                                          (away, (pick.get("awayTeamOdds") or {}).get("moneyLine"))) if k and v is not None}, "marketSpread": pick.get("spread"), "marketTotal": pick.get("overUnder"),
           # prices on the main spread/total, for pricing legs the slip didn't (same-game parlays)
           "marketSpreadOdds": {k: v for k, v in ((home, (pick.get("homeTeamOdds") or {}).get("spreadOdds")),
                                                  (away, (pick.get("awayTeamOdds") or {}).get("spreadOdds"))) if k and v is not None},
           "marketOverOdds": pick.get("overOdds"), "marketUnderOdds": pick.get("underOdds"),
           "linescores": linescores, "scoringPlays": scoring_plays,
           **_status(comp.get("status") or {})}
    if cache is not None:
        cache[key] = out
    return out


CORE = "https://sports.core.api.espn.com/v2/sports"
_YARDS = re.compile(r"for (?:(no gain)|(?:a )?loss of (\d+) yards?|(-?\d+) yards?)|(\d+) yd (?:pass|run)\b", re.I)
_ROLES = {"passer", "receiver", "rusher"}


def _yards(m):
    return 0 if m.group(1) else -int(m.group(2)) if m.group(2) else int(m.group(3) or m.group(4))


def play_stats(league, event_id, players):
    """Football: {period: {player: {stat key: n}}} from ESPN's play-by-play, keyed like the box score (receiving.YDS..).
    Who did what comes from the play's tagged participants (athlete ids, so nicknames don't matter); yards come from
    the play's text, because ESPN's yardage field folds in penalty yards. Nullified plays and sacks don't count."""
    sport, lg = league.split("/")
    data = _get(f"{CORE}/{sport}/leagues/{lg}/events/{event_id}/competitions/{event_id}/plays?limit=1000")
    by_id = {p.get("_id"): n for n, p in players.items() if p.get("_id")}
    out = {}

    def add(period, name, key, n):
        row = out.setdefault(period, {}).setdefault(name, {"_team": players[name]["_team"]})
        row[key] = row.get(key, 0) + n

    for p in data.get("items") or []:
        text, kind = p.get("text") or "", (p.get("type") or {}).get("text") or ""
        text = re.split(r"play was reversed\.", text, flags=re.I)[-1]  # replay: only the final ruling counts
        text = re.split(r"two-point conversion", text, flags=re.I)[0]  # the try isn't a stat
        low, period = text.lower(), (p.get("period") or {}).get("number")
        if not period or kind in ("Pass Incompletion", "Sack") or "no play" in low or "sacked" in low:
            continue
        roles = {}
        for x in p.get("participants") or []:
            aid = ((x.get("athlete") or {}).get("$ref") or "").split("/athletes/")[-1].split("?")[0]
            if x.get("type") in _ROLES and aid in by_id:
                roles.setdefault(x["type"], by_id[aid])
        if not roles:
            continue
        td = "touchdown" in kind.lower() and "fumble" not in low and "intercept" not in low
        # yards belong to the ball carrier up to a fumble or lateral; after that it's someone else's (a return)
        own = re.split(r"fumbles|lateral to", text, flags=re.I)[0]
        ys = list(_YARDS.finditer(text)) if "and recovers" in low else list(_YARDS.finditer(own))[:1]
        yds = sum(_yards(y) for y in ys)
        if "passer" in roles:
            if "intercept" in low:
                add(period, roles["passer"], "passing.INT", 1)
                continue
            at = low.find("pass")
            if at < 0 or "incomplete" in low[at:at + 25] or not ys or "receiver" not in roles:
                continue
            for who, pre in ((roles["passer"], "passing"), (roles["receiver"], "receiving")):
                add(period, who, f"{pre}.YDS", yds)
                add(period, who, f"{pre}.TD", int(td))
                add(period, who, "passing.C/ATT" if pre == "passing" else "receiving.REC", 1)
        elif "rusher" in roles:  # an aborted snap is a carry for no gain
            add(period, roles["rusher"], "rushing.CAR", 1)
            add(period, roles["rusher"], "rushing.YDS", yds)
            add(period, roles["rusher"], "rushing.TD", int(td))
    return out


# how many periods make up a segment, by league family: 1H, 1Q, first period (hockey), first 5 innings
SEGMENTS = {"1H": {"football": 2, "basketball/nba": 2, "basketball/wnba": 2, "basketball/womens-college-basketball": 2,
                   "basketball/mens-college-basketball": 1, "soccer": 1},
            "1Q": {"football": 1, "basketball/nba": 1, "basketball/wnba": 1, "basketball/womens-college-basketball": 1},
            "1P": {"hockey": 1},
            "F5": {"baseball": 5}}


def segment_periods(league, seg):
    """How many periods a segment ('1H', '1Q', '1P', 'F5') covers in this league, or None if it doesn't apply."""
    table = SEGMENTS.get(seg) or {}
    return table.get(league) or table.get(league.split("/")[0])


def segment(s, seg, period_players=None):
    """The summary narrowed to the first N periods: scores from linescores, TD/FG from scoring plays, player stats
    from play_stats() when given. 'post' once that stretch is over, so legs settle at halftime."""
    n = segment_periods(s["league"], seg)
    if not n:
        return None
    total = next((v[0] for k, v in PERIODS.items() if s["league"].startswith(k)), 4)
    period, state = s.get("period") or 0, s["state"]
    clock = (s.get("clock") or "").strip()
    if state != "in":
        done = state == "post"
    elif s["league"].startswith(("soccer", "baseball")):  # soccer clocks count up; baseball has no clock
        d = (s.get("detail") or "").lower()
        done = period > n or "halftime" in d or d.startswith(f"end {n}")
    else:  # the period after it has started, or its clock ran out (halftime)
        done = period > n or (period == n and clock in ("0:00", "0.0", "00:00"))
    teams = [{**t, "score": sum((s.get("linescores") or {}).get(t["abbr"], [])[:n]) if state != "pre" else None} for t in s["teams"]]
    scoring = {t["abbr"]: {"TD": 0, "FG": 0} for t in s["teams"]}
    for per, abbr, kind in s.get("scoringPlays") or []:
        if per and per <= n and abbr in scoring:
            scoring[abbr][kind] += 1
    players = {}
    if period_players is not None:
        players = {n: {"_team": p["_team"]} for n, p in s["players"].items()}  # in the box score = played, even if 0
        for per, rows in period_players.items():
            if int(per) <= n:
                for name, row in rows.items():
                    tgt = players.setdefault(name, {"_team": row["_team"]})
                    for k, v in row.items():
                        if k != "_team":
                            tgt[k] = tgt.get(k, 0) + v
    full = fraction_elapsed(s["league"], period, s.get("clock"), state)
    elapsed = 1.0 if done else min(1.0, full * total / n)
    label = {"1H": "1st half", "1Q": "1st quarter", "1P": "1st period", "F5": "first 5"}[seg]
    detail = f"{label} final" if done else s.get("detail")
    return {**s, "teams": teams, "scoring": scoring, "players": players, "segment": seg, "elapsed": elapsed,
            "state": "post" if done else state, "detail": detail}


def _category(cat, labels):
    """Stable stat-key prefix. ESPN leaves NBA/MLB categories unnamed, and MLB batting and pitching share labels."""
    name = cat.get("name") or cat.get("type")
    if name in ("forwards", "defenses", "skaters"):
        return "skaters"
    if name:
        return name
    if "IP" in labels:
        return "pitching"
    if "AB" in labels:
        return "batting"
    return "stats"


# Stat keys the resolver may use, per sport (prefix.LABEL as produced by summary())
STAT_KEYS = {
    "NFL": "passing.YDS passing.TD passing.INT passing.C/ATT(completions) rushing.CAR rushing.YDS rushing.TD receiving.REC "
           "receiving.YDS receiving.TD kicking.FG kicking.PTS defensive.SACKS",
    "NCAAF": "same as NFL",
    "NBA": "stats.PTS stats.REB stats.AST stats.3PT(made) stats.STL stats.BLK stats.TO",
    "WNBA": "same as NBA",
    "NCAAB": "same as NBA",
    "MLB": "batting.H batting.R batting.RBI batting.HR batting.BB batting.K pitching.K pitching.ER pitching.H pitching.IP",
    "NHL": "skaters.G skaters.A skaters.SOG skaters.BS goalies.SV goalies.GA",
    "Soccer": "box scores are limited; prefer game/team markets",
}


def _num(v):
    """'24/37' -> 24 (completions), '2-12' -> 2, '7.5' -> 7.5, '--' -> None."""
    s = str(v).split("/")[0].split("-")[0] if v not in (None, "") else ""
    try:
        return float(s) if "." in s else int(s)
    except ValueError:
        return None


def fraction_elapsed(league, period, clock, state):
    """0..1 share of regulation played; used for pace projections."""
    if state == "post":
        return 1.0
    if state != "in" or not period:
        return 0.0
    fam = next((v for k, v in PERIODS.items() if league.startswith(k) or league == k), (4, 15))
    periods, minutes = fam
    if minutes is None:  # baseball: innings
        return min(1.0, (period - 0.5) / periods)
    try:
        m, s = (clock or "0:00").split(":")
        left = int(m) + int(float(s)) / 60
    except ValueError:
        left = 0
    if league.startswith("soccer"):  # soccer clocks count up
        return min(1.0, left / 90)
    return min(1.0, ((period - 1) * minutes + (minutes - left)) / (periods * minutes))


def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def utcnow():
    return datetime.now(timezone.utc)


def as_date(s):
    return date.fromisoformat(s[:10])
