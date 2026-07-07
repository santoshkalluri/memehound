import os

from v2.contract import Event, Field, make_fields, merge_field
from v2.spine import Spine

T0 = 1_783_400_000.0


def ev(kind="trade", source="own_ws", t=T0, sig=None, mint="MINTA",
       source_time=None, **fields):
    return Event(kind=kind, source=source, observed_at=t, sig=sig, mint=mint,
                 source_time=source_time,
                 fields=make_fields(source, seen_at=t, **fields))


# -- provenance merge (the WYNN rule) ---------------------------------------

def test_higher_confidence_wins():
    chain = Field(1.0, "chain", T0)
    tg = Field(9.9, "gmgn_tg", T0 + 10)
    assert merge_field(chain, tg) is chain
    assert merge_field(tg, chain) is chain


def test_equal_confidence_fresher_wins():
    old = Field(1.0, "dexscreener", T0)
    new = Field(2.0, "gecko", T0 + 5)   # same 0.8 confidence
    assert merge_field(old, new) is new
    assert merge_field(new, old) is new


def test_lower_confidence_beats_only_stale_incumbent():
    stale_chain = Field(1.0, "dexscreener", T0)
    fresh_tg = Field(2.0, "gmgn_tg", T0 + 100)      # not stale enough
    assert merge_field(stale_chain, fresh_tg) is stale_chain
    fresher_tg = Field(2.0, "gmgn_tg", T0 + 400)    # incumbent now stale
    assert merge_field(stale_chain, fresher_tg) is fresher_tg


def test_wynn_scenario_phantom_pool_cannot_clobber():
    """A fresh clone-pool price (low trust) must not replace a recent
    Jupiter-confirmed price."""
    jup = Field(0.00025720, "jupiter", T0)
    phantom = Field(1.4775, "x_bridge", T0 + 60)
    assert merge_field(jup, phantom).value == 0.00025720


# -- event identity -----------------------------------------------------------

def test_dedup_key_sig_wins():
    a = ev(sig="SIG1", source="own_ws")
    b = ev(sig="SIG1", source="cielo", t=T0 + 8)
    assert a.dedup_key() == b.dedup_key()


def test_dedup_key_time_bucket_without_sig():
    a = ev(source="dexscreener", t=T0 + 0.5, source_time=T0)
    b = ev(source="gecko", t=T0 + 30, source_time=T0 + 1)
    assert a.dedup_key() == b.dedup_key()


def test_json_roundtrip():
    e = ev(sig="S", price_usd=1.5, liq=2)
    back = Event.from_json(e.to_json())
    assert back.dedup_key() == e.dedup_key()
    assert back.fields["price_usd"].value == 1.5
    assert back.fields["price_usd"].source == "own_ws"


# -- spine: dedup, sightings, fan-out, league ----------------------------------

def test_first_sighting_fans_out_echo_does_not():
    sp = Spine()
    got = []
    sp.subscribe(got.append)
    assert sp.ingest(ev(sig="S1", source="own_ws")) is True
    assert sp.ingest(ev(sig="S1", source="gmgn_tg", t=T0 + 30)) is False
    assert len(got) == 1
    assert sp.sighting_sources(ev(sig="S1")) == ["gmgn_tg", "own_ws"]


def test_latency_league_measures_echo_lag():
    sp = Spine()
    sp.ingest(ev(sig="S1", source="own_ws", t=T0))
    sp.ingest(ev(sig="S1", source="gmgn_tg", t=T0 + 30))
    row = [r for r in sp.league_table() if r["source"] == "gmgn_tg"][0]
    assert row["avg_echo_lag_s"] == 30.0
    own = [r for r in sp.league_table() if r["source"] == "own_ws"][0]
    assert own["firsts"] == 1


def test_bad_subscriber_never_blocks_pipe():
    sp = Spine()
    sp.subscribe(lambda e: 1 / 0)
    got = []
    sp.subscribe(got.append)
    sp.ingest(ev(sig="S1"))
    assert got and sp.subscriber_errors == 1


def test_dedup_lru_bounded():
    sp = Spine(max_keys=10)
    for i in range(25):
        sp.ingest(ev(sig=f"S{i}"))
    assert len(sp.sightings) == 10
    assert sp.evicted == 15


# -- journal / replay / crash drill ----------------------------------------------

def test_journal_replay_and_torn_tail(tmp_path):
    path = str(tmp_path / "journal.jsonl")
    sp = Spine(journal_path=path)
    for i in range(5):
        sp.ingest(ev(sig=f"S{i}", price_usd=float(i)))
    sp.close()
    with open(path, "a") as fh:            # simulate crash mid-write
        fh.write('{"kind":"trade","source":"own_')
    events = list(Spine.replay(path))
    assert len(events) == 5
    assert events[3].fields["price_usd"].value == 3.0
