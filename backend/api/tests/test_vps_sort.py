from sqlalchemy import insert
from .agent_support import api, store, hosts


def test_name_pagination_is_stable_and_separate_from_id_cursor(api, store):
    base = store.host("vps_one")
    with store.engine.begin() as conn:
        for index, name in enumerate(("Zoo", "beta", "Alpha", "BETA"), 2):
            conn.execute(insert(hosts).values(**{
                **base, "id": f"vps_{index}", "name": name, "mesh_ip": f"10.77.0.{index}"
            }))
    path = "/api/v1/vps"
    page = api.get(path, params={"sort": "name", "limit": 2}).json()
    assert [r["id"] for r in page["data"]] == ["vps_4", "vps_3"]
    cursor = page["page"]["nextCursor"]
    assert cursor and cursor != "vps_3"
    for extra in ({}, {"sort": "name", "q": "beta"}, {"sort": "name", "cursor": "vps_3"}):
        assert api.get(path, params={"cursor": cursor, **extra}).status_code == 422
    # Deleting/renaming the previous last row must not invalidate the tuple boundary.
    store.save_host("vps_3", name="aaa")
    tail = api.get(path, params={"sort": "name", "cursor": cursor}).json()
    assert [r["id"] for r in tail["data"]] == ["vps_5", "vps_one", "vps_2"]
    assert tail["page"]["nextCursor"] is None
    assert api.get(path, params={"limit": 1}).json()["page"]["nextCursor"] == "vps_2"
    assert api.get(path, params={"sort": "unknown"}).status_code == 422
