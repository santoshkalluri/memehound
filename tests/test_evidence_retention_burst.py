import json
from types import SimpleNamespace

from memehound.evidence_shadow import EvidenceShadow
from memehound.models import Token


def test_retention_reserves_before_a_burst_rotates_real_files(tmp_path):
    cfg = SimpleNamespace(data_dir=str(tmp_path), category2=SimpleNamespace(
        evidence_shadow_max_bytes=65_536, evidence_shadow_rotations=4,
        evidence_shadow_min_minutes=20))
    tokens = {f'T{i}': Token(f'T{i}') for i in range(200)}
    shadow = EvidenceShadow(cfg, SimpleNamespace(tokens=tokens))
    shadow.rate_started_at = 10_000.0

    def entries(mints):
        return tuple((mint, 0.0, '', 0, (), 0) for mint in mints)

    for cycle in range(41):
        shadow.enqueue(entries(['T0']))
        shadow.assemble_pending(now=10_000.0 + cycle * 31.0)
    assert shadow.oldest_record_age_s(11_240.0) >= 1_200

    shadow.enqueue(entries(tokens))
    shadow.assemble_pending(now=11_271.0)

    rows = [json.loads(line) for path in tmp_path.glob('evidence-shadow.jsonl*')
            for line in path.read_text().splitlines()]
    wanted_cycles = set(range(4, 43))
    assert wanted_cycles <= {row['cycle'] for row in rows}
    assert sum(row['cycle'] == 42 for row in rows) == 200
    assert shadow.artifact_errors == shadow.artifact_refused == 0
    assert shadow.build_failures == 0
    assert 4 < shadow.ledger.rotations <= 48
    assert sum(path.stat().st_size for path in tmp_path.glob('evidence-shadow.jsonl*')) <= 49 * 65_536
