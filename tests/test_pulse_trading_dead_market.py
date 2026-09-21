"""Cold attack 2026-09-21 (record F, D1.1 / D1.2 / D1.9): with the http
block present the trading-dead probe ignored the market sources, and any
response from any host (rugcheck, a 429 storm) read as "market
reachable". Now the probe needs BOTH a market host with a recent success
AND the market sources rule; either failing = dead. The young-daemon
grace is not a fresh start: a dead verdict from before a restart is
carried until something on the market actually succeeds."""
import json
import os
import time

from memehound import pulsecheck as P

NOW = time.time()
DEAD3H = 3 * 3600
HOSTS = ["api.dexscreener.com", "api.geckoterminal.com", "api.jup.ag",
         "api.rugcheck.xyz", "mainnet.helius-rpc.com",
         "solana-mainnet.g.alchemy.com"]


class _Runner:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))

        class R:
            returncode = 0
            stdout = "active\n"
        return R()


def _setup(tmp_path, doc, state=None):
    d = str(tmp_path)
    for f in ("radar.json", "trader_state.json"):
        open(os.path.join(d, f), "w").write("{}")
    json.dump(doc, open(os.path.join(d, P.HEALTH_FILE), "w"))
    if state is not None:
        json.dump(state, open(os.path.join(d, P.STATE_FILE), "w"))
    return d


def _health(hosts_age, sources_age, started_age=DEAD3H, http=True):
    doc = {"generated_at": NOW - 20, "version": 1}
    if http:
        h = {k: NOW - v for k, v in hosts_age.items()}
        doc["http"] = {"hosts": h, "started_at": NOW - started_age,
                       "rebuilds": 0,
                       "last_success_at": max(h.values()) if h else None}
    doc["sources"] = {n: {"failures": 400, "last_attempt_at": NOW - 30,
                          "last_success_at": None if a is None else NOW - a,
                          "next_due_at": NOW + 30}
                      for n, a in sources_age.items()}
    return doc


def _check(d):
    r = _Runner()
    res = P.run_check(d, now=NOW, runner=r, trading_dead_enabled=True)
    restarted = any(a[:3] == ["systemctl", "--user", "restart"]
                    for a in r.calls)
    return res["failures"], restarted, res


def _dead_state():
    return {P.TRADING_DEAD_KEY: {"dead": True, "detail": "x",
                                 "at": NOW - 600, "since": NOW - DEAD3H}}


def test_d1_1_non_market_host_answering_does_not_mask_dead_market(tmp_path):
    d = _setup(tmp_path, _health({h: DEAD3H for h in HOSTS}
                                 | {"api.rugcheck.xyz": 10},
                                 {"dex-lists": DEAD3H, "gecko-lists": DEAD3H}))
    failures, restarted, _ = _check(d)
    assert "trading-dead" in failures and restarted


def test_d1_2_hosts_stamped_but_market_sources_dead_is_dead(tmp_path):
    d = _setup(tmp_path, _health({h: 5 for h in HOSTS},
                                 {"dex-lists": DEAD3H, "gecko-lists": DEAD3H}))
    failures, restarted, _ = _check(d)
    assert "trading-dead" in failures and restarted


def test_d1_10_one_market_host_and_one_source_fresh_is_healthy(tmp_path):
    d = _setup(tmp_path, _health({h: DEAD3H for h in HOSTS}
                                 | {"api.dexscreener.com": 10},
                                 {"dex-lists": 10, "gecko-lists": DEAD3H}))
    failures, restarted, res = _check(d)
    assert failures == [] and not restarted
    state = json.load(open(os.path.join(d, P.STATE_FILE)))
    assert state[P.TRADING_DEAD_KEY]["dead"] is False


def test_d1_8_young_daemon_without_a_prior_dead_verdict_gets_grace(tmp_path):
    d = _setup(tmp_path, _health({h: 3600 for h in HOSTS},
                                 {"dex-lists": 3600, "gecko-lists": 3600},
                                 started_age=120))
    failures, restarted, _ = _check(d)
    assert failures == [] and not restarted


def test_d1_9_dead_before_restart_stays_dead_until_a_market_success(tmp_path):
    """Crash-restart loop: the daemon is 10 minutes old, nothing on the
    market has succeeded since it started, the verdict before the restart
    was dead. Grace must not reset it; the restart cap governs."""
    d = _setup(tmp_path, _health({}, {"dex-lists": None, "gecko-lists": None},
                                 started_age=600), state=_dead_state())
    failures, restarted, res = _check(d)
    assert "trading-dead" in failures, res
    assert restarted
    state = json.load(open(os.path.join(d, P.STATE_FILE)))
    assert state[P.TRADING_DEAD_KEY]["dead"] is True
    assert state[P.TRADING_DEAD_KEY]["since"] == NOW - DEAD3H


def test_d1_9_success_since_start_clears_the_carried_verdict(tmp_path):
    d = _setup(tmp_path, _health({"api.geckoterminal.com": 30},
                                 {"dex-lists": None, "gecko-lists": 30},
                                 started_age=600), state=_dead_state())
    failures, restarted, _ = _check(d)
    assert failures == [] and not restarted
    state = json.load(open(os.path.join(d, P.STATE_FILE)))
    assert state[P.TRADING_DEAD_KEY]["dead"] is False


def test_d1_3_older_daemon_without_http_block_still_uses_sources_rule(tmp_path):
    d = _setup(tmp_path, _health({}, {"dex-lists": DEAD3H, "gecko-lists": DEAD3H},
                                 http=False))
    failures, restarted, _ = _check(d)
    assert "trading-dead" in failures and restarted


def test_market_hosts_are_configurable(tmp_path):
    d = _setup(tmp_path, _health({h: DEAD3H for h in HOSTS}
                                 | {"api.rugcheck.xyz": 10},
                                 {"dex-lists": 10, "gecko-lists": DEAD3H}))
    r = _Runner()
    res = P.run_check(d, now=NOW, runner=r, trading_dead_enabled=True,
                      trading_dead_market_hosts=("api.rugcheck.xyz",))
    assert res["failures"] == []
