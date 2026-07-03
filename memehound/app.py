"""CLI, orchestrator, and dashboard — where all the pieces run together."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from collections import deque

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__, config, scout as scout_mod, sources as S, ui
from .clusters import Clusters
from .http import HTTP
from .live import LiveExecutor
from .models import Token
from .rpc import Rpc
from .scanner import Scanner
from .traderdb import TraderDB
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
              "boosts", "tape_organic", "inflow_dumb")
def dump_radar(path: str, ranked: list[Token], scans: int, scan_s: float,
               top_series=None, ws_mb: float = 0.0):
    """Publish the board so `top` can render it without running an engine."""
    rows = []
    for t in ranked[:15]:
        row = {k: getattr(t, k) for k in RADAR_KEYS}
        row["sources"] = sorted(t.sources)
        row["smart"] = len(t.smart_buyers)
        rows.append(row)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"t": time.time(), "scans": scans,
                       "scan_s": scan_s, "rows": rows, "ws_mb": ws_mb,
                       "top_series": top_series}, f)
        os.replace(tmp, path)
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


def daemon_pid(data_dir: str) -> int | None:
    """The running watch daemon's pid — via pid file (start.sh) or process
    table (systemd service), whichever answers."""
    try:
        with open(os.path.join(data_dir, "watch.pid"), encoding="utf-8") as f:
            pid = int(f.read().split()[0])
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        pass
    import subprocess
    try:
        out = subprocess.run(["pgrep", "-f", "run.py watch"],
                             capture_output=True, text=True, timeout=5)
        pids = [int(p) for p in out.stdout.split() if p.strip()]
        pids = [p for p in pids if p != os.getpid()]
        return pids[0] if pids else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


# ------------------------------------------------------------------ rendering

def grade_line(meta: dict) -> str:
    return meta.get("label", "manual")


# ------------------------------------------------------------------ the app

class App:
    def __init__(self, cfg, live_flag: bool = False, extra_wallets=(),
                 headless: bool = False):
        self.cfg = cfg
        self.headless = headless
        S.BIRDEYE_KEY = getattr(cfg, "birdeye_key", "") or ""
        self.rpc = Rpc(cfg.rpc_url, fallback_url=(cfg.rpc_url_2 or None))
        self.scanner = Scanner(cfg, self.rpc)
        self.tracker = Tracker(cfg, self.rpc)
        self.store = scout_mod.Store(cfg.data_dir)
        self.traderdb = TraderDB(self.store.graded)
        self.scanner.enricher.traderdb = self.traderdb
        self.clusters = Clusters(os.path.join(cfg.data_dir, "clusters.json"))
        executor = LiveExecutor.create(cfg, self.rpc, live_flag, console.print)
        self.trader = Trader(cfg, cfg.data_dir, executor,
                             self.resolve_token, self.alert,
                             clusters=self.clusters)
        # tiny sells of mints we HOLD must never be dust-filtered
        self.tracker.hold_check = lambda mint: mint in self.trader.positions
        self.loglines: deque[str] = deque(maxlen=30)
        self.ranked: list[Token] = []
        self.prices: dict[str, float] = {}
        self.sol: float = 0.0
        self.ws: WsFeed | None = None
        self.poolfeed: WsFeed | None = None     # tick-level exit subscriptions
        self.pair_to_mint: dict[str, str] = {}
        self.poolq: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._pool_last: dict[str, float] = {}
        self._alerted: set[str] = set()
        self._inflow_alerted: set[str] = set()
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
            apath = os.path.join(self.cfg.data_dir, "alerts.jsonl")
            if (os.path.exists(apath)
                    and os.path.getsize(apath) > 5 * 2**20):
                os.replace(apath, apath + ".old")
            with open(apath, "a", encoding="utf-8") as f:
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

    def make_passive(self):
        """CLI one-shot beside a running daemon: read everything, write
        nothing, trade nothing — two engines must never share one book."""
        self.trader.persist = False
        for k in ("enabled", "fresh_green_paper", "smart_inflow_paper"):
            self.cfg.copy.as_dict()[k] = False
        self.log("👓 daemon owns the book — running read-only")

    async def resolve_token(self, mint: str) -> Token | None:
        tok = self.scanner.tokens.get(mint)
        if tok is not None and tok.roundtrip_pct is not None:
            return tok
        try:
            return await self.scanner.deep_check(mint)
        except Exception:
            return None

    def _on_pool_activity(self, pair: str, _sig: str):
        """A swap just happened in a pool we hold — schedule a fast re-price
        (throttled per mint so a busy pool doesn't melt the price API)."""
        mint = self.pair_to_mint.get(pair)
        if not mint or mint not in self.trader.positions:
            return
        now = time.monotonic()
        if now - self._pool_last.get(mint, 0.0) < 2.5:
            return
        self._pool_last[mint] = now
        try:
            self.poolq.put_nowait(mint)
        except asyncio.QueueFull:
            pass

    def _sync_pool_subs(self):
        """Keep the pool feed subscribed to exactly the held positions."""
        if self.poolfeed is None:
            return
        want = {p.pair_address: m for m, p in self.trader.positions.items()
                if p.pair_address}
        self.pair_to_mint = want
        for pair in want:
            self.poolfeed.want(pair)
        for pair in list(self.poolfeed.wanted):
            if pair not in want:
                self.poolfeed.unwant(pair)

    async def on_event(self, ev):
        tok = self.scanner.tokens.get(ev.mint)
        sym = tok.symbol if tok else ev.mint[:6] + "…"
        label = self.tracker.wallets.get(ev.wallet, "")[:10]
        self.log(f"👁 [{label}] {ev.wallet[:6]}… {ev.side} {sym} "
                 f"{ev.sol_amount:.2f} SOL")
        await self.trader.on_wallet_event(ev, await S.sol_price())
        self._sync_pool_subs()

    async def scan_cycle(self):
        self.ranked = await self.scanner.scan()
        solp = await S.sol_price()
        self.sol = solp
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
        for tok in self.ranked:
            if len(tok.inflow_proven) >= self.cfg.copy.min_inflow_proven:
                if tok.mint not in self._inflow_alerted:
                    self._inflow_alerted.add(tok.mint)
                    self.alert(f"🧲 smart inflow: {len(tok.inflow_proven)} "
                               f"proven trader(s) bought {tok.symbol} "
                               f"(${sum(tok.inflow_proven.values()):,.0f})  "
                               f"{tok.mint}")
                await self.trader.maybe_smart_inflow(tok, solp)
        # ranked tokens count as priced only if a feed refreshed them THIS
        # scan — a token that left the feeds keeps a frozen price_usd, and
        # exiting on frozen prices is how stops silently stop working
        now = time.time()
        prices = {t.mint: t.price_usd for t in self.ranked
                  if t.price_usd and now - t.seen_at < 120}
        need = ((set(self.trader.positions) | self.trader.shadow.pending_mints())
                - set(prices))
        if need:
            for m, p in (await S.jup_prices(list(need))).items():
                known = self.scanner.tokens.get(m)
                # a quote 99.9% below last-known on a FRESHLY-SEEN token with
                # live liquidity is index lag / pool migration, not a fill
                # price — treat as missing; the reaper's grace period decides
                if (known and known.price_usd and known.liquidity_usd > 1000
                        and now - known.seen_at < 120
                        and p < known.price_usd * 0.001):
                    continue
                prices[m] = p
        self.prices = prices
        await self.trader.refresh(prices, self.scanner.tokens, await S.sol_price())
        self.trader.save()
        top_series = None
        if self.ranked:
            lead = self.ranked[0]
            series = list(self.scanner.price_hist.get(lead.mint, []))
            if len(series) >= 2:
                top_series = [lead.symbol, series]
        if self.trader.persist:
            ws_mb = sum(f.bytes_in for f in
                        (self.ws, getattr(self, "poolfeed", None),
                         getattr(self, "programfeed", None),
                         getattr(self, "tapefeed", None)) if f) / 1e6
            dump_radar(os.path.join(self.cfg.data_dir, RADAR_FILE),
                       self.ranked, self.scanner.scans,
                       self.scanner.last_scan_s, top_series,
                       ws_mb=round(ws_mb, 1))
        self._sync_pool_subs()

    # ---- dashboard

    def render(self):
        return ui.build(
            console,
            mode="LIVE" if self.trader.executor else "PAPER",
            daemon=None,
            ws_live=(self.ws.connected if self.ws else None),
            pushes=(self.ws.notifications if self.ws else 0),
            sol=self.sol,
            scan_n=self.scanner.scans,
            scan_s=self.scanner.last_scan_s,
            scan_age=None,
            tokens=self.ranked,
            trader=self.trader,
            prices=self.prices,
            feed=list(self.loglines),
            n_wallets=len(self.tracker.wallets),
            db=self.traderdb.counts(),
            roster=self.store.wallets,
            breaker=self.trader.breaker_status(self.sol),
            attach_mode=False,
            charts={"token": (
                (self.ranked[0].symbol,
                 list(self.scanner.price_hist.get(self.ranked[0].mint, [])))
                if self.ranked else None)},
        )

    async def watch(self, minutes: float | None = None):
        stop = asyncio.Event()
        # graceful SIGTERM (./stop.sh, systemd): flush state instead of dying
        try:
            import signal
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
        if self.cfg.tracker.websocket:
            self.ws = WsFeed(self.cfg.rpc_url, self.tracker.enqueue_sig,
                             self.log, self.cfg.tracker.ws_max_subs)
            self.tracker.ws = self.ws
            for w in self.tracker.wallets:
                self.ws.want(w)
            self.poolfeed = WsFeed(self.cfg.rpc_url, self._on_pool_activity,
                                   lambda *_: None, max_subs=12)
            self._sync_pool_subs()              # restored positions subscribe now

        launchlane = programfeed = None
        if self.cfg.launch.enabled and self.trader.executor is None:
            from .feeds import HeliusMintTape, PumpPortalCreates
            from .launch import LaunchLane
            launchlane = LaunchLane(self.cfg, self.rpc, self.trader, self.log,
                                    tiers=self.traderdb.tier)
            # creates ride PumpPortal's free stream; the Helius program
            # firehose is dead money (26 GB/day ≈ 15M credits/mo at 20/MB).
            # The tape comes back per-mint, governed by a daily byte budget.
            self.programfeed = programfeed = PumpPortalCreates(
                launchlane.on_event, self.log,
                api_key=getattr(self.cfg, "pumpportal_key", ""))
            # the tape rides the second key when one exists — its own
            # credit pool, so tape bytes never crowd out HTTP reads
            self.tapefeed = HeliusMintTape(
                self.cfg.rpc_url_2 or self.cfg.rpc_url,
                launchlane.on_event, self.log,
                max_subs=self.cfg.launch.tape_max_subs,
                mb_per_day=self.cfg.launch.tape_mb_per_day)
            launchlane.tape = self.tapefeed
            self.log("🚀 launch lane armed (paper): watching pump.fun creates")

        async def tick_loop():
            """Consume pool-activity triggers: fresh price + exit check in ~2s."""
            while not stop.is_set():
                try:
                    mint = await asyncio.wait_for(self.poolq.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                if mint not in self.trader.positions:
                    continue
                try:
                    px = (await S.jup_prices([mint])).get(mint)
                    if px:
                        self.prices[mint] = px
                        await self.trader.tick(mint, px,
                                               self.scanner.tokens.get(mint),
                                               await S.sol_price())
                except Exception:
                    pass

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
                winners = scout_mod.pick_winners(self.scanner.tokens,
                                                 self.cfg.scout)
                seasoned = [t for t in self.ranked
                            if t.pair_address and (t.age_min or 0) > 60]
                hot = [t.pair_address for t in
                       (seasoned or [t for t in self.ranked if t.pair_address])
                       ][: self.cfg.scout.pairs_to_sample]
                if not hot and not winners:
                    continue
                try:
                    for w, action, label in await scout_mod.revalidate(
                            self.cfg, self.rpc, self.store):
                        if action == "demoted":
                            self.tracker.untrack(w)
                            self.alert(f"🧊 demoted {w}  {label} — "
                                       f"spot un-earned, copies stop")
                        elif action == "strike":
                            self.log(f"⚠️ strike on {w[:6]}… ({label})")
                        else:
                            self.log(f"✅ revalidated {w[:6]}… ({label})")
                except Exception as e:
                    self.log(f"revalidate error: {e!r}")
                try:
                    before = set(self.store.wallets)
                    self.log("🔭 auto-scout sweep… winners: " + (", ".join(
                        f"{t.symbol}+{max(t.chg_h1, t.chg_h24):.0f}%"
                        for t in winners) or "none"))
                    lb = None
                    if launchlane is not None and launchlane.winner_buyers:
                        lb = launchlane.winner_buyers[:]
                        launchlane.winner_buyers.clear()
                    await scout_mod.run_scout(self.cfg, self.rpc, hot,
                                              self.store, winners=winners,
                                              launch_buyers=lb)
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
                    import traceback
                    self.log(f"scan error: {e!r}")
                    try:
                        with open(os.path.join(self.cfg.data_dir,
                                               "errors.log"), "a",
                                  encoding="utf-8") as f:
                            f.write(f"--- {time.strftime('%F %T')}\n")
                            f.write(traceback.format_exc())
                    except OSError:
                        pass
                wait = max(5.0, self.cfg.scan_interval_s - (time.time() - t0))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass

        tasks = [asyncio.create_task(scan_loop()),
                 asyncio.create_task(self.tracker.run(stop)),
                 asyncio.create_task(scout_loop()),
                 asyncio.create_task(tick_loop())]
        if self.ws is not None:
            tasks.append(asyncio.create_task(self.ws.run(stop)))
        if self.poolfeed is not None:
            tasks.append(asyncio.create_task(self.poolfeed.run(stop)))
        if launchlane is not None:
            tasks.append(asyncio.create_task(launchlane.run(stop)))
            tasks.append(asyncio.create_task(programfeed.run(stop)))
            tasks.append(asyncio.create_task(self.tapefeed.run(stop)))
        deadline = time.time() + minutes * 60 if minutes else None
        try:
            if self.headless:
                while not stop.is_set():
                    if deadline and time.time() >= deadline:
                        break
                    await asyncio.sleep(1)
            else:
                from rich.live import Live
                with Live(self.render(), console=console, screen=True,
                          refresh_per_second=2) as live:
                    while not stop.is_set():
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
            self.clusters.save(force=True)
            self.log("state saved. bye.")


# ------------------------------------------------------------------ commands

async def cmd_scan(app: App):
    if daemon_pid(app.cfg.data_dir):
        app.make_passive()
    await app.scan_cycle()
    console.print(ui.radar_table(app.ranked, wide=console.width >= ui.WIDE_AT,
                                 max_rows=15))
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
    prices: dict[str, float] = {}
    solp = 0.0

    def daemon_alive() -> bool:
        return daemon_pid(data) is not None

    def render():
        t = _Trader(app.cfg, data)             # fresh read of state files
        ranked, meta = load_radar(os.path.join(data, RADAR_FILE))
        try:
            with open(logpath, encoding="utf-8") as f:
                tail = [ln.rstrip() for ln in f.readlines()[-40:]]
        except OSError:
            tail = []
        return ui.build(
            console,
            mode=None,
            daemon=daemon_alive(),
            ws_live=None,
            pushes=0,
            sol=solp,
            scan_n=meta.get("scans", 0),
            scan_s=meta.get("scan_s", 0.0),
            scan_age=(time.time() - meta["t"]) if meta.get("t") else None,
            tokens=ranked,
            trader=t,
            prices=prices,
            feed=tail,
            n_wallets=len(app.tracker.wallets),
            db=app.traderdb.counts(),
            roster=scout_mod.Store(app.cfg.data_dir).wallets,
            breaker=t.breaker_status(solp),
            attach_mode=True,
            charts={"token": tuple(meta["top_series"])
                    if meta.get("top_series") else None},
        )

    solp = await S.sol_price()
    last_px = time.time()
    try:
        with Live(render(), console=console, screen=True,
                  refresh_per_second=2) as live:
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
    if daemon_pid(app.cfg.data_dir):
        app.make_passive()
    tok = await app.scanner.deep_check(mint)
    console.print(ui.radar_table([tok], wide=console.width >= ui.WIDE_AT,
                                 max_rows=1))
    lines = [
        f"mint       {tok.mint}",
        f"name       {tok.name}  ·  dex {tok.dex}  ·  pair {tok.pair_address[:12]}…",
        f"authority  mint renounced: {tok.mint_renounced}  ·  "
        f"freeze renounced: {tok.freeze_renounced}",
        f"program    {'Token-2022' if tok.token2022 else 'SPL Token'}"
        + (f"  ·  ⚠️ {', '.join(tok.t22_traps)}" if tok.t22_traps else "")
        + (f"  ·  transfer tax {tok.xfer_fee_bps / 100:.2f}%"
           if tok.xfer_fee_bps else ""),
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


async def cmd_grade(app: App, path: str):
    """Batch-grade a file of wallet addresses on the 30-day position ruler.

    Grade-only by design: results land in graded.json where the tiers feed
    the 🧲/smart-inflow signals — nobody joins the copy roster by being on
    a list, theirs or ours."""
    if daemon_pid(app.cfg.data_dir):
        app.make_passive()
    try:
        with open(path) as fh:
            rows = [ln.strip() for ln in fh]
    except OSError as e:
        console.print(f"[red]cannot read {path}: {e}[/]")
        return
    wallets = [w for w in dict.fromkeys(rows) if w and not w.startswith("#")]
    scfg = app.cfg.scout
    fresh = [w for w in wallets
             if not app.store.graded_recently(w, scfg.regrade_after_h)]
    console.print(f"grading {len(fresh)} of {len(wallets)} wallet(s) on the "
                  f"30-day ruler ({len(wallets) - len(fresh)} recently graded)…")
    from .tracker import wallet_history
    sem = asyncio.Semaphore(4)
    done = 0
    graded: list = []

    async def one(w: str):
        nonlocal done
        depth = scfg.swaps_per_wallet * 2
        async with sem:
            events = await wallet_history(app.rpc, w, depth,
                                          max_tx=depth + 10,
                                          max_age_s=30 * 86400)
        g = scout_mod.grade(events, w)
        ok = scout_mod.passes(g, scfg)
        app.store.record(g, ok, "import", near=scout_mod.near_miss(g, scfg))
        graded.append(g)
        done += 1
        if done % 25 == 0:
            console.print(f"  …{done}/{len(fresh)}")

    await asyncio.gather(*(one(w) for w in fresh))
    app.store.save()
    keepers = sorted((g for g in graded if g.net_sol > 0 and g.closed_trades),
                     key=lambda g: g.net_sol, reverse=True)
    console.print(f"\n[b]{len(keepers)}[/] of {len(graded)} showed positive "
                  f"realized PnL over 30d — tiered into the smart-money "
                  f"signals (graded.json), not the copy roster")
    for g in keepers[:15]:
        console.print(f"  {g.wallet}  [dim]{scout_mod.label_for(g, 'import')}[/]")


async def cmd_scout(app: App):
    if daemon_pid(app.cfg.data_dir):
        app.make_passive()
    await app.scan_cycle()
    for w, action, label in await scout_mod.revalidate(
            app.cfg, app.rpc, app.store, progress=console.print):
        if action == "demoted":
            console.print(f"🧊 demoted {w}  [dim]{label}[/]")
            app.tracker.untrack(w)
    # pairs need some age: traders on 2-minute-old pairs have no closed
    # round-trips to grade yet
    winners = scout_mod.pick_winners(app.scanner.tokens, app.cfg.scout)
    seasoned = [t for t in app.ranked
                if t.pair_address and (t.age_min or 0) > 60]
    hot = (seasoned or [t for t in app.ranked if t.pair_address]
           )[: app.cfg.scout.pairs_to_sample]
    console.print(f"winners: {', '.join(t.symbol for t in winners) or 'none'} · "
                  f"hot pairs: {', '.join(t.symbol for t in hot) or 'none'}")
    grades = await scout_mod.run_scout(app.cfg, app.rpc,
                                       [t.pair_address for t in hot],
                                       app.store, progress=console.print,
                                       winners=winners)
    kept = [g for g in grades if scout_mod.passes(g, app.cfg.scout)]
    console.print(f"\n[b]{len(kept)}[/] wallet(s) earned tracking "
                  f"({len(app.store.wallets)} total in data/tracked.json)")
    for w, meta in app.store.wallets.items():
        console.print(f"  {w}  [dim]{grade_line(meta)}[/]")


async def cmd_status(app: App) -> int:
    """Health check for humans and cron. Exit 0 = healthy, 1 = attention."""
    data = app.cfg.data_dir
    problems = []
    pid = daemon_pid(data)
    if pid:
        daemon = f"✓ running (pid {pid})"
    else:
        daemon = "✗ not running"
        problems.append("daemon down")
    scan_line = "✗ no radar.json yet"
    meta: dict = {}
    try:
        with open(os.path.join(data, RADAR_FILE), encoding="utf-8") as f:
            meta = json.load(f)
        age = time.time() - meta.get("t", 0)
        stale = age > 3 * float(app.cfg.scan_interval_s) + 30
        scan_line = (f"{'✗' if stale else '✓'} scan #{meta.get('scans')} "
                     f"({age:.0f}s ago)")
        if stale:
            problems.append("radar stale")
    except (OSError, ValueError):
        problems.append("no radar")
    s = app.trader.pnl_summary({})
    rate, n = app.trader.shadow.recent_hit_rate()
    du = sum(os.path.getsize(os.path.join(data, f))
             for f in os.listdir(data)
             if os.path.isfile(os.path.join(data, f))) if os.path.isdir(data) else 0
    console.print(Panel("\n".join([
        f"daemon     {daemon}",
        f"radar      {scan_line}",
        f"wallets    {len(app.tracker.wallets)} tracked · "
        f"{len(app.store.graded)} graded all-time · "
        f"{len(app.store.wallets)} smart",
        f"book       open {s['open']} · closed {s['closed']} · "
        f"realized ${s['realized_usd']:+.2f}",
        f"regime     {rate:.0%} hit over last {n} signals"
        + ("" if n >= 6 else " (warming up)"),
        f"data dir   {du / 2**20:.1f} MB in {data}/",
        f"ws stream  {meta.get('ws_mb', 0):.0f} MB since daemon start "
        f"(~{meta.get('ws_mb', 0) * 20:,.0f} credits)",
        f"mode       {'LIVE ⚠️' if app.trader.executor else 'paper'}",
    ]), title=f"memehound v{__version__} status "
              f"{'🟢' if not problems else '🔴 ' + ', '.join(problems)}",
        border_style="green" if not problems else "red"))
    return 1 if problems else 0


async def cmd_report(app: App):
    mints = list(app.trader.positions) + list(app.trader.shadow.pending_mints())
    if mints:
        app.prices = await S.jup_prices(mints)
        app.trader.shadow.fill(app.prices)
    s = app.trader.pnl_summary(app.prices)
    chans: dict[str, list[int]] = {}
    for row in app.store.graded.values():
        c = chans.setdefault(row.get("via") or "hot-pair", [0, 0])
        c[0] += 1
        c[1] += bool(row.get("passed"))
    scout_line = " · ".join(f"{via}: {p}/{n} passed"
                            for via, (n, p) in sorted(chans.items())) or "—"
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
        f"shadow ledger: {s['shadow']}\n"
        f"scout channels: {scout_line}\n"
        f"trader db: {app.traderdb.counts()}",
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
    p = sub.add_parser("grade", help="batch-grade a file of wallet addresses "
                                     "(30-day ruler, grade-only)")
    p.add_argument("file", help="one address per line, # comments ok")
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
    sub.add_parser("status", help="health check (exit 0 healthy, 1 attention)")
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
            elif args.cmd == "grade":
                await cmd_grade(app, args.file)
            elif args.cmd == "watch":
                await app.watch(args.minutes)
            elif args.cmd == "report":
                await cmd_report(app)
            elif args.cmd == "status":
                raise SystemExit(await cmd_status(app))
            elif args.cmd == "top":
                await cmd_top(app)
        finally:
            await HTTP.close()

    asyncio.run(run())
