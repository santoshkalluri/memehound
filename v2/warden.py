"""Tracker warden — design E (locked): league transfer windows + wildcards.

Governs external wallet trackers (Cielo live, GMGN stub) against the Wallet
Book's desired state. Rosters change ONLY at transfer windows (bounded swaps,
inherent hysteresis) plus an event-driven wildcard pool for wakeups. Every
mutation is journaled with a reason. Manual adds discovered at resync are
adopted as pins, never "corrected".

Usage:
    python -m v2.warden window  --state data/v2 [--apply] [--bootstrap]
    python -m v2.warden wildcard <wallet> --state data/v2 [--apply]
    python -m v2.warden resync  --state data/v2 [--apply]
    python -m v2.warden status  --state data/v2
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time

CIELO_CAP = 50
RESERVED_WILDCARDS = 5          # kept free for wakeups; windows fill the rest
MAX_SWAPS_PER_WINDOW = 3
TENURE_S = 48 * 3600            # a wallet holds its slot at least this long
WILDCARD_TTL_S = 72 * 3600
MUTATION_SPACING_S = 4.0        # be gentle: it's the user's own TG account

B58 = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")


class CieloProvider:
    """Drives run.py wallet-control cielo (verified live)."""
    name = "cielo"
    capacity = CIELO_CAP

    def __init__(self, repo: str):
        self.repo = repo

    def _run(self, *args: str) -> tuple[bool, str]:
        cmd = [os.path.join(self.repo, ".venv/bin/python"), "run.py",
               "wallet-control", "cielo", *args]
        try:
            p = subprocess.run(cmd, cwd=self.repo, capture_output=True,
                               text=True, timeout=120)
            out = (p.stdout + p.stderr)[-2000:]
            return p.returncode == 0, out
        except Exception as e:
            return False, f"exec-error: {e}"

    @staticmethod
    def _bot_texts(out: str) -> str:
        """The CLI echoes our command in JSON; only the bot's reply texts
        count as evidence (learned live: 'add' matched our own echo)."""
        texts = []
        try:
            for mline in out.splitlines():
                mline = mline.strip()
                if not mline.startswith("{"):
                    continue
                d = json.loads(mline)
                for m in d.get("messages") or []:
                    if not m.get("out"):
                        texts.append(m.get("text") or "")
        except Exception:
            pass
        return " | ".join(texts) or out

    def add(self, wallet: str) -> tuple[bool, str]:
        ok, out = self._run("add", wallet, "--yes")
        reply = self._bot_texts(out)
        low = reply.lower()
        if "maximum number of wallets" in low:
            return False, "CAP-REACHED: " + reply[:200]
        if "already" in low:
            return True, "already-tracked: " + reply[:200]
        return ok and ("added" in low or "👍" in reply), reply[:300]

    def remove(self, wallet: str) -> tuple[bool, str]:
        ok, out = self._run("remove", wallet, "--yes")
        reply = self._bot_texts(out)
        low = reply.lower()
        return ok and ("delet" in low or "remov" in low or "👍" in reply), reply[:300]

    def list(self) -> list[str] | None:
        """Cielo truncates addresses ('GUy4Az...beQcj'); return raw tokens —
        full addresses where present, else (prefix, suffix) markers the
        warden resolves against wallets it knows."""
        ok, out = self._run("list")
        if not ok:
            return None
        reply = self._bot_texts(out)
        full = list(dict.fromkeys(B58.findall(reply)))
        trunc = re.findall(r"\b([1-9A-HJ-NP-Za-km-z]{4,8})\.\.\."
                           r"([1-9A-HJ-NP-Za-km-z]{3,6})\b", reply)
        return full + [f"{p}...{s}" for p, s in dict.fromkeys(trunc)]


class GmgnAndroidProvider:
    """Drives run.py wallet-control gmgn-android (verified ADB UI automation).
    UI adds are slow (~seconds each) — bulk loads must run bounded batches.
    No list action exists yet, so resync is shadow-trusting for now."""
    name = "gmgn_tg"
    capacity = 2000

    def __init__(self, repo: str):
        self.repo = repo

    def _run(self, *args: str, tail: int | None = 2000) -> tuple[bool, str]:
        cmd = [os.path.join(self.repo, ".venv/bin/python"), "run.py",
               "wallet-control", "gmgn-android", *args]
        try:
            p = subprocess.run(cmd, cwd=self.repo, capture_output=True,
                               text=True, timeout=300)
            out = p.stdout + p.stderr
            if tail is not None:
                out = out[-tail:]
            return p.returncode == 0, out
        except Exception as e:
            return False, f"exec-error: {e}"

    def add(self, wallet: str) -> tuple[bool, str]:
        ok, out = self._run("add", wallet, "--yes")
        low = out.lower()
        if "maximum" in low or "limit" in low:
            return False, "CAP-REACHED: " + out[-200:]
        good = ok and ('"ok": true' in low or "added" in low
                       or "followed" in low)
        return good, out[-300:]

    def remove(self, wallet: str) -> tuple[bool, str]:
        ok, out = self._run("remove", wallet, "--yes")
        low = out.lower()
        return ok and ('"ok": true' in low or "remov" in low
                       or "unfollow" in low), out[-300:]

    def list(self):
        ok, out = self._run("list", tail=None)
        if not ok:
            return None
        try:
            payload = json.loads(out.strip().splitlines()[-1])
        except Exception:
            return None
        if not payload.get("ok"):
            return None
        wallets = payload.get("wallets")
        if not isinstance(wallets, list):
            return None
        return [str(w) for w in wallets if B58.fullmatch(str(w))]


class Warden:
    def __init__(self, state_dir: str, provider, repo: str = "."):
        self.state_dir = state_dir
        self.provider = provider
        self.state_path = os.path.join(state_dir, f"warden-{provider.name}.json")
        self.journal_path = os.path.join(state_dir, "warden-journal.jsonl")
        self.state = self._load_state()

    # -- state ----------------------------------------------------------------
    def _load_state(self) -> dict:
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            return {"roster": {}, "last_window": 0.0}

    def save(self) -> None:
        tmp = self.state_path + ".tmp"
        os.makedirs(self.state_dir, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, indent=1)
        os.replace(tmp, self.state_path)

    def journal(self, op: str, wallet: str, reason: str, ok: bool | None,
                detail: str = "") -> None:
        row = {"t": time.time(), "provider": self.provider.name, "op": op,
               "wallet": wallet, "reason": reason, "ok": ok,
               "detail": detail[-300:]}
        with open(self.journal_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    def desired(self) -> list[str]:
        with open(os.path.join(self.state_dir, "transports.json"),
                  encoding="utf-8") as fh:
            return json.load(fh).get(self.provider.name, [])

    # -- the transfer window (§design E) ----------------------------------------
    def plan_window(self, now: float | None = None,
                    bootstrap: bool = False) -> list[dict]:
        """Compute this window's mutations. Bounded by MAX_SWAPS unless
        bootstrap (initial fill). Pins and young tenure are untouchable."""
        now = now or time.time()
        roster = self.state["roster"]
        desired = self.desired()
        managed_cap = self.provider.capacity - RESERVED_WILDCARDS
        target = desired[:managed_cap]
        plan: list[dict] = []
        budget = 10**9 if bootstrap else MAX_SWAPS_PER_WINDOW

        # 1. expired wildcards go first (their slot returns to the pool)
        for w, meta in sorted(roster.items()):
            if meta.get("wildcard") and now - meta.get("added_at", 0) > WILDCARD_TTL_S:
                plan.append({"op": "remove", "wallet": w,
                             "reason": "wildcard-expired"})

        # 2. relegations: in roster, not in target, not protected
        removable = [w for w, m in roster.items()
                     if w not in target and not m.get("pinned")
                     and not m.get("wildcard")
                     and now - m.get("added_at", 0) >= TENURE_S]
        removable.sort(key=lambda w: roster[w].get("added_at", 0))
        # 3. promotions: top of target not yet in roster
        managed_now = [w for w, m in roster.items()
                       if not m.get("wildcard")]
        additions = [w for w in target if w not in roster]

        free = max(0, managed_cap - len(managed_now))
        swaps = 0
        for w in additions:
            if free > 0:
                plan.append({"op": "add", "wallet": w, "reason": "window-fill"})
                free -= 1
            elif swaps < budget and removable:
                out = removable.pop(0)
                plan.append({"op": "remove", "wallet": out,
                             "reason": "relegated: below cut past tenure"})
                plan.append({"op": "add", "wallet": w,
                             "reason": "promoted: above cut"})
                swaps += 1
            else:
                break
        return plan

    def apply(self, plan: list[dict], live: bool) -> dict:
        done = {"add": 0, "remove": 0, "failed": 0}
        for step in plan:
            w, op, reason = step["wallet"], step["op"], step["reason"]
            if not live:
                self.journal(f"dry-{op}", w, reason, None)
                continue
            ok, out = (self.provider.add(w) if op == "add"
                       else self.provider.remove(w))
            self.journal(op, w, reason, ok, out)
            if not ok and out.startswith("CAP-REACHED"):
                # provider is full: stop burning the window on refused adds
                self.journal("cap-reached", w, "provider at capacity — "
                             "remaining plan abandoned", False)
                done["failed"] += 1
                break
            if ok and op == "add":
                self.state["roster"][w] = {"added_at": time.time(),
                                           "wildcard": step.get("wildcard", False)}
                done["add"] += 1
            elif ok and op == "remove":
                self.state["roster"].pop(w, None)
                done["remove"] += 1
            else:
                done["failed"] += 1
            time.sleep(MUTATION_SPACING_S)
        if live:
            self.state["last_window"] = time.time()
            self.save()
        return done

    # -- wildcards (event-driven fast lane) -----------------------------------------
    def wildcard(self, wallet: str) -> list[dict]:
        n_wild = sum(1 for m in self.state["roster"].values()
                     if m.get("wildcard"))
        if n_wild >= RESERVED_WILDCARDS:
            return []          # pool exhausted; next window/expiry frees one
        if wallet in self.state["roster"]:
            return []
        return [{"op": "add", "wallet": wallet, "wildcard": True,
                 "reason": "wildcard: wakeup/hot event"}]

    # -- seam #5: serve queued wildcard requests (wakeups) --------------------------
    def serve_wildcards(self, live: bool) -> dict:
        """Consume data/v2/wildcard-queue.jsonl (written by the bridge on
        wallet wakeups). Pool-capped; malformed rows are journaled and failed
        provider mutations are requeued for the next pass."""
        queue = os.path.join(self.state_dir, "wildcard-queue.jsonl")
        work = queue + ".work"
        empty = {"served": 0, "skipped": 0, "failed": 0,
                 "requeued": 0, "malformed": 0}
        if os.path.exists(work):
            pass
        elif os.path.exists(queue):
            os.replace(queue, work)      # bridge keeps appending to a fresh file
        else:
            return empty

        served = skipped = failed = malformed = 0
        retry: list[dict] = []
        with open(work, encoding="utf-8") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    req = json.loads(raw)
                except Exception:
                    self.journal("wildcard-malformed", "",
                                 "invalid wildcard queue JSON", False, raw)
                    malformed += 1
                    continue
                wallet = req.get("wallet") if isinstance(req, dict) else None
                if not wallet:
                    self.journal("wildcard-malformed", "",
                                 "missing wallet in wildcard queue row",
                                 False, raw)
                    malformed += 1
                    continue
                plan = self.wildcard(wallet)
                if not plan:
                    self.journal("wildcard-skip", wallet,
                                 f"pool full or already tracked ({req.get('reason')})",
                                 None)
                    skipped += 1
                    continue
                plan[0]["reason"] = f"wildcard: {req.get('reason', 'wakeup')}"
                out = self.apply(plan, live=live)
                added = out.get("add", 0)
                served += added
                failed_now = out.get("failed", 0)
                if added <= 0 and failed_now:
                    failed += failed_now
                    retry.append(req)
                    self.journal("wildcard-requeue", wallet,
                                 "provider add failed; queued for retry",
                                 False)
        if retry:
            with open(queue, "a", encoding="utf-8") as fh:
                for req in retry:
                    fh.write(json.dumps(req) + "\n")
        os.remove(work)
        return {"served": served, "skipped": skipped, "failed": failed,
                "requeued": len(retry), "malformed": malformed}

    # -- resync (drift detection; manual adds become pins) ------------------------------
    def _resolve(self, tokens: list[str]) -> tuple[list[str], list[str]]:
        """Resolve provider tokens (full or 'prefix...suffix' truncations)
        against wallets we know (shadow roster + desired list)."""
        known = set(self.state["roster"]) | set(self.desired())
        wb = os.path.join(self.state_dir, "walletbook.jsonl")
        if os.path.exists(wb):
            with open(wb, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        known.add(json.loads(line)["wallet"])
                    except Exception:
                        continue
        resolved, unresolved = [], []
        for tok in tokens:
            if "..." not in tok:
                resolved.append(tok)
                continue
            pre, suf = tok.split("...", 1)
            hits = [w for w in known if w.startswith(pre) and w.endswith(suf)]
            if len(hits) == 1:
                resolved.append(hits[0])
            else:
                unresolved.append(tok)
        return resolved, unresolved

    def resync(self, adopt: bool) -> dict:
        tokens = self.provider.list()
        if tokens is None:
            return {"error": "provider list unavailable"}
        actual, unresolved = self._resolve(tokens)
        roster = self.state["roster"]
        unknown = [w for w in actual if w not in roster]
        missing = [w for w in roster if w not in actual]
        if adopt:
            for w in unknown:
                roster[w] = {"added_at": time.time(), "pinned": True}
                self.journal("adopt-pin", w, "manual add found at resync", True)
            for w in missing:
                roster.pop(w, None)
                self.journal("drift-lost", w,
                             "provider no longer tracks it", False)
            self.save()
        return {"actual": len(actual), "shadow": len(roster),
                "unresolved_truncations": unresolved,
                "unknown_adopted" if adopt else "unknown": unknown,
                "missing" if not adopt else "missing_dropped": missing}


def main() -> None:
    ap = argparse.ArgumentParser(description="memehound v2 tracker warden")
    ap.add_argument("cmd", choices=["window", "wildcard", "serve", "resync",
                                    "status"])
    ap.add_argument("wallet", nargs="?")
    ap.add_argument("--state", default="data/v2")
    # NOT defaulted. Cielo has been owned by memehound-cielo-sync.timer since
    # 2026-08-02; the warden's Cielo commands are commented out of its unit, but
    # a default of "cielo" meant any argument-less invocation -- a person, a
    # script, an agent -- silently resurrected the second writer. Two managers
    # with different rules overwrite each other's choices. Say which one.
    ap.add_argument("--provider", required=True, choices=["cielo", "gmgn_tg"])
    ap.add_argument("--repo", default=".")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--bootstrap", action="store_true")
    ap.add_argument("--limit", type=int, default=0,
                    help="cap this run's mutations (bounded bulk batches)")
    args = ap.parse_args()

    provider = (CieloProvider(args.repo) if args.provider == "cielo"
                else GmgnAndroidProvider(args.repo))
    warden = Warden(args.state, provider, repo=args.repo)

    if args.cmd == "window":
        plan = warden.plan_window(bootstrap=args.bootstrap)
        if args.limit:
            plan = plan[:args.limit]
        print(json.dumps({"plan": plan[:5], "planned": len(plan),
                          "live": args.apply}, indent=1))
        if plan:
            print(json.dumps(warden.apply(plan, live=args.apply), indent=1))
    elif args.cmd == "wildcard":
        if not args.wallet:
            ap.error("wildcard needs a wallet")
        plan = warden.wildcard(args.wallet)
        print(json.dumps({"plan": plan, "live": args.apply}, indent=1))
        if plan:
            print(json.dumps(warden.apply(plan, live=args.apply), indent=1))
    elif args.cmd == "serve":
        print(json.dumps(warden.serve_wildcards(live=args.apply), indent=1))
    elif args.cmd == "resync":
        print(json.dumps(warden.resync(adopt=args.apply), indent=1))
    else:
        r = warden.state["roster"]
        print(json.dumps({"provider": provider.name, "roster": len(r),
                          "wildcards": sum(1 for m in r.values()
                                           if m.get("wildcard")),
                          "pins": sum(1 for m in r.values()
                                      if m.get("pinned")),
                          "last_window": warden.state["last_window"]}, indent=1))


if __name__ == "__main__":
    main()
