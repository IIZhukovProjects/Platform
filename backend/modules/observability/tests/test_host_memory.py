import pytest

from platform_backend.modules.observability.host_metrics import expressions, matched_expressions


@pytest.mark.parametrize("match,queries", [
    ('platform_vps_id="vps_first"', expressions("vps_first")),
    ('platform_vps_id=~"vps_first|vps_second"', matched_expressions('platform_vps_id=~"vps_first|vps_second"')),
])
def test_host_memory_selects_used_once_per_host_and_prefers_primary_transport(match, queries):
    # Both single-host history and the fleet overview must ignore cache, slab,
    # buffers and duplicate series from another collector.
    query, unit = queries["memory_used_bytes"]
    assert unit == "bytes"
    primary, legacy = query.split(" or on (platform_vps_id) ")
    for expression, operator in [(primary, "="), (legacy, "!=")]:
        assert expression == (
            f'(max by (platform_vps_id) (system_memory_usage{{{match},'
            f'platform_collection_transport{operator}"icmp",state="used"}}))'
        )
