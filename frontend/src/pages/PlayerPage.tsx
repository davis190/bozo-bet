import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { ScoutingCard } from "../components/ScoutingCard";
import { useApi } from "../lib/api";
import { fmtDate, fmtMoney, fmtOdds, fmtPct, fmtSigned, record } from "../lib/format";
import { useSession } from "../lib/session";
import type { Drought, Player, RecordOut, Stats } from "../lib/types";
import { Avatar, ErrorBox, Section, Spinner, Stat } from "../components/ui";
import { RangePicker, useRange } from "./Stats";

const SPLIT_LABELS: Record<string, string> = {
  sport: "By sport", market: "By market", subject: "Team / player / game", oddsBucket: "By odds",
  slot: "By time slot", favDog: "Favorite vs dog", homeAway: "Home vs road", propType: "Prop type",
  position: "Position", divisional: "Divisional game", venue: "Dome vs outdoors", seasonPhase: "Season phase",
  dayOfWeek: "Day of week",
};

// Splits whose labels aren't self-explanatory
const SPLIT_HELP: Record<string, string> = {
  divisional: "NFL only: a game between two teams in the same division (Cowboys–Eagles, Bears–Packers). Division rivals play each other twice a season. “no” = any other NFL game.",
  slot: "When the game kicked off (Central). NFL uses the usual slots: early window (Sunday before 2 PM), late window, SNF, MNF, TNF and holidays. Other sports are day or night (6 PM or later).",
  subject: "What the leg was on: a team (moneyline, spread, team total), a player prop, or the whole game (game total).",
  oddsBucket: "Your legs grouped by their price, from heavy favorites to long shots.",
  favDog: "Whether the side you took was the betting favorite or the underdog in that game.",
  homeAway: "Whether the team you backed (or your player's team) was at home or on the road. Neutral-site games are left out.",
  venue: "Whether the game was played indoors (dome or closed roof) or outside.",
  seasonPhase: "NFL: early season (weeks 1–6), mid season (7–12), late season, playoffs. Other sports: the month the game was played.",
  propType: "Player props by the stat: passing yards, receptions, anytime TD and so on.",
};

export default function PlayerPage() {
  const { id = "" } = useParams();
  const { players, setPlayers, me } = useSession();
  const { range, setRange, qs } = useRange();
  const cur = useApi<{ players: Player[]; droughts: Record<string, Drought>; currentBozoId?: string }>("/current");
  const { data, error, loading } = useApi<Stats>(`/stats?${qs}`);
  useEffect(() => { if (cur.data) setPlayers(cur.data.players); }, [cur.data, setPlayers]);

  if (loading && !data) return <Spinner />;
  if (error || !data) return <ErrorBox error={error} />;
  const p = players[id];
  const s = data.players.find((x) => x.playerId === id);

  return (
    <div>
      <div className="flex items-center justify-between">
        <Link to="/stats" className="text-sm text-muted">← Stats</Link>
        {id === me?.id && <Link to="/me" className="btn btn-ghost !min-h-9 text-sm">⚙️ Settings</Link>}
      </div>
      <div className="flex items-center gap-4 mt-3">
        <Avatar p={p} size={64} />
        <div className="min-w-0">
          <h1 className="font-display text-2xl leading-tight break-words">{p?.displayName}</h1>
          {p?.pseudonym && p.name && <div className="text-sm text-ink-2">a.k.a. “{p.pseudonym}”</div>}
          {s?.streaks.current && <div className="text-xs mt-1 font-bold" style={{ color: s.streaks.current.startsWith("W") ? "var(--good)" : "var(--critical)" }}>{s.streaks.current.startsWith("W") ? "🔥" : "🧊"} {s.streaks.current} streak</div>}
        </div>
      </div>
      {p?.scouting && <ScoutingCard s={p.scouting} mine={id === me?.id} />}
      <div className="mt-3"><RangePicker range={range} setRange={setRange} /></div>
      {!s ? (
        <div className="card p-6 mt-4 text-center text-ink-2">No bets in this range. Suspicious.</div>
      ) : (
        <>
          <div className="flex gap-1 mt-4" aria-label="Last 20 legs">
            {s.recent.map((r, i) => (
              <div key={i} className="flex-1 h-6 rounded-[3px] grid place-items-center text-[9px] font-bold text-white"
                style={{ background: r === "W" ? "var(--good)" : r === "L" ? "var(--critical)" : "var(--muted)" }}>{r}</div>
            ))}
          </div>
          <div className="text-[11px] text-muted mt-1">last {s.recent.length} legs, oldest → newest</div>

          <div className="grid grid-cols-2 gap-2 mt-4">
            <Stat info="record" label="Record" value={record(s)} sub={`${fmtPct(s.pct)} · odds said ${fmtPct(s.xPct)}`} />
            <Stat info="luck" label="Luck" value={fmtSigned(s.luck)} sub="wins vs. what the odds predicted" />
            <Stat info="units" label="Flat-bet units" value={fmtSigned(s.units)} sub="$1 on every leg, straight up" />
            <Stat info="avgOdds" label="Avg odds" value={fmtOdds(s.avgOdds)} sub={`avg winner ${fmtOdds(s.avgWinOdds)} · best ${fmtOdds(s.bestWin)}`} />
            <LastBozo d={cur.data?.droughts?.[id]} now={cur.data?.currentBozoId === id} />
            <Stat info="timesBozo" label="Times bozo" value={s.bozoCount} sub={`${s.votedBozo} voted · ${s.autoBozo} solo · ${s.reloadBozo} reload`} />
            <Stat info="bozoCurse" label="Bozo curse" value={record(s.bozoCurse)} sub="own leg while being the bozo" />
            <Stat info="soleAssassin" label="Sole assassin" value={s.soleKiller} sub={`${fmtMoney(s.leftOnTable)} left on the table`} />
            <Stat info="net" label="Net $" value={fmtMoney(s.net)} sub={`${fmtMoney(s.spent)} spent · ${fmtMoney(s.won)} won`} />
            {s.homer.w + s.homer.l > 0 && <Stat info="homer" label="Homer index" value={record(s.homer)} sub={`${fmtPct(s.homer.pct)} betting on ${p?.favoriteTeams?.map((t) => t.team).join("/") || "your teams"}`} />}
            {s.againstTeam.w + s.againstTeam.l > 0 && <Stat info="traitor" label="Traitor index" value={record(s.againstTeam)} sub="betting against your own team" />}
            {s.badBeatIndex != null && <Stat info="badBeat" label="Bad beat index" value={s.badBeatIndex} sub="avg miss on losing legs" />}
            {s.crowd && s.crowd.up + s.crowd.down > 0 && (
              <Stat info="approval" label="Group approval" value={fmtPct(s.crowd.up / (s.crowd.up + s.crowd.down))}
                sub={`👍 ${s.crowd.up} · 👎 ${s.crowd.down}${s.crowd.unknown ? ` · 🤷 ${s.crowd.unknown}` : ""} in Slack`} />
            )}
          </div>

          {Object.entries(s.splits).map(([key, vals]) => (
            <Splits key={key} title={SPLIT_LABELS[key] ?? key} help={SPLIT_HELP[key]} vals={vals} />
          ))}
          {!("slot" in s.splits) && (
            <div className="card p-4 mt-6 text-sm text-ink-2">🧪 Time-slot, home/road, favorite/dog, prop-type and bad-beat splits appear once the historical legs are enriched.</div>
          )}
        </>
      )}
    </div>
  );
}

function Splits({ title, help, vals }: { title: string; help?: string; vals: Record<string, RecordOut> }) {
  const [open, setOpen] = useState(false);
  const rows = Object.entries(vals).filter(([, r]) => r.w + r.l + r.p > 0);
  if (!rows.length) return null;
  const info = help && (
    <button onClick={() => setOpen(!open)} aria-expanded={open} aria-label={open ? `Hide what ${title} means` : `What does ${title} mean?`}
      className="w-8 h-8 -my-2 grid place-items-center rounded-full text-muted hover:text-ink text-sm">{open ? "✕" : "ⓘ"}</button>
  );
  return (
    <Section title={title} right={info}>
      {open && <p className="text-xs text-ink-2 leading-snug px-1 mb-2">{help}</p>}
      <div className="card divide-y divide-[var(--border)]">
        {rows.map(([k, r]) => (
          <div key={k} className="p-3 flex items-center gap-3 text-sm">
            <div className="flex-1 min-w-0 font-semibold truncate">{k}</div>
            <div className="w-16 h-2 rounded-full bg-surface-2 overflow-hidden shrink-0" aria-hidden>
              <div className="h-full rounded-full" style={{ width: `${(r.pct ?? 0) * 100}%`, background: (r.pct ?? 0) >= 0.5 ? "var(--good)" : "var(--critical)" }} />
            </div>
            <div className="w-20 text-right font-mono tabular whitespace-nowrap">{record(r)}</div>
            <div className="w-12 text-right tabular text-ink-2">{fmtPct(r.pct)}</div>
          </div>
        ))}
      </div>
    </Section>
  );
}

function LastBozo({ d, now }: { d?: Drought; now: boolean }) {
  if (now) return <Stat info="lastBozo" label="Last bozo" value="Right now 👑" sub="enjoy the casino" />;
  if (!d) return <Stat info="lastBozo" label="Last bozo" value="Never 😇" sub="suspiciously clean" />;
  const how = { voted: "voted in", auto: "only loser", reload: "reload", stays: "hit, went again" }[d.how ?? "voted"];
  return <Stat info="lastBozo" label="Last bozo" value={`${d.betsSince} bet${d.betsSince === 1 ? "" : "s"} ago`} sub={`${fmtDate(d.lastDate, { month: "short", day: "numeric", year: "numeric" })} · ${how}`} />;
}
