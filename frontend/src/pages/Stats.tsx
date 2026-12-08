import { useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Bar, BarChart, CartesianGrid, Cell, LabelList, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis, ReferenceLine } from "recharts";
import { useApi } from "../lib/api";
import { fmtDate, fmtMoney, fmtOdds, fmtPct, fmtSigned, record } from "../lib/format";
import { useSession } from "../lib/session";
import type { Drought, Player, PlayerStats, Stats as StatsT } from "../lib/types";
import { Avatar, ErrorBox, Glossary, Section, Spinner, Stat, slotColor } from "../components/ui";
import { GLOSSARY, type TermKey } from "../lib/glossary";

export const RANGES = [
  { id: "all", label: "All time" },
  { id: "nfl26", label: "2026 NFL", from: "2026-09-01", to: "2027-02-15" },
  { id: "off26", label: "2026 offseason", from: "2026-02-11", to: "2026-08-31" },
  { id: "nfl25", label: "2025 NFL", from: "2025-09-01", to: "2026-02-10" },
  { id: "off25", label: "2025 offseason", from: "2025-02-10", to: "2025-08-31" },
  { id: "nfl24", label: "2024 NFL", from: "2024-09-01", to: "2025-02-09" },
] as const;

export function useRange() {
  const [range, setRange] = useState<string>(() => {
    try { return localStorage.getItem("bozo.range") || "all"; } catch { return "all"; }
  });
  useEffect(() => { try { localStorage.setItem("bozo.range", range); } catch { /* ignore */ } }, [range]);
  const r = RANGES.find((x) => x.id === range) ?? RANGES[0];
  const qs = new URLSearchParams({ ...("from" in r ? { from: r.from, to: r.to } : {}) }).toString();
  return { range, setRange, qs };
}

export function RangePicker({ range, setRange }: { range: string; setRange: (r: string) => void }) {
  return (
    <div className="flex gap-1.5 overflow-x-auto -mx-4 px-4 pb-1 no-scrollbar" role="tablist" aria-label="Date range">
      {RANGES.map((r) => (
        <button key={r.id} role="tab" aria-selected={range === r.id} onClick={() => setRange(r.id)}
          className={`chip !py-1.5 !px-3 whitespace-nowrap ${range === r.id ? "bg-ink text-bg" : "bg-surface-2 text-ink-2"}`}>
          {r.label}
        </button>
      ))}
    </div>
  );
}

type SortKey = "pct" | "luck" | "units" | "bozoCount" | "net" | "streak";
const SORTS: { key: SortKey; label: string }[] = [
  { key: "pct", label: "Win %" }, { key: "luck", label: "Luck" }, { key: "units", label: "Units" },
  { key: "bozoCount", label: "Bozos" }, { key: "net", label: "Net $" }, { key: "streak", label: "Streak" },
];

/** "W3" -> 3, "L2" -> -2: hottest first when sorted. */
const streakVal = (r: PlayerStats) => {
  const c = r.streaks.current;
  return c ? (c.startsWith("W") ? 1 : -1) * Number(c.slice(1)) : 0;
};

/** Bozo bets and side bets never mix: the toggle swaps the whole page. Kept in the URL so it can be linked. */
function KindToggle({ side, setSide }: { side: boolean; setSide: (v: boolean) => void }) {
  return (
    <div className="inline-flex rounded-full bg-surface-2 p-1 mb-3" role="tablist" aria-label="Bet type">
      {([[false, "🤡 Bozo bets"], [true, "🎲 Side bets"]] as const).map(([v, label]) => (
        <button key={label} role="tab" aria-selected={side === v} onClick={() => setSide(v)}
          className={`rounded-full px-3.5 py-1.5 text-sm font-semibold ${side === v ? "bg-ink text-bg" : "text-ink-2"}`}>
          {label}
        </button>
      ))}
    </div>
  );
}

export default function Stats() {
  const { players, setPlayers } = useSession();
  const { range, setRange, qs } = useRange();
  const [params, setParams] = useSearchParams();
  const side = params.get("kind") === "side";
  const setSide = (v: boolean) => setParams(v ? { kind: "side" } : {}, { replace: true });
  const cur = useApi<{ players: Player[]; droughts: Record<string, Drought>; currentBozoId?: string }>("/current");
  const { data: raw, error } = useApi<StatsT>(`/stats?${qs}${side ? "&kind=side" : ""}`);
  const [sort, setSort] = useState<SortKey>("pct");
  const [showRetired, setShowRetired] = useState(() => {
    try { return localStorage.getItem("bozo.showRetired") === "1"; } catch { return false; }
  });
  useEffect(() => { try { localStorage.setItem("bozo.showRetired", showRetired ? "1" : "0"); } catch { /* ignore */ } }, [showRetired]);

  // Retired players drop out of per-player views only; group numbers always include everyone who bet
  const data = useMemo(() => {
    if (!raw || showRetired) return raw;
    const visible = (id: string) => players[id]?.active !== false;
    return {
      ...raw,
      players: raw.players.filter((p) => visible(p.playerId)),
      group: { ...raw.group, heartbreaks: (raw.group.heartbreaks ?? []).filter((h) => visible(h.playerId)) },
      votes: Object.fromEntries(Object.entries(raw.votes).filter(([v]) => visible(v))
        .map(([v, c]) => [v, Object.fromEntries(Object.entries(c).filter(([cand]) => visible(cand)))])),
    };
  }, [raw, showRetired, players]);
  const retiredCount = (raw?.players ?? []).filter((p) => players[p.playerId]?.active === false).length;

  useEffect(() => { if (cur.data) setPlayers(cur.data.players); }, [cur.data, setPlayers]);

  const rows = useMemo(() => [...(data?.players ?? [])].sort((a, b) =>
    sort === "streak" ? streakVal(b) - streakVal(a) : (b[sort] ?? -999) - (a[sort] ?? -999)), [data, sort]);

  const retiredToggle = retiredCount > 0 && (
    <label className="flex items-center justify-center gap-2 text-xs text-muted mt-10 mb-2">
      <input type="checkbox" checked={showRetired} onChange={(e) => setShowRetired(e.target.checked)} />
      Show retired bozos ({retiredCount})
    </label>
  );
  const header = (
    <>
      <h1 className="font-display text-3xl">Stats</h1>
      <p className="text-ink-2 text-sm mb-3">Numbers don't lie. Bozos do.</p>
      <KindToggle side={side} setSide={setSide} />
      <RangePicker range={range} setRange={setRange} />
    </>
  );

  // The old kind's numbers stay in data until the new fetch lands: never show them under the other toggle
  if (!error && (!data || data.range?.kind !== (side ? "side" : "bozo"))) return <div>{header}<Spinner label="Crunching the shame…" /></div>;
  if (error || !data) return <div>{header}<ErrorBox error={error} /></div>;
  if (side) return <div>{header}<SideStats data={data} players={players} />{retiredToggle}</div>;
  const g = data.group;
  const cursed = g.hitRate != null && g.expectedHitRate != null ? g.hitRate - g.expectedHitRate : null;

  return (
    <div>
      {header}

      <div className="grid grid-cols-2 gap-2 mt-3">
        <Stat info="parlaysHit" label="Parlays hit" value={`${g.hits}/${g.parlays}`} sub={<>{fmtPct(g.hitRate, 1)} · odds said {fmtPct(g.expectedHitRate, 1)}<br />legs {record(g.legs)}</>} />
        <Stat info="curseMeter" label="Curse meter" value={cursed == null ? "—" : cursed < 0 ? "CURSED" : "Blessed"} sub={cursed == null ? "" : `${fmtSigned(cursed * 100)} pts vs expected`} />
        <Stat info="oneLegAway" label="One leg away" value={g.nearMisses} sub="parlays killed by a single leg" />
        <Stat info="groupPnl" label="Group P&L" value={fmtMoney(g.paidOut - g.spent)} sub={`${fmtMoney(g.spent)} in · ${fmtMoney(g.paidOut)} out`} />
      </div>

      {cur.data && <DroughtStrip droughts={cur.data.droughts ?? {}} currentBozoId={cur.data.currentBozoId} />}

      <Awards rows={data.players} players={players} />

      <Section title="Leaderboard">
        <div className="flex gap-1.5 overflow-x-auto pb-2 no-scrollbar">
          {SORTS.map((s) => (
            <button key={s.key} onClick={() => setSort(s.key)} className={`chip !py-1.5 !px-3 whitespace-nowrap shrink-0 ${sort === s.key ? "bg-accent text-white" : "bg-surface-2 text-ink-2"}`}>{s.label}</button>
          ))}
        </div>
        <div className="card overflow-x-auto">
          <table className="w-full text-sm tabular">
            <thead className="text-[11px] uppercase text-muted">
              <tr className="text-left">
                <th className="p-3 font-semibold">Bozo</th>
                <th className="p-3 font-semibold text-right">Record</th>
                <th className="p-3 font-semibold text-right">Win%</th>
                <th className="p-3 font-semibold text-right" title="Current win or loss streak">Streak</th>
                <th className="p-3 font-semibold text-right" title="Wins above what the odds predicted">Luck</th>
                <th className="p-3 font-semibold text-right" title="Profit if every leg were a 1-unit straight bet">Units</th>
                <th className="p-3 font-semibold text-right">🤡</th>
                <th className="p-3 font-semibold text-right">Net</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => {
                const p = players[r.playerId];
                return (
                  <tr key={r.playerId} className="border-t border-[var(--border)]">
                    <td className="p-3">
                      <Link to={`/stats/${r.playerId}`} className="flex items-center gap-2 font-bold whitespace-nowrap">
                        <Avatar p={p} size={26} /> <span className="truncate max-w-[9rem]">{p?.displayName}</span>
                      </Link>
                    </td>
                    <td className="p-3 text-right font-mono whitespace-nowrap">{record(r)}</td>
                    <td className="p-3 text-right">{fmtPct(r.pct)}</td>
                    <td className="p-3 text-right font-bold whitespace-nowrap" style={{ color: !r.streaks.current ? "var(--muted)" : r.streaks.current.startsWith("W") ? "var(--good)" : "var(--critical)" }}>
                      {r.streaks.current ? `${r.streaks.current.startsWith("W") ? "🔥" : "🧊"} ${r.streaks.current}` : "—"}
                    </td>
                    <td className="p-3 text-right" style={{ color: (r.luck ?? 0) < 0 ? "var(--serious)" : "var(--good)" }}>{fmtSigned(r.luck)}</td>
                    <td className="p-3 text-right">{fmtSigned(r.units)}</td>
                    <td className="p-3 text-right">{r.bozoCount}</td>
                    <td className="p-3 text-right whitespace-nowrap">{fmtMoney(r.net)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        <Glossary keys={["record", "winPct", "streak", "luck", "units", "bozos", "net"]} />
      </Section>

      <SoleAssassins rows={data.players} players={players} />
      <Heartbreak data={data} players={players} />
      <RecordChart data={data} />
      <SlotSplits data={data} />
      <AboveFiveHundred data={data} players={players} />
      <WallOfShame data={data} players={players} />
      <HotStreaks data={data} players={players} />
      <BackToBack data={data} players={players} />
      <LongestDroughts data={data} players={players} />
      <VoteMatrix data={data} players={players} />
      <WhoGetsBlamed data={data} />

      <Section title="Glossary">
        <Glossary title="Every stat, explained" keys={Object.keys(GLOSSARY) as TermKey[]} />
      </Section>

      {retiredToggle}
    </div>
  );
}

/** Side bets: who plays them, how their legs do, who pays. No bozo, no votes, so none of the bozo sections. */
function SideStats({ data, players }: { data: StatsT; players: Record<string, Player> }) {
  const g = data.group;
  if (!g.parlays && !data.players.length) return <div className="card p-6 text-center text-ink-2 mt-3">No side bets in this range.</div>;
  const rows = [...data.players].sort((a, b) => (b.pct ?? -1) - (a.pct ?? -1) || b.w + b.l - (a.w + a.l));
  const c = g.closest;
  const recent = [...data.timeline].reverse().slice(0, 8);
  return (
    <>
      <div className="grid grid-cols-2 gap-2 mt-3">
        <Stat label="Side bets hit" value={`${g.hits}/${g.parlays}`} sub={g.hits ? fmtPct(g.hitRate, 1) : "still waiting on the first one"} />
        <Stat label="Legs hit" value={record(g.legs)} sub={fmtPct(g.legs.pct)} />
        <Stat label="Wagered" value={fmtMoney(g.spent)} sub={`${fmtMoney(g.paidOut)} paid out`} />
        <Stat label="Closest call" value={c?.record ?? "—"} sub={c ? `${c.title ?? fmtDate(c.date)} · ${c.losers} leg${c.losers === 1 ? "" : "s"} short` : ""} />
      </div>

      <Section title="Side bet records">
        <div className="card overflow-x-auto">
          <table className="w-full text-sm tabular">
            <thead className="text-[11px] uppercase text-muted">
              <tr className="text-left">
                <th className="p-3 font-semibold">Bettor</th>
                <th className="p-3 font-semibold text-right" title="Side bets they had a leg in">Bets</th>
                <th className="p-3 font-semibold text-right">Record</th>
                <th className="p-3 font-semibold text-right">Win%</th>
                <th className="p-3 font-semibold text-right" title="Money they put up as the payer">Paid</th>
                <th className="p-3 font-semibold text-right" title="Their share of side bets that hit">Won</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => {
                const p = players[r.playerId];
                return (
                  <tr key={r.playerId} className="border-t border-[var(--border)]">
                    <td className="p-3">
                      <span className="flex items-center gap-2 font-bold whitespace-nowrap">
                        <Avatar p={p} size={26} /> <span className="truncate max-w-[9rem]">{p?.displayName}</span>
                      </span>
                    </td>
                    <td className="p-3 text-right">{r.bets}</td>
                    <td className="p-3 text-right font-mono whitespace-nowrap">{record(r)}</td>
                    <td className="p-3 text-right">{fmtPct(r.pct)}</td>
                    <td className="p-3 text-right whitespace-nowrap">{r.spent ? fmtMoney(r.spent) : "—"}</td>
                    <td className="p-3 text-right whitespace-nowrap">{r.won ? fmtMoney(r.won) : "—"}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        {g.noPayer > 0 && (
          <p className="text-xs text-muted mt-2 px-1">
            {g.noPayer} of {g.parlays} side bets don't say who paid, so "Paid" is short. An admin can set "Paid by" on the bet.
          </p>
        )}
      </Section>

      <Heartbreak data={data} players={players} />
      <RecordChart data={data} />

      <Section title="Recent side bets">
        <div className="card divide-y divide-[var(--border)]">
          {recent.map((b) => (
            <Link key={b.betId} to={`/bets/${b.betId}`} className="flex items-center gap-3 p-3">
              <div className="min-w-0 flex-1">
                <div className="text-sm font-semibold truncate">{b.title || "Side bet"}</div>
                <div className="text-xs text-muted">{fmtDate(b.date, { month: "short", day: "numeric", year: "numeric" })}{b.bozoId && players[b.bozoId] ? ` · paid by ${players[b.bozoId].displayName}` : ""}</div>
              </div>
              <div className="font-mono text-sm tabular whitespace-nowrap">{b.record ?? "—"}</div>
              <div className="w-6 text-center">{b.result === "W" ? "💰" : b.result === "L" ? "💀" : "⏳"}</div>
            </Link>
          ))}
        </div>
      </Section>
    </>
  );
}

function Awards({ rows, players }: { rows: PlayerStats[]; players: Record<string, Player> }) {
  const decided = rows.filter((r) => r.w + r.l >= 5);
  if (!decided.length) return null;
  const by = <K extends keyof PlayerStats>(k: K, dir: 1 | -1 = 1) =>
    [...decided].filter((r) => r[k] != null).sort((a, b) => dir * ((b[k] as number) - (a[k] as number)))[0];
  const dec = (o: number | null) => (o == null ? 0 : o > 0 ? 1 + o / 100 : 1 + 100 / -o);
  const chalk = [...decided].filter((r) => r.avgOdds != null).sort((a, b) => dec(a.avgOdds) - dec(b.avgOdds))[0];
  const moon = [...decided].filter((r) => r.bestWin != null).sort((a, b) => dec(b.bestWin) - dec(a.bestWin))[0];
  const curse = [...decided].filter((r) => r.bozoCurse.w + r.bozoCurse.l >= 3).sort((a, b) => (a.bozoCurse.pct ?? 1) - (b.bozoCurse.pct ?? 1))[0];
  const cold = [...decided].sort((a, b) => b.streaks.longestL - a.streaks.longestL)[0];
  const hot = [...decided].sort((a, b) => b.streaks.longestW - a.streaks.longestW)[0];
  const judged = rows.filter((r) => r.crowd && r.crowd.up + r.crowd.down >= 3);
  const loved = [...judged].sort((a, b) => b.crowd.up - b.crowd.down - (a.crowd.up - a.crowd.down))[0];
  const hated = [...judged].sort((a, b) => b.crowd.down - b.crowd.up - (a.crowd.down - a.crowd.up))[0];
  const awards = [
    by("soleKiller") && { emoji: "🔪", title: "Sole Assassin", r: by("soleKiller"), v: `${by("soleKiller").soleKiller} parlays killed alone` },
    by("luck", -1) && { emoji: "🪦", title: "Born Unlucky", r: by("luck", -1), v: `${fmtSigned(by("luck", -1).luck)} wins vs the odds` },
    by("luck") && { emoji: "🍀", title: "Horseshoe Award", r: by("luck"), v: `${fmtSigned(by("luck").luck)} wins vs the odds` },
    chalk && { emoji: "🧱", title: "Chalk Merchant", r: chalk, v: `avg odds ${fmtOdds(chalk.avgOdds)}` },
    moon && { emoji: "🚀", title: "Moonshot", r: moon, v: `best hit ${fmtOdds(moon.bestWin)}` },
    by("bozoCount") && { emoji: "🎰", title: "Casino Regular", r: by("bozoCount"), v: `bozo ${by("bozoCount").bozoCount} times` },
    curse && { emoji: "🧿", title: "Bozo Curse", r: curse, v: `${record(curse.bozoCurse)} while bozo` },
    hot && { emoji: "🔥", title: "Heater", r: hot, v: `${hot.streaks.longestW} straight Ws` },
    cold && { emoji: "🥶", title: "Ice Cold", r: cold, v: `${cold.streaks.longestL} straight Ls` },
    loved && loved.crowd.up > loved.crowd.down && { emoji: "🥰", title: "Crowd Favorite", r: loved, v: `👍 ${loved.crowd.up} · 👎 ${loved.crowd.down} in Slack` },
    hated && hated.crowd.down > hated.crowd.up && hated !== loved && { emoji: "🍅", title: "Group Chat Pariah", r: hated, v: `👎 ${hated.crowd.down} · 👍 ${hated.crowd.up} in Slack` },
  ].filter(Boolean) as { emoji: string; title: string; r: PlayerStats; v: string }[];
  return (
    <Section title="Awards">
      <div className="grid grid-cols-2 gap-2">
        {awards.map((a) => (
          <Link to={`/stats/${a.r.playerId}`} key={a.title} className="card p-3 flex gap-2.5 items-center">
            <div className="text-3xl" aria-hidden>{a.emoji}</div>
            <div className="min-w-0">
              <div className="text-[11px] uppercase tracking-wider text-muted font-bold">{a.title}</div>
              <div className="font-bold text-sm truncate">{players[a.r.playerId]?.displayName}</div>
              <div className="text-xs text-ink-2">{a.v}</div>
            </div>
          </Link>
        ))}
      </div>
    </Section>
  );
}

/** Running wins-minus-losses per player, over time. Tap a name to spotlight it. */
function AboveFiveHundred({ data, players }: { data: StatsT; players: Record<string, Player> }) {
  const [focus, setFocus] = useState<string | null>(null);
  const ids = data.players.map((p) => p.playerId);
  const series = useMemo(() => {
    const run: Record<string, number> = Object.fromEntries(ids.map((i) => [i, 0]));
    return data.timeline.map((t) => {
      for (const [pid, r] of Object.entries(t.legs)) {
        if (pid in run && r) run[pid] += r === "W" ? 1 : r === "L" ? -1 : 0;
      }
      return { date: t.date, ...run };
    });
  }, [data, ids]);
  if (series.length < 3) return null;
  return (
    <Section title="Games Above .500">
      <div className="card p-3">
        <div className="h-64">
          <ResponsiveContainer>
            <LineChart data={series} margin={{ top: 8, right: 8, bottom: 0, left: -20 }}>
              <CartesianGrid stroke="var(--grid)" vertical={false} />
              <XAxis dataKey="date" tickFormatter={(d) => fmtDate(d, { month: "short", year: "2-digit" })} tick={{ fill: "var(--muted)", fontSize: 11 }} axisLine={{ stroke: "var(--grid)" }} tickLine={false} minTickGap={40} />
              <YAxis tick={{ fill: "var(--muted)", fontSize: 11 }} axisLine={false} tickLine={false} />
              <ReferenceLine y={0} stroke="var(--muted)" strokeDasharray="3 3" />
              <Tooltip
                contentStyle={{ background: "var(--surface)", border: "1px solid var(--border)", borderRadius: 12, fontSize: 12 }}
                labelFormatter={(d) => fmtDate(String(d), { month: "short", day: "numeric", year: "numeric" })}
                formatter={(v, k) => [fmtSigned(Number(v), 0), players[String(k)]?.displayName ?? k]}
                itemSorter={(i) => -Number(i.value)}
              />
              {ids.map((id) => (
                <Line key={id} dataKey={id} type="monotone" dot={false} strokeWidth={focus === id ? 3 : 2}
                  stroke={slotColor(players[id])} strokeOpacity={focus && focus !== id ? 0.15 : 1} isAnimationActive={false} />
              ))}
            </LineChart>
          </ResponsiveContainer>
        </div>
        <div className="flex flex-wrap gap-x-3 gap-y-1.5 mt-2" role="group" aria-label="Legend: tap to spotlight">
          {ids.map((id) => (
            <button key={id} onClick={() => setFocus(focus === id ? null : id)} aria-pressed={focus === id}
              className="flex items-center gap-1.5 text-xs" style={{ opacity: focus && focus !== id ? 0.5 : 1 }}>
              <span className="w-3 h-[3px] rounded" style={{ background: slotColor(players[id]) }} />
              {players[id]?.displayName}
            </button>
          ))}
        </div>
      </div>
    </Section>
  );
}

/** Every bet × every player. Green won, red lost, gray push. */
function WallOfShame({ data, players }: { data: StatsT; players: Record<string, Player> }) {
  const ids = data.players.map((p) => p.playerId);
  const cols = data.timeline.slice(-40);
  const color = { W: "var(--good)", L: "var(--critical)", P: "var(--muted)" } as const;
  return (
    <Section title="Wall of Shame" right={<span className="text-xs text-muted">last {cols.length} bets</span>}>
      <div className="card p-3 overflow-x-auto">
        <div className="grid gap-[2px]" style={{ gridTemplateColumns: `minmax(64px,auto) repeat(${cols.length}, minmax(12px,1fr))` }}>
          {ids.map((id) => (
            <div key={id} className="contents">
              <div className="text-[11px] font-semibold truncate pr-2 flex items-center">{players[id]?.displayName}</div>
              {cols.map((t) => {
                const r = t.legs[id];
                const killer = r === "L" && Object.values(t.legs).filter((x) => x === "L").length === 1;
                return (
                  <div key={t.betId} title={`${fmtDate(t.date)}: ${r ?? "no leg"}${killer ? " (sole killer)" : ""}${t.nextBozoId === id ? " · became bozo" : ""}`}
                    className="h-4 rounded-[3px] grid place-items-center"
                    style={{ background: r ? color[r] : "var(--surface-2)", opacity: r ? 1 : 0.5, boxShadow: t.nextBozoId === id ? "0 0 0 2px var(--gold)" : undefined }}>
                    {killer && <span className="w-1.5 h-1.5 rounded-full bg-white" />}
                  </div>
                );
              })}
            </div>
          ))}
        </div>
        <div className="flex gap-3 text-[11px] text-muted mt-3 flex-wrap">
          <span><span className="inline-block w-2.5 h-2.5 rounded-sm align-middle mr-1" style={{ background: "var(--good)" }} />Won</span>
          <span><span className="inline-block w-2.5 h-2.5 rounded-sm align-middle mr-1" style={{ background: "var(--critical)" }} />Lost</span>
          <span><span className="inline-block w-2.5 h-2.5 rounded-sm align-middle mr-1" style={{ background: "var(--muted)" }} />Push</span>
          <span><span className="inline-block w-2.5 h-2.5 rounded-sm align-middle mr-1" style={{ boxShadow: "0 0 0 2px var(--gold)" }} />Became bozo</span>
          <span><span className="inline-block w-1.5 h-1.5 rounded-full align-middle mr-1 bg-ink" />Only loser</span>
        </div>
      </div>
    </Section>
  );
}

function VoteMatrix({ data, players }: { data: StatsT; players: Record<string, Player> }) {
  const voters = Object.keys(data.votes);
  if (!voters.length)
    return (
      <Section title="Vote Grudges">
        <div className="card p-4 text-sm text-ink-2">Votes cast in the app show up here — who always votes for whom. The spreadsheet never tracked it, so the grudges start now. 😈</div>
      </Section>
    );
  const cands = [...new Set(voters.flatMap((v) => Object.keys(data.votes[v])))];
  const max = Math.max(1, ...voters.flatMap((v) => Object.values(data.votes[v])));
  return (
    <Section title="Vote Grudges">
      <div className="card p-3 overflow-x-auto">
        <table className="text-xs tabular">
          <thead><tr><th className="p-1.5 text-left text-muted">voter ↓ / for →</th>{cands.map((c) => <th key={c} className="p-1.5"><Avatar p={players[c]} size={22} /></th>)}</tr></thead>
          <tbody>
            {voters.map((v) => (
              <tr key={v}>
                <td className="p-1.5 font-semibold whitespace-nowrap">{players[v]?.displayName}</td>
                {cands.map((c) => {
                  const n = data.votes[v][c] ?? 0;
                  return <td key={c} className="p-0.5"><div className="w-8 h-8 rounded grid place-items-center font-bold" style={{ background: n ? `color-mix(in srgb, var(--accent) ${20 + (n / max) * 80}%, var(--surface-2))` : "var(--surface-2)" }} title={`${players[v]?.displayName} → ${players[c]?.displayName}: ${n}`}>{n || ""}</div></td>;
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Section>
  );
}

/** Who killed a parlay all by themselves: ranked, with the latest kill and the full rap sheet on tap. */
function SoleAssassins({ rows, players }: { rows: PlayerStats[]; players: Record<string, Player> }) {
  const killers = rows.filter((r) => r.soleKiller > 0)
    .sort((a, b) => b.soleKiller - a.soleKiller || (b.soleKills[0]?.date ?? "").localeCompare(a.soleKills[0]?.date ?? ""));
  if (!killers.length) return null;
  const clean = rows.filter((r) => !r.soleKiller && r.w + r.l > 0);
  const max = killers[0].soleKiller;
  const total = killers.reduce((t, r) => t + r.leftOnTable, 0);
  const day = (d: string) => fmtDate(d, { month: "short", day: "numeric", year: "numeric" });
  return (
    <Section title="Sole Assassins" right={<span className="text-xs text-muted whitespace-nowrap">🔪 one leg killed it</span>}>
      <div className="card p-4 min-w-0">
        <div className="text-sm text-ink-2">
          <b className="text-ink">{fmtMoney(total)}</b> left on the table by lone wolves.
        </div>
        <div className="grid grid-cols-1 gap-4 mt-4">
          {killers.map((r) => {
            const last = r.soleKills[0];
            return (
              <details key={r.playerId} className="group min-w-0">
                <summary className="list-none cursor-pointer">
                  <div className="flex items-center gap-3">
                    <Avatar p={players[r.playerId]} size={32} />
                    <div className="min-w-0 flex-1">
                      <div className="flex items-baseline justify-between gap-2">
                        <span className="font-bold truncate">{players[r.playerId]?.displayName}</span>
                        <span className="font-display text-2xl tabular leading-none">{r.soleKiller}</span>
                      </div>
                      <div className="h-2.5 rounded-full bg-surface-2 overflow-hidden mt-1.5" aria-hidden>
                        <div className="h-full rounded-full" style={{ width: `${(r.soleKiller / max) * 100}%`, background: "var(--critical)" }} />
                      </div>
                    </div>
                  </div>
                  {last && (
                    <div className="text-xs text-ink-2 mt-1.5 pl-11 break-words">
                      Last: <b>{day(last.date)}</b> · {last.text} {last.odds != null && <span className="font-mono">{fmtOdds(last.odds)}</span>}
                      {last.toWin ? <> · cost {fmtMoney(last.toWin)}</> : null}
                      <span className="text-muted"> · {fmtMoney(r.leftOnTable)} total{r.soleKiller > 1 && <span className="group-open:hidden"> · tap for all</span>}</span>
                    </div>
                  )}
                </summary>
                {r.soleKiller > 1 && (
                  <div className="pl-11 mt-2 grid gap-1 min-w-0">
                    {r.soleKills.map((k) => (
                      <Link key={k.betId} to={`/bets/${k.betId}`} className="text-xs flex justify-between gap-2 py-1 border-t border-[var(--border)] min-w-0">
                        <span className="min-w-0 truncate"><span className="text-muted">{day(k.date)}</span> · {k.text}</span>
                        <span className="tabular whitespace-nowrap text-ink-2">{k.toWin ? fmtMoney(k.toWin) : ""}</span>
                      </Link>
                    ))}
                  </div>
                )}
              </details>
            );
          })}
        </div>
        {!!clean.length && (
          <div className="text-xs text-muted mt-4 pt-3 border-t border-[var(--border)]">
            😇 Clean hands: {clean.map((r) => players[r.playerId]?.displayName).join(", ")}
          </div>
        )}
      </div>
      <Glossary keys={["soleAssassins"]} title="What counts?" />
    </Section>
  );
}

function Heartbreak({ data, players }: { data: StatsT; players: Record<string, Player> }) {
  const hb = data.group.heartbreaks ?? [];
  if (!hb.length) return null;
  return (
    <Section title="Hall of Heartbreak" right={<span className="text-xs text-muted">closest losses, last 12 months</span>}>
      <div className="card divide-y divide-[var(--border)]">
        {hb.slice(0, 8).map((h, i) => (
          <Link key={`${h.betId}-${h.playerId}`} to={`/bets/${h.betId}`} className="flex items-center gap-3 p-3">
            <div className="w-6 text-center font-display text-muted">{i + 1}</div>
            <Avatar p={players[h.playerId]} size={30} />
            <div className="min-w-0 flex-1">
              <div className="text-sm font-semibold truncate">{h.text}</div>
              <div className="text-xs text-muted">{players[h.playerId]?.displayName} · {fmtDate(h.date, { month: "short", day: "numeric", year: "numeric" })}</div>
            </div>
            <div className="text-sm font-bold tabular whitespace-nowrap" style={{ color: "var(--serious)" }}>{h.margin === 0 ? "by a hair" : `by ${Math.abs(h.margin)}`} 💔</div>
          </Link>
        ))}
      </div>
    </Section>
  );
}

function SlotSplits({ data }: { data: StatsT }) {
  const rows = Object.entries(data.group.bySlot ?? {}).filter(([, r]) => r.w + r.l >= 5);
  if (!rows.length) return null;
  return (
    <Section title="When We Bet" right={<span className="text-xs text-muted">group record by time slot</span>}>
      <div className="card divide-y divide-[var(--border)]">
        {rows.map(([slot, r]) => (
          <div key={slot} className="p-3 flex items-center gap-3 text-sm">
            <div className="flex-1 min-w-0 font-semibold truncate">{slot}</div>
            <div className="w-20 h-2 rounded-full bg-surface-2 overflow-hidden shrink-0" aria-hidden>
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

/** How long since each player was last crowned. Longest drought first: they're "due". */
function DroughtStrip({ droughts, currentBozoId }: { droughts: Record<string, Drought>; currentBozoId?: string }) {
  const { players } = useSession();
  const rows = Object.values(players)
    .filter((p) => p.active)
    .map((p) => ({ p, d: droughts[p.id] }))
    .sort((a, b) => (b.d?.betsSince ?? 9999) - (a.d?.betsSince ?? 9999));
  if (!rows.length) return null;
  return (
    <Section title="Bozo Drought" right={<span className="text-xs text-muted">bets since last crowned</span>}>
      <div className="flex gap-2 overflow-x-auto -mx-4 px-4 pb-1 no-scrollbar">
        {rows.map(({ p, d }, i) => {
          const now = p.id === currentBozoId;
          return (
            <div key={p.id} className="card shrink-0 w-[104px] p-3 flex flex-col items-center text-center"
              style={now ? { boxShadow: "inset 0 0 0 2px var(--gold)" } : undefined}>
              <Avatar p={p} size={40} crown={now} />
              <div className="text-[11px] font-semibold mt-1.5 leading-tight line-clamp-2 min-h-[2.2em]">{p.displayName}</div>
              <div className="font-display text-2xl tabular leading-none mt-1">{now ? "👑" : d ? d.betsSince : "∞"}</div>
              <div className="text-[10px] text-muted mt-1">
                {now ? "bozo now" : d ? (d.betsSince === 1 ? "bet ago" : "bets ago") : "never bozo 😇"}
              </div>
              {d && !now && <div className="text-[10px] text-muted">{fmtDate(d.lastDate, { month: "short", day: "numeric", year: "2-digit" })}</div>}
              {i === 0 && !now && <span className="chip mt-1.5 bg-accent text-white !text-[10px]">due 👀</span>}
            </div>
          );
        })}
      </div>
    </Section>
  );
}

/** How often each final record happened, for one parlay size at a time (a 5-1 and a 6-1 aren't the same week). */
function RecordChart({ data }: { data: StatsT }) {
  const sizes = Object.entries(data.group.records ?? {}).filter(([n]) => Number(n) > 1)
    .map(([n, c]) => ({ n: Number(n), total: Object.values(c).reduce((a, b) => a + b, 0), c }));
  const busiest = [...sizes].sort((a, b) => b.total - a.total)[0]?.n;
  const [pick, setPick] = useState<number | null>(null);
  const size = sizes.find((x) => x.n === pick) ?? sizes.find((x) => x.n === busiest);
  if (!size) return null;
  // Every W-L the size allows, best first, so the shape reads even where a record never happened; push records only if they did
  const plain = Array.from({ length: size.n + 1 }, (_, i) => `${size.n - i}-${i}`);
  const pushes = Object.keys(size.c).filter((r) => !plain.includes(r))
    .sort((a, b) => Number(b.split("-")[0]) - Number(a.split("-")[0]) || a.localeCompare(b));
  const order = [...plain, ...pushes].sort((a, b) => Number(b.split("-")[0]) - Number(a.split("-")[0]) || a.split("-").length - b.split("-").length);
  const rows = order.map((r) => ({ r, n: size.c[r] ?? 0, hit: r.split("-")[1] === "0" }));
  return (
    <Section title="Final Records" right={<span className="text-xs text-muted">{size.total} bets with {size.n} legs</span>}>
      {sizes.length > 1 && (
        <div className="flex gap-1.5 overflow-x-auto pb-2 no-scrollbar" role="tablist" aria-label="Legs in the parlay">
          {sizes.map((x) => (
            <button key={x.n} role="tab" aria-selected={x.n === size.n} onClick={() => setPick(x.n)}
              className={`chip !py-1.5 !px-3 whitespace-nowrap shrink-0 ${x.n === size.n ? "bg-ink text-bg" : "bg-surface-2 text-ink-2"}`}>
              {x.n} legs <span className="opacity-60 ml-1">{x.total}</span>
            </button>
          ))}
        </div>
      )}
      <div className="card p-3">
        <div className="h-52">
          <ResponsiveContainer>
            <BarChart data={rows} margin={{ top: 18, right: 4, bottom: 0, left: -28 }} barCategoryGap="18%">
              <CartesianGrid stroke="var(--grid)" vertical={false} />
              <XAxis dataKey="r" tick={{ fill: "var(--muted)", fontSize: 11 }} axisLine={{ stroke: "var(--grid)" }} tickLine={false} interval={0} />
              <YAxis allowDecimals={false} tick={{ fill: "var(--muted)", fontSize: 11 }} axisLine={false} tickLine={false} />
              <Tooltip cursor={{ fill: "var(--surface-2)" }}
                contentStyle={{ background: "var(--surface)", border: "1px solid var(--border)", borderRadius: 12, fontSize: 12 }}
                labelStyle={{ color: "var(--ink)", fontWeight: 700 }} itemStyle={{ color: "var(--ink-2)" }}
                formatter={(v) => [`${v} bet${v === 1 ? "" : "s"} · ${fmtPct(Number(v) / size.total)}`, ""]} separator="" />
              <Bar dataKey="n" radius={[4, 4, 0, 0]} isAnimationActive={false}>
                {rows.map((x) => <Cell key={x.r} fill={x.hit ? "var(--good)" : "var(--ink-2)"} />)}
                <LabelList dataKey="n" position="top" fill="var(--muted)" fontSize={11} formatter={(v) => (v ? String(v) : "")} />
              </Bar>
            </BarChart>
          </ResponsiveContainer>
        </div>
        <p className="text-xs text-muted mt-1">Green = cashed. Reloads are left out; their record only covers the legs before the roll.</p>
      </div>
    </Section>
  );
}

/** Does the group pin it on whoever lost first? Voted bozos by when their leg played, against random voting
 * among that bet's losers. Only votes where the losers played at different times count. */
function WhoGetsBlamed({ data }: { data: StatsT }) {
  const [view, setView] = useState<"window" | "slot">("window");
  const first = data.group.bozoByFirstLoss;
  if (!first?.bets) return null;
  const f = first.rows.find((r) => r.key === "First loss");
  const src = view === "slot" ? data.group.bozoBySlot : data.group.bozoByWindow;
  const rows = src.rows.map((r) => ({ ...r, label: typeof r.key === "number" ? `Window ${r.key}` : String(r.key) }));
  const max = Math.max(1, ...rows.flatMap((r) => [r.bozo, r.expected]));
  return (
    <Section title="Who Gets Blamed" right={<span className="text-xs text-muted">{first.bets} split votes</span>}>
      {f && (
        <div className="card p-3.5 mb-2">
          <div className="text-[11px] uppercase tracking-wider text-muted font-semibold">First to lose</div>
          <div className="font-display text-2xl tabular mt-0.5">{f.bozo} of {first.bets} votes <span className="text-ink-2 text-base">({fmtPct(f.bozo / first.bets)})</span></div>
          <div className="text-xs text-ink-2 mt-0.5">
            went to someone whose leg lost in the first losing window. Random voting among the losers would give about {Math.round(f.expected)} ({fmtPct(f.expected / first.bets)}).
            {f.expected > 0 && ` That's ${(f.bozo / f.expected).toFixed(1)}× random.`}
          </div>
        </div>
      )}
      <div className="flex gap-1.5 pb-2" role="tablist" aria-label="Group games by">
        {([["window", "Bet's own windows"], ["slot", "NFL slots"]] as const).map(([k, label]) => (
          <button key={k} role="tab" aria-selected={view === k} onClick={() => setView(k)}
            className={`chip !py-1.5 !px-3 whitespace-nowrap ${view === k ? "bg-ink text-bg" : "bg-surface-2 text-ink-2"}`}>{label}</button>
        ))}
      </div>
      {!src.bets ? (
        <div className="card p-4 text-sm text-ink-2">Not enough votes yet.</div>
      ) : (
        <div className="card divide-y divide-[var(--border)]">
          {rows.map((r) => (
            <div key={r.label} className="p-3 text-sm" title={`${r.losers} losing legs in this window`}>
              <div className="flex items-baseline gap-2">
                <div className="flex-1 min-w-0 font-semibold truncate">{r.label}</div>
                <div className="tabular whitespace-nowrap"><b>{r.bozo}</b> <span className="text-muted">bozo · {r.expected.toFixed(1)} if random</span></div>
                <div className="w-12 text-right tabular font-bold" style={{ color: r.bozo >= r.expected ? "var(--critical)" : "var(--good)" }}>
                  {r.expected ? `${(r.bozo / r.expected).toFixed(1)}×` : "—"}
                </div>
              </div>
              <div className="relative h-2 mt-1.5 rounded-full bg-surface-2" aria-hidden>
                <div className="absolute inset-y-0 left-0 rounded-full bg-[var(--ink-2)]" style={{ width: `${(r.bozo / max) * 100}%` }} />
                <div className="absolute -inset-y-1 w-0.5 rounded bg-[var(--accent)]" style={{ left: `calc(${(r.expected / max) * 100}% - 1px)` }} />
              </div>
            </div>
          ))}
        </div>
      )}
      <p className="text-xs text-muted mt-2 px-1">
        {view === "window"
          ? "Window 1 is the bet's earliest game plus anything kicking off within an hour of it, then the next group, and so on. If nobody took a noon game, the afternoon slate is window 1."
          : "NFL legs only, by the standard Sunday slots."} Bar = times voted bozo; red tick = what random voting would give. Above 1× means that window gets blamed more than its share.
      </p>
    </Section>
  );
}

/** Longest runs of winning legs, across bets. Pushes don't break a run. */
function HotStreaks({ data, players }: { data: StatsT; players: Record<string, Player> }) {
  const runs = data.winRuns ?? [];
  if (!runs.length) return null;
  const day = (d: string) => fmtDate(d, { month: "short", day: "numeric", year: "2-digit" });
  return (
    <Section title="Longest Win Streaks" right={<span className="text-xs text-muted">legs in a row</span>}>
      <div className="card divide-y divide-[var(--border)]">
        {runs.slice(0, 8).map((r, i) => (
          <Link key={`${r.playerId}-${r.firstBetId}`} to={`/bets/${r.firstBetId}`} className="flex items-center gap-3 p-3">
            <div className="w-6 text-center font-display text-muted">{i + 1}</div>
            <Avatar p={players[r.playerId]} size={30} />
            <div className="min-w-0 flex-1">
              <div className="text-sm font-semibold truncate">
                {players[r.playerId]?.displayName}
                {r.active && <span className="chip !py-0.5 !px-2 ml-2 text-[11px] bg-accent text-white align-middle">still going</span>}
              </div>
              <div className="text-xs text-muted">{r.from === r.to ? day(r.from) : `${day(r.from)} – ${day(r.to)}`}</div>
            </div>
            <div className="text-right whitespace-nowrap">
              <div className="font-display text-xl tabular leading-none" style={{ color: "var(--good)" }}>{r.n}W</div>
              <div className="text-[11px] text-muted">in a row</div>
            </div>
          </Link>
        ))}
      </div>
      <p className="text-xs text-muted mt-2 px-1">Winning legs in a row, carried across bets. A push doesn't count or break it; a loss ends it.</p>
    </Section>
  );
}

/** Longest stretches between crownings. Someone who left the group isn't "still going". */
function LongestDroughts({ data, players }: { data: StatsT; players: Record<string, Player> }) {
  const runs = (data.droughtRuns ?? []).filter((r) => !r.active || players[r.playerId]?.active !== false);
  if (!runs.length) return null;
  const day = (d: string) => fmtDate(d, { month: "short", day: "numeric", year: "2-digit" });
  return (
    <Section title="Longest Bozo Droughts" right={<span className="text-xs text-muted">bets between crownings</span>}>
      <div className="card divide-y divide-[var(--border)]">
        {runs.slice(0, 8).map((r, i) => (
          <Link key={`${r.playerId}-${r.from}`} to={`/stats/${r.playerId}`} className="flex items-center gap-3 p-3">
            <div className="w-6 text-center font-display text-muted">{i + 1}</div>
            <Avatar p={players[r.playerId]} size={30} />
            <div className="min-w-0 flex-1">
              <div className="text-sm font-semibold truncate">
                {players[r.playerId]?.displayName}
                {r.active && <span className="chip !py-0.5 !px-2 ml-2 text-[11px] bg-accent text-white align-middle">still going</span>}
              </div>
              <div className="text-xs text-muted">{day(r.from)} – {r.to ? day(r.to) : "now"}</div>
            </div>
            <div className="text-right whitespace-nowrap">
              <div className="font-display text-xl tabular leading-none">{r.n}</div>
              <div className="text-[11px] text-muted">{r.n === 1 ? "bet" : "bets"}</div>
            </div>
          </Link>
        ))}
      </div>
      <p className="text-xs text-muted mt-2 px-1">Bets closed between one crowning and the next, counted like the drought strip up top. Before someone's first crowning, it runs from the first bet they played in.</p>
    </Section>
  );
}

/** Most bozo turns in a row. A reload that keeps the same bozo is one turn; a hit that keeps them is another. */
function BackToBack({ data, players }: { data: StatsT; players: Record<string, Player> }) {
  const runs = (data.bozoRuns ?? []).filter((r) => players[r.playerId]?.active !== false || data.players.some((p) => p.playerId === r.playerId));
  if (!runs.length) return null;
  const day = (d: string) => fmtDate(d, { month: "short", day: "numeric", year: "2-digit" });
  return (
    <Section title="Back-to-Back Bozos" right={<span className="text-xs text-muted">most turns in a row</span>}>
      <div className="card divide-y divide-[var(--border)]">
        {runs.slice(0, 8).map((r, i) => (
          <Link key={r.firstBetId} to={`/bets/${r.firstBetId}`} className="flex items-center gap-3 p-3">
            <div className="w-6 text-center font-display text-muted">{i + 1}</div>
            <Avatar p={players[r.playerId]} size={30} />
            <div className="min-w-0 flex-1">
              <div className="text-sm font-semibold truncate">
                {players[r.playerId]?.displayName}
                {r.active && <span className="chip !py-0.5 !px-2 ml-2 text-[11px] bg-accent text-white align-middle">still going</span>}
              </div>
              <div className="text-xs text-muted">{day(r.from)} – {day(r.to)}{r.stays ? ` · ${r.stays} kept by a hit` : ""}</div>
            </div>
            <div className="text-right whitespace-nowrap">
              <div className="font-display text-xl tabular leading-none">{r.n}×</div>
              <div className="text-[11px] text-muted">in a row</div>
            </div>
          </Link>
        ))}
      </div>
      <p className="text-xs text-muted mt-2 px-1">Bets in a row with the same bozo, however they got it: voted, only loser, or kept it after a hit. A reload that keeps the same bozo counts as one turn.</p>
    </Section>
  );
}
