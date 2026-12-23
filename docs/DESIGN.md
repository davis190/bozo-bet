# Bozo Bet — Design

## Principles
1. **Code does the math, the LLM tells the jokes.** Odds, records, luck and money are computed in `backend/bozo/stats.py` and `odds.py`. LLMs only classify, extract and write narrative over numbers they are given.
2. **One obvious action per screen.** The home screen always shows what *you* need to do next (submit, vote, sweat).
3. **Unserious by default.** Clown crowns, roasts, bad-beat shame. Each player sets their own roast level.

## Rules
- Each active player submits one leg. The admin uploads a slip photo, which locks the legs; odds are read off the ticket.
- **Settle:**
  - **Hit:** current bozo goes again. Winnings = payout − next wager, split evenly among bettors.
  - **Exactly 1 loser** (pushes don't count): that player is bozo automatically.
  - **2+ losers:** vote. Everyone with a leg votes for a loser (self-votes allowed). Votes stay hidden until all are in, then everything is revealed, including who voted for whom. The admin can close early or break ties.
- **Reload:** an early leg (e.g. Thursday) lost. That player self-proclaims "reload bozo", other legs carry over into a new bet (editable), and the reloader places it.
- **Push:** the leg is dropped from the parlay and the payout is recomputed (admin can override with the casino number). Never eligible for bozo.
- **Betting floor:** optional minimum odds per leg set by the bozo; the app warns, never blocks.
- **Side bets:** same flow, no bozo/vote; whoever pays is tracked.

## Access
| | Public | Logged in (unapproved) | Viewer | Player | Admin |
|---|---|---|---|---|---|
| Current bet, live board | pseudonyms | pseudonyms | names | names | names |
| History, stats, money | – | – | ✓ | ✓ | ✓ |
| Submit leg, vote, profile | – | – | – | ✓ | ✓ |
| Admin console | – | – | – | – | ✓ |

## Data (DynamoDB single table)
See the docstring in `backend/bozo/db.py`. Players carry a fixed slot → fixed color (validated categorical palette) so the group always recognizes each other behind the pseudonyms.

## LLM usage (Bedrock)
| Feature | Model | Status |
|---|---|---|
| Free-text leg → structured leg + "your history says…" nudge | Haiku | built |
| Slack paste → legs (admin reviews) | Haiku | built |
| Slip photo → per-leg odds, totals | Haiku → Sonnet fallback on low confidence | built |
| Weekly pseudonyms (respects roast level, banned words, never real names) | Haiku | built (fallback generator until Bedrock is verified) |
| Historical enrichment (slot, fav/dog, home/road, prop type, margin…) | cheapest model + ESPN data | next |
| Live tracker (green/yellow/red, self-scheduling) | AgentCore + Haiku | next |
| Weekly "Bozo Gazette" roast recap, scouting reports | Sonnet, cached | next |
| Bozo Oracle (ask stats in English, tool-calls only) | Haiku, daily cap | next |
| Bet analyst in Slack: route the message | Haiku | built |
| Bet analyst: explain code-picked bets by id | Sonnet → Haiku fallback | built |

## Stats
Built: record, win% vs implied, **luck** (wins − expected), **flat-bet units**, avg/best odds, bozo counts by method, bozo curse, sole assassin + $ left on table, streaks, near misses, group hit rate vs expected ("curse meter"), splits by sport/market/subject/odds bucket, games-above-.500 race, wall of shame, vote grudge matrix, awards.

Unlocked by enrichment: time slot (TNF/SNF/MNF/early/late window/international/holiday), favorite vs dog, home/road, divisional, dome/outdoor + weather, prop type & position, when the leg was decided, bad-beat margin, homer index.

## Live tracking (next)
Slip lock → find game start times → EventBridge Scheduler one-time `at()` for first kickoff → each run checks legs (free ESPN endpoints / AgentCore web tool), writes `leg.live`, and schedules the next run (default 30 min, shorter near close finishes, capped per day). Runs stop when all games are final. Every on/off/frequency change posts to the Slack logs channel.

## Bet analyst (Slack, invite-only)
`@bozo-bet give me some solid bets for the NFL slate Sunday` (or a DM). Only Slack user ids in Admin → Settings → *Analyst Slack user IDs* get answers; anyone else gets a one-line brush-off, and #ops posts their id (that's how you find yours).

- **Asks:** slate picks, game breakdown (sides, totals, leader props), player prop buy points ("over up to 249.5 / under from 270.5"), multi-game parlay, same-game parlay, and thread follow-ups that confirm a line and price (`245.5 -115`, `KC -2.5 -110`, `+450` for the parlay just built).
- **Code does the numbers** (`matchup.py`). The market's no-vig probability is the anchor. ESPN's win projection plus points for/against form tilt it by 35% for sides and 20% for totals. Props project from ESPN game logs (60% season, 40% last 5; NFL yardage is scaled by the opponent's yards allowed), using a normal distribution or a Poisson one for low counts. A buy point is the line where our probability beats -110's breakeven by 3%.
- **LLM:** Haiku turns the message into a typed request. Sonnet gets a brief per game (market, open favorite, ESPN projection, form, per-game stats with ranks on the slate, sack rate allowed vs pass rush, injuries, weather, leaders) and picks candidate ids with a "why". Every number shown comes from code. About 4¢ per slate.
- **Data:** free ESPN endpoints only: summary/pickcenter (DraftKings), team schedules, core team stats, rosters and athlete game logs. ESPN has no prop prices, so props get buy points plus a confirm step instead of edges.
- **Plumbing:** the API Lambda verifies the Slack signature, checks the allowlist, dedupes the event, and invokes `bozo-bet-analyst` async with no retries. Thread context is kept for 7 days (DynamoDB TTL). Every suggestion goes to `ANALYST#PICK` so it can be graded against results and the closing line later.
- **Slack app setup:** subscribe to bot events `app_mention` and `message.im`; add scopes `app_mentions:read`, `im:history`, `chat:write`; turn on the App Home Messages tab so DMs work.
