import json

import pytest

from platform_vps_worker.observability_bundle import render_bundle


@pytest.mark.parametrize("profile", ["primary", "recovery"])
@pytest.mark.parametrize("grafana_url", [None, "https://grafana.example"])
def test_grafana_disables_news_and_feedback_links(profile, grafana_url):
    bundle = render_bundle(
        "10.77.0.5", 19002, "fixture", 30002, "00" * 32,
        resource_profile=profile, grafana_url=grafana_url,
    )
    environment = json.loads(bundle["compose.json"])["services"]["grafana"]["environment"]
    assert environment["GF_NEWS_NEWS_FEED_ENABLED"] == "false"
    assert environment["GF_ANALYTICS_FEEDBACK_LINKS_ENABLED"] == "false"
