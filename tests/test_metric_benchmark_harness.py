from datetime import datetime, timedelta, timezone
from decimal import Decimal

from scripts.benchmark_metric_stores import Digest, canonical, summary


def test_recovery_digest_handles_cross_driver_numeric_and_timezone_forms():
    expected = Digest()
    actual = Digest()
    expected.add({"id": 1, "data": {"cpu": 10.0, "available": True},
                  "time": datetime(2026, 1, 1, tzinfo=timezone.utc), "value": Decimal("0.1000")})
    actual.add({"id": 1, "data": {"available": True, "cpu": 10},
                "time": datetime(2026, 1, 1, 8, tzinfo=timezone(timedelta(hours=8))), "value": Decimal("0.1")})
    assert expected.value() == actual.value()
    assert canonical(True) != canonical(1)


def test_recovery_digest_detects_mutation_and_is_order_independent():
    original, reordered, changed = Digest(), Digest(), Digest()
    rows = [{"id": 1, "data": {"qps": 7}}, {"id": 2, "data": {"qps": 8}}]
    for row in rows:
        original.add(row)
    for row in reversed(rows):
        reordered.add(row)
    changed.add(rows[0])
    changed.add({"id": 2, "data": {"qps": 9}})
    assert original.value() == reordered.value()
    assert original.value() != changed.value()


def test_latency_summary_uses_nearest_rank_and_reports_empty_results():
    result = summary([i / 1000 for i in range(1, 101)], 2)
    assert result["p50_ms"] == 50 and result["p95_ms"] == 95
    assert result["operations_per_second"] == 50
    assert summary([], 10)["p95_ms"] is None
