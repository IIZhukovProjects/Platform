"""Journalled stopped-container replacement; canonical name swaps after catalog CAS."""

import json
from copy import copy

from ..validation import safe
from .paused import perform, stopped


def reconfigure(deployment, action, payload):
    runtime, root = deployment.runtime, deployment.root
    snapshot = safe(payload["snapshotId"])
    marker = root / (snapshot + ".reconfigure.json")
    expected = {key: payload[key] for key in ("expectedContainerId", "expectedImageId")}
    intent = {
        "old": expected,
        "environmentRebase": payload["environmentRebase"],
        "snapshotId": snapshot,
        "archiveBound": payload["archiveBound"],
    }
    if marker.is_file():
        saved = json.loads(marker.read_text())
        if any(saved.get(key) != value for key, value in intent.items()):
            raise ValueError("Paused reconfiguration intent differs")
    else:
        stopped(deployment, expected)
        saved = intent
        runtime.write(marker, json.dumps(saved))
    temporary = copy(deployment)
    temporary.name = "platform-paused-" + snapshot[-48:]
    if action == "delivery-paused-reconfigure":
        if "archive" not in saved:
            saved["archive"] = perform(
                deployment,
                "delivery-paused-export",
                {
                    **expected,
                    "snapshotId": snapshot,
                    "archiveBound": payload["archiveBound"],
                },
            )
            runtime.write(marker, json.dumps(saved))
        archive = saved["archive"]
        result = perform(
            temporary,
            "delivery-paused-import",
            {
                "snapshotId": snapshot,
                "sha256": archive["sha256"],
                "rootfsImageId": archive["rootfsImageId"],
                "environmentRebase": payload["environmentRebase"],
                "archiveBound": payload["archiveBound"],
            },
        )
        saved["new"] = result
        runtime.write(marker, json.dumps(saved))
        return result
    if action != "delivery-paused-reconfigure-finish" or "new" not in saved:
        raise ValueError("Paused reconfiguration is not prepared")
    new = saved["new"]
    if new["containerId"] != payload["newContainerId"]:
        raise ValueError("Adopted reconfiguration proof differs")
    proof = {
        "expectedContainerId": new["containerId"],
        "expectedImageId": new["imageId"],
    }
    canonical = deployment.inspect()
    if canonical and canonical["Id"] == new["containerId"]:
        stopped(deployment, proof)
        return {"finished": True}
    stopped(temporary, proof)
    if canonical:
        stopped(deployment, expected)
        runtime.run(["docker", "rm", expected["expectedContainerId"]], timeout=35)
    runtime.run(["docker", "rename", new["containerId"], deployment.name], timeout=35)
    stopped(deployment, proof)
    saved["finished"] = True
    runtime.write(marker, json.dumps(saved))
    return {"finished": True}
