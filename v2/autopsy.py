"""Mooner autopsy: the party-rule measuring instrument (§0, §10).

For each of the day's runners, answers: did we see it, how early, through
which doors, and what did we decide? Produces the two numbers everything
else is judged by: RECALL (were we at the party) and LEAD TIME (how long
before ignition we were already in the book).

Read-only over v1 data. Gainers come from a JSON file or, best-effort, from
GeckoTerminal trending (free, one call).

Usage:
    .venv/bin/python -m v2.autopsy --data data --gainers-file gainers.json
    .venv/bin/python -m v2.autopsy --data data --fetch
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from memehound.shadow_store import unique_export_row  # noqa: E402

GECKO_TRENDING = ("https://api.geckoterminal.com/api/v2/networks/solana/"
                  "trending_pools?page=1")


# -- where we could have seen it -------------------------------------------------

def load_seen(data_dir: str) -> dict[str, dict]:
    """mint -> {first_seen, doors, decisions[]} from our own corpus."""
    seen: dict[str, dict] = {}

    def note(mint: str, ts: float | None, door: str, decision: str | None = None):
        if not mint:
            return
        row = seen.setdefault(mint, {"first_seen": None, "doors": [],
                                     "decisions": []})
        if ts is not None and (row["first_seen"] is None or ts < row["first_seen"]):
            row["first_seen"] = ts
        if door not in row["doors"]:
            row["doors"].append(door)
        if decision:
            row["decisions"].append(decision)

    launches = os.path.join(data_dir, "launches.jsonl")
    if os.path.exists(launches):
        with open(launches, encoding="utf-8") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                note(d.get("mint"), d.get("t") or d.get("t0") or d.get("ts"),
                     "launch-lane", d.get("outcome"))

    decisions = os.path.join(data_dir, "decisions.jsonl")
    if os.path.exists(decisions):
        with open(decisions, encoding="utf-8") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                mint = d.get("mint") or (d.get("evidence") or {}).get("mint")
                kind = d.get("kind") or d.get("stage") or "radar"
                verdict = d.get("decision") or d.get("verdict")
                note(mint, d.get("ts") or d.get("t"), f"radar:{kind}", verdict)
    return seen


# -- gainers input ----------------------------------------------------------------

def fetch_trending() -> list[dict]:
    """Best-effort: today's runners from GeckoTerminal trending (free)."""
    req = urllib.request.Request(GECKO_TRENDING, headers={
        "accept": "application/json",
        "user-agent": "Mozilla/5.0 (X11; Linux x86_64) memehound-autopsy/2.0",
    })
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode())
    out = []
    for pool in data.get("data") or []:
        at = pool.get("attributes") or {}
        rel = (((pool.get("relationships") or {}).get("base_token") or {})
               .get("data") or {})
        token_id = rel.get("id") or ""          # "solana_<mint>"
        mint = token_id.split("_", 1)[1] if "_" in token_id else None
        chg = ((at.get("price_change_percentage") or {}).get("h24"))
        out.append({"mint": mint, "symbol": (at.get("name") or "?").split(" /")[0],
                    "chg_h24": float(chg) if chg is not None else None})
    return [g for g in out if g["mint"]]


def load_gainers(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# -- trading outcomes (capture + participation + giveback) --------------------------

def load_trades(data_dir: str) -> dict[str, dict]:
    """mint -> {opens, closes, pnl_usd, entries[], exits[]} from the paper
    ledger. entries/exits keep price + reason so the winner ledger can tell
    the story ("out at -35% stop, then it did 10x"), not just the score."""
    out: dict[str, dict] = {}
    path = os.path.join(data_dir, "ledger.jsonl")
    if not os.path.exists(path):
        return out
    seen_ids = set()
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except Exception:
                continue
            if not unique_export_row(d, seen_ids):
                continue
            mint = d.get("mint")
            if not mint:
                continue
            row = out.setdefault(mint, {"opens": 0, "closes": 0, "pnl_usd": 0.0,
                                        "entries": [], "exits": []})
            if d.get("kind") == "open":
                row["opens"] += 1
                row["entries"].append({"t": d.get("t"), "price": d.get("price"),
                                       "reason": d.get("reason")})
            elif d.get("kind") == "close":
                row["closes"] += 1
                row["pnl_usd"] += float(d.get("pnl_usd") or 0.0)
                row["exits"].append({"t": d.get("t"), "price": d.get("price"),
                                     "reason": d.get("reason"),
                                     "pnl_usd": d.get("pnl_usd")})
    return out


# -- winner ledger: the story behind each runner we touched --------------------

def load_shadow_kinds(data_dir: str) -> dict[str, list[str]]:
    """mint -> shadow mark kinds in first-mark order (green / copy-taken /
    copy-skipped / kol-call / whale-fomo / second-look / ...). Each kind is
    one measured chance we had to act on that mint."""
    out: dict[str, list[str]] = {}
    path = os.path.join(data_dir, "shadow-scored.jsonl")
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except Exception:
                continue
            mint, kind = d.get("mint"), d.get("kind")
            if not mint or not kind:
                continue
            kinds = out.setdefault(mint, [])
            if kind not in kinds:
                kinds.append(kind)
    return out


# copy/strategy/trade only: those stages have long retention, while radar
# rows are capped (db_retention_radar_max_rows) and churn out within hours —
# a radar excuse for yesterday's winner is usually already evicted
EXCUSE_STAGES = ("copy", "strategy", "trade")


def load_skip_excuses(data_dir: str, mints: list[str], per_mint: int = 5,
                      db_file: str = "memehound.db") -> dict[str, list[dict]]:
    """mint -> top (decision, reason) audit rows: the excuses we logged.

    Opened READ-ONLY via the sqlite URI — the live daemon owns the write
    lock and this runs beside it. Per-mint queries ride idx_events_mint_t."""
    import sqlite3
    out: dict[str, list[dict]] = {}
    path = os.path.join(data_dir, db_file)
    if not mints or not os.path.exists(path):
        return out
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return out
    try:
        for mint in mints:
            try:
                rows = con.execute(
                    "select decision, reason, count(*) from events"
                    " where mint = ? and stage in (?, ?, ?)"
                    " group by decision, reason order by count(*) desc"
                    " limit ?", (mint, *EXCUSE_STAGES, per_mint)).fetchall()
            except sqlite3.Error:
                break
            if rows:
                out[mint] = [{"decision": d, "reason": r, "n": n}
                             for d, r, n in rows]
    finally:
        con.close()
    return out


def winner_ledger(gainers: list[dict], trades: dict[str, dict],
                  shadow: dict[str, list[str]],
                  excuses: dict[str, list[dict]]) -> list[dict]:
    """One story row per runner we TOUCHED: what we traded, what the shadow
    lanes marked, and what excuse the audit trail recorded for not (fully)
    acting. Untouched runners carry no story — rows[].missing_door already
    answers for them."""
    out: list[dict] = []
    for g in gainers:
        mint = g.get("mint")
        tr = trades.get(mint)
        marks = shadow.get(mint) or []
        exc = excuses.get(mint) or []
        touched = bool((tr and (tr["opens"] or tr["closes"])) or marks or exc)
        if not touched:
            continue
        traded = None
        if tr and (tr["opens"] or tr["closes"]):
            traded = {"opens": tr["opens"], "closes": tr["closes"],
                      "net_pnl_usd": round(tr["pnl_usd"], 2),
                      "entries": tr["entries"], "exits": tr["exits"]}
        out.append({"mint": mint, "symbol": g.get("symbol"),
                    "chg_h24": g.get("chg_h24"), "traded": traded,
                    "shadow_kinds": marks, "excuses": exc})
    return out


def vault_stats(data_dir: str) -> dict:
    """Diamond-bag vault mark-to-market: the lottery tickets the ghost kept
    on winners (ghost.diamond_bag, memehound/vault.py). Cost is the banked
    profit forgone at vaulting — never new money — value marks held bags at
    the last swept price. This is the morning-report answer to 'we sold the
    lot and it ran 2M→100M without us'."""
    path = os.path.join(data_dir, "ghost_vault.json")
    try:
        with open(path, encoding="utf-8") as fh:
            bags = list((json.load(fh).get("bags") or {}).values())
    except (OSError, ValueError):
        return {"held": 0, "dead": 0}
    held = [b for b in bags if b.get("state") == "held"]
    gone = [b for b in bags if b.get("state") != "held"]

    def mark(b):
        return (b.get("qty") or 0.0) * (b.get("last_px") or 0.0)

    best = max(held, key=mark, default=None)
    return {"held": len(held), "dead": len(gone),
            "cost_usd": round(sum(b.get("forgone_usd") or 0.0
                                  for b in held), 2),
            "value_usd": round(sum(mark(b) for b in held), 2),
            "best": ({"symbol": best.get("symbol"), "mint": best.get("mint"),
                      "value_usd": round(mark(best), 2)} if best else None),
            "dead_realized_usd": round(sum(b.get("realized_usd") or 0.0
                                           for b in gone), 2)}


def giveback_stats(data_dir: str) -> dict:
    """Banked vs peak on closed positions (the SAPIJIJU number): of the
    profit that existed at peak, how much did we keep?"""
    path = os.path.join(data_dir, "trader_state.json")
    try:
        with open(path, encoding="utf-8") as fh:
            closed = (json.load(fh).get("closed") or [])
    except Exception:
        return {"positions": 0}
    banked = potential = 0.0
    winners = 0
    for c in closed:
        entry, peak = c.get("entry_price") or 0.0, c.get("peak_price") or 0.0
        usd_in = c.get("usd_in") or 0.0
        if entry <= 0 or peak <= entry or usd_in <= 0:
            continue
        winners += 1
        potential += usd_in * (peak / entry - 1.0)
        banked += float(c.get("realized_usd") or 0.0)
    return {"positions": len(closed), "peaked_winners": winners,
            "peak_profit_usd": round(potential, 2),
            "banked_usd": round(banked, 2),
            "capture_ratio": round(banked / potential, 3) if potential else None}


# -- the autopsy ---------------------------------------------------------------------

def autopsy(gainers: list[dict], seen: dict[str, dict],
            trades: dict[str, dict] | None = None,
            now: float | None = None) -> dict:
    now = now or time.time()
    trades = trades or {}
    rows, hits, acted, part_pnl = [], 0, 0, 0.0
    for g in gainers:
        mint = g["mint"]
        s = seen.get(mint)
        tr = trades.get(mint)
        if tr and tr["opens"]:
            acted += 1
            part_pnl += tr["pnl_usd"]
        if s:
            hits += 1
            lead_h = ((now - s["first_seen"]) / 3600.0
                      if s["first_seen"] else None)
            rows.append({**g, "seen": True,
                         "lead_time_h": round(lead_h, 2) if lead_h else None,
                         "doors": s["doors"],
                         "traded": bool(tr and tr["opens"]),
                         "trade_pnl_usd": round(tr["pnl_usd"], 2) if tr else None,
                         "last_decision": s["decisions"][-1] if s["decisions"] else None})
        else:
            rows.append({**g, "seen": False, "lead_time_h": None,
                         "doors": [], "last_decision": None,
                         "missing_door": "not in launches/decisions — "
                         "non-pump birth or pre-corpus token"})
    recall = round(hits / len(gainers), 3) if gainers else None
    return {"generated_at": now, "runners": len(gainers), "seen": hits,
            "recall": recall,
            "captured": acted,
            "capture_rate": round(acted / len(gainers), 3) if gainers else None,
            "participation_pnl_usd": round(part_pnl, 2),
            "rows": rows}


def _px(p) -> str:
    return f"${p:.8g}" if isinstance(p, (int, float)) else "?"


def render_ledger(report: dict) -> list[str]:
    """Per-winner story lines: which winners did we touch and what excuse
    did we have."""
    ledger = report.get("ledger") or []
    if not ledger:
        return []
    lines = [f"  — winner ledger: {len(ledger)} touched —"]
    for w in ledger:
        tr = w.get("traded")
        if tr:
            ins = ", ".join(_px(e.get("price")) for e in tr["entries"]) or "?"
            outs = ", ".join(f"{_px(e.get('price'))} ({e.get('reason')})"
                             for e in tr["exits"]) or "still open"
            lines.append(f"  📒 {w.get('symbol', '?'):<12} traded: in {ins} "
                         f"→ out {outs}, net ${tr['net_pnl_usd']:+.2f}")
        else:
            lines.append(f"  📒 {w.get('symbol', '?'):<12} untraded")
        if w.get("shadow_kinds"):
            lines.append(f"       shadow: {', '.join(w['shadow_kinds'])}")
        for e in (w.get("excuses") or [])[:3]:
            lines.append(f"       excuse: {e['decision']}/{e['reason']} "
                         f"×{e['n']}")
    return lines


def render(report: dict) -> str:
    lines = [f"MOONER AUTOPSY — runners {report['runners']}, "
             f"seen {report['seen']}, RECALL {report['recall']}, "
             f"captured {report.get('captured')}, "
             f"participation ${report.get('participation_pnl_usd')}"]
    gb = report.get("giveback") or {}
    if gb.get("capture_ratio") is not None:
        lines.append(f"  giveback: banked ${gb['banked_usd']} of "
                     f"${gb['peak_profit_usd']} peak "
                     f"(capture_ratio {gb['capture_ratio']}, "
                     f"{gb['peaked_winners']} peaked winners)")
    va = report.get("vault") or {}
    if va.get("held") or va.get("dead"):
        line = (f"  vault: {va['held']} diamond bags — cost "
                f"${va.get('cost_usd', 0)} banked profit forgone, "
                f"marked ${va.get('value_usd', 0)}")
        best = va.get("best")
        if best:
            line += f", best {best['symbol']} ${best['value_usd']}"
        if va.get("dead"):
            line += (f"; {va['dead']} dead/rugged "
                     f"(${va.get('dead_realized_usd', 0)} realized)")
        lines.append(line)
    for r in report["rows"]:
        if r["seen"]:
            lines.append(f"  ✅ {r.get('symbol','?'):<12} lead {r['lead_time_h']}h "
                         f"doors={','.join(r['doors'])} "
                         f"last={r['last_decision']}")
        else:
            lines.append(f"  ❌ {r.get('symbol','?'):<12} MISS — {r['missing_door']}")
    lines.extend(render_ledger(report))
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="memehound v2 mooner autopsy")
    ap.add_argument("--data", default="data")
    ap.add_argument("--gainers-file")
    ap.add_argument("--fetch", action="store_true",
                    help="pull today's runners from GeckoTerminal trending")
    ap.add_argument("--out", help="write JSON report here")
    args = ap.parse_args()

    if args.gainers_file:
        gainers = load_gainers(args.gainers_file)
    elif args.fetch:
        gainers = fetch_trending()
    else:
        ap.error("need --gainers-file or --fetch")

    seen = load_seen(args.data)
    trades = load_trades(args.data)
    report = autopsy(gainers, seen, trades=trades)
    report["giveback"] = giveback_stats(args.data)
    report["vault"] = vault_stats(args.data)
    report["ledger"] = winner_ledger(
        gainers, trades, load_shadow_kinds(args.data),
        load_skip_excuses(args.data, [g["mint"] for g in gainers]))
    print(render(report))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=1)


if __name__ == "__main__":
    main()
