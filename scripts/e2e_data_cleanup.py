from e2e_data import api, call, check, purge_backups, save, state


def main():
    with api() as a:
        clusters = [
            c for c in call(a, "GET", "/data-clusters") if c["id"] in state["clusters"]
        ]
        assert all(c["phase"] == "archived" for c in clusters), [
            (c["id"], c["phase"]) for c in clusters
        ]
        assert all(
            call(a, "GET", "/data-clusters/" + c["id"] + "/nodes") == []
            for c in clusters
        )
        for c in clusters:
            if call(a, "GET", "/data-clusters/" + c["id"] + "/backup-policy"):
                purge_backups(a, c)
        connections = [
            co
            for co in call(a, "GET", "/data-connections")
            if co["clusterId"] in state["clusters"]
        ]
        resources = [
            r
            for r in call(a, "GET", "/data-resources")
            if r["clusterId"] in state["clusters"]
        ]
        resource_ids = {r["id"] for r in resources}
        refs = {co["credentialRef"] for co in connections}
        for c in clusters:
            for b in call(a, "GET", "/data-clusters/" + c["id"] + "/backups"):
                refs.add(b["keyRef"])
                assert not any(v == "verified" for v in b["copies"].values())
        for g in call(a, "GET", "/data-grants"):
            if g["resourceId"] in resource_ids and g.get("secretRef"):
                refs.add(g["secretRef"])
        for ref in refs:
            item = call(a, "GET", "/secrets/" + ref)
            if item["status"] != "archived":
                call(a, "DELETE", "/secrets/" + ref, revision=item["revision"])
        target = call(a, "GET", "/backup-targets/" + state["target"]["id"])
        if target["status"] != "archived":
            call(
                a,
                "DELETE",
                "/backup-targets/" + target["id"],
                revision=target["revision"],
            )
        project = call(a, "GET", "/projects/" + state["project"]["id"])
        call(a, "DELETE", "/projects/" + project["id"], revision=project["revision"])
        state["cleanup"] = {
            "clustersArchived": len(clusters),
            "nodesRemaining": 0,
            "secretsArchived": len(refs),
            "backupTargetArchived": True,
            "projectDeleted": True,
        }
        save()
        check("catalog, backup copies, secrets, target and project cleanup")


if __name__ == "__main__":
    main()
