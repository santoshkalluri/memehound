"""Wave-call runner: the judgment organ of the narrative loop (one-shot).

Reads the newest eligible request from data/agents/wave-queue.jsonl, builds
a compact evidence packet, runs `claude -p --model <pinned>` with NO tools,
validates the JSON verdict, writes it into the wave book (which the trader,
ghost, and ranker already read), journals the run. The journal is the
invoice: the daily budget is counted from it, and budget 0 — the default —
means the runner exits without doing anything.

Run by hand or a (not-enabled) systemd timer:
    .venv/bin/python -m memehound.wavecall --data data [--dry-run]

Model policy (user decision 2026-07-07): pinned small model, never the CLI
default; escalation is a deliberate config change, not a fallback.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import time

VERDICTS = ("real_theme", "watch", "spam", "avoid")
REQUEST_FRESH_S = 6 * 3600      # older ignitions aren't worth a scarce call
CALL_TIMEOUT_S = 240
MAX_PACKET_KB = 8


# ---------------------------------------------------------------- selection
def _today(ts: float) -> str:
    return time.strftime("%Y%m%d", time.gmtime(ts))


def journal_words_today(journal_path: str, now: float) -> list[str]:
    words = []
    try:
        with open(journal_path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if _today(float(d.get("t") or 0)) == _today(now):
                    words.append(d.get("word") or "?")
    except OSError:
        pass
    return words


def pick_request(queue_path: str, book, now: float,
                 called_today: list[str]) -> dict | None:
    """Newest queue row that is fresh, unjudged, and not already called."""
    rows = []
    try:
        with open(queue_path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return None
    for r in reversed(rows):
        if now - float(r.get("t") or 0) > REQUEST_FRESH_S:
            continue
        w = r.get("word")
        if not w or w in called_today:
            continue
        if book.lookup(w, now):
            continue
        return r
    return None


# ---------------------------------------------------------------- packet
def build_packet(req: dict, data_dir: str, now: float) -> dict:
    waves = {}
    try:
        waves = json.load(open(os.path.join(data_dir, "waves.json")))
    except (OSError, ValueError):
        pass
    context = [{k: w.get(k) for k in ("word", "score", "n", "traction", "tg")}
               for w in (waves.get("waves") or [])[:10]]
    packet = {
        "wave_word": req.get("word"),
        "launches_with_this_name": req.get("n"),
        "rank_score": req.get("score"),
        "a_member_ran_the_curve": bool(req.get("traction")),
        "telegram_channels_fired_on_a_member": bool(req.get("tg")),
        "wave_age_hours": req.get("age_h"),
        "sample_member_mints": (req.get("members") or [])[:6],
        "other_waves_right_now": context,
        "asked_at_utc": time.strftime("%F %T", time.gmtime(now)),
    }
    raw = json.dumps(packet)
    if len(raw) > MAX_PACKET_KB * 1024:          # hard packet bound
        packet["other_waves_right_now"] = context[:3]
    return packet


def render_prompt(packet: dict) -> str:
    return f"""You judge Solana memecoin narrative waves for a trading bot.
A "wave" is a burst of new token launches sharing a name-word. Your verdict
becomes a recorded feature; it never trades by itself.

Evidence packet:
{json.dumps(packet, indent=1)}

Judge whether this wave is a REAL cultural/narrative theme that later
expressions can ride, or manufactured/spam. Consider: is the word a real
meme/person/event or word-salad; does the evidence (member traction,
telegram confirmation, flood size vs the other waves) look organic or
coordinated; would buying strong later expressions of this theme be
riding attention or exit liquidity.

Reply with ONLY a JSON object, no other text:
{{"verdict": "real_theme|watch|spam|avoid",
 "confidence": 0.0-1.0,
 "thesis": "<one sentence>",
 "bear_case": "<one sentence>",
 "until_hours": <6-72, how long this verdict should stand>}}"""


# ---------------------------------------------------------------- model call
def run_claude(prompt: str, model: str) -> str:
    out = subprocess.run(
        ["claude", "-p", prompt, "--model", model,
         "--allowedTools", ""],                    # judgment only, no tools
        capture_output=True, text=True, timeout=CALL_TIMEOUT_S)
    return out.stdout or ""


def parse_verdict(text: str) -> dict | None:
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b <= a:
        return None
    try:
        d = json.loads(text[a:b + 1])
    except ValueError:
        return None
    if d.get("verdict") not in VERDICTS:
        return None
    try:
        conf = min(1.0, max(0.0, float(d.get("confidence", 0.5))))
        hours = min(72.0, max(1.0, float(d.get("until_hours", 12))))
    except (TypeError, ValueError):
        return None
    return {"verdict": d["verdict"], "confidence": round(conf, 2),
            "thesis": str(d.get("thesis") or "")[:300],
            "bear_case": str(d.get("bear_case") or "")[:300],
            "until_hours": hours}


# ---------------------------------------------------------------- book/journal
def write_book(book_path: str, word: str, v: dict, model: str, now: float):
    try:
        book = json.load(open(book_path, encoding="utf-8"))
    except (OSError, ValueError):
        book = {}
    book = {w: e for w, e in book.items()          # prune expired entries
            if float(e.get("until") or 0) > now}
    book[word] = {**v, "until": now + v.pop("until_hours") * 3600,
                  "model": model, "t": now}
    tmp = book_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(book, fh, indent=1)
    os.replace(tmp, book_path)


def journal(journal_path: str, row: dict):
    os.makedirs(os.path.dirname(journal_path), exist_ok=True)
    with open(journal_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


# ---------------------------------------------------------------- one-shot
def run_once(data_dir: str, budget: int, model: str,
             runner=run_claude, now: float | None = None,
             dry_run: bool = False) -> dict:
    """One eligible request -> one model call -> one book verdict."""
    from .waves import WaveBook
    now = now or time.time()
    queue_path = os.path.join(data_dir, "agents", "wave-queue.jsonl")
    journal_path = os.path.join(data_dir, "agents", "llm-journal.jsonl")
    book_path = os.path.join(data_dir, "wave-book.json")
    if budget <= 0:
        return {"status": "off"}
    called = journal_words_today(journal_path, now)
    if len(called) >= budget:
        return {"status": "budget-spent", "called_today": len(called)}
    req = pick_request(queue_path, WaveBook(book_path), now, called)
    if req is None:
        return {"status": "no-eligible-request"}
    packet = build_packet(req, data_dir, now)
    prompt = render_prompt(packet)
    if dry_run:
        return {"status": "dry-run", "word": req["word"], "prompt": prompt}
    text = runner(prompt, model)
    v = parse_verdict(text)
    row = {"t": now, "word": req["word"], "model": model,
           "packet_kb": round(len(json.dumps(packet)) / 1024, 2),
           "ok": v is not None}
    if v is None:
        row["error"] = f"unparseable: {text[:200]!r}"
        journal(journal_path, row)
        return {"status": "unparseable", "word": req["word"]}
    write_book(book_path, req["word"], dict(v), model, now)
    row["verdict"] = v["verdict"]
    row["confidence"] = v["confidence"]
    journal(journal_path, row)
    return {"status": "ok", "word": req["word"], **v}


def main():
    ap = argparse.ArgumentParser(description="memehound wave-call runner")
    ap.add_argument("--data", default="data")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    from .config import load
    cfg = load(args.config)
    agents = getattr(cfg, "agents", None)
    budget = int(getattr(agents, "wave_calls_per_day", 0) or 0) if agents else 0
    model = str(getattr(agents, "wave_call_model", "haiku")) if agents else "haiku"
    print(json.dumps(run_once(args.data, budget, model,
                              dry_run=args.dry_run), indent=1))


if __name__ == "__main__":
    main()
