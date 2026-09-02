"""Weekly Dune wallet pull — the owner's hand-paste, automated.

The owner's best wallet source is the public Dune query "Top Traders Query"
(dune.com/couldbebasic/top-traders, query 5263787): whole-chain scan for
human-scale winners — 30d window, 15-500 SOL earned, 5-50 SOL spent, 5-30
distinct tokens, 50-100% win rate, investigate-wallets removed. It used to be
pasted by hand into data/dune-wallets.txt (once, 2026-07-03, then starved for
a month). This tool pulls it on a timer instead.

Money-conscious by design: Dune's latest-cached-result endpoint is free, so a
fresh-enough cached run (< dune.max_result_age_h) is taken as-is; only a stale
or empty cache triggers ONE paid execution per run (hard cap). A pull smaller
than dune.min_wallets is refused — bad run, not data — and the previous files
stay untouched.

Provenance: --grade hands the dated archive to `run.py grade --via
dune-YYYYMMDD`, so every batch is measurable on its own in graded.json
(first_via keeps the origin through regrades).

The trading bot never imports this module; grading is the only consumer.
"""
from __future__ import annotations

import argparse
import calendar
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

API = "https://api.dune.com/api/v1"
PAGE = 1000                      # rows per result page
MAX_ROWS = 5000                  # sanity ceiling: the query returns 100-200
B58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
# the query's wallet column is an HTML anchor (<a href=solscan...>ADDR</a>);
# pull the address out of whatever wrapper the SQL renders
B58_FIND = re.compile(r"(?<![1-9A-HJ-NP-Za-km-z])"
                      r"[1-9A-HJ-NP-Za-km-z]{32,44}"
                      r"(?![1-9A-HJ-NP-Za-km-z])")

# The owner's exact filter set (also the query's own defaults, so the free
# cached result normally matches). Changing these means the cached run no
# longer reflects our filters — pass --force-execute after an edit.
QUERY_PARAMS = {
    "Days to Analyse": 30,
    "Min Total SOL Earned": 15,
    "Max Total SOL Earned": 500,
    "Min Total SOL Spent": 5,
    "Max Total SOL Spent": 50,
    "Min Total SOL Balance": 5,
    "Min Distinct Tokens Traded": 5,
    "Max Distinct Tokens Traded": 30,
    "Min Winrate": 50,
    "Max Winrate": 100,
    "Remove Investigate Wallets": "Enable",
}


# 2026-08-31 05:10: the timer run died on http.client.IncompleteRead
# (1,276,405 bytes read) mid-page inside json.load(resp) and the unit sat in
# `failed` unnoticed. One torn read must not cost a whole (possibly paid)
# pull, so every request gets a bounded retry: RETRY_ATTEMPTS tries with
# RETRY_BACKOFF_S between them (the 45 is the third gap if attempts is ever
# raised to 4). Retried: torn/incomplete reads, torn JSON bodies, URL/socket
# errors, timeouts, HTTP 429 and 5xx. Any other 4xx (bad key, bad query id)
# fails fast — retrying a rejection is not persistence.
RETRY_ATTEMPTS = 3
RETRY_BACKOFF_S = (5, 15, 45)
_urlopen = urllib.request.urlopen    # module attrs so tests can fake them
_sleep = time.sleep


def _retryable(e: BaseException) -> bool:
    if isinstance(e, urllib.error.HTTPError):
        return e.code == 429 or e.code >= 500
    return isinstance(e, (urllib.error.URLError, http.client.HTTPException,
                          TimeoutError, ConnectionError,
                          json.JSONDecodeError))


def _req(url: str, key: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        req = urllib.request.Request(
            url, data=data, method="POST" if data else "GET",
            headers={"X-Dune-API-Key": key,
                     "Content-Type": "application/json"})
        try:
            with _urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except Exception as e:
            if not _retryable(e) or attempt >= RETRY_ATTEMPTS:
                raise
            delay = RETRY_BACKOFF_S[min(attempt - 1, len(RETRY_BACKOFF_S) - 1)]
            print(f"dune: {type(e).__name__} on attempt "
                  f"{attempt}/{RETRY_ATTEMPTS} — retrying in {delay}s")
            _sleep(delay)
    raise RuntimeError("unreachable: retry loop exhausted without raising")


def _result_age_h(body: dict) -> float | None:
    ended = body.get("execution_ended_at") or ""
    m = re.match(r"(\d+)-(\d+)-(\d+)T(\d+):(\d+):(\d+)", ended)
    if not m:
        return None
    then = calendar.timegm(tuple(int(g) for g in m.groups()) + (0, 0, 0))
    return max(0.0, (time.time() - then) / 3600)


def _page_rows(key: str, base_url: str) -> tuple[list[dict], dict]:
    """All result rows (paged) plus the first page's body for metadata."""
    rows: list[dict] = []
    first: dict = {}
    offset = 0
    while offset < MAX_ROWS:
        sep = "&" if "?" in base_url else "?"
        body = _req(f"{base_url}{sep}limit={PAGE}&offset={offset}", key)
        if not first:
            first = body
        got = (body.get("result") or {}).get("rows") or []
        rows.extend(got)
        if len(got) < PAGE:
            break
        offset += PAGE
    return rows, first


def _execute(key: str, query_id: int, poll_timeout_s: float,
             log=print) -> list[dict]:
    body = _req(f"{API}/query/{query_id}/execute", key,
                {"query_parameters": QUERY_PARAMS})
    ex_id = body.get("execution_id")
    if not ex_id:
        raise RuntimeError(f"execute refused: {body}")
    log(f"execution {ex_id} started (1 paid run — the per-pull cap)")
    deadline = time.monotonic() + poll_timeout_s
    delay = 5.0
    while time.monotonic() < deadline:
        time.sleep(delay)
        delay = min(delay * 1.5, 30.0)
        st = _req(f"{API}/execution/{ex_id}/status", key)
        state = st.get("state", "")
        if state == "QUERY_STATE_COMPLETED":
            rows, _ = _page_rows(key, f"{API}/execution/{ex_id}/results")
            return rows
        if state in ("QUERY_STATE_FAILED", "QUERY_STATE_CANCELLED"):
            raise RuntimeError(f"execution {state}: {st.get('error')}")
    raise RuntimeError(f"execution timed out after {poll_timeout_s:.0f}s")


def extract_wallets(rows: list[dict]) -> list[str]:
    """Distinct plausible Solana addresses from the wallet column, in order.

    Accepts both a bare address and the query's live shape — an HTML anchor
    whose href AND text carry the address (both must agree to count)."""
    out: dict[str, None] = {}
    for r in rows:
        cell = str(r.get("wallet") or "").strip()
        if B58_RE.match(cell):
            out.setdefault(cell, None)
            continue
        if "<" not in cell:              # not markup: bare-match or nothing
            continue
        found = {m for m in B58_FIND.findall(cell)}
        if len(found) == 1:              # ambiguous cells never count
            out.setdefault(found.pop(), None)
    return list(out)


def _write_files(wallets: list[str], data_dir: str, note: str,
                 today: str) -> str:
    """Dated archive + refreshed drop box. Returns the archive path."""
    pulls = os.path.join(data_dir, "dune-pulls")
    os.makedirs(pulls, exist_ok=True)
    archive = os.path.join(pulls, f"dune-{today}.txt")
    with open(archive, "w") as fh:
        fh.write(f"# Dune couldbebasic 'Top Traders Query' — auto-pull "
                 f"{today} ({note})\n")
        fh.write("\n".join(wallets) + "\n")

    drop = os.path.join(data_dir, "dune-wallets.txt")
    header: list[str] = []
    try:
        with open(drop) as fh:
            for ln in fh:
                if ln.startswith("#") or not ln.strip():
                    header.append(ln.rstrip("\n"))
                else:
                    break
    except OSError:
        header = ["# Dune copy-wallet list (auto-pulled — see dune-pulls/)",
                  "# ------------------- paste below this line ------------"]
    with open(drop, "w") as fh:
        fh.write("\n".join(header) + "\n")
        fh.write("\n".join(wallets) + "\n")
    return archive


def pull(cfg, data_dir: str = "data", log=print, *,
         force_execute: bool = False,
         _today: str | None = None) -> dict:
    """One pull. Returns a summary dict (also appended to pull-log.jsonl)."""
    dcfg = cfg.dune
    key = (dcfg.api_key or "").strip()
    summary = {"ts": int(time.time()), "ok": False, "mode": "", "rows": 0,
               "wallets": 0, "note": ""}
    if not key:
        summary["note"] = "no dune.api_key configured — refusing"
        log(summary["note"])
        return _log_row(data_dir, summary)

    today = _today or time.strftime("%Y%m%d", time.gmtime())
    try:
        rows: list[dict] = []
        mode = ""
        if not force_execute:
            cached, first = _page_rows(
                key, f"{API}/query/{int(dcfg.query_id)}/results")
            age_h = _result_age_h(first)
            if (age_h is not None and age_h <= float(dcfg.max_result_age_h)
                    and len(cached) >= int(dcfg.min_wallets)):
                rows, mode = cached, f"latest-cached ({age_h:.1f}h old, free)"
            else:
                log(f"cached result unusable (age "
                    f"{'?' if age_h is None else f'{age_h:.1f}h'}, "
                    f"{len(cached)} rows) — buying one fresh run")
        if not rows:
            rows = _execute(key, int(dcfg.query_id),
                            float(dcfg.poll_timeout_s), log)
            mode = "executed (paid run)"

        wallets = extract_wallets(rows)
        summary.update(mode=mode, rows=len(rows), wallets=len(wallets))
        if len(wallets) < int(dcfg.min_wallets):
            summary["note"] = (f"only {len(wallets)} wallets (< "
                               f"{dcfg.min_wallets}) — refused, files kept")
            log("⚠ " + summary["note"])
            return _log_row(data_dir, summary)

        archive = _write_files(wallets, data_dir, mode, today)
        summary.update(ok=True, archive=archive, via=f"dune-{today}")
        log(f"✅ {len(wallets)} wallets → {archive} + dune-wallets.txt")
    except (urllib.error.URLError, http.client.HTTPException, RuntimeError,
            OSError, json.JSONDecodeError) as e:
        summary["note"] = f"{type(e).__name__}: {e}"
        log(f"⚠ pull failed, previous files untouched — {summary['note']}")
    return _log_row(data_dir, summary)


def _log_row(data_dir: str, summary: dict) -> dict:
    try:
        pulls = os.path.join(data_dir, "dune-pulls")
        os.makedirs(pulls, exist_ok=True)
        with open(os.path.join(pulls, "pull-log.jsonl"), "a") as fh:
            fh.write(json.dumps(summary) + "\n")
    except OSError:
        pass
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--grade", action="store_true",
                    help="after a good pull, run `run.py grade` on the "
                         "archive with via=dune-YYYYMMDD")
    ap.add_argument("--force-execute", action="store_true",
                    help="skip the free cached result, buy a fresh run")
    args = ap.parse_args(argv)

    from . import config as config_mod
    cfg = config_mod.load(args.config)
    summary = pull(cfg, args.data_dir, force_execute=args.force_execute)
    if not summary.get("ok"):
        return 1
    if args.grade:
        cmd = [sys.executable, "run.py", "grade", summary["archive"],
               "--via", summary["via"]]
        print("grading:", " ".join(cmd))
        return subprocess.call(cmd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
