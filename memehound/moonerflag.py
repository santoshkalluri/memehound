"""Mooner flag — the 2026-07-22 research turned into an alert.

Two measured triggers (record-only: this module never trades):
  T1 wallet pile: >= mooner.min_wallets distinct tracked wallets bought a
     mint inside a rolling window, AND the market reads organic (tape >= 70
     or a quiet-accum/ignition phase). Measured: 34% of such coins went 10x
     (base rate 1.8%), ~19 flags/day, week-over-week stable.
  T2 social: a curated high-hit X handle names the CA, or >= mooner.min_handles
     distinct handles do. Measured out-of-sample: 42% mooned, median 2.4x
     still ahead at fire, 7% clear deaths. Fire-to-peak is ~35min — the
     Discord ping exists so a human can act in minutes.

Every flag: Discord row (hourly-capped), shadow mark "mooner-flag" (the
ledger grades the trigger honestly), audit row, log line. One flag per mint
per 24h; fired-map persists so a restart never re-pings.
"""
from __future__ import annotations

import json
import os
import time

WALLET_WINDOW_S_DEFAULT = 180 * 60
HANDLE_WINDOW_S_DEFAULT = 360 * 60
REFIRE_S = 24 * 3600
STATE_FILE = "mooner-flags.json"
HANDLES_FILE = "mooner-handles.json"


class MoonerFlag:
    def __init__(self, cfg, log, audit, shadow=None):
        self.cfg = cfg
        self.log = log
        self.audit = audit
        self.shadow = shadow            # trader.shadow, wired by app
        self.data_dir = cfg.data_dir
        self._buys: dict[str, dict[str, float]] = {}     # mint -> wallet -> t
        self._handles: dict[str, dict[str, float]] = {}  # mint -> handle -> t
        self._curated: set[str] = set()
        self._curated_mtime = 0.0
        self._discord_hour = 0
        self._discord_sent = 0
        self._voice_day = ""
        self._voice_counts: dict[str, int] = {}
        self.fired: dict[str, float] = {}
        self.flag_rows: list[dict] = []      # recent, for the UI panel
        self._load()

    # ------------------------------------------------------------ state

    def _mcfg(self, key, default):
        m = getattr(self.cfg, "mooner", None)
        return getattr(m, key, default) if m is not None else default

    @property
    def enabled(self) -> bool:
        return (bool(self._mcfg("enabled", False))
                and not getattr(self, "force_disabled", False))

    def _state_path(self) -> str:
        return os.path.join(self.data_dir, STATE_FILE)

    def _load(self):
        try:
            with open(self._state_path(), encoding="utf-8") as f:
                st = json.load(f)
            cut = time.time() - REFIRE_S
            self.fired = {m: t for m, t in (st.get("fired") or {}).items()
                          if t > cut}
            self.flag_rows = list(st.get("recent") or [])[-40:]
        except (OSError, ValueError):
            pass

    def _save(self):
        tmp = self._state_path() + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"fired": self.fired,
                           "recent": self.flag_rows[-40:]}, f)
            os.replace(tmp, self._state_path())
        except OSError:
            pass

    def curated(self) -> set[str]:
        """data/mooner-handles.json — the measured high-hit handle list."""
        path = os.path.join(self.data_dir, HANDLES_FILE)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return self._curated
        if mtime != self._curated_mtime:
            try:
                with open(path, encoding="utf-8") as f:
                    rows = json.load(f)
                self._curated = {str(h).lower().lstrip("@")
                                 for h in (rows.get("handles") or [])}
                self._curated_mtime = mtime
            except (OSError, ValueError):
                pass
        return self._curated

    # ------------------------------------------------------------ intake

    def note_buy(self, mint: str, wallet: str, ts: float, tok=None):
        if not self.enabled:
            return
        win = float(self._mcfg("wallet_window_min", 180)) * 60
        d = self._buys.setdefault(mint, {})
        d[wallet] = ts
        cutoff = time.time() - win
        for w in [w for w, t in d.items() if t < cutoff]:
            del d[w]
        self._bound(self._buys)
        need = int(self._mcfg("min_wallets", 5))
        if len(d) >= need and self._market_organic(tok):
            self._fire(mint, tok, "wallet-pile",
                       {"wallets": len(d),
                        "tape": getattr(tok, "tape_organic", None),
                        "phase": getattr(tok, "phase", None)})

    def note_handle(self, mint: str, handle: str, ts: float, tok=None):
        if not self.enabled:
            return
        handle = handle.lower().lstrip("@")
        win = float(self._mcfg("handle_window_min", 360)) * 60
        d = self._handles.setdefault(mint, {})
        d[handle] = ts
        cutoff = time.time() - win
        for h in [h for h, t in d.items() if t < cutoff]:
            del d[h]
        self._bound(self._handles)
        if handle in self.curated():
            # per-handle daily cap (2026-07-24: one handle fired 20x/day and
            # trusted-voice precision fell to 25% vs the 42% measured on
            # FIRST mentions — a caller who calls everything calls nothing)
            day = time.strftime("%F")
            if day != self._voice_day:
                self._voice_day, self._voice_counts = day, {}
            cap = int(self._mcfg("voice_per_handle_day", 0) or 0)
            n = self._voice_counts.get(handle, 0)
            if cap and n >= cap:
                return
            self._voice_counts[handle] = n + 1
            self._fire(mint, tok, "trusted-voice",
                       {"handle": handle, "handles": len(d)})
        elif len(d) >= int(self._mcfg("min_handles", 3)):
            self._fire(mint, tok, "x-chorus",
                       {"handles": sorted(d)[:8], "n": len(d)})

    def note_scan(self, tok):
        """T3 accum-confluence (audit 2026-07-24: 51.8% moon5+/39.3% moon10,
        ~4/day — the strongest tested signal): 2+ hype families lit while
        the coin is still in quiet accumulation."""
        if not self.enabled or tok is None:
            return
        if (getattr(tok, "phase", "") == "quiet-accum"
                and (getattr(tok, "confluence", 0) or 0) >= 2):
            self._fire(tok.mint, tok, "accum-confluence",
                       {"confluence": tok.confluence,
                        "phase": tok.phase,
                        "tape": getattr(tok, "tape_organic", None)})

    @staticmethod
    def _bound(book: dict, cap: int = 3000):
        if len(book) > cap:
            stale = sorted(book, key=lambda m: max(book[m].values(),
                                                   default=0))[:1000]
            for m in stale:
                book.pop(m, None)

    @staticmethod
    def _market_organic(tok) -> bool:
        """T1 needs the market to read real: organic tape or an
        accumulation/ignition phase. No token data = not confirmable."""
        if tok is None:
            return False
        tape = getattr(tok, "tape_organic", None)
        if tape is not None and tape >= 70:
            return True
        return getattr(tok, "phase", "") in ("quiet-accum", "ignition")

    # ------------------------------------------------------------ output

    def _fire(self, mint: str, tok, trigger: str, detail: dict):
        now = time.time()
        if now - self.fired.get(mint, 0.0) < REFIRE_S:
            return
        self.fired[mint] = now
        sym = getattr(tok, "symbol", "") or mint[:8]
        price = getattr(tok, "price_usd", 0.0) or 0.0
        row = {"t": round(now, 1), "kind": "mooner-flag", "mint": mint,
               "symbol": sym, "trigger": trigger, "price": price,
               "liq": getattr(tok, "liquidity_usd", None),
               "detail": detail}
        self.flag_rows.append(row)
        self.log(f"🌕 MOONER FLAG [{trigger}] {sym}  "
                 f"{detail}  {mint}")
        self.audit.write("market", "mooner-flag", mint=mint,
                         decision="flag", reason=trigger, evidence=row)
        if self.shadow is not None and tok is not None and price:
            try:
                self.shadow.mark("mooner-flag", tok)
            except Exception:
                pass                      # a flag must never break intake
        self._discord(row)
        self._save()

    def _discord(self, row: dict):
        """Append to the discord alert tail, capped per hour so a signal
        storm can't bury the phone in pings (overflow stays recorded)."""
        cap = int(self._mcfg("discord_per_hour", 6))
        hour = int(time.time() // 3600)
        if hour != self._discord_hour:
            self._discord_hour, self._discord_sent = hour, 0
        if cap and self._discord_sent >= cap:
            return
        self._discord_sent += 1
        path = os.path.join(self.data_dir, "discord-alerts.jsonl")
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
        except OSError:
            pass
