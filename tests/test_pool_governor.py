"""Pool-feed byte governor (2026-07-28): the pool feed was the LAST
unbudgeted WSS consumer — measured 125 MB/h average over 93 logged hours
(~3,000 MB/day ≈ 60k credits/day), bursts to 839 MB/h. Under test: hourly
pro-rata accrual with 1h headstart, shed keeps only critical (REAL live
position) pairs, 0.9 re-arm hysteresis, and the governor doctrine — day
spend survives restarts via data/pool-wss-spent.json."""
import calendar
import json
import time

from memehound.feeds import PoolFeedGovernor


class FakeFeed:
    def __init__(self):
        self.bytes_in = 0
        self.wanted = set()

    def want(self, pair, priority=100):
        self.wanted.add(pair)

    def unwant(self, pair):
        self.wanted.discard(pair)


def utc(h, m=0):
    """A timestamp today (UTC) at h:m — allowed_mb only reads time-of-day."""
    g = time.gmtime()
    return calendar.timegm((g.tm_year, g.tm_mon, g.tm_mday, h, m, 0, 0, 0, 0))


def gov(tmp_path, feed=None, budget=2400.0):
    logs = []
    g = PoolFeedGovernor(feed or FakeFeed(), budget,
                         str(tmp_path / "pool-wss-spent.json"), logs.append)
    return g, logs


def test_hourly_accrual_with_headstart(tmp_path):
    g, _ = gov(tmp_path, budget=2400.0)          # 100 MB/h
    assert g.allowed_mb(utc(0, 0)) == 100.0      # 1h headstart at midnight
    assert g.allowed_mb(utc(11, 0)) == 1200.0    # half-day = half + headstart
    assert g.allowed_mb(utc(23, 0)) == 2400.0    # full ration by the last hour


def test_under_budget_keeps_all_wanted(tmp_path):
    feed = FakeFeed()
    g, logs = gov(tmp_path, feed)
    g.sync({"P1": "m1", "P2": "m2"}, critical=set(), now=utc(12))
    assert feed.wanted == {"P1", "P2"}
    assert not g.shedding and not logs


def test_over_budget_sheds_paper_keeps_critical(tmp_path):
    feed = FakeFeed()
    g, logs = gov(tmp_path, feed)
    g.sync({"P1": "m1", "P2": "m2"}, critical=set(), now=utc(12))
    feed.bytes_in = 2400 * 1_000_000             # blow the whole day budget
    g.sync({"P1": "m1", "P2": "m2"}, critical={"P2"}, now=utc(12))
    assert feed.wanted == {"P2"}                 # live position never shed
    assert g.shedding
    assert any("pool feed budget spent" in ln for ln in logs)


def test_rearm_needs_hysteresis_band(tmp_path):
    feed = FakeFeed()
    g, logs = gov(tmp_path, feed, budget=2400.0)
    g.spent_today_mb()                           # snap the day baseline at 0
    feed.bytes_in = int(600 * 1e6)               # 600 MB spent
    g.sync({"P1": "m1"}, critical=set(), now=utc(5))   # allowed 600 -> shed
    assert g.shedding
    # allowance rides just past spend: 0.9 band holds the shed state
    g.sync({"P1": "m1"}, critical=set(), now=utc(5, 30))  # allowed 650, band 585
    assert g.shedding and feed.wanted == set()
    # allowance well clear of the band: re-arm, subs resume
    g.sync({"P1": "m1"}, critical=set(), now=utc(6, 30))  # allowed 750, band 675
    assert not g.shedding and feed.wanted == {"P1"}
    assert any("re-armed" in ln for ln in logs)


def test_stale_pairs_always_dropped(tmp_path):
    feed = FakeFeed()
    feed.wanted = {"GONE"}                       # closed-position leftover
    g, _ = gov(tmp_path, feed)
    g.sync({"P1": "m1"}, critical=set(), now=utc(12))
    assert feed.wanted == {"P1"}


def test_day_spend_survives_restart(tmp_path):
    feed = FakeFeed()
    g, _ = gov(tmp_path, feed)
    g.spent_today_mb()                           # snap the day baseline at 0
    feed.bytes_in = int(500 * 1e6)
    g._persisted = -1e9                          # force the persist write
    g.sync({"P1": "m1"}, critical=set(), now=utc(12))
    row = json.load(open(tmp_path / "pool-wss-spent.json"))
    assert row["mb"] == 500.0 and row["day"] == time.gmtime().tm_yday
    # "restart": fresh governor + fresh feed counter, same spend file
    feed2 = FakeFeed()
    g2, _ = gov(tmp_path, feed2)
    assert g2.spent_today_mb() == 500.0          # carry loaded, not refunded
    feed2.bytes_in = int(10 * 1e6)
    assert g2.spent_today_mb() == 510.0          # new bytes stack on carry


def test_restart_carry_still_enforces_budget(tmp_path):
    """The 2026-07-07 failure mode: a restart must not grant a fresh ration."""
    feed = FakeFeed()
    g, _ = gov(tmp_path, feed, budget=1000.0)
    g.spent_today_mb()                           # snap the day baseline at 0
    feed.bytes_in = int(1000 * 1e6)
    g._persisted = -1e9
    g.sync({"P1": "m1"}, critical=set(), now=utc(23))
    assert g.shedding
    g2, _ = gov(tmp_path, FakeFeed(), budget=1000.0)
    g2.sync({"P1": "m1"}, critical=set(), now=utc(23))
    assert g2.shedding                           # carry keeps the cap bound
