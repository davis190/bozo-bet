"""Ballot for a bozo vote: the losing legs, shuffled and nameless, each with fact-grounded color commentary.
We vote on the worst bet, not the person, so nothing here may name a player in the group."""
import hashlib
import logging
import re

from . import bets as rules
from . import llm, slack
from .util import now_iso

log = logging.getLogger()

SCHEMA = {
    "type": "object",
    "properties": {"takes": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "label": {"type": "string", "description": "The ballot label exactly as given, e.g. 'Bet A'"},
            "headline": {"type": "string", "description": "Punchy verdict, max 8 words"},
            "take": {"type": "string", "description": "1-2 sentence roast of the pick"},
        },
        "required": ["label", "headline", "take"]}}},
    "required": ["takes"],
}

SYSTEM = (llm.BET_CONTEXT +
          "The parlay lost and the group is voting on which losing leg was the WORST BET. You write the roast on each "
          "ballot card: a buddy in the group chat dunking on a bad pick. It's a roast first; facts are just the ammo.\n"
          "- 1-2 short sentences, then stop. Land a punchline. No stat recaps.\n"
          "- Use at most one or two facts (the miss, the final number, the odds). Every fact you use must be in the "
          "facts given; never invent stats, injuries, game flow or storylines. Never do math: every number you write "
          "must appear in that bet's facts exactly (the Result line says who won and by how much).\n"
          "- Odds are fine as a plain number ('-175'). Never mention implied probability, percentages, vig, juice math, "
          "closing lines, line movement or what 'the market' thought.\n"
          "- Roast the bet, not the bettor. Never guess who made it; only athletes/teams in the bet get named.\n"
          "- The headline is the joke in 8 words or less.\n"
          "- Nothing hateful or about real-life sensitive topics.")


def _label(i):
    return f"Bet {chr(ord('A') + i)}"


def _order(bet, pids):
    """Stable shuffle so ballot order doesn't give away whose leg is whose (slot order would)."""
    return sorted(pids, key=lambda p: hashlib.sha256(f"{bet['id']}:{p}".encode()).hexdigest())


def _need(line):
    """What a spread asked for in plain words: -3.5 -> 'win by 4 or more', +3.5 -> 'lose by 3 or less'."""
    whole = line == int(line)
    if line < 0:
        return f"win by {int(-line) + (0 if whole else 1)} or more" + (" (a push at exactly that)" if whole else "")
    if line == 0:
        return "win"
    return f"lose by {int(line) - (1 if whole else 0)} or less, or win" if line >= 1 else "win or tie"


def result(leg):
    """The outcome spelled out, so the writer never has to do the math (it got 'won by 0.5' out of DEN -3.5 losing 24-22)."""
    t, live = leg.get("track") or {}, leg.get("live") or {}
    v, kind, line = live.get("value"), t.get("kind"), t.get("line")
    if v is None or not kind:
        return None
    if kind in ("moneyline", "spread"):
        diff = v - (float(line or 0) if kind == "spread" else 0)
        team = t.get("team") or "The side"
        out = f"{team} won by {diff:g}." if diff > 0 else f"{team} lost by {-diff:g}." if diff < 0 else f"{team} tied."
        if kind == "spread" and line is not None:
            out += f" At {float(line):+g} they needed to {_need(float(line))}."
        return out
    if line is None:
        return None
    return f"Final number: {v:g}. Needed {t.get('direction', 'over')} {float(line):g}."


def facts(leg):
    lines = [f"Bet: {leg.get('text')}"]
    if r := result(leg):
        lines.append(f"Result: {r}")
    o = leg.get("odds")
    if o is not None:
        lines.append(f"Odds: {o:+d}")
    if leg.get("sgp"):
        lines.append("Same-game parlay leg")
    live = leg.get("live") or {}
    if live.get("detail"):
        lines.append(f"Final from the tracker: {live['detail']}")
    e = leg.get("enrichment") or {}
    if isinstance(e.get("margin"), (int, float)):
        lines.append(f"Missed by: {abs(e['margin']):g}")
    for k, name in (("game", "Game"), ("dayOfWeek", "Day"), ("slot", "Time slot"), ("homeAway", "Side was"),
                    ("favDog", "Side was the"),
                    ("seasonPhase", "Season"), ("propType", "Prop stat")):
        if e.get(k) not in (None, ""):
            lines.append(f"{name}: {e[k]}")
    if e.get("divisional"):
        lines.append("Divisional game")
    return "\n".join(lines)


def _names(players):
    """What must not show up in the commentary: real names / Slack handles as words, pseudonyms as whole phrases
    (pseudonyms are made of ordinary words like 'The Sloppy Prayer', so their single words are fair game)."""
    words, phrases = set(), set()
    for p in players.values():
        for n in [p.get("name"), *(p.get("slackNames") or [])]:
            words |= {w.lower() for w in re.findall(r"[A-Za-z']{3,}", n or "")}
        if p.get("pseudonym"):
            phrases.add(p["pseudonym"].lower())
    return words, phrases


def _leaks(text, banned, allowed_text):
    words, phrases = banned
    said = {w.lower() for w in re.findall(r"[A-Za-z']{3,}", text)}
    ok = {w.lower() for w in re.findall(r"[A-Za-z']{3,}", allowed_text)}
    return ((said & words) - ok) | {ph for ph in phrases if ph in text.lower()}


MARKET_TALK = re.compile(r"\bmarkets?\b|implied|probabilit|percent|%|\bjuice\b|\bvig\b|closing line|line move|sharps?\b", re.I)
NUMBER = re.compile(r"\d+(?:\.\d+)?")


def _unknown_numbers(text, allowed_text):
    """Numbers the take uses that its facts don't have: the 0.5 in 'won by 0.5', but also the 1 in '1 job'."""
    ok = {float(n) for n in NUMBER.findall(allowed_text)}
    return {n for n in NUMBER.findall(text) if float(n) not in ok}


CHECK_SCHEMA = {"type": "object", "properties": {
    "ok": {"type": "boolean"},
    "problem": {"type": ["string", "null"], "description": "The wrong claim, when ok is false"}}, "required": ["ok"]}


def _fact_check(text, facts_text):
    """Cheap second look when a take has numbers its facts don't: a wrong claim, or just a joke?
    None = fine, else what's wrong. If the checker is down, stay strict."""
    try:
        out = llm.structured(
            "You fact-check a one-line roast of a losing sports bet against the facts it was given. Flag only a factual "
            "claim about this bet or game (score, margin, who won, the line, odds, a stat) that the facts contradict or "
            "don't support. Jokes, exaggeration and figures of speech are fine ('1 job', 'zero chance', 'a 100 times').",
            f"FACTS:\n{facts_text}\n\nROAST:\n{text}", CHECK_SCHEMA, max_tokens=200, task="factcheck")
    except Exception:
        log.exception("fact check failed")
        return "numbers not in its facts (fact check unavailable)"
    return None if out.get("ok") else (out.get("problem") or "a claim not in its facts")


def build(bet, players, model=None):
    """-> ballot list [{playerId, label, text, odds, headline, take}] in shuffled order. Never raises."""
    legs = {l["playerId"]: l for l in rules.counted_legs(bet)}
    pids = _order(bet, [c for c in bet.get("candidates", []) if c in legs])
    ballot = [{"playerId": p, "label": _label(i), "text": legs[p].get("text"), "odds": legs[p].get("odds")} for i, p in enumerate(pids)]
    winners = [l.get("text") for l in legs.values() if l.get("result") == "W"]
    sheet = "\n\n".join(f"[{b['label']}]\n{facts(legs[b['playerId']])}" for b in ballot)
    prompt = (f"Parlay record: {bet.get('record')} at {bet.get('totalOdds') or ''} total odds.\n"
              f"Legs that hit (for context): {'; '.join(winners) or 'none'}\n\nLOSING LEGS ON THE BALLOT:\n\n{sheet}")
    banned, allowed = _names(players), " ".join(l.get("text") or "" for l in legs.values())
    header = f"{bet.get('record')} {bet.get('totalOdds') or ''}"

    def problems(b, t):
        text = t["headline"] + " " + t["take"]
        if _leaks(text, banned, allowed):
            return "it named a group member"
        found = []
        if talk := {m.group(0).lower() for m in MARKET_TALK.finditer(text)}:
            found.append(f"market talk ({', '.join(sorted(talk))})")
        sheet = f"Parlay: {header}\n{facts(legs[b['playerId']])}"
        if _unknown_numbers(text, sheet) and (wrong := _fact_check(text, sheet)):
            found.append(f"it got a fact wrong: {wrong}")
        return "; ".join(found) or None

    todo, why, note = {b["label"]: b for b in ballot}, {}, ""
    for _ in range(2):  # one retry for the cards that broke a rule
        try:
            out = llm.structured(SYSTEM, prompt + note, SCHEMA, model=model, max_tokens=1200, task="commentary")
            takes = {t["label"].strip(): t for t in out.get("takes", [])}
        except Exception as e:
            log.exception("ballot commentary failed for %s", bet.get("id"))
            slack.ops_error(f"Ballot commentary for {bet.get('id')} (ballot posted without it)", e)
            break
        for label, b in list(todo.items()):
            t = takes.get(label)
            if not t:
                continue
            why[label] = problems(b, t)
            if not why[label]:
                b["headline"], b["take"] = t["headline"].strip(), t["take"].strip()
                del todo[label]
        retry = [label for label in todo if why.get(label)]
        if not retry:
            break
        note = ("\n\nRewrite ONLY these, they broke the rules last time: "
                + "; ".join(f"{label} ({why[label]})" for label in retry) + ". Use only numbers from that bet's facts.")
    for label in todo:
        if why.get(label):
            log.warning("dropped commentary for %s: %s", label, why[label])
            slack.ops(f":see_no_evil: Dropped ballot commentary for {label} on {bet.get('id')}: {why[label]}.")
    return ballot


def attach(bet, players):
    """Called when a vote opens: store the ballot on the bet."""
    bet["ballot"] = build(bet, players)
    bet["ballotAt"] = now_iso()
    rules._save_meta(bet)
    return bet["ballot"]
