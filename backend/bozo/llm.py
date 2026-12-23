"""Bedrock helpers. The LLM classifies, extracts and jokes; it never computes stats or money.

Each task routes to its own model so cheap models handle cheap jobs. Defaults are the eval winners
(see evals/); override per task with the LLM_MODELS env var, e.g. '{"parse": "us.amazon.nova-micro-v1:0"}'.
"""
import contextvars
import json
import logging
import os
import re
import time

import boto3
from botocore.config import Config

from . import odds
from .util import ApiError, today_ct

log = logging.getLogger()

HAIKU = "global.anthropic.claude-haiku-4-5-20251001-v1:0"
SONNET = "global.anthropic.claude-sonnet-4-6"
# Picked from evals/results/2026-11-22.md (accuracy first, then cost). <task>_fallback runs when the
# primary model errors or can't produce valid output twice.
DEFAULT_MODELS = {
    "parse": HAIKU,                      # 0.93; interactive and low-volume, so best-accuracy-per-dollar wins
    "slack": "us.amazon.nova-lite-v1:0",  # 0.99, same as Haiku at 1/21 the cost
    "slack_fallback": HAIKU,
    "slip": HAIKU,                       # 0.99; money is on the line
    "slip_fallback": SONNET,             # 1.00; also used when the first read is low-confidence
    "fun": "qwen.qwen3-next-80b-a3b",    # funniest names in human review, 1/8 Haiku's cost
    "fun_fallback": HAIKU,
    "track": HAIKU,                      # tracker agent: leg -> game/stat spec (tool loop over ESPN)
    "commentary": SONNET,                # ballot color commentary; Haiku flipped over/under and invented game flow
    "commentary_fallback": HAIKU,        # in spot checks. Once a vote, so ~1-2c.
    "factcheck": HAIKU,                  # second look at a roast whose numbers aren't in its facts: joke or wrong?
    "scout": SONNET,                     # player scouting reports; picks splits by id, so the numbers stay ours
    "scout_fallback": HAIKU,
    "writer": SONNET,                    # recaps / scouting reports (not yet evaluated)
    "analyst_route": HAIKU,              # Slack message -> typed analyst request
    "analyst": SONNET,                   # analyst write-up; picks candidates by id, numbers stay ours (not yet evaluated)
    "analyst_fallback": HAIKU,
}
MODELS = {**DEFAULT_MODELS, **json.loads(os.environ.get("LLM_MODELS") or "{}")}

_client = None
usage_hook = None  # evals set this to collect (model, usage, latencyMs) per call


def client():
    global _client
    # New accounts have low Bedrock quotas; back off and retry instead of failing the request
    _client = _client or boto3.client("bedrock-runtime", config=Config(retries={"max_attempts": 8, "mode": "adaptive"}, read_timeout=120))
    return _client


# App Hub LLM usage: who is asking (set per request/event) and for which task. Token counts only, never content.
CALLER = contextvars.ContextVar("apphub_caller", default=None)   # {"email": …} or {"slack_user": …, "slack_team": …}
_TASK = contextvars.ContextVar("apphub_task", default=None)


def _hub(model, resp, ok, t0):
    try:
        from . import apphub_usage

        who = CALLER.get() or {}
        apphub_usage.report(app="bozobet", model=model, tokens=apphub_usage.tokens_from(resp or {}),
                            email=who.get("email"), slack_user=who.get("slack_user"), slack_team=who.get("slack_team"),
                            feature=_TASK.get(), ok=ok, latency_ms=int((time.monotonic() - t0) * 1000))
    except Exception:
        log.debug("apphub usage skipped")


def _converse(**kwargs):
    t0 = time.monotonic()
    try:
        resp = client().converse(**kwargs)
    except client().exceptions.AccessDeniedException as e:
        _hub(kwargs["modelId"], None, False, t0)
        raise ApiError(503, f"Bedrock model unavailable: {e}") from e
    except Exception:
        _hub(kwargs["modelId"], None, False, t0)
        raise
    _hub(kwargs["modelId"], resp, True, t0)
    if usage_hook:
        usage_hook(kwargs["modelId"], resp.get("usage", {}), resp.get("metrics", {}).get("latencyMs"))
    return resp


def _tool_input(resp):
    for block in resp["output"]["message"]["content"]:
        if "toolUse" in block:
            return block["toolUse"]["input"]
    return None


def structured(system, content, schema, model=None, max_tokens=2000, task="parse"):
    """Force a single tool call so the answer always parses. `content` is a str or Converse content blocks.
    With no explicit model, a failing primary model falls back to MODELS['<task>_fallback'] if one exists."""
    tok = _TASK.set(task)
    try:
        return _structured_task(system, content, schema, model, max_tokens, task)
    finally:
        _TASK.reset(tok)


def _structured_task(system, content, schema, model, max_tokens, task):
    if model is None:
        fallback = MODELS.get(f"{task}_fallback")
        try:
            return _structured(system, content, schema, MODELS[task], max_tokens)
        except (ApiError, client().exceptions.ModelErrorException) as e:
            if not fallback or getattr(e, "status", 502) == 503:
                raise
            log.warning("structured: %s failed for %s (%s), falling back to %s", MODELS[task], task, e, fallback)
            return _structured(system, content, schema, fallback, max_tokens)
    return _structured(system, content, schema, model, max_tokens)


def _structured(system, content, schema, model, max_tokens):
    if isinstance(content, str):
        content = [{"text": content}]
    tool = {"tools": [{"toolSpec": {"name": "respond", "description": "Return the answer", "inputSchema": {"json": schema}}}]}
    base = dict(modelId=model, messages=[{"role": "user", "content": content}], inferenceConfig={"maxTokens": max_tokens})
    try:
        resp = _converse(system=[{"text": system}], toolConfig={**tool, "toolChoice": {"tool": {"name": "respond"}}}, **base)
    except client().exceptions.ValidationException as e:
        if "tool" not in str(e).lower():
            raise
        # Some models (e.g. Llama) reject forced tool choice; ask nicely instead
        resp = _converse(system=[{"text": system + " Always answer by calling the respond tool."}], toolConfig=tool, **base)
    out = _tool_input(resp)
    problems = _validate(out, schema) if out is not None else ["no tool call"]
    if problems:
        # One retry with the complaint attached; cheap models usually fix themselves
        log.info("structured: %s failed schema (%s), retrying", model, problems[:3])
        fix = [{"text": f"Your previous answer was invalid: {'; '.join(problems[:5])}. Answer again by calling respond with every required field."}]
        try:
            resp = _converse(system=[{"text": system}], toolConfig={**tool, "toolChoice": {"tool": {"name": "respond"}}},
                             **{**base, "messages": [{"role": "user", "content": content + fix}]})
        except client().exceptions.ValidationException:
            resp = _converse(system=[{"text": system + " Always answer by calling the respond tool."}], toolConfig=tool,
                             **{**base, "messages": [{"role": "user", "content": content + fix}]})
        out = _tool_input(resp)
        problems = _validate(out, schema) if out is not None else ["no tool call"]
        if problems:
            raise ApiError(502, f"Model didn't answer in the expected shape: {problems[:3]}")
    return out


def _validate(value, schema, path="$"):
    """Minimal JSON-schema check (required + object/array types) that also repairs
    a common cheap-model habit: returning nested objects/arrays as JSON strings. Mutates in place."""
    problems = []
    t = schema.get("type")
    if t == "object":
        if not isinstance(value, dict):
            return [f"{path} should be an object"]
        for k in schema.get("required", []):
            if value.get(k) in (None, ""):
                problems.append(f"{path}.{k} is required")
        for k, sub in (schema.get("properties") or {}).items():
            if k not in value:
                continue
            if sub.get("type") in ("object", "array") and isinstance(value[k], str):
                try:
                    value[k] = json.loads(value[k])
                except ValueError:
                    pass
            problems += _validate(value[k], sub, f"{path}.{k}")
    elif t == "array":
        if not isinstance(value, list):
            return [f"{path} should be an array"]
        for i, item in enumerate(value):
            if (schema.get("items") or {}).get("type") == "object" and isinstance(item, str):
                try:
                    value[i] = item = json.loads(item)
                except ValueError:
                    pass
            problems += _validate(item, schema.get("items") or {}, f"{path}[{i}]")
    return problems


def text(system, prompt, model=None, max_tokens=800, task="writer"):
    tok = _TASK.set(task)
    try:
        return _text(system, prompt, model, max_tokens, task)
    finally:
        _TASK.reset(tok)


def _text(system, prompt, model, max_tokens, task):
    resp = _converse(modelId=model or MODELS[task], system=[{"text": system}],
                     messages=[{"role": "user", "content": [{"text": prompt}]}], inferenceConfig={"maxTokens": max_tokens})
    return "".join(b.get("text", "") for b in resp["output"]["message"]["content"]).strip()


# ---------- schemas ----------
PARSED_SCHEMA = {
    "type": "object",
    "properties": {
        "sport": {"type": "string", "enum": ["NFL", "NCAAF", "NBA", "NCAAB", "MLB", "NHL", "Golf", "Soccer", "Other"]},
        "market": {"type": "string", "enum": ["ML", "Spread", "Over", "Under"],
                   "description": "ML = moneyline (also 'to win'). Spread incl. alt lines and +/- points. Over/Under for any total "
                                  "or prop with o/u, including player props. Yes/no props (anytime TD, to score, 2+ TDs) count as Over."},
        "subject": {"type": "string", "enum": ["Team", "Person", "Game"],
                    "description": "Game = both teams' combined total (e.g. 'GB/CHI O 44'). Team = one team's ML/spread/team total. Person = a player prop."},
        "teams": {"type": "array", "items": {"type": "string"}, "description": "Team abbreviations involved, e.g. GB, CHI"},
        "player": {"type": "string"},
        "stat": {"type": "string", "description": "e.g. pass yds, rec yds, rush yds, receptions, ATD, pass TDs, points"},
        "line": {"type": "number"},
        "side": {"type": "string", "description": "the team/side picked for ML/spread"},
    },
    "required": ["sport", "market", "subject"],
}

LEG_SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"type": "string", "description": "Cleaned-up leg text in the group's style, e.g. 'Josh Allen O 1.5 Pass TDs'. Keep the bettor's own "
                 "kind of line: '90+ rush yds' stays '90+' in the text (parsed.line still gets the Over N-0.5)"},
        "odds": {"type": ["integer", "null"], "description": "American odds if stated"},
        "sgp": {"type": "boolean"},
        "parsed": PARSED_SCHEMA,
        "confidence": {"type": "number"},
    },
    "required": ["text", "parsed", "confidence"],
}

BET_CONTEXT = ("You help run 'Bozo Bet': a group of friends where each person picks one leg of a weekly parlay. "
               "The worst leg's owner (the 'bozo') has to go to the casino and place next week's bet. ")


def parse_leg(raw, model=None):
    return structured(
        BET_CONTEXT + "Turn a casually typed bet into a structured leg. Never invent odds that weren't given. "
        "'N+' means at least N, which is Over N-0.5 (2+ TDs = O 1.5, never O 2): put that in parsed.line, but keep "
        "'N+' in text the way they wrote it ('cook 90+ rush' -> 'James Cook 90+ rush yds'). Today is " + today_ct(),
        f"Leg as typed: {raw}", LEG_SCHEMA, model=model, task="parse")


def extract_slack(conversation, roster, model=None):
    schema = {
        "type": "object",
        "properties": {"legs": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "slackName": {"type": "string", "description": "The group member who SUBMITTED this leg, exactly as their name appears on the message header"},
                "bettor": {"type": ["string", "null"], "description": "That group member's name from the roster (never an athlete or team), or null if unsure"},
                **LEG_SCHEMA["properties"],
                "evidence": {"type": "string", "description": "The message the leg came from"},
            },
            "required": ["slackName", "text", "parsed", "confidence", "evidence"],
        }}},
        "required": ["legs"],
    }
    return structured(
        BET_CONTEXT + "Extract each person's FINAL submitted leg from a pasted Slack conversation. If someone changes their pick, "
        "keep only the last one. Ignore jokes, trash talk and other people's suggestions. Exactly one leg per group member. "
        "Keep each leg's wording close to how its owner wrote it. Slack handles in parentheses belong to that member. "
        "Group members (bettors) on the roster: " + ", ".join(roster),
        conversation, schema, max_tokens=4000, model=model, task="slack")


def extract_slip(image_bytes, fmt, legs, model=None, fallback=True):
    """Read a casino/sportsbook ticket photo and match each line to a submitted leg."""
    schema = {
        "type": "object",
        "properties": {
            "totalOdds": {"type": ["integer", "null"], "description": "The whole ticket's American odds, printed in the header beside "
                          "'Parlay (N Picks)' (e.g. +1689)"},
            "wager": {"type": ["number", "null"], "description": "The stake in dollars (e.g. 10.00), never an odds number"},
            "toWin": {"type": ["number", "null"], "description": "Total payout (stake + profit) if shown"},
            "legs": {"type": "array", "items": {"type": "object", "properties": {
                "playerId": {"type": ["string", "null"], "description": "id of the submitted leg this ticket line matches"},
                "ticketText": {"type": "string"},
                "odds": {"type": ["integer", "null"], "description": "This line's own price. null when it's part of a same-game group priced together"},
                "printedOdds": {"type": ["integer", "null"], "description": "The price printed beside this line on the ticket, if any, whatever it belongs to"},
                "game": {"type": ["string", "null"], "description": "The matchup this line is in, as printed (e.g. 'JAX Jaguars @ CHI Bears')"},
                "legText": {"type": ["string", "null"], "description": "Only when the ticket's bet differs from the submitted leg it matches "
                            "(a different line number, side, over/under, player or stat): the submitted leg rewritten in the same style with "
                            "the ticket's terms, e.g. submitted 'James Cook O 89.5 rush yds' + ticket 'Over 94.5' -> 'James Cook O 94.5 rush yds'. "
                            "null when it's the same bet, however differently it's worded ('90+' and 'Over 89.5' are the same bet)"},
            }, "required": ["ticketText"]}},
            "sgpGroups": {"type": "array", "description": "Same-game parlays inside the ticket: lines from one game priced with ONE combined number",
                          "items": {"type": "object", "properties": {
                              "playerIds": {"type": "array", "items": {"type": "string"}}, "odds": {"type": "integer"}},
                              "required": ["playerIds", "odds"]}},
            "confidence": {"type": "number"},
        },
        "required": ["legs", "confidence"],
    }
    submitted = "\n".join(f"- id={l['playerId']}: {l['text']}" for l in legs)
    content = [
        {"image": {"format": fmt, "source": {"bytes": image_bytes}}},
        {"text": f"Submitted legs:\n{submitted}\n\nRead the ticket. Match every ticket line to a submitted leg id and give its American odds. "
                 "Same-game parlays: when two or more lines from the same game share one price (often printed once, beside "
                 "only one of them), that price is the group's combined odds. Put it in sgpGroups with those leg ids and leave "
                 "each of those lines' odds null. Never copy a group price onto an individual line. Lines from different games are "
                 "never a same-game parlay, even when they're next to each other or the same kind of bet."},
    ]
    sys = BET_CONTEXT + "You read sportsbook tickets precisely. Never guess numbers you can't read; use null."
    result = structured(sys, content, schema, model=model, task="slip")
    if fallback and result.get("confidence", 0) < 0.8:
        log.info("slip extraction low confidence, retrying with fallback model")
        result = structured(sys, content, schema, task="slip_fallback")
    return vet_sgp_groups(result)


def _game_key(g):
    return " ".join(sorted(re.findall(r"[a-z0-9]+", (g or "").lower()))) or None


def vet_sgp_groups(result):
    """The model sometimes calls neighbouring lines a same-game parlay, or puts a group's price on one line. Check it in code:
    - every line in a group must be from the same game (when the ticket says which game);
    - if each line's own printed price multiplies out to the ticket's total, there is no grouped price at all;
    - lines from one game with ONE printed price among them are one same-game parlay at that price (the ticket prints
      the group price once, beside any one of its lines), never that line's own price;
    - then the groups and remaining line prices must multiply out to the ticket total: result["oddsCheck"] says if they do.
    A dropped group's lines get back the price printed beside them."""
    lines = result.get("legs") or []
    by_id = {l.get("playerId"): l for l in lines if l.get("playerId")}
    price = lambda l: l.get("printedOdds") if l.get("printedOdds") is not None else l.get("odds")
    printed = [price(l) for l in lines]
    total = result.get("totalOdds")
    straight = odds.parlay_decimal(printed) if lines and total is not None else None
    no_sgp = straight is not None and abs(straight / odds.to_decimal(total) - 1) < 0.03
    keep = []
    for g in result.get("sgpGroups") or []:
        games = {_game_key(by_id.get(pid, {}).get("game")) for pid in g.get("playerIds") or []}
        if no_sgp or (None not in games and len(games) > 1):
            log.info("dropping sgp group %s (%s)", g, "prices multiply out" if no_sgp else "different games")
            for pid in g.get("playerIds") or []:
                line = by_id.get(pid)
                if line and line.get("odds") is None:
                    line["odds"] = line.get("printedOdds")
            continue
        keep.append(g)
    if not no_sgp:
        by_game = {}
        for l in lines:
            if l.get("playerId") and _game_key(l.get("game")):
                by_game.setdefault(_game_key(l["game"]), []).append(l)
        for ls in by_game.values():
            prices = [price(l) for l in ls if price(l) is not None]
            if len(ls) < 2 or len(prices) != 1:
                continue
            ids = [l["playerId"] for l in ls]
            group = {"playerIds": ids, "odds": prices[0]}
            if group not in keep:
                log.info("rebuilt sgp group from the ticket's games: %s", group)
            keep = [g for g in keep if not set(g.get("playerIds") or []) & set(ids)] + [group]
            for l in ls:
                l["odds"] = None  # a group price is never one line's price
    result["sgpGroups"] = keep
    grouped = {pid for g in keep for pid in g.get("playerIds") or []}
    parts = [g["odds"] for g in keep] + [l.get("odds") for l in lines if l.get("playerId") not in grouped]
    computed = odds.parlay_decimal(parts) if parts else None
    if computed is not None and total is not None:
        result["oddsCheck"] = {"computed": odds.to_american(computed), "ticket": total,
                               "ok": abs(computed / odds.to_decimal(total) - 1) < 0.03}
    return result


ROAST = {"mild": "Keep it light and friendly.", "spicy": "Roast them, but keep it fun.",
         "no mercy": "Absolutely no mercy (still nothing hateful, sexual, or about real-life sensitive topics)."}


def pseudonyms(players, model=None):
    """players: [{id, recent: [leg + game context + result], roastLevel}] -> {id: {name, why}}"""
    schema = {"type": "object", "properties": {"names": {"type": "array", "items": {
        "type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "why": {"type": "string"}},
        "required": ["id", "name", "why"]}}}, "required": ["names"]}
    lines = "\n".join(
        f"- id={p['id']} (roast level: {p.get('roastLevel') or 'spicy'}; banned words: {', '.join(p.get('bannedWords') or []) or 'none'}): "
        + "; ".join(p["recent"]) for p in players)
    out = structured(
        BET_CONTEXT + "Invent a funny 2-4 word pseudonym for each bettor based on their recent picks and results "
        "(teams, opponents, players, bad beats, blowouts, chalk habits). These are shown publicly, so never include real first or last names "
        "of the bettors, and keep them unique. Sports puns welcome. Respect each roast level and banned words. "
        "For each, add `why`: one short sentence naming the specific picks or results the name is riffing on.",
        "Recent legs per bettor:\n" + lines, schema, model=model, task="fun")
    return {n["id"]: {"name": n["name"], "why": n["why"]} for n in out["names"]}
