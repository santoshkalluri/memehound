"""CLI, orchestrator, and dashboard — where all the pieces run together."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from collections import deque

from rich.console import Console, Group
from rich.columns import Columns
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__, config, scout as scout_mod, sources as S
from .clusters import Clusters
from .http import HTTP
from .live import LiveExecutor
from .models import Token
from .rpc import Rpc
from .scanner import Scanner
from .tracker import Tracker, wallet_history
from .trader import Trader
from .ws import WsFeed

console = Console()

# lines with these prefixes are pushed to the webhook (if configured)
ALERT_PREFIXES = ("🟩", "🟥", "💀", "🕸", "🛡", "🧠", "🟢", "⚡", "⛔")

RADAR_FILE = "radar.json"
RADAR_KEYS = ("mint", "symbol", "score", "trend", "spark", "safety", "momentum",
              "liquidity_usd", "vol_m5", "pair_created_ms", "roundtrip_pct",
              "mint_renounced", "freeze_renounced", "rug_score", "verdict",
              "boosts")
FEED_STYLES = (("🟩", "bold green"), ("🟥", "bold red"), ("🟢", "green"),
               ("👁", "cyan"), ("⛔", "yellow"), ("🕸", "yellow"),
               ("💀", "red"), ("🧠", "magenta"), ("🛡", "blue"),
               ("🔭", "magenta"), ("📡", "bright_black"),
               ("⚡", "bright_black"))


def dump_radar(path: str, ranked: list[Token], scans: int, scan_s: float):
    """Publish the board so `top` can render it without running an engine."""
    rows = []
    for t in ranked[:15]:
        row = {k: getattr(t, k) for k in RADAR_KEYS}
        row["sources"] = sorted(t.sources)
        row["smart"] = len(t.smart_buyers)
        rows.append(row)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"t": time.time(), "scans": scans,
                       "scan_s": scan_s, "rows": rows}, f)
    except OSError:
        pass


def load_radar(path: str) -> tuple[list[Token], dict]:
    try:
        with open(path, encoding="utf-8") as f:
            blob = json.load(f)
    except (OSError, ValueError):
        return [], {}
    toks = []
    for row in blob.get("rows", []):
        smart = row.pop("smart", 0)
        srcs = row.pop("sources", [])
        tok = Token(**{k: v for k, v in row.items() if k in RADAR_KEYS})
        tok.sources = set(srcs)
        tok.smart_buyers = set(range(smart))   # only the count is displayed
        toks.append(tok)
    return toks, blob


def feed_text(lines: list[str]) -> Text:
    txt = Text()
    for ln in lines:
        style = next((s for emoji, s in FEED_STYLES if emoji in ln[:24]), "white")
        txt.append(ln.rstrip() + "\n", style=style)
    if not lines:
        txt.append("…waiting for events…", style="dim")
    return txt


# ------------------------------------------------------------------ rendering

def radar_table(tokens: list[Token], limit: int = 12) -> Table:
    t = Table(title=None, expand=True, pad_edge=False, border_style="dim")
    for col, justify in (("", "left"), ("sym", "left"), ("score", "right"),
                         ("trend", "left"), ("safe", "right"), ("mom", "right"),
                         ("liq $", "right"), ("vol5m $", "right"),
                         ("age", "right"), ("trip%", "right"),
                         ("auth", "center"), ("rug", "right"), ("src", "left")):
        t.add_column(col, justify=justify, no_wrap=True)
    for tok in tokens[:limit]:
        age = f"{tok.age_min:.0f}m" if tok.age_min is not None else "?"
        trip = f"{tok.roundtrip_pct:.0f}" if tok.roundtrip_pct is not None else "·"
        auth = ("".join({True: "✓", False: "✗", None: "·"}[x]
                        for x in (tok.mint_renounced, tok.freeze_renounced)))
        rug = f"{tok.rug_score:.0f}" if tok.rug_score is not None else "·"
        smart = f" +{len(tok.smart_buyers)}🧠" if tok.smart_buyers else ""
        trend = (Text(f"{tok.spark}{tok.trend:+.0f}",
                      style="green" if tok.trend > 0 else
                            "red" if tok.trend < 0 else "dim")
                 if tok.spark else Text("·", style="dim"))
        t.add_row(tok.verdict, f"{tok.symbol[:10]}{smart}", f"{tok.score:.0f}",
                  trend, f"{tok.safety:.0f}", f"{tok.momentum:.0f}",
                  f"{tok.liquidity_usd:,.0f}", f"{tok.vol_m5:,.0f}", age, trip,
                  auth, rug, ",".join(sorted(tok.sources))[:22])
    return t


def positions_table(trader: Trader, prices: dict[str, float]) -> Table:
    t = Table(expand=True, pad_edge=False, border_style="dim")
    for col in ("sym", "reason", "in SOL", "entry $", "now $", "pnl %",
                "pnl $", "held"):
        t.add_column(col, justify="right" if col != "sym" else "left",
                     no_wrap=True)
    for pos in trader.positions.values():
        now = prices.get(pos.mint, pos.entry_price)
        pnl = pos.pnl_pct(now)
        style = "green" if pnl >= 0 else "red"
        t.add_row(pos.symbol[:10], pos.reason[:14], f"{pos.sol_in:.3f}",
                  f"{pos.entry_price:.8f}", f"{now:.8f}",
                  Text(f"{pnl:+.0f}%", style=style),
                  Text(f"{pos.unrealized_usd(now):+.2f}", style=style),
                  f"{(time.time() - pos.opened) / 60:.0f}m")
    for pos in trader.closed[-3:]:
        style = "green" if pos.realized_usd > 0 else "red"
        t.add_row(Text(f"{pos.symbol[:10]}", style="dim"),
                  Text(pos.exit_reason[:14], style="dim"), f"{pos.sol_in:.3f}",
                  f"{pos.entry_price:.8f}", f"{pos.exit_price:.8f}", "closed",
                  Text(f"{pos.realized_usd:+.2f}", style=style),
                  Text("done", style="dim"))
    return t


def grade_line(meta: dict) -> str:
    return meta.get("label", "manual")


# ------------------------------------------------------------------ the app

class App:
    def __init__(self, cfg, live_flag: bool = False, extra_wallets=(),
                 headless: bool = False):
        self.cfg = cfg
        self.headless = headless
        self.rpc = Rpc(cfg.rpc_url)
        self.scanner = Scanner(cfg, self.rpc)
        self.tracker = Tracker(cfg, self.rpc)
        self.store = scout_mod.Store(cfg.data_dir)
        self.clusters = Clusters(os.path.join(cfg.data_dir, "clusters.json"))
        executor = LiveExecutor.create(cfg, self.rpc, live_flag, console.print)
        self.trader = Trader(cfg, cfg.data_dir, executor,
                             self.resolve_token, self.alert,
                             clusters=self.clusters)
        self.loglines: deque[str] = deque(maxlen=12)
        self.ranked: list[Token] = []
        self.prices: dict[str, float] = {}
        self.ws: WsFeed | None = None
        self._alerted: set[str] = set()
        for w in cfg.tracked_wallets or []:
            self.tracker.track(w, "config")
        for w in extra_wallets:
            self.tracker.track(w, "cli")
        for w, meta in self.store.wallets.items():
            self.tracker.track(w, grade_line(meta))
        self.tracker.listeners.append(self.on_event)

    def log(self, msg: str):
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        self.loglines.append(line)
        if self.headless:
            console.print(line)

    def alert(self, msg: str):
        """Log + append to alerts.jsonl + push to webhook for the loud stuff."""
        self.log(msg)
        try:
            os.makedirs(self.cfg.data_dir, exist_ok=True)
            with open(os.path.join(self.cfg.data_dir, "alerts.jsonl"),
                      "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": round(time.time(), 1),
                                    "msg": msg}) + "\n")
        except OSError:
            pass
        url = self.cfg.alerts.webhook_url
        if url and msg.startswith(ALERT_PREFIXES):
            try:
                asyncio.get_running_loop().create_task(
                    HTTP.post_json(url, {"content": msg}, tries=1))
            except RuntimeError:
                pass

    async def resolve_token(self, mint: str) -> Token | None:
        tok = self.scanner.tokens.get(mint)
        if tok is not None and tok.roundtrip_pct is not None:
            return tok
        try:
            return await self.scanner.deep_check(mint)
        except Exception:
            return None

    async def on_event(self, ev):
        tok = self.scanner.tokens.get(ev.mint)
        sym = tok.symbol if tok else ev.mint[:6] + "…"
        label = self.tracker.wallets.get(ev.wallet, "")[:10]
        self.log(f"👁 [{label}] {ev.wallet[:6]}… {ev.side} {sym} "
                 f"{ev.sol_amount:.2f} SOL")
        await self.trader.on_wallet_event(ev, await S.sol_price())

    async def scan_cycle(self):
        self.ranked = await self.scanner.scan()
        solp = await S.sol_price()
        for tok in self.ranked:
            if tok.verdict == "🟢":
                self.trader.shadow.mark("green", tok)
                if tok.score >= 70 and tok.mint not in self._alerted:
                    self._alerted.add(tok.mint)
                    self.alert(f"🟢 {tok.symbol} score {tok.score:.0f} "
                               f"(trend {tok.trend:+.0f}) "
                               f"liq ${tok.liquidity_usd:,.0f} "
                               f"age {tok.age_min:.0f}m  {tok.mint}")
                await self.trader.maybe_fresh_green(tok, solp)
        prices = {t.mint: t.price_usd for t in self.ranked if t.price_usd}
        need = ((set(self.trader.positions) | self.trader.shadow.pending_mints())
                - set(prices))
        if need:
            for m, p in (await S.jup_prices(list(need))).items():
                known = self.scanner.tokens.get(m)
                # a quote 99.9% below last-known on a token with live liquidity
                # is index lag / pool migration, not a fill price — treat it as
                # missing and let the dead-token reaper's grace period decide
                if (known and known.price_usd and known.liquidity_usd > 1000
                        and p < known.price_usd * 0.001):
                    continue
                prices[m] = p
        self.prices = prices
        await self.trader.refresh(prices, self.scanner.tokens, await S.sol_price())
        self.trader.save()
        dump_radar(os.path.join(self.cfg.data_dir, RADAR_FILE), self.ranked,
                   self.scanner.scans, self.scanner.last_scan_s)

    # ---- dashboard

    def render(self):
        mode = "[red bold]LIVE[/]" if self.trader.executor else "[cyan]PAPER[/]"
        why = self.trader.breaker(1.0) or "ok"
        s = self.trader.pnl_summary(self.prices)
        feed = ("[green]⚡ realtime[/]" if self.ws and self.ws.connected
                else "[yellow]○ polling[/]")
        pushes = self.ws.notifications if self.ws else 0
        head = (f"[b]memehound[/] v{__version__} · {mode} · {feed} ({pushes}) · "
                f"scan #{self.scanner.scans} ({self.scanner.last_scan_s:.0f}s) · "
                f"radar {len(self.ranked)} · wallets {len(self.tracker.wallets)} "
                f"(polls {self.tracker.polls}) · day {s['day_spent_sol']} SOL · "
                f"realized ${s['realized_usd']:+.2f} · breaker {why}")
        wl = Table(expand=True, pad_edge=False, border_style="dim", show_header=False)
        wl.add_column("w", no_wrap=True)
        for addr, label in list(self.tracker.wallets.items())[:8]:
            wl.add_row(f"{addr[:6]}…{addr[-4:]}  [dim]{label[:34]}[/]")
        feed = Text("\n".join(self.loglines) or "…waiting for events…")
        sh = s["shadow"]
        shadow_line = " · ".join(
            f"{k}: n={v.get('n', 0)}"
            + (f" hit60m={v['hit_rate_60m']:.0%} med={v['median_60m_pct']:+.1f}%"
               if v.get("n") else "")
            for k, v in sh.items())
        return Group(
            Panel(head, border_style="dim"),
            Panel(radar_table(self.ranked), title="radar", border_style="dim"),
            Columns([Panel(wl, title="smart wallets", border_style="dim"),
                     Panel(feed, title="feed", border_style="dim")],
                    expand=True),
            Panel(positions_table(self.trader, self.prices),
                  title=f"positions · closed {s['closed']} "
                        f"(win {s['win_rate'] if s['win_rate'] is not None else '—'}) "
                        f"· unrealized ${s['unrealized_usd']:+.2f} · "
                        f"shadow {shadow_line}",
                  border_style="dim"),
        )

    async def watch(self, minutes: float | None = None):
        stop = asyncio.Event()
        if self.cfg.tracker.websocket:
            self.ws = WsFeed(self.cfg.rpc_url, self.tracker.enqueue_sig,
                             self.log, self.cfg.tracker.ws_max_subs)
            self.tracker.ws = self.ws
            for w in self.tracker.wallets:
                self.ws.want(w)

        async def scout_loop():
            every = float(self.cfg.scout.auto_every_min or 0) * 60
            if every <= 0:
                return
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=every)
                    return
                except asyncio.TimeoutError:
                    pass
                seasoned = [t for t in self.ranked
                            if t.pair_address and (t.age_min or 0) > 60]
                hot = [t.pair_address for t in
                       (seasoned or [t for t in self.ranked if t.pair_address])
                       ][: self.cfg.scout.pairs_to_sample]
                if not hot:
                    continue
                try:
                    before = set(self.store.wallets)
                    self.log("🔭 auto-scout sweep…")
                    await scout_mod.run_scout(self.cfg, self.rpc, hot, self.store)
                    new = set(self.store.wallets) - before
                    for w in new:
                        self.tracker.track(w, grade_line(self.store.wallets[w]))
                        self.alert(f"🧠 new smart wallet earned tracking: {w}  "
                                   f"{self.store.wallets[w].get('label', '')}")
                    if not new:
                        self.log(f"🔭 auto-scout: none passed the bar "
                                 f"({len(self.store.graded)} wallets graded all-time)")
                except Exception as e:
                    self.log(f"scout error: {e!r}")

        async def scan_loop():
            while not stop.is_set():
                t0 = time.time()
                try:
                    await self.scan_cycle()
                    if self.headless:
                        g = sum(1 for t in self.ranked if t.verdict == "🟢")
                        self.log(f"📡 scan #{self.scanner.scans}: "
                                 f"{len(self.ranked)} on radar, {g} green, "
                                 f"{self.scanner.last_scan_s:.0f}s")
                except Exception as e:
                    self.log(f"scan error: {e!r}")
                wait = max(5.0, self.cfg.scan_interval_s - (time.time() - t0))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass

        tasks = [asyncio.create_task(scan_loop()),
                 asyncio.create_task(self.tracker.run(stop)),
                 asyncio.create_task(scout_loop())]
        if self.ws is not None:
            tasks.append(asyncio.create_task(self.ws.run(stop)))
        deadline = time.time() + minutes * 60 if minutes else None
        try:
            if self.headless:
                while not stop.is_set():
                    if deadline and time.time() >= deadline:
                        break
                    await asyncio.sleep(1)
            else:
                from rich.live import Live
                with Live(self.render(), console=console,
                          refresh_per_second=1) as live:
                    while True:
                        if deadline and time.time() >= deadline:
                            break
                        live.update(self.render())
                        await asyncio.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.trader.save()
            self.log("state saved. bye.")


# ------------------------------------------------------------------ commands

async def cmd_scan(app: App):
    await app.scan_cycle()
    console.print(radar_table(app.ranked, 15))
    console.print(f"[dim]{len(app.scanner.tokens)} tokens tracked · "
                  f"scan {app.scanner.last_scan_s:.1f}s · "
                  f"api errors {HTTP.errors or 'none'}[/]")


async def cmd_top(app: App):
    """Read-only live dashboard attached to the running watch daemon.

    Renders from the daemon's published files (radar.json, watch.log, trader
    state) — no engine, no writes, safe to run alongside it. Ctrl-C detaches;
    the daemon doesn't notice.
    """
    from rich.live import Live

    from .trader import Trader as _Trader
    data = app.cfg.data_dir
    logpath = os.path.join(data, "watch.log")
    pidpath = os.path.join(data, "watch.pid")
    prices: dict[str, float] = {}
    solp = 0.0

    def daemon_state() -> str:
        try:
            with open(pidpath, encoding="utf-8") as f:
                pid = int(f.read().split()[0])
            os.kill(pid, 0)                    # signal 0 = existence check
            return f"[bold green]● live[/] [dim]pid {pid}[/]"
        except (OSError, ValueError):
            return "[bold red]○ daemon down[/] [dim]run: memehound start[/]"

    def render():
        t = _Trader(app.cfg, data)             # fresh read of state files
        s = t.pnl_summary(prices)
        ranked, meta = load_radar(os.path.join(data, RADAR_FILE))
        radar_age = time.time() - meta.get("t", 0) if meta else 0
        try:
            with open(logpath, encoding="utf-8") as f:
                tail = f.readlines()[-12:]
        except OSError:
            tail = []
        sh = " · ".join(
            f"{k} n={v.get('n', 0)}"
            + (f" hit {v['hit_rate_60m']:.0%} med {v['median_60m_pct']:+.1f}%"
               if v.get("n") else "")
            for k, v in s["shadow"].items())
        pnl_style = "green" if s["realized_usd"] + s["unrealized_usd"] >= 0 else "red"
        head = (f"[b cyan]memehound[/] {daemon_state()} · "
                f"SOL ${solp:,.0f} · scan #{meta.get('scans', '—')} "
                f"[dim]({radar_age:.0f}s ago)[/] · "
                f"open {s['open']} · closed {s['closed']} "
                f"(win {s['win_rate'] if s['win_rate'] is not None else '—'}) · "
                f"[{pnl_style}]realized ${s['realized_usd']:+.2f} · "
                f"unrealized ${s['unrealized_usd']:+.2f}[/] · "
                f"day {s['day_spent_sol']} SOL · [dim]{time.strftime('%H:%M:%S')}[/]")
        return Group(
            Panel(head, border_style="cyan"),
            Panel(radar_table(ranked, 10),
                  title=f"[b]radar[/] · top {min(10, len(ranked))}",
                  border_style="dim"),
            Panel(feed_text(tail), title="[b]feed[/]", border_style="dim"),
            Panel(positions_table(t, prices),
                  title=f"[b]positions[/] · shadow: {sh}", border_style="dim"),
        )

    solp = await S.sol_price()
    last_px = time.time()
    try:
        with Live(render(), console=console, refresh_per_second=1) as live:
            while True:
                if time.time() - last_px > 10:
                    solp = await S.sol_price()
                    mints = list(_Trader(app.cfg, data).positions)
                    if mints:
                        prices.update(await S.jup_prices(mints))
                    last_px = time.time()
                live.update(render())
                await asyncio.sleep(1)
    except KeyboardInterrupt:
        pass


async def cmd_check(app: App, mint: str):
    tok = await app.scanner.deep_check(mint)
    console.print(radar_table([tok], 1))
    lines = [
        f"mint       {tok.mint}",
        f"name       {tok.name}  ·  dex {tok.dex}  ·  pair {tok.pair_address[:12]}…",
        f"authority  mint renounced: {tok.mint_renounced}  ·  "
        f"freeze renounced: {tok.freeze_renounced}",
        f"holders    top10 (excl. pool): "
        + (f"{tok.top10_pct:.1f}%" if tok.top10_pct is not None
           else "unavailable on this RPC"),
        f"honeypot   round-trip retains "
        + (f"{tok.roundtrip_pct:.1f}%" if tok.roundtrip_pct is not None
           else "no route yet"),
        f"rugcheck   risk {tok.rug_score} · {', '.join(tok.rug_risks) or 'no flags'}",
        f"verdict    {tok.verdict}  (safety {tok.safety} · momentum {tok.momentum})",
    ]
    console.print(Panel("\n".join(lines), border_style="dim"))


async def cmd_wallet(app: App, addr: str):
    with console.status("reading wallet history from chain…"):
        events = await wallet_history(app.rpc, addr, max_swaps=20, max_tx=30)
    t = Table(expand=True, border_style="dim")
    for col in ("time", "side", "mint", "qty", "SOL"):
        t.add_column(col)
    for ev in events:
        t.add_row(time.strftime("%m-%d %H:%M", time.localtime(ev.ts)), ev.side,
                  ev.mint[:10] + "…", f"{ev.token_amount:,.0f}",
                  f"{ev.sol_amount:.3f}")
    console.print(t)
    g = scout_mod.grade(events, addr)
    ok = scout_mod.passes(g, app.cfg.scout)
    console.print(Panel(
        f"closed {g.closed_trades} · win rate {g.win_rate:.0%} · "
        f"net {g.net_sol:+.2f} SOL · best x{g.best_multiple} · "
        f"median hold {g.median_hold_min}m · open {g.open_positions}\n"
        f"{'✅ passes smart-money bar' if ok else '❌ below smart-money bar'}"
        f" (needs ≥{app.cfg.scout.min_closed_trades} closed, "
        f"≥{app.cfg.scout.min_win_rate:.0%} wr, "
        f"≥{app.cfg.scout.min_net_sol} SOL net)",
        title=f"grade: {addr[:10]}…", border_style="dim"))


async def cmd_scout(app: App):
    await app.scan_cycle()
    # pairs need some age: traders on 2-minute-old pairs have no closed
    # round-trips to grade yet
    seasoned = [t for t in app.ranked
                if t.pair_address and (t.age_min or 0) > 60]
    hot = (seasoned or [t for t in app.ranked if t.pair_address]
           )[: app.cfg.scout.pairs_to_sample]
    console.print(f"scouting pairs: {', '.join(t.symbol for t in hot)}")
    grades = await scout_mod.run_scout(app.cfg, app.rpc,
                                       [t.pair_address for t in hot],
                                       app.store, progress=console.print)
    kept = [g for g in grades if scout_mod.passes(g, app.cfg.scout)]
    console.print(f"\n[b]{len(kept)}[/] wallet(s) earned tracking "
                  f"({len(app.store.wallets)} total in data/tracked.json)")
    for w, meta in app.store.wallets.items():
        console.print(f"  {w}  [dim]{grade_line(meta)}[/]")


async def cmd_report(app: App):
    mints = list(app.trader.positions) + list(app.trader.shadow.pending_mints())
    if mints:
        app.prices = await S.jup_prices(mints)
        app.trader.shadow.fill(app.prices)
    s = app.trader.pnl_summary(app.prices)
    for pos in app.trader.positions.values():
        now = app.prices.get(pos.mint, 0.0)
        if now:
            console.print(f"  open: {pos.symbol} {pos.sol_in} SOL @ "
                          f"${pos.entry_price:.8f} → ${now:.8f} "
                          f"({pos.pnl_pct(now):+.1f}%, "
                          f"${pos.unrealized_usd(now):+.2f})")
    console.print(Panel(
        f"open {s['open']} · closed {s['closed']} · "
        f"win rate {s['win_rate'] if s['win_rate'] is not None else '—'}\n"
        f"realized ${s['realized_usd']:+.2f} · "
        f"unrealized ${s['unrealized_usd']:+.2f} · "
        f"deployed today {s['day_spent_sol']} SOL\n"
        f"shadow ledger: {s['shadow']}",
        title="performance", border_style="dim"))


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="memehound",
        description="Solana memecoin radar, smart-wallet scout, copy-trader. "
                    "Paper mode unless triple-armed.")
    ap.add_argument("--config", default="config.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan", help="one radar sweep, print the board")
    p = sub.add_parser("check", help="deep-dive one mint")
    p.add_argument("mint")
    p = sub.add_parser("wallet", help="recent trades + grade for a wallet")
    p.add_argument("addr")
    sub.add_parser("scout", help="discover + grade smart wallets, save winners")
    p = sub.add_parser("watch", help="run radar + tracker + trader")
    p.add_argument("--live", action="store_true",
                   help="arm live trading (also needs config + env key)")
    p.add_argument("--track", nargs="*", default=[],
                   help="extra wallet addresses to follow this session")
    p.add_argument("--minutes", type=float, default=None,
                   help="stop after N minutes (default: run until Ctrl-C)")
    p.add_argument("--headless", action="store_true",
                   help="log lines instead of the dashboard")
    sub.add_parser("report", help="PnL + shadow-ledger signal quality")
    sub.add_parser("top", help="live dashboard attached to the watch daemon "
                               "(read-only, Ctrl-C to detach)")

    args = ap.parse_args(argv)
    cfg = config.load(args.config)

    async def run():
        app = App(cfg,
                  live_flag=getattr(args, "live", False),
                  extra_wallets=getattr(args, "track", []),
                  headless=getattr(args, "headless", False))
        try:
            if args.cmd == "scan":
                await cmd_scan(app)
            elif args.cmd == "check":
                await cmd_check(app, args.mint)
            elif args.cmd == "wallet":
                await cmd_wallet(app, args.addr)
            elif args.cmd == "scout":
                await cmd_scout(app)
            elif args.cmd == "watch":
                await app.watch(args.minutes)
            elif args.cmd == "report":
                await cmd_report(app)
            elif args.cmd == "top":
                await cmd_top(app)
        finally:
            await HTTP.close()

    asyncio.run(run())
