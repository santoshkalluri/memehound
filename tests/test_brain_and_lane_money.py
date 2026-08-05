"""Page 1 brain/leader display + page 6 lane money strip.

Born 2026-07-29 from two operator complaints: (1) page 1 never showed the
🧠 brain split — radar.json carried only a COUNT of smart buyers, so the
top viewer could not tell copyable roster wallets from watch-only ones,
and the 👁 glyph (ambiguous terminal width) shredded the column anyway;
(2) page 6 showed winning/losing COINS but never WHICH LANE made or lost
the money.
"""
import json
import os
import time
from datetime import date

from rich.console import Console

from memehound import ui
from memehound.app import dump_radar, load_radar
from memehound.models import Position, Token
from memehound.trader import LEDGER, Trader

W_COPY = "7cVyqNK6fEq6EGAw1UoyKLy8ni84BanEKkdfj5FvZQBh"
W_WATCH = "9sensorSENSORsensorSENSORsensorSENSORsensor"


def _tok(**kw):
    base = dict(mint="M", symbol="GARY", score=82, safety=90, momentum=70,
                liquidity_usd=45_000, market_cap_usd=1_200_000,
                vol_m5=12_000, chg_m5=5.0, chg_m30=18.0, chg_h1=44.0)
    base.update(kw)
    return Token(**base)


# --------------------------------------------------- radar smart plumbing

def test_radar_file_roundtrips_smart_wallet_addresses(tmp_path):
    # the count-only serialization made the 🧠-vs-👀 split impossible in
    # the attach viewer: set(range(n)) can never intersect a roster
    path = str(tmp_path / "radar.json")
    tok = _tok(smart_buyers={W_COPY, W_WATCH})

    dump_radar(path, [tok], scans=1, scan_s=1.0)
    toks, _meta = load_radar(path)

    assert toks[0].smart_buyers == {W_COPY, W_WATCH}


def test_radar_file_old_snapshot_still_loads_counts(tmp_path):
    path = str(tmp_path / "radar.json")
    tok = _tok(smart_buyers={W_COPY, W_WATCH})
    dump_radar(path, [tok], scans=1, scan_s=1.0)
    with open(path, encoding="utf-8") as f:
        blob = json.load(f)
    for row in blob["rows"]:
        row.pop("smart_wallets")           # a pre-fix daemon's snapshot
    with open(path, "w", encoding="utf-8") as f:
        json.dump(blob, f)

    toks, _meta = load_radar(path)

    assert len(toks[0].smart_buyers) == 2


# --------------------------------------------------- radar smart display

def test_radar_wide_shows_roster_watch_split_under_legend_header():
    # the column header IS the legend (owner: no cryptic letters): a
    # `roster+watch` header over `1+1` cells — first number roster,
    # second watch-only
    tok = _tok(smart_buyers={W_COPY, W_WATCH})
    roster = {W_COPY: {"label": "scout"}}
    console = Console(record=True, width=170)

    console.print(ui.radar_table([tok], wide=True, max_rows=1,
                                 roster=roster, width=170))
    out = console.export_text()

    assert "roster+watch" in out          # the header is the legend
    assert "1+1" in out
    assert "👁" not in out and "🧠" not in out


def test_radar_prefers_daemon_stamped_counts_over_wallet_set():
    # daemon counts include streamed buys the tape never saw — 124 roster +
    # 600 watch scale; the wallet set alone under-counts (audit 2026-08-04)
    tok = _tok(smart_buyers={W_COPY}, in_roster=2, in_watch=7)
    roster = {W_COPY: {"label": "scout"}}

    assert ui.radar_smart_cell(tok, roster).plain == "2+7"
    assert ui.radar_smart_badge(tok, roster) == " 🧠2 👀7"
    # a zero side still renders two-part — header keeps it unambiguous
    assert ui.radar_smart_cell(_tok(in_roster=0, in_watch=3),
                               roster).plain == "0+3"
    # counts present but coin empty: cell stays blank
    assert ui.radar_smart_cell(_tok(in_roster=0, in_watch=0),
                               roster).plain == ""


def test_radar_file_roundtrips_roster_watch_counts(tmp_path):
    path = str(tmp_path / "radar.json")
    dump_radar(path, [_tok(in_roster=3, in_watch=9)], scans=1, scan_s=1.0)

    toks, _meta = load_radar(path)

    assert (toks[0].in_roster, toks[0].in_watch) == (3, 9)
    # old snapshots without the keys stay unknown, not zero
    dump_radar(path, [_tok()], scans=1, scan_s=1.0)
    with open(path, encoding="utf-8") as f:
        blob = json.load(f)
    for row in blob["rows"]:
        row.pop("in_roster"), row.pop("in_watch")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(blob, f)
    toks, _meta = load_radar(path)
    assert toks[0].in_roster is None and toks[0].in_watch is None


def test_radar_narrow_badge_splits_copy_and_watch_legibly():
    # narrow keeps a compact badge but with width-stable glyphs:
    # 🧠 (copyable) and 👀 (watch-only) — never the ambiguous-width 👁
    tok = _tok(symbol="BULLIONAIRE", smart_buyers={W_COPY, W_WATCH})
    roster = {W_COPY: {"label": "scout"}}
    console = Console(record=True, width=120)

    console.print(ui.radar_table([tok], wide=False, max_rows=1,
                                 roster=roster, width=120))
    out = console.export_text()

    assert "🧠1" in out
    assert "👀1" in out
    assert "👁" not in out


def test_radar_squeezed_wide_keeps_compact_badge():
    # wide layout on a 120-130 col terminal has no room for the words
    # column — the compact badge rides the token cell instead
    tok = _tok(smart_buyers={W_COPY}, symbol="GARY")
    roster = {W_COPY: {"label": "scout"}}
    console = Console(record=True, width=130)

    console.print(ui.radar_table([tok], wide=True, max_rows=1,
                                 roster=roster, width=130))
    out = console.export_text()

    assert "🧠1" in out
    assert "roster+watch" not in out.splitlines()[0]


# ------------------------------------------------ positions leader + lane

class _PosTrader:
    conv_scores = {}
    closed = []

    def __init__(self, positions):
        self.positions = positions


def _leader_positions():
    off_roster = "XppYcY1RZyDTLayChp87oyJtAE9azfTyfJTvv3YK45f"
    return {
        "M1": Position(mint="M1", symbol="MITCH", entry_price=1.0, qty=1.0,
                       sol_in=0.1, usd_in=8.0, opened=0.0,
                       reason="copy:XppYcY", leader=off_roster),
        "M2": Position(mint="M2", symbol="USELESS", entry_price=1.0, qty=1.0,
                       sol_in=0.1, usd_in=8.0, opened=0.0,
                       reason="slow-copy:explore"),
        "M3": Position(mint="M3", symbol="FRANK", entry_price=1.0, qty=1.0,
                       sol_in=0.1, usd_in=8.0, opened=0.0,
                       reason="fresh-green:explore"),
        "M4": Position(mint="M4", symbol="JIM", entry_price=1.0, qty=1.0,
                       sol_in=0.1, usd_in=8.0, opened=0.0,
                       reason="conviction"),
    }


def test_positions_show_lane_and_short_leader_at_wide_and_narrow():
    # 118 = a 170-col page 1 minus the LANES panel; 120 = narrow layout
    for width in (118, 120):
        console = Console(record=True, width=width, height=30)
        console.print(ui.positions_panel(
            _PosTrader(_leader_positions()), {}, now=0.0,
            roster={"other": {}}, width=width))
        out = console.export_text()

        # the leader wallet shows shortened even when rotated OFF the roster
        assert "copy XppY…K45f" in out, out
        # lanes render in FULL words — no 'fresh-gree'/'explor' crop
        # garbage; the ':explore' probe tag reads 'probe', never a wallet
        assert "slow-copy probe" in out
        assert "fresh-green probe" in out
        assert "pile-in" in out
        assert "explor " not in out


def test_positions_carry_roster_watch_column_when_room():
    # same split as the radar column, on every held coin ("at this scale
    # there should be more numbers showing per coin" — owner 2026-08-04)
    registry = {"M1": _tok(mint="M1", in_roster=1, in_watch=4)}
    console = Console(record=True, width=118, height=30)
    console.print(ui.positions_panel(
        _PosTrader(_leader_positions()), {}, now=0.0,
        roster={"other": {}}, width=118, token_registry=registry))
    out = console.export_text()

    assert "roster+watch" in out
    assert "1+4" in out
    assert "copy XppY…K45f" in out          # via keeps lane + leader


def test_positions_shed_roster_watch_before_money_when_tight():
    # 88 cols: the new column must not steal the money columns — it sheds
    console = Console(record=True, width=88, height=30)
    console.print(ui.positions_panel(
        _PosTrader(_leader_positions()), {}, now=0.0,
        roster={"other": {}}, width=88,
        token_registry={"M1": _tok(mint="M1", in_roster=1, in_watch=4)}))
    out = console.export_text()

    assert "roster+watch" not in out
    assert "net$" in out and "held" in out


def test_app_coin_wallet_split_counts_streamed_buys_and_exits():
    # the audit gap (2026-08-04): a streamed watch-tier buy never reached
    # tok.smart_buyers unless the tape or a convergence quorum caught it —
    # the per-coin numbers under-counted at the 124-roster/600-watch scale.
    # The app-side ledger counts every on_event; full exits drop out.
    from memehound.app import App
    from memehound.models import WalletEvent

    app = App.__new__(App)
    app.store = type("S", (), {"wallets": {W_COPY: {}}})()
    app._note_coin_wallet(WalletEvent(wallet=W_COPY, side="BUY", mint="M",
                                      token_amount=10.0, sol_amount=0.5,
                                      sig="s1", ts=1.0))
    app._note_coin_wallet(WalletEvent(wallet=W_WATCH, side="BUY", mint="M",
                                      token_amount=5.0, sol_amount=0.2,
                                      sig="s2", ts=2.0))
    tok = _tok(smart_buyers=set())

    assert app.coin_wallet_split(tok) == (1, 1)

    # the watcher exits in full — it stops counting as "in" the coin
    app._note_coin_wallet(WalletEvent(wallet=W_WATCH, side="SELL", mint="M",
                                      token_amount=5.0, sol_amount=0.2,
                                      sig="s3", ts=3.0))
    assert app.coin_wallet_split(tok) == (1, 0)

    # tape-proven wallets (smart_buyers) union in without double-counting
    tok2 = _tok(smart_buyers={W_COPY, "someProvenGradedWallet"})
    assert app.coin_wallet_split(tok2) == (1, 1)


def test_positions_via_never_steals_money_columns_when_tight():
    # 88 cols = the smallest POSITIONS panel (140-col page 1 with LANES):
    # the via flexes down and the money columns stay intact
    console = Console(record=True, width=88, height=30)
    console.print(ui.positions_panel(
        _PosTrader(_leader_positions()), {"M1": 1.1}, now=0.0,
        roster={"other": {}}, width=88))
    out = console.export_text()

    assert "net$" in out
    assert "held" in out
    assert "copy XppY" in out                 # lane + wallet head survive


# ------------------------------------------------ page 6 lane money strip

def _write_ledger(data_dir, rows):
    os.makedirs(data_dir, exist_ok=True)
    with open(os.path.join(data_dir, LEDGER), "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def test_day_lane_pnl_attributes_closes_to_opening_lane(cfg):
    now = time.time()
    day_start = time.mktime(date.today().timetuple())
    yday = day_start - 100
    _write_ledger(cfg.data_dir, [
        {"kind": "open", "mint": "M1", "reason": "copy:AB", "t": now - 900},
        {"kind": "close", "mint": "M1", "pnl_usd": 10.0, "fraction": 0.5,
         "t": now - 800},
        {"kind": "close", "mint": "M1", "pnl_usd": 5.0, "fraction": 1.0,
         "t": now - 700},
        # yesterday's convergence close is not today's money
        {"kind": "open", "mint": "M2", "reason": "convergence", "t": yday - 50},
        {"kind": "close", "mint": "M2", "pnl_usd": 7.0, "fraction": 1.0,
         "t": yday},
        # the mint re-opens under another lane — later closes follow IT
        {"kind": "open", "mint": "M2", "reason": "re-look:dip", "t": now - 600},
        {"kind": "close", "mint": "M2", "pnl_usd": -3.0, "fraction": 1.0,
         "t": now - 500},
        # a close with no surviving open books as unknown, not a crash
        {"kind": "close", "mint": "M3", "pnl_usd": 2.0, "fraction": 1.0,
         "t": now - 400},
    ])
    t = Trader(cfg, cfg.data_dir)

    lanes = t.day_lane_pnl()

    assert lanes["copy"] == {"pnl_usd": 15.0, "closes": 2}
    assert lanes["re-look"] == {"pnl_usd": -3.0, "closes": 1}
    assert lanes["unknown"] == {"pnl_usd": 2.0, "closes": 1}
    assert "convergence" not in lanes


def test_day_lane_pnl_memoized_until_ledger_changes(cfg, monkeypatch):
    now = time.time()
    _write_ledger(cfg.data_dir, [
        {"kind": "open", "mint": "M1", "reason": "copy:AB", "t": now - 900},
        {"kind": "close", "mint": "M1", "pnl_usd": 4.0, "fraction": 1.0,
         "t": now - 800},
    ])
    t = Trader(cfg, cfg.data_dir)
    parses = {"n": 0}
    real = Trader._iter_rows_of

    def counting(self, path):
        parses["n"] += 1
        return real(self, path)

    monkeypatch.setattr(Trader, "_iter_rows_of", counting)
    first = t.day_lane_pnl()
    after_first = parses["n"]
    second = t.day_lane_pnl()

    # unchanged files: no re-parse AND no re-walk (same memoized object)
    assert parses["n"] == after_first
    assert second is first

    with open(os.path.join(cfg.data_dir, LEDGER), "a",
              encoding="utf-8") as f:
        f.write(json.dumps({"kind": "close", "mint": "M1", "pnl_usd": 1.0,
                            "fraction": 1.0, "t": now}) + "\n")
    os.utime(os.path.join(cfg.data_dir, LEDGER))

    third = t.day_lane_pnl()
    assert third["unknown"]["closes"] == 1     # M1's open was retired
    assert third is not first


def test_lane_money_strip_plain_words_sorted_by_money():
    strip = ui.lane_money_strip({
        "copy": {"pnl_usd": 45.0, "closes": 30},
        "convergence": {"pnl_usd": 310.0, "closes": 12},
        "conviction": {"pnl_usd": 2.0, "closes": 1},
        "whale-fomo": {"pnl_usd": -3.0, "closes": 2},
        "re-look": {"pnl_usd": -12.0, "closes": 4},
    }).plain

    # biggest money first by MAGNITUDE — a big loss outranks small wins
    # (narrow terminals crop the tail; small movers are what may hide)
    assert strip.index("convergence") < strip.index("copy")
    assert strip.index("copy") < strip.index("re-look")
    assert strip.index("re-look") < strip.index("pile-in")
    assert "pile-in +$2.00 ×1" in strip
    assert "other −$3.00 ×2" in strip          # whale-fomo folds into other
    assert "conviction" not in strip
    assert "convergence +$310.00 ×12" in strip


def test_lane_money_strip_empty_day_reads_plainly():
    assert "no closes yet today" in ui.lane_money_strip({}).plain


def test_ledger_page_carries_lane_strip(cfg):
    now = time.time()
    _write_ledger(cfg.data_dir, [
        {"kind": "open", "mint": "M1", "reason": "copy:AB", "t": now - 900},
        {"kind": "close", "mint": "M1", "pnl_usd": 4.0, "fraction": 1.0,
         "t": now - 800, "symbol": "GARY"},
    ])
    trader = Trader(cfg, cfg.data_dir)
    for width in (170, 120):
        console = Console(record=True, width=width, height=40)
        console.print(ui.build(
            console, mode=None, daemon=True, ws_live=None, pushes=0,
            sol=80.0, scan_n=1, scan_s=1.0, scan_age=1.0, tokens=[],
            trader=trader, prices={}, feed=[], n_wallets=0, breaker="",
            attach_mode=True, page="ledger",
            ledger_closes=trader.recent_close_rows()))
        out = console.export_text()

        assert "TODAY BY LANE" in out
        assert "copy +$4.00 ×1" in out
        assert "WINNING COINS" in out


def test_radar_count_only_snapshot_never_claims_watch_split():
    # a pre-fix daemon's radar.json yields int placeholders — the copy/watch
    # split is unknown, so the cell says 'smart N', not 'watch N'
    tok = _tok(smart_buyers={0, 1})
    roster = {W_COPY: {"label": "scout"}}

    assert ui.radar_smart_cell(tok, roster).plain == "smart 2"
    assert "🧠2" in ui.radar_smart_badge(tok, roster)
    assert "👀" not in ui.radar_smart_badge(tok, roster)


# ------------------------------------------- page 6 coin-panel geometry

def test_fit_exit_chain_never_chops_tags_and_keeps_count():
    chain = "tp¼+trim+tp½+convic+trail+bag"
    # plenty of room: verbatim
    assert ui.fit_exit_chain(chain, 6, 40) == "tp¼+trim+tp½+convic+trail+bag ×6"
    # tight: whole tags only, '…' marks the drop, ×n survives
    assert ui.fit_exit_chain(chain, 6, 20) == "tp¼+trim+tp½… ×6"
    # single close: no ×1 noise
    assert ui.fit_exit_chain("leader", 1, 20) == "leader"
    # pathological: even one tag overflows — hard-crop but keep '…' + count
    out = ui.fit_exit_chain("leader", 9, 8)
    assert out.endswith("… ×9") and len(out) <= 8
    # a chain must never end mid-tag without a marker
    for room in range(8, 41):
        fitted = ui.fit_exit_chain(chain, 6, room)
        body = fitted[:-3] if fitted.endswith(" ×6") else fitted
        body = body.rstrip("…")
        for tag in body.split("+"):
            assert tag in ("tp¼", "trim", "tp½", "convic", "trail",
                           "bag") or body.index(tag) + len(tag) == len(body)


def test_page6_money_sits_next_to_token_and_chains_fit(cfg):
    now = time.time()
    _write_ledger(cfg.data_dir, [
        {"kind": "open", "mint": "M1", "reason": "copy:AB", "t": now - 990},
        *[{"kind": "close", "mint": "M1", "symbol": "KVRO", "pnl_usd": 3.0,
           "fraction": 0.1, "t": now - 900 + i, "price": 2.0,
           "entry_price": 1.0, "reason": r}
          for i, r in enumerate(("take-profit-25", "trim", "take-profit-50",
                                 "conviction-add", "trailing-stop",
                                 "micro-bag-trail", "blow-off-bank"))],
    ])
    trader = Trader(cfg, cfg.data_dir)
    for width in (170, 120):
        console = Console(record=True, width=width, height=40)
        console.print(ui.build(
            console, mode=None, daemon=True, ws_live=None, pushes=0,
            sol=80.0, scan_n=1, scan_s=1.0, scan_age=1.0, tokens=[],
            trader=trader, prices={}, feed=[], n_wallets=0, breaker="",
            attach_mode=True, page="ledger",
            ledger_closes=trader.recent_close_rows()))
        out = console.export_text()

        # tight columns: the money header sits close to the token column,
        # not floated across an expand=True gulf
        header = next(line for line in out.splitlines() if "made" in line)
        assert header.index("made") < 30
        # the exit chain ends with the repeat count, never a chopped tag
        row = next(line for line in out.splitlines() if "KVRO" in line)
        assert "×7" in row
        half = width // 2 if width >= ui.WIDE_AT else width
        coin = ui.pnl_coin_rows(trader.recent_close_rows())[0]
        chain = ui.fit_exit_chain(coin["exits"], coin["n"],
                                  max(8, half - 52))
        assert chain in row
