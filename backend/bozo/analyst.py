"""Bet analyst: '@bozo-bet give me some solid bets for the NFL slate Sunday' -> picks, props and parlays in a Slack thread.

Invite-only while it's tuned: only Slack user ids in settings.analystSlackUsers get answers; anyone else gets a
one-line brush-off (and #ops learns their id, which is how you find your own the first time).

Flow:
  API Lambda   on_slack_event(): gate, dedupe, hand off async (Slack wants a 200 within 3s)
  this Lambda  handler(): route the message (Haiku -> typed request) -> data + math in code (matchup.py)
               -> write-up (Sonnet picks candidates *by id* and explains them; every number shown is ours)
               -> thread reply. Thread context is saved so "225.5 -115?" or "make it 4 legs" works as a follow-up."""
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import boto3

from . import apphub_feedback, db, games, llm, matchup, odds, slack
from .util import TZ, now_iso, today_ct

log = logging.getLogger()
log.setLevel(logging.INFO)

FN = os.environ.get("ANALYST_FN", "bozo-bet-analyst")
ASKS = ["bug", "picks", "game", "why", "prop", "parlay", "sgp", "confirm", "help", "chat"]

HELP = ("I'm the Bozo analyst (invite-only while I'm tuned). Try:\n"
        "• `give me some solid bets for the NFL slate Sunday`\n"
        "• `break down SF @ KC`\n"
        "• `Mahomes passing yards`, then reply in the thread with `255.5 -115` and I'll confirm\n"
        "• `build me a 3-leg parlay for tonight's NBA games`\n"
        "• `SGP for the Niners game`\n"
        "Follow-ups in my thread don't need the @mention.\n"
        "Numbers come from code (book line tilted toward ESPN's projection + recent form). I explain them; I don't make them up.")


# ---------------------------------------------------------------- Slack entry (API Lambda)
def allowed_users(settings=None):
    raw = (settings or db.get_settings()).get("analystSlackUsers") or ""
    return {u.strip() for u in re.split(r"[,\s]+", raw) if u.strip()}


def _thread_followup(payload, e):
    """A plain reply (no @mention) from an analyst user inside a thread the analyst already answered."""
    if e.get("type") != "message" or e.get("channel_type") not in ("channel", "group") or not e.get("thread_ts"):
        return False
    if e.get("bot_id") or e.get("subtype") or not e.get("user"):
        return False
    bot = next((a.get("user_id") for a in payload.get("authorizations") or [] if a.get("user_id")), None)
    text = e.get("text") or ""
    if (f"<@{bot}" if bot else "<@") in text:
        return False  # Slack also sends this one as an app_mention; answer it once, there
    if e["user"] not in allowed_users():
        return False  # everyone else's thread chatter is just chatter
    return bool(db.get_analyst_thread(e["channel"], e["thread_ts"]))


def on_slack_event(payload, headers):
    """-> True when this event was for the analyst (handled or deliberately ignored), False to let others look at it."""
    e = payload.get("event") or {}
    kind = e.get("type")
    is_dm = kind == "message" and e.get("channel_type") == "im"
    if kind != "app_mention" and not is_dm and not _thread_followup(payload, e):
        return False
    if e.get("bot_id") or e.get("subtype") or not e.get("user"):
        return True  # our own posts, edits, joins: never answer those
    h = {k.lower(): v for k, v in (headers or {}).items()}
    if h.get("x-slack-retry-num"):
        return True  # first delivery already handed off; Slack retries only because it wanted a faster 200
    thread = e.get("thread_ts") or e.get("ts")
    settings = db.get_settings()
    if apphub_feedback.is_log_request(e.get("text") or ""):
        # "@bozo-bet log a bug …": anyone in the workspace may file one, not just analyst users
        if db.claim_event(payload.get("event_id") or f"{e['channel']}#{e['ts']}"):
            _handoff({"kind": "feedback", "channel": e["channel"], "user": e["user"], "team": payload.get("team_id"),
                      "text": e.get("text") or "", "ts": e["ts"], "threadTs": e.get("thread_ts")}, e["channel"], thread, settings)
        return True
    if e["user"] not in allowed_users(settings):
        if db.claim_event(f"deny#{e['user']}#{today_ct()}"):  # one brush-off + one ops note per person per day
            slack.post(e["channel"], ":lock: The analyst is invite-only while it's being tuned.", thread_ts=thread)
            slack.ops(f":lock: Analyst ignored <@{e['user']}> (`{e['user']}`). If that's you, add `{e['user']}` under "
                      "Admin → Settings → Analyst Slack user IDs.", settings)
        return True
    if not db.claim_event(payload.get("event_id") or f"{e['channel']}#{e['ts']}"):
        return True
    _handoff({"channel": e["channel"], "user": e["user"], "team": payload.get("team_id"), "text": e.get("text") or "",
              "ts": e["ts"], "threadTs": thread}, e["channel"], thread, settings)
    return True


def _handoff(body, channel, thread, settings):
    try:
        boto3.client("lambda").invoke(FunctionName=FN, InvocationType="Event", Payload=json.dumps(body).encode())
    except Exception as err:
        log.exception("couldn't start analyst")
        slack.post(channel, ":warning: Couldn't start the analyst. Check #ops.", thread_ts=thread)
        slack.ops_error("analyst handoff", err, settings)


def file_feedback(event):
    """Write the bug/idea to App Hub with the Slack thread (and its screenshots) as context. -> the reply to post."""
    text = apphub_feedback.request_text(event.get("text") or "") or clean(event.get("text"))
    try:
        ctx, files = apphub_feedback.slack_context(slack._bot_token(), event["channel"], ts=event["ts"], thread_ts=event.get("threadTs"))
    except Exception:
        log.exception("feedback context failed")  # still file it: the words are what matter most
        ctx, files = {"channel": event["channel"], "ts": event["ts"]}, []
    try:
        fid = apphub_feedback.log(app="bozobet", text=text, source="slack", context=ctx, files=files,
                                  reporter={"slack": event.get("user"), **({"slack_team": event["team"]} if event.get("team") else {})})
    except Exception as err:
        log.exception("feedback log failed")
        slack.ops_error("feedback log", err)
        return ":warning: I couldn't log that (the App Hub feedback write failed). Nothing was saved; ops has the error."
    shots = f" with {len(files)} file{'s' if len(files) != 1 else ''}" if files else ""
    return f":memo: Logged *{fid}*{shots}: _{text[:300]}_"


# ---------------------------------------------------------------- routing (Haiku)
ROUTE_SCHEMA = {
    "type": "object",
    "properties": {
        "ask": {"type": "string", "enum": ASKS, "description":
                "picks = best bets across a slate; game = deep dive on specific game(s) when they want everything on it; bug = they want a bug/idea/feature request logged or filed; why = ONE question about a line or bet (why is X only -2.5? what are we basing that on? did we factor in Y?); prop = a player stat (player null when they ask about props in general, e.g. 'any props you like?'); parlay = multi-game parlay; "
                "sgp = same-game parlay; confirm = they give a line/price to check against something already discussed or named; "
                "help = what can you do; chat = anything else"},
        "sport": {"type": ["string", "null"], "enum": list(games.LEAGUES) + [None]},
        "dateFrom": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
        "dateTo": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
        "teams": {"type": "array", "items": {"type": "string"}, "description": "Team names/abbreviations mentioned (e.g. KC, Niners -> SF)"},
        "player": {"type": ["string", "null"]},
        "stat": {"type": ["string", "null"], "enum": list(matchup.PROPS) + [None]},
        "betKind": {"type": ["string", "null"], "enum": ["spread", "ml", "over", "under", "prop", "parlay", None],
                    "description": "confirm only: what kind of bet they're asking about ('parlay' = a price for the parlay/SGP we built)"},
        "betTeam": {"type": ["string", "null"], "description": "confirm only: team abbreviation for a spread/ML"},
        "line": {"type": ["number", "null"]},
        "odds": {"type": ["integer", "null"], "description": "American odds if given"},
        "side": {"type": ["string", "null"], "enum": ["over", "under", None]},
        "legs": {"type": ["integer", "null"]},
        "count": {"type": ["integer", "null"], "description": "how many picks they want"},
        "reply": {"type": ["string", "null"], "description": "chat only: a short friendly reply. Never claim to have done anything "
                  "(logged, filed, saved, placed, flagged for the team): you can't, only code can."},
        "claim": {"type": ["string", "null"], "description": "Their own reasoning or question about the bet, restated plainly "
                  "(e.g. 'CAR faces a backup QB who played badly last week'). Null when they only give a bet/line/price."},
    },
    "required": ["ask"],
}


def route(text, ctx):
    today = datetime.now(TZ).date()
    context = ""
    if ctx:
        context = (f"\nThis is a follow-up in a thread. Earlier in the thread: ask={ctx.get('ask')}, sport={ctx.get('sport')}, "
                   f"dates={ctx.get('dateFrom')}..{ctx.get('dateTo')}, games: {', '.join(g['name'] for g in ctx.get('games', [])[:16])}"
                   + (f", props discussed: {', '.join(p['player'] + ' ' + p['label'] for p in ctx.get('props', []))}" if ctx.get("props") else "")
                   + ". A bare line/price like '255.5 -115' or 'what about -2.5 at -110' is a confirm about the last thing discussed. "
                   "Keep the thread's sport and dates unless they change them.")
    return llm.structured(
        "You route messages to a sports-betting analyst bot. Read the message into a typed request. "
        f"Today is {today:%A} {today.isoformat()} (US Central). Resolve relative dates ('Sunday' = the coming Sunday, 'tonight' = today, "
        "'this weekend' = Sat-Sun). Don't guess a sport the message doesn't imply; teams usually imply it. "
        "'N+' means over N-0.5. Stat keys: pass_yds, pass_tds, completions, pass_att, ints, rush_yds, rush_att, rec_yds, receptions, "
        "rush_rec_yds, points, rebounds, assists, threes, pra, steals, blocks, shots, goals, strikeouts, hits, home_runs, rbis." + context,
        f"Message: {text}", ROUTE_SCHEMA, task="analyst_route", max_tokens=600)


# ---------------------------------------------------------------- write-up (Sonnet)
WRITE_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string", "description": "10 words max"},
        "take": {"type": "string", "description": "1-3 sentences on the slate/game overall"},
        "picks": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"},
            "why": {"type": "string", "description": "45 words max: the matchup reasons, citing the data given"},
            "risk": {"type": "string", "description": "20 words max: the single biggest matchup/injury/weather fact FROM THE DATA GIVEN that cuts AGAINST this pick. Never the edge or price math, never outside knowledge"},
            "confidence": {"type": "string", "enum": ["strong", "solid", "lean", "pass"]}},
            "required": ["id", "why", "risk", "confidence"]}},
        "watch": {"type": "array", "items": {"type": "string"}, "description": "Up to 3 things that could change the call (injury designations, weather)"},
    },
    "required": ["headline", "take", "picks"],
}

WRITER = ("You are the Bozo Bet group's sharp friend: a sports betting analyst with a little sarcasm. Code already did the math; "
          "you explain WHY a bet makes sense using the matchup data (injuries, unit ranks, form, pass protection vs pass rush, "
          "weather, ESPN's projection vs the market). Rules:\n"
          "- Only use candidate/prop ids from the list. Write one pick entry for EVERY id listed (the count is given), in the order you'd bet them.\n"
          "- 'ours' below 'book' means negative edge at this price: that's not a bet. Use 'pass', or 'lean' only while pointing at the better "
          "number it needs (the buy point). Never call a negative-edge bet a real lean.\n"
          "- Never invent numbers, injuries, matchups or storylines (no player names or roles that aren't in the data). Quote only numbers from the data. Don't restate the prices/edges; code shows them.\n"
          "- Mark confidence 'pass' when the edge probably isn't real: e.g. the model's form numbers include a player who is now Out, "
          "or the market moved for news the data shows. Say so.\n"
          "- 'our number' is the market line nudged toward the model: that is what we believe. Quote it, never a raw model projection.\n"
          "- 'why' argues FOR the pick only. Anything that points the other way (e.g. a QB/RB Out or Doubtful when the pick is the over or "
          "that team's side) goes in 'risk'. If that risk is big enough to flip the bet, set confidence 'pass' or 'lean' and say to wait on the news.\n"
          "- The model is crude (book line nudged toward ESPN's projection and points for/against). Be honest when a 'why' is thin.\n"
          "- Short and punchy. Slack mrkdwn only (*bold*, _italic_), no headers or tables.")


def _game_brief(d, rk):
    mk = d.get("market") or {}
    h, a = d["home"]["abbr"], d["away"]["abbr"]
    lines = [f"## {d['name']} ({d['start']}) id={d['id']}" + (" neutral site" if d.get("neutral") else "")]
    if mk:
        lines.append(f"Market ({mk.get('book')}): {mk.get('details')}, total {mk.get('total')}, ML {a} {mk['ml'].get(a)} / {h} {mk['ml'].get(h)}"
                     + (f"; {mk['favoriteAtOpen']} was the favorite at open" if mk.get("favoriteAtOpen") else ""))
    if d.get("espnHomeWinPct") is not None:
        lines.append(f"ESPN projection: {h} wins {d['espnHomeWinPct']:.0%}")
    if d.get("weather"):
        lines.append(f"Weather: {d['weather']}")
    for abbr in (a, h):
        f = (d.get("form") or {}).get(abbr) or {}
        st = (d.get("stats") or {}).get(abbr) or {}
        r = rk.get(abbr) or {}
        u = (d.get("units") or {}).get(abbr) or {}
        lines.append(f"{abbr}: {f.get('record', '?')}, scores {f.get('pf')} / allows {f.get('pa')} per game (last 5: {', '.join(f.get('last5') or [])})")
        if st:
            lines.append("  per game (rank on slate, 1 = BEST: most for offense, fewest for anything 'allowed'): " + ", ".join(f"{k} {v} ({r.get(k, '-')})" for k, v in st.items() if v is not None))
        if u:
            lines.append(f"  sack rate allowed {u.get('sackRateAllowed')} ({r.get('sackRateAllowed', '-')}), defensive sacks/g {u.get('sacksPerGame')} "
                         f"({r.get('sacksPerGame', '-')}), 3rd down {u.get('thirdDownPct')}%, RZ TD {u.get('redZoneTDPct')}%, TO diff {u.get('turnoverDiff')}")
        q = (d.get("qbs") or {}).get(abbr)
        if q:
            lines.append(f"  QB: expected starter {q.get('expected') or 'unknown'} (top healthy QB on ESPN's depth chart; "
                         f"started {q.get('expectedStarts', '?')} of the last {len(q['recent'])}); depth: {', '.join(q.get('depth') or []) or '?'}")
            lines.append(f"  QB history: season passing leader {q['seasonLeader']}" + (f" ({q['leaderStatus']})" if q.get("leaderStatus") else "")
                         + f"; started the last {q['streak']}: {q['lastStarter']}" + ("  <-- QB CHANGE" if q.get("change") else "")
                         + " | recent: " + "; ".join(q["recent"]))
        inj = (d.get("injuries") or {}).get(abbr) or []
        if inj:
            lines.append("  injuries: " + "; ".join(f"{i['name']} {i['pos']} {i['status']} ({i['detail']})" for i in inj))
        ld = (d.get("leaders") or {}).get(abbr) or []
        if ld:
            lines.append("  leaders: " + "; ".join(f"{l['cat']}: {l['name']} {l['line']}" for l in ld[:4]))
    return "\n".join(lines)


def _cand_line(c):
    m = c["model"]
    if c["kind"] in ("over", "under"):
        ours = f"our total {m['ourTotal']} vs book {c['line']} (model leans {'over' if m['ourTotal'] > c['line'] else 'under'})"
    else:
        ours = f"our home margin {m['ourMargin']} vs book {m['marketMargin']}"
    return f"- id={c['id']} | {c['label']} ({_o(c['price'])}) | ours {c['fairProb']:.1%} vs book {c['impliedProb']:.1%} | {ours}"


def _prop_line(p):
    adj = f", opponent {p['oppAdj']['stat']} {p['oppAdj']['oppValue']} (x{p['oppAdj']['factor']})" if p.get("oppAdj") else ""
    leg = f" | SGP LEG: the {p['sgpSide'].upper()}, because it fits the game script" if p.get("sgpSide") else ""
    if p.get("script"):
        leg += f" (the model leans {p['script']} in this game)"
    return (f"- id={p['id']} | {p['player']} ({p['team']} {p.get('pos') or ''}) {p['label']}: projects {p['mu']} ± {p['sd']} "
            f"over {p['games']} games (season {p['seasonAvg']}, last 5 {p['last5']}){adj}; over playable to {p['buyOver']}, under from {p['buyUnder']}{leg}")


def write(text, ds, cands, props=()):
    rk = matchup.ranks(ds)
    body = (f"Request: {text}\n\n" + "\n\n".join(_game_brief(d, rk) for d in ds)
            + "\n\n# Candidates\n" + ("\n".join(_cand_line(c) for c in cands) or "(none)")
            + ("\n\n# Props\n" + "\n".join(_prop_line(p) for p in props) if props else ""))
    body += f"\n\nWrite exactly {len(cands) + len(props)} pick entries, one per id above."
    out = llm.structured(WRITER, body, WRITE_SCHEMA, task="analyst", max_tokens=3000)
    known = {c["id"] for c in cands} | {p["id"] for p in props}
    out["picks"] = [p for p in out.get("picks") or [] if p.get("id") in known]  # ids are the contract; drop anything invented
    return out


# ---------------------------------------------------------------- rendering
def _o(x):
    return "?" if x is None else (f"+{int(x)}" if x > 0 else str(int(x)))


def _g(x):
    return "?" if x is None else f"{x:g}"


def _pct(x):
    return f"{x:.0%}"


def _buy_text(c):
    bp = c.get("buyPoint")
    if c["kind"] == "ml":
        return f"worth it at {_o(matchup.american(c['fairProb'] - matchup.MIN_EDGE))} or better"
    if bp is None:
        return ""
    if c["kind"] == "spread":
        return f"playable to {c['team']} {matchup.fmt_line(bp)}"
    return f"playable to {'O' if c['kind'] == 'over' else 'U'} {_g(bp)}"


CONF = {"strong": ":fire:", "solid": ":white_check_mark:", "lean": ":thinking_face:", "pass": ":no_entry_sign:"}


# The badge can't outrank the math: 'strong'/'solid' need a 3%+ edge, 'lean' needs 1%+.
CAP = {"yes": ("solid", "strong", "lean", "pass"), "lean": ("lean", "pass"), "pass": ("pass",)}


def badge(conf, call):
    allowed = CAP.get(call, ("pass",))
    return conf if conf in allowed else allowed[0]


def render_cand(i, c, pick=None):
    pick = pick or {}
    head = f"*{i}. {c['label']} ({_o(c['price'])})* {CONF[badge(pick.get('confidence'), c['call'])]}"
    nums = f"ours {_pct(c['fairProb'])} vs book {_pct(c['impliedProb'])} · edge {c['edge']:+.1%} · {_buy_text(c)}"
    out = f"{head}\n      {nums}" + (f"\n      _{pick['why']}_" if pick.get("why") else "")
    return out + (f"\n      :warning: {pick['risk']}" if pick.get("risk") else "")


def render_prop(p, why=None):
    adj = f" · vs {p['oppAdj']['oppValue']:.0f} allowed/g (x{p['oppAdj']['factor']})" if p.get("oppAdj") else ""
    last5 = ", ".join(f"{v:g}" for v in p["last5"])
    out = (f"*{p['player']} {p['label']}*: projects *{p['mu']:g}* (±{p['sd']:g}; season {p['seasonAvg']:g}, last 5: {last5}){adj}\n"
           f"      I'd take the *over up to {_g(p['buyOver'])}* or the *under from {_g(p['buyUnder'])}*. Give me the line + price and I'll confirm.")
    return out + (f"\n      _{why}_" if why else "")


FOOTER = "_Book line nudged toward ESPN's projection + recent form. Tuning mode, so trust it about as much as a bozo._"


def _split(text, limit=3500):
    """Slack caps a message; break on blank lines."""
    parts, cur = [], ""
    for block in text.split("\n\n"):
        if cur and len(cur) + len(block) > limit:
            parts.append(cur)
            cur = ""
        cur = f"{cur}\n\n{block}" if cur else block
    return parts + ([cur] if cur else [])


# ---------------------------------------------------------------- answering
def _dates(req, ctx):
    today = datetime.now(TZ).date()
    sport = req.get("sport") or ctx.get("sport") or "NFL"
    lo, hi = matchup.window(today, sport)
    d0 = req.get("dateFrom") or ctx.get("dateFrom") or lo.isoformat()
    d1 = req.get("dateTo") or req.get("dateFrom") or ctx.get("dateTo") or hi.isoformat()
    return sport, d0, max(d0, d1)


def _slim(c):
    return {k: c[k] for k in ("id", "kind", "team", "label", "line", "price", "fairProb", "lever", "eventId", "game", "league") if k in c}


def _best_per_game(cands):
    best = {}
    for c in cands:
        if c["edge"] > 0 and (c["eventId"] not in best or c["edge"] > best[c["eventId"]]["edge"]):
            best[c["eventId"]] = c
    return sorted(best.values(), key=lambda c: -c["edge"])


PROP_GAMES = 8   # the props board looks at this many games at most (each one pulls a few game logs)
PROP_SHOWN = 6   # and shows this many props
MIN_SHOWN = 3  # a slate answer tops up with leans until it shows at least this many bets


def _leans(cands, picks, k):
    """The closest-to-value bet in each game that didn't make the picks, best first."""
    if k <= 0:
        return []
    taken = {c["eventId"] for c in picks}
    best = {}
    for c in cands:
        if c["eventId"] not in taken and (c["eventId"] not in best or c["edge"] > best[c["eventId"]]["edge"]):
            best[c["eventId"]] = c
    return sorted(best.values(), key=lambda c: -c["edge"])[:k]


def _leader_props(d, sport):
    """The obvious props for a game: each side's passing/rushing/receiving leader (NFL) or scoring leader."""
    want = {"passingYards": "pass_yds", "rushingYards": "rush_yds", "receivingYards": "rec_yds",
            "points": "points", "pointsPerGame": "points", "strikeouts": "strikeouts"}
    out = []
    for abbr, rows in (d.get("leaders") or {}).items():
        opp = d["away"]["abbr"] if abbr == d["home"]["abbr"] else d["home"]["abbr"]
        q = (d.get("qbs") or {}).get(abbr) or {}
        for l in rows:
            key = want.get(l["cat"])
            if not key:
                continue
            if key == "pass_yds" and q.get("change"):
                if not q.get("expectedId"):
                    continue  # nobody we can name is starting: no QB prop
                l = {**l, "id": q["expectedId"], "name": q["expected"]}
            try:
                p = matchup.project_prop(d, {"id": l["id"], "name": l["name"], "team": abbr}, key, (d.get("stats") or {}).get(opp))
            except Exception:
                log.exception("leader prop failed %s", l)
                p = None
            if p:
                p["id"] = f"{d['id']}:prop:{l['id']}:{key}"
                out.append(p)
    return out


def _find_prop(req, ctx, sport, d0, d1):
    """-> (dossier, projection) for the requested player stat, searching the thread's games first."""
    name, key = req.get("player"), req.get("stat")
    if not name or not key:
        return None, None
    found = matchup.slate(sport, d0, d1, req.get("teams") or None)

    def look(g):
        teams = {("home" if t["home"] else "away"): t for t in g["teams"]}
        return (g, matchup.find_athlete(g["league"], teams, name)) if len(teams) == 2 else (g, None)

    with ThreadPoolExecutor(8) as ex:
        hits = [(g, a) for g, a in ex.map(look, found) if a]
    if not hits:
        return None, None
    # best name match wins; ties go to a game already discussed in this thread
    seen = {g["id"] for g in ctx.get("games") or []}
    g, athlete = max(hits, key=lambda h: (h[1]["score"], h[0]["id"] in seen))
    d = matchup.dossier(g["league"], g["id"])
    opp = d["away"]["abbr"] if athlete["team"] == d["home"]["abbr"] else d["home"]["abbr"]
    p = matchup.project_prop(d, athlete, key, (d.get("stats") or {}).get(opp))
    if p:
        p["id"] = f"{d['id']}:prop:{athlete['id']}:{key}"
    return d, p
    return None, None


def _confirm(req, ctx, sport, d0, d1):
    line, price = req.get("line"), req.get("odds") if req.get("odds") is not None else -110
    if ctx.get("parlay") and req.get("odds") is not None and (req.get("betKind") == "parlay" or (line is None and not req.get("betKind"))):
        pl = ctx["parlay"]
        edge, ev, call = matchup.verdict(pl["fairProb"], price)
        note = " Correlated legs hit together more often than this, so treat it as a floor." if pl.get("correlated") else ""
        return (f"*{pl['label']} at {_o(price)}*: we have it hitting {_pct(pl['fairProb'])} vs {_pct(odds.implied_prob(price))} implied "
                f"→ edge {edge:+.1%}, EV {ev:+.1%} per $ → *{_call(call)}*.{note}")
    if line is None and req.get("betKind") not in ("ml", "spread", "over", "under") and not req.get("claim"):
        return "Give me the line too (e.g. `255.5 -115` or `KC -2.5 -110`) and I'll run it."
    kind = req.get("betKind") or ("prop" if req.get("player") or ctx.get("ask") == "prop" else None)
    if kind == "prop" or req.get("player"):
        prop = None
        if req.get("player"):
            prop = next((p for p in ctx.get("props", []) if matchup._name_score(req["player"], p["player"]) >= 0.75
                         and (not req.get("stat") or p["key"] == req["stat"])), None)
            if not prop:
                _, prop = _find_prop(req, ctx, sport, d0, d1)
        elif ctx.get("props"):
            prop = ctx["props"][-1]
        if not prop:
            return "I couldn't tell which player prop you mean. Name the player and stat."
        sides = [req["side"]] if req.get("side") else ["over", "under"]
        rows = []
        for side in sides:
            p = matchup.prop_prob(prop, line, side)
            edge, ev, call = matchup.verdict(p, price)
            rows.append((edge, f"*{prop['player']} {side} {line:g} {prop['label']} ({_o(price)})*: ours {_pct(p)} vs {_pct(odds.implied_prob(price))} implied "
                                f"→ edge {edge:+.1%}, EV {ev:+.1%} per $ → *{_call(call)}*"))
        rows.sort(key=lambda r: -r[0])
        return "\n".join(r[1] for r in (rows if req.get("side") else rows[:1])) + f"\n      (projection {prop['mu']:g} ± {prop['sd']:g})"
    team = (req.get("betTeam") or (req.get("teams") or [None])[0] or "").upper()
    pool = ctx.get("cands") or []
    if not pool:
        ds = matchup.dossiers(matchup.slate(sport, d0, d1, req.get("teams") or None)[:4])
        pool = [_slim(c) for d in ds for c in matchup.candidates(d)]
        ctx.setdefault("cands", pool)
    match = [c for c in pool if (kind is None or c["kind"] == kind) and (c["kind"] in ("over", "under") or (c.get("team") or "").upper() == team)]
    if kind in ("over", "under") and team:
        match = [c for c in match if team in c["game"].upper()] or match
    if not match and team:
        # a team the thread hasn't looked at yet: go get its game
        ds = matchup.dossiers(matchup.slate(sport, d0, d1, [team])[:1])
        extra = [_slim(c) for d in ds for c in matchup.candidates(d)]
        ctx["cands"] = pool + extra
        match = [c for c in extra if (kind is None or c["kind"] == kind) and (c["kind"] in ("over", "under") or (c.get("team") or "").upper() == team)]
    if not match:
        return "I couldn't match that to a game I've looked at. Say the team and bet type (e.g. `KC -2.5 -110`)."
    c = match[0]
    if line is None and c["kind"] != "ml":
        line = c["line"]
        price = req["odds"] if req.get("odds") is not None else c["price"]
    p = matchup.prob_at(c["lever"], line if c["kind"] != "ml" else None)
    edge, ev, call = matchup.verdict(p, price)
    what = c["label"].rsplit(" ", 1)[0] + (f" {matchup.fmt_line(line)}" if c["kind"] == "spread" else f" {line:g}" if line is not None else "")
    math = f"*{what} ({_o(price)})*: ours {_pct(p)} vs {_pct(odds.implied_prob(price))} implied → edge {edge:+.1%}, EV {ev:+.1%} per $ → *{_call(call)}*"
    return _check_claim(req, c, math) if req.get("claim") else math


CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string", "description": "2-4 sentences answering their point head-on with the data: does it confirm it, "
                   "contradict it, or can't the data tell? Quote the numbers that settle it."},
        "modelSees": {"type": "string", "enum": ["yes", "partly", "no"],
                      "description": "Does OUR number already account for their point?"},
        "impact": {"type": "string", "description": "1-2 sentences: what their point does to our number and the call, in plain words."},
    },
    "required": ["answer", "modelSees", "impact"],
}

CHECKER = ("You are the Bozo Bet group's sharp friend checking a bettor's reasoning. They asked about a bet and gave a reason. "
           "Answer THEIR point first, using only the data given. How our number is built: the book's no-vig line nudged toward a model "
           "(ESPN's win projection 60%, points-for/against form 40%: 70% full season, 30% last 5). ESPN's projection rates QBs; our form "
           "numbers don't know who played QB. When 'model sources' says points form was dropped for a QB change, our number already "
           "leans only on ESPN + the market for that. The market always knows the news, so 'the book already priced it' is often the "
           "honest answer. Be direct, a little sarcastic, never invent facts. Slack mrkdwn only.")


def _check_claim(req, c, math):
    """They gave a reason ('backup QB'): check it against the data and say whether our number already sees it."""
    try:
        d = matchup.dossier(c["league"], c["eventId"])
        full = next((x for x in matchup.candidates(d) if x["id"] == c["id"]), None)
    except Exception:
        log.exception("claim dossier failed %s", c.get("eventId"))
        return math
    mdl = (full or {}).get("model") or {}
    body = (f"Their point: {req['claim']}\nBet: {c['label']}\nMath: {math}\n"
            f"Model sources: {', '.join(mdl.get('sources') or []) or 'none'}; our home margin {mdl.get('ourMargin')} vs book {mdl.get('marketMargin')}"
            f"; our total {mdl.get('ourTotal')}\n\n" + _game_brief(d, matchup.ranks([d])))
    try:
        out = llm.structured(CHECKER, body, CHECK_SCHEMA, task="analyst", max_tokens=700)
    except Exception:
        log.exception("claim check failed")
        return math
    sees = {"yes": "already in our number", "partly": "partly in our number", "no": "not in our number"}[out["modelSees"]]
    return f"{out['answer']}\n\n{math}\n:brain: *Your point is {sees}.* {out['impact']}"


WHY_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string", "description": "2-4 sentences answering exactly what they asked, from the facts given. "
                              "If the facts can't answer part of it, say so."}},
    "required": ["answer"],
}

WHY = ("You answer one question about one betting line for the Bozo Bet group. Use ONLY the facts given, answer exactly what was asked, "
       "a little sarcasm is fine. Don't list other bets or props. If a fact is missing (e.g. a QB with no starts), say we don't know.")


def _r(x):
    return "?" if x is None else f"{x:.1f}"


def _fmt_m(team_margin, team):
    """Margin from `team`'s view -> 'CAR by 3.9' / 'PIT by 1.2'."""
    return f"{team} by {abs(team_margin):.1f}" if team_margin >= 0 else f"other side by {abs(team_margin):.1f}"


def _explain(text, req, ctx, sport, d0, d1, new):
    teams = req.get("teams") or ([req["betTeam"]] if req.get("betTeam") else None)
    found = matchup.slate(sport, d0, d1, teams)
    if not found and ctx.get("games"):
        found = [{"league": g["league"], "id": g["id"]} for g in ctx["games"][:1]]
    if not found:
        return ["Which game? Name a team."], new
    d = matchup.dossiers(found[:1])
    if not d:
        return ["Couldn't load that game from ESPN. Try again in a minute."], new
    d = d[0]
    cands = matchup.candidates(d)
    h, a = d["home"]["abbr"], d["away"]["abbr"]
    team = (req.get("betTeam") or (teams or [None])[0] or "").upper()
    team = team if team in (h, a) else None
    kind = req.get("betKind") if req.get("betKind") in ("spread", "ml", "over", "under") else "spread"
    c = next((x for x in cands if x["kind"] == kind and (kind in ("over", "under") or x["team"] == (team or h))), None) \
        or next((x for x in cands if x["kind"] == "spread"), None)
    new["games"] = [{"id": d["id"], "name": d["name"], "league": d["league"]}]
    new["cands"] = [_slim(x) for x in cands]
    mk = d.get("market") or {}
    if not c:
        return [f"No line posted for {d['name']} yet, so there's nothing to explain."], new
    m = c["model"]
    view = c["team"] or h
    sgn = 1 if view == h else -1  # model margins are from the home view
    facts, lines = [], []

    # 1. the line
    opened = f"; {mk['favoriteAtOpen']} was favored when it opened" if mk.get("favoriteAtOpen") else ""
    lines.append(f"*Book ({mk.get('book') or 'ESPN'}):* {mk.get('details')}, total {mk.get('total')}{opened}")

    # 2. our number and what's in it
    if kind in ("over", "under"):
        lines.append(f"*Our total:* {m.get('ourTotal')} vs book {c['line']}")
    else:
        ours = m.get("ourMargin")
        lines.append(f"*Our number:* {_fmt_m(sgn * ours, view)} vs book {_fmt_m(sgn * m['marketMargin'], view)} "
                     f"(we start at the book and move {matchup.MODEL_WEIGHT:.0%} toward our model)")
        for p in m.get("parts") or []:
            what = ("ESPN's win projection, as a margin. ESPN's model rates both offenses, defenses and the QBs"
                    if p["source"] == "ESPN projection" else "points scored vs allowed, both teams (70% season, 30% last 5)")
            lines.append(f"   • {p['source']} ({p['weight']:.0%}): {_fmt_m(sgn * p['margin'], view)}: {what}")
        for src in m.get("sources") or []:
            if src.startswith("points form dropped"):
                lines.append(f"   • points form: *switched off*: {src.split('(', 1)[-1].rstrip(')')}, so season scoring says little about this game")
    lines.append("*Not in our number* (context only): yards, sack rate, red zone, turnovers, weather, non-QB injuries")

    # 3. offense / defense
    rk = matchup.ranks([d])
    for abbr in (a, h):
        f = (d.get("form") or {}).get(abbr) or {}
        st = (d.get("stats") or {}).get(abbr) or {}
        lines.append(f"*{abbr}* {f.get('record', '?')}: scores {_r(f.get('pf'))} (last 5: {_r(f.get('pf5'))}), allows {_r(f.get('pa'))} (last 5: {_r(f.get('pa5'))})"
                     + (f" · {st.get('totalYards'):g} yds/g" if st.get("totalYards") is not None else "")
                     + (f", allows {st.get('totalYardsAllowed') or st.get('yardsAllowed'):g}" if (st.get('totalYardsAllowed') or st.get('yardsAllowed')) else ""))
    # 4. QBs and injuries that matter
    for abbr in (a, h):
        q = (d.get("qbs") or {}).get(abbr)
        if q:
            starter = q.get("expected") or "unknown"
            note = (f"{q['expectedStarts']} of the last {len(q['recent'])} starts" if q.get("expected") else "nobody healthy we can name")
            lines.append(f"*{abbr} QB:* {starter} expected ({note}; depth chart: {', '.join(q.get('depth') or []) or '?'})"
                         + ("  :rotating_light: QB change" if q.get("change") else ""))
        out = [i for i in (d.get("injuries") or {}).get(abbr, []) if i["status"] in ("Out", "Doubtful")]
        if out:
            lines.append(f"   {abbr} out/doubtful: " + ", ".join(f"{i['name']} {i['pos']} ({i['status']})" for i in out[:6]))

    edge = f"{c['label']} ({_o(c['price'])}): ours {_pct(c['fairProb'])} vs book {_pct(c['impliedProb'])} → edge {c['edge']:+.1%}"
    facts = "\n".join(lines) + f"\n{edge}\n\nRaw game data:\n" + _game_brief(d, rk)
    try:
        w = llm.structured(WHY, f"Question: {text}\n\nFacts:\n{facts}", WHY_SCHEMA, task="analyst", max_tokens=500)
        top = w["answer"]
    except Exception:
        log.exception("why writer failed")
        top = f"Here's what goes into {c['label']}:"
    msg = f"{top}\n\n" + "\n".join(lines) + f"\n\n*{edge}* → {_call(c['call'])}"
    return _split(msg), new


def _call(c):
    return {"yes": "yes, bet it", "lean": "lean yes, thin", "pass": "pass"}[c]


def answer(text, req, ctx):
    """-> (messages, new ctx)"""
    ask = req.get("ask")
    if ask == "help":
        return [HELP], ctx
    if ask == "chat":
        return [req.get("reply") or HELP], ctx
    sport, d0, d1 = _dates(req, ctx)
    new = {**ctx, "ask": ask if ask != "confirm" else ctx.get("ask", "confirm"), "sport": sport, "dateFrom": d0, "dateTo": d1}
    if ask == "confirm":
        return [_confirm(req, new, sport, d0, d1)], new

    if ask == "why":
        return _explain(text, req, ctx, sport, d0, d1, new)
    if ask == "prop" and not req.get("player"):
        return _props_board(text, req, ctx, sport, d0, d1, new)
    if ask == "prop":
        d, p = _find_prop(req, ctx, sport, d0, d1)
        if not p:
            who = req.get("player") or "that player"
            return [f"Couldn't find {who} ({req.get('stat') or 'stat?'}) in {sport} games {d0}..{d1}, or not enough games logged. "
                    "Try naming the team or the stat."], new
        new["props"] = [x for x in ctx.get("props", []) if x["id"] != p["id"]] + [p]
        new["games"] = ctx.get("games") or [{"id": d["id"], "name": d["name"], "league": d["league"]}]
        msg = render_prop(p)
        if req.get("line") is not None:
            msg += "\n" + _confirm({**req, "betKind": "prop"}, new, sport, d0, d1)
        inj = next((i for i in (d.get("injuries") or {}).get(p["team"], []) if matchup._name_score(p["player"], i["name"]) >= 0.9), None)
        if inj:
            msg = f":rotating_light: {p['player']} is listed *{inj['status']}* ({inj['detail']}).\n" + msg
        return [msg], new

    teams = req.get("teams") or None
    found = matchup.slate(sport, d0, d1, teams)
    if not found:
        return [f"No upcoming {sport} games {d0}..{d1}" + (f" for {', '.join(teams)}" if teams else "") + ". Started games are skipped."], new
    if ask in ("game", "sgp"):
        found = found[:2]
    ds = matchup.dossiers(found)
    cands = [c for d in ds for c in matchup.candidates(d)]
    new["games"] = [{"id": d["id"], "name": d["name"], "league": d["league"]} for d in ds]
    new["cands"] = [_slim(c) for c in cands]
    by_id = {c["id"]: c for c in cands}

    if ask in ("game", "sgp"):
        props = [p for d in ds for p in _leader_props(d, sport)]
        new["props"] = props
        shown = sorted(cands, key=lambda c: -c["edge"])
        if ask == "sgp":
            msgs, new["parlay"] = _sgp(text, ds, shown, props)
            return msgs, new
        w = write(text, ds, shown, props)
        msg = [f"*{w['headline']}*\n{w['take']}"]
        why = {p["id"]: p for p in w["picks"]}
        for i, c in enumerate(shown, 1):
            if c["edge"] > 0 or c["id"] in why:
                msg.append(render_cand(i, c, why.get(c["id"])))
        for p in props:
            msg.append(render_prop(p, why.get(p["id"], {}).get("why")))
        if w.get("watch"):
            msg.append(":eyes: " + " · ".join(w["watch"]))
        msg.append(FOOTER)
        _log(shown[:2], text)
        return _split("\n\n".join(msg)), new

    best = _best_per_game(cands)
    if ask == "parlay":
        n = max(2, min(req.get("legs") or 3, 6))
        legs = [c for c in best if c["edge"] >= 0.01][:n]
        if len(legs) < 2:
            return ["Not enough games with an edge to build a parlay. Honestly the board looks efficient."], new
        w = write(text, ds, legs)
        why = {p["id"]: p for p in w["picks"]}
        pl = matchup.parlay(legs)
        msg = [f"*{w['headline']}*\n{w['take']}"] + [render_cand(i, c, why.get(c["id"]))
                                                    for i, c in enumerate(legs, 1)]
        msg.append(f":ticket: *{len(legs)}-leg parlay*: book ≈ {_o(pl['price'])}, fair {_o(pl.get('fairPrice'))} "
                   f"(hits {_pct(pl['fairProb'])}) · EV {pl['ev']:+.1%} per $. Every leg's vig compounds, so the slip price is the truth.")
        msg.append(FOOTER)
        new["parlay"] = {"label": f"{len(legs)}-leg parlay", "fairProb": pl["fairProb"], "legs": [c["label"] for c in legs]}
        _log(legs, text)
        return _split("\n\n".join(msg)), new

    n = max(1, min(req.get("count") or 5, 10))
    picks = [c for c in best if c["edge"] >= 0.01][:n]
    thin = not picks
    if thin:  # flat board: still show the closest things to value, labeled as such
        picks = sorted(cands, key=lambda c: -c["edge"])[:min(n, 3)]
    leans = [] if thin else _leans(cands, picks, MIN_SHOWN - len(picks))
    note = (" [NOTE: nothing clears a 1% edge; these are just the closest to value, so say so]" if thin else
            f" [NOTE: only {len(picks)} bet(s) clear a 1% edge; ids {', '.join(c['id'] for c in leans)} are leans below that, "
            "so frame them as leans and point at the number they need]" if leans else "")
    w = write(text + note, ds, picks + leans)
    why = {p["id"]: p for p in w["picks"]}
    rank = {p["id"]: i for i, p in enumerate(w["picks"])}
    order = lambda group: sorted(group, key=lambda c: rank.get(c["id"], len(rank)))
    msg = [f"*{w['headline']}*\n{w['take']}"]
    if thin:
        msg.append(f":zzz: Nothing in these {len(ds)} games beats the book by 1%+. Closest to value:")
    msg += [render_cand(i, c, why.get(c["id"])) for i, c in enumerate(order(picks), 1)]
    if leans:
        msg.append(":thinking_face: *Leans* (under a 1% edge at today's price: only at a better number)")
        msg += [render_cand(i, c, why.get(c["id"])) for i, c in enumerate(order(leans), len(picks) + 1)]
    if w.get("watch"):
        msg.append(":eyes: " + " · ".join(w["watch"]))
    msg.append(FOOTER)
    _log(picks, text)
    return _split("\n\n".join(msg)), new


def _script(d, cands):
    """-> (side, total) candidates the model leans toward for this game, by its own numbers vs the market (not edge after juice)."""
    game = [c for c in cands if c["eventId"] == d["id"]]
    mdl = game[0]["model"] if game else {}
    side = total = None
    if mdl.get("marketMargin") is not None:
        team = d["home"]["abbr"] if mdl["margin"] >= mdl["marketMargin"] else d["away"]["abbr"]
        side = next((c for c in game if c["kind"] == "spread" and c["team"] == team), None)
    mk_total = next((c["line"] for c in game if c["kind"] in ("over", "under")), None)
    if mdl.get("total") is not None and mk_total is not None:
        total = next((c for c in game if c["kind"] == ("over" if mdl["total"] > mk_total else "under")), None)
    return side, total


def _fits(d, props, side, total):
    """-> [(prop, 'over'|'under')] for props that ride the same game script as the side/total."""
    fits = []
    for p in props:
        if p["eventId"] != d["id"]:
            continue
        if total and total["kind"] == "over" and p["key"] in ("pass_yds", "rec_yds", "points"):
            fits.append((p, "over"))
        elif side and p["team"] == side["team"] and p["key"] == "rush_yds":
            fits.append((p, "over"))  # the side we like should be running the clock late
        elif total and total["kind"] == "under" and p["key"] in ("pass_yds",):
            fits.append((p, "under"))
    return fits


def _sidelined(d, p):
    """The player's injury entry if he's Out/Doubtful (no point projecting a prop he won't play)."""
    inj = next((i for i in (d.get("injuries") or {}).get(p["team"], []) if matchup._name_score(p["player"], i["name"]) >= 0.9), None)
    return inj if inj and (inj.get("status") or "").lower() in ("out", "doubtful", "injured reserve") else None


def _props_board(text, req, ctx, sport, d0, d1, new):
    """'what about props?' with no player named: props that fit each game's script, for the thread's games (or the slate)."""
    found = matchup.slate(sport, d0, d1, req.get("teams") or None)
    ids = {g["id"] for g in ctx.get("games") or []}
    if ids and not req.get("teams"):
        found = [g for g in found if g["id"] in ids] or found
    if not found:
        return [f"No upcoming {sport} games {d0}..{d1} to pull props from."], new
    ds = matchup.dossiers(found[:PROP_GAMES])
    cands = [c for d in ds for c in matchup.candidates(d)]
    with ThreadPoolExecutor(4) as ex:
        per_game = list(ex.map(lambda d: _leader_props(d, sport), ds))
    picks = []
    for d, props in zip(ds, per_game):
        props = [p for p in props if not _sidelined(d, p)]
        side, total = _script(d, cands)
        fits = _fits(d, props, side, total)
        lean_txt = " and ".join(c["label"] for c in (side, total) if c)
        fits = [({**p, "script": lean_txt}, sd) for p, sd in fits]
        # strongest matchup first: how far the projection sits from the player's own season average, in the script's direction
        lean = lambda f: (f[0]["mu"] - f[0]["seasonAvg"]) / max(f[0]["sd"], 1) * (1 if f[1] == "over" else -1)
        picks += sorted(fits, key=lean, reverse=True)[:2]
    if not picks:
        return ["Nothing on the props side lines up with a game script I like here. Name a player and stat and I'll project it anyway."], new
    picks = picks[:PROP_SHOWN]
    note = (" [PROPS BOARD: these props ride the game script the model leans toward (its side/total vs the market). "
            "Each prop's 'why' should tie it to that game's lean and the matchup. No book prices yet, so no edge claims.]")
    w = write(text + note, ds, [], [{**p, "sgpSide": sd} for p, sd in picks])
    why = {p["id"]: p for p in w["picks"]}
    msg = [f"*{w['headline']}*\n{w['take']}"]
    for i, (p, sd) in enumerate(picks, 1):
        bp = p["buyOver"] if sd == "over" else p["buyUnder"]
        pk = why.get(p["id"]) or {}
        msg.append(f"*{i}. {p['player']} {sd.upper()} {p['label']}* ({p['team']}): projects *{p['mu']:g}* "
                   f"(season {p['seasonAvg']:g}) · playable {'up to' if sd == 'over' else 'from'} *{_g(bp)}*"
                   + (f"\n      _{pk['why']}_" if pk.get("why") else "") + (f"\n      :warning: {pk['risk']}" if pk.get("risk") else ""))
    msg.append("Give me a line + price (e.g. `Allen 245.5 -115`) and I'll confirm it.")
    msg.append(FOOTER)
    new["props"] = [p for p, _ in picks]
    new["games"] = [{"id": d["id"], "name": d["name"], "league": d["league"]} for d in ds]
    return _split("\n\n".join(msg)), new


def _sgp(text, ds, cands, props):
    """Same-game parlay: the side and the total the model likes, plus props that fit the same game script."""
    d = ds[0]
    side, total = _script(d, cands)
    legs = [c for c in (side, total) if c]
    fits = _fits(d, props, side, total)[:3]
    script = (f" [SGP: the game script is {side['label'] if side else '?'} + {total['label'] if total else '?'}. Judge each leg by how it fits "
              "that script and say what has to happen for it to cash. Standalone edge matters less here.]")
    w = write(text + script, ds, legs, [{**p, "sgpSide": sd} for p, sd in fits])
    why = {p["id"]: p for p in w["picks"]}
    msg = [f"*{w['headline']}*\n{w['take']}"]
    msg += [render_cand(i, c, why.get(c["id"])) for i, c in enumerate(legs, 1)]
    for i, (p, side_) in enumerate(fits, len(legs) + 1):
        bp = p["buyOver"] if side_ == "over" else p["buyUnder"]
        msg.append(f"*{i}. {p['player']} {side_} {p['label']}* (playable {'up to' if side_ == 'over' else 'from'} {_g(bp)}; projects {p['mu']:g})"
                   + (f"\n      _{why[p['id']]['why']}_" if p["id"] in why else ""))
    probs = [c["fairProb"] for c in legs] + [matchup.prop_prob(p, p["buyOver"] if s == "over" else p["buyUnder"], s) for p, s in fits]
    fair = 1.0
    for x in probs:
        fair *= x
    msg.append(f":link: If they were independent this hits {_pct(fair)} (fair {_o(matchup.american(fair))}). They're correlated on purpose, "
               "so the book's SGP price will be shorter than the legs multiplied. Paste me the SGP price and I'll tell you if it's worth it.")
    msg.append(FOOTER)
    _log(legs, text)
    return _split("\n\n".join(msg)), {"label": f"{d['name']} SGP", "fairProb": round(fair, 4), "correlated": True}


def _log(cands, text):
    """Every suggestion is saved so we can grade it later (result + closing line)."""
    try:
        db.put_analyst_picks([{"id": c["id"], "label": c["label"], "kind": c["kind"], "team": c.get("team"), "line": c.get("line"),
                               "price": c["price"], "fairProb": c["fairProb"], "edge": c["edge"], "eventId": c["eventId"],
                               "league": c["league"], "game": c["game"], "start": c.get("start"), "request": text[:300]} for c in cands])
    except Exception:
        log.exception("couldn't log analyst picks")


def clean(text):
    return re.sub(r"<@[A-Z0-9]+>", "", text or "").strip()


def handler(event, context):
    ch, thread = event["channel"], event.get("threadTs") or event["ts"]
    from . import apphub_usage

    llm.CALLER.set({"slack_user": event.get("user"), "slack_team": event.get("team")})
    apphub_usage.event(app="bozobet", action="slack_message", slack_user=event.get("user"), slack_team=event.get("team"))
    text = clean(event.get("text"))
    if event.get("kind") == "feedback":
        slack.post(ch, file_feedback(event), thread_ts=thread)
        return
    ctx = db.get_analyst_thread(ch, thread) or {}
    try:
        req = route(text, ctx) if text else {"ask": "help"}
        log.info("analyst request %s", req)
        if req.get("ask") == "bug":  # "can you file this?" phrasings the regex doesn't catch
            slack.post(ch, file_feedback({**event, "threadTs": event.get("threadTs") if event.get("threadTs") != event["ts"] else None}),
                       thread_ts=thread)
            return
        if req.get("ask") in ("picks", "game", "why", "parlay", "sgp"):
            slack.post(ch, ":mag: Pulling lines, injuries and form…", thread_ts=thread)
        messages, ctx = answer(text, req, ctx)
    except Exception as e:
        log.exception("analyst failed")
        slack.post(ch, ":warning: I tripped over that one. Details are in #ops.", thread_ts=thread)
        slack.ops_error("analyst", e)
        return
    for m in messages:
        slack.post(ch, m, thread_ts=thread)
    db.put_analyst_thread(ch, thread, {**ctx, "updatedAt": now_iso()})
