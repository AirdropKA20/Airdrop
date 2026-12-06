from datetime import datetime, timezone

from scripts.pm_weather.collect_nbm import parse_nbe
from scripts.pm_weather.common import parse_bucket, taker_fee
from scripts.pm_weather.model import bucket_prob

NBE = """ KLGA    NBM  NBE GUIDANCE    12/01/2026  1300 UTC
  WED 02 |THU 03 |FRI 04 |SAT 05
 UTC    12| 00  12| 00  12| 00  12
 FHR    23| 35  47| 59  71| 83  95
 TXN    39| 49  40| 55  46| 57  54
 XND     1|  1   2|  1   2|  2   3
 KXYZ    NBM  NBE GUIDANCE    12/01/2026  1300 UTC
 FHR    23| 35
 TXN    10| 20
 XND     1|  1
""".splitlines()


def test_parse_bucket():
    assert parse_bucket("60-61°F") == (60, 61)
    assert parse_bucket("55°F or below") == (None, 55)
    assert parse_bucket("72°F or higher") == (72, None)
    assert parse_bucket("-1°F or below") == (None, -1)


def test_parse_nbe_maps_00z_max_to_previous_local_day():
    out = parse_nbe(NBE, {"KLGA"}, datetime(2026, 12, 1, 13, tzinfo=timezone.utc))
    assert set(out) == {"KLGA"}
    assert out["KLGA"] == [["2026-12-02", 49, 1, 35], ["2026-12-03", 55, 1, 59], ["2026-12-04", 57, 2, 83]]


def test_bucket_probabilities_sum_to_one():
    buckets = [(None, 49), (50, 51), (52, 53), (54, None)]
    assert abs(sum(bucket_prob(lo, hi, 51.3, 2.0) for lo, hi in buckets) - 1) < 1e-9


def test_fee_is_small_at_50c():
    assert abs(taker_fee(10, 0.5) - 0.025) < 1e-12
