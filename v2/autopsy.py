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
import time
import urllib.request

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


# -- the autopsy ---------------------------------------------------------------------

def autopsy(gainers: list[dict], seen: dict[str, dict],
            now: float | None = None) -> dict:
    now = now or time.time()
    rows, hits = [], 0
    for g in gainers:
        mint = g["mint"]
        s = seen.get(mint)
        if s:
            hits += 1
            lead_h = ((now - s["first_seen"]) / 3600.0
                      if s["first_seen"] else None)
            rows.append({**g, "seen": True,
                         "lead_time_h": round(lead_h, 2) if lead_h else None,
                         "doors": s["doors"],
                         "last_decision": s["decisions"][-1] if s["decisions"] else None})
        else:
            rows.append({**g, "seen": False, "lead_time_h": None,
                         "doors": [], "last_decision": None,
                         "missing_door": "not in launches/decisions — "
                         "non-pump birth or pre-corpus token"})
    recall = round(hits / len(gainers), 3) if gainers else None
    return {"generated_at": now, "runners": len(gainers), "seen": hits,
            "recall": recall, "rows": rows}


def render(report: dict) -> str:
    lines = [f"MOONER AUTOPSY — runners {report['runners']}, "
             f"seen {report['seen']}, RECALL {report['recall']}"]
    for r in report["rows"]:
        if r["seen"]:
            lines.append(f"  ✅ {r.get('symbol','?'):<12} lead {r['lead_time_h']}h "
                         f"doors={','.join(r['doors'])} "
                         f"last={r['last_decision']}")
        else:
            lines.append(f"  ❌ {r.get('symbol','?'):<12} MISS — {r['missing_door']}")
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
    report = autopsy(gainers, seen)
    print(render(report))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=1)


if __name__ == "__main__":
    main()
