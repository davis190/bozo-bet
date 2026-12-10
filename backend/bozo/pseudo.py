"""Weekly public pseudonyms. Color + slot never change, so the group always knows who's who."""
import logging
import random

from . import db, llm, slack
from .bets import counted_legs
from .util import ApiError

log = logging.getLogger()

# Used when Bedrock is unavailable: adjective + noun, still dumb, still anonymous
_ADJ = ["Chalky", "Sweaty", "Busted", "Backdoor", "Degenerate", "Parlay-Brained", "Unhinged", "Sharp-ish", "Fading", "Tilted"]
_NOUN = ["Clown", "Gambler", "Square", "Bookie's Friend", "Lock Merchant", "Prop Goblin", "Underdog", "Casino Regular", "Sweat Lord"]


def _fallback(players):
    rng = random.Random()
    used = set()
    out = {}
    for p in players:
        while True:
            name = f"{rng.choice(_ADJ)} {rng.choice(_NOUN)}"
            if name not in used:
                used.add(name)
                out[p["id"]] = name
                break
    return out


def blocked(name, real, banned=None):
    """True when a pseudonym is empty, contains a real name, or uses one of the player's banned words."""
    n = (name or "").lower()
    return not n or any(r in n for r in real) or any(w.strip().lower() in n for w in banned or [] if w.strip())


def describe(leg):
    """A leg as the name writer sees it: the pick, who it was against, how it ended and by how much.
    'Dolphins +15 (MIA @ DEN): lost, missed by 18, Final · DEN 34 – MIA 6'"""
    en, live = leg.get("enrichment") or {}, leg.get("live") or {}
    abbrs = (en.get("game") or "").split(" vs ") if en.get("game") else []
    side = (en.get("teams") or [None])[0] if len(en.get("teams") or []) == 1 else None
    opp = next((a for a in abbrs if a != side), None) if side in abbrs else None
    game = (f"{side} @ {opp}" if en.get("homeAway") == "Road" else f"{side} vs {opp}") if opp else " vs ".join(abbrs)
    result = {"W": "won", "L": "lost", "P": "pushed"}.get(leg.get("result"), "pending")
    bits = [result]
    m = en.get("margin")
    if m and leg.get("result") in ("W", "L"):
        bits.append(f"cleared by {m:g}" if m > 0 else f"missed by {-m:g}")
    if str(live.get("detail") or "").startswith("Final"):
        bits.append(live["detail"].split(" (line")[0])
    return f"{leg['text']}{f' ({game})' if game else ''}: {', '.join(bits)}"


def regenerate(only=None):
    players = [p for p in db.list_players() if p.get("active") and (not only or p["id"] in only)]
    bets = [b for b in db.all_data() if b["kind"] == "bozo"][-6:]
    ctx = []
    for p in players:
        recent = [describe(l) for b in bets for l in counted_legs(b) if l["playerId"] == p["id"]]
        ctx.append({"id": p["id"], "recent": recent or ["no recent bets - a mystery bozo"],
                    "roastLevel": p.get("roastLevel"), "bannedWords": p.get("bannedWords")})
    try:
        picks = llm.pseudonyms(ctx)
    except ApiError as e:
        log.warning("pseudonyms: LLM unavailable (%s), using fallback", e.message)
        picks = {pid: {"name": n, "why": "random fallback (model unavailable)"} for pid, n in _fallback(players).items()}
    real = {p["name"].lower() for p in db.list_players()}
    out = {}
    for p in players:
        pick = picks.get(p["id"]) or {}
        name, why = pick.get("name"), pick.get("why") or ""
        # Never leak a real name or use a word the player vetoed, even if the model slips one in
        if blocked(name, real, p.get("bannedWords")):
            why = f"random fallback (model's pick {name!r} used a real name or banned word)" if name else "random fallback (model skipped them)"
        tries = 0
        while blocked(name, real, p.get("bannedWords")) and tries < 50:
            name = _fallback([p])[p["id"]]
            tries += 1
        p["pseudonym"] = name
        db.put_player(p)
        out[p["id"]] = {"name": name, "why": why}
    return out


def post_to_ops(names, header=":performing_arts: Weekly public names rerolled:"):
    real = {p["id"]: p["name"] for p in db.list_players()}
    slack.ops(header + "\n" + "\n".join(f"• {real.get(pid, pid)} → *{n['name']}*" + (f"\n    _{n['why']}_" if n["why"] else "")
                                          for pid, n in names.items()))


def handler(event, context):
    names = regenerate()
    post_to_ops(names)
    return {pid: n["name"] for pid, n in names.items()}
