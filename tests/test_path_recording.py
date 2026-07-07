"""Price paths must record sparsely, keep new-peak prints, and coarsen —
never truncate — at the cap. Old saved states without `path` must load."""
from memehound.models import Position
from memehound.trader import PATH_MAX_SAMPLES, PATH_MIN_GAP_S, record_path


def pos(entry=1.0):
    return Position(mint="M", symbol="M", entry_price=entry, qty=1.0,
                    sol_in=0.1, usd_in=10.0, opened=0.0, reason="test",
                    peak_price=entry)


def test_sparse_sampling_and_peaks_always_land():
    p = pos()
    record_path(p, 100.0, 1.0)
    record_path(p, 101.0, 0.9)              # inside gap, not a peak -> skipped
    assert len(p.path) == 1
    record_path(p, 102.0, 1.5)              # new peak -> lands despite gap
    assert len(p.path) == 2
    p.peak_price = 1.5
    record_path(p, 100.0 + PATH_MIN_GAP_S + 3, 0.8)   # gap elapsed -> lands
    assert len(p.path) == 3


def test_cap_coarsens_instead_of_truncating():
    p = pos()
    t = 0.0
    for i in range(PATH_MAX_SAMPLES + 1):
        t += PATH_MIN_GAP_S + 1
        record_path(p, t, 0.5)              # below peak, gap-spaced
    assert len(p.path) <= PATH_MAX_SAMPLES
    assert p.path[0][0] < p.path[-1][0]     # both ends of history survive
    span = p.path[-1][0] - p.path[0][0]
    assert span > PATH_MAX_SAMPLES * PATH_MIN_GAP_S * 0.9


def test_old_state_without_path_still_loads():
    d = pos().__dict__.copy()
    d.pop("path")
    restored = Position.from_dict(d)
    assert restored.path == []
