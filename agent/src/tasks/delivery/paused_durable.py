"""Finite private intent proofs and disk headroom for stopped delivery transfer."""

import hashlib
import json
import os
import shutil


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_file(path):
    with path.open("rb") as stream:
        os.fsync(stream.fileno())


def headroom(path, required):
    if (
        type(required) is not int
        or required <= 0
        or shutil.disk_usage(path).free < required
    ):
        raise ValueError("Paused transfer lacks measured disk headroom")


def footprint(deployment, info):
    runtime = deployment.runtime
    row = json.loads(
        runtime.run(["docker", "inspect", "--size", info["Id"]], timeout=15)
    )[0]
    image = json.loads(
        runtime.run(["docker", "image", "inspect", info["Image"]], timeout=15)
    )[0]
    if (row["Id"], row["Image"], image["Id"]) != (
        info["Id"],
        info["Image"],
        info["Image"],
    ):
        raise ValueError("Paused footprint identity changed")
    sizes = [
        row.get("SizeRw"),
        row.get("SizeRootFs"),
        image.get("Size", image.get("VirtualSize")),
    ]
    if any(type(n) is not int or n < 0 for n in sizes):
        raise ValueError("Paused footprint unavailable")
    bound = max(sizes[1], sizes[2] + sizes[0]) + 4 * 1024**2
    return {
        "writableBytes": sizes[0],
        "rootfsBytes": sizes[1],
        "imageBytes": sizes[2],
        "archiveBound": bound,
        "peakDiskBytes": bound * 4,
    }


def verify_created(info, create, image):
    if not info or info["Image"] != image or info["State"].get("Running") is not False:
        raise ValueError("Paused imported runtime proof differs")
    config, host = info["Config"], info["HostConfig"]
    if any(config.get(k) != v for k, v in create.items() if k != "HostConfig"):
        raise ValueError("Paused imported configuration differs")
    if any(host.get(k) != v for k, v in create["HostConfig"].items()):
        raise ValueError("Paused imported host configuration differs")


def docker_headroom(runtime, required):
    from pathlib import Path

    directory = json.loads(
        runtime.run(
            ["docker", "info", "--format", "{{json .DockerRootDir}}"], timeout=15
        )
    )
    if (
        not isinstance(directory, str)
        or not Path(directory).is_absolute()
        or not Path(directory).is_dir()
    ):
        raise ValueError("Docker storage headroom unavailable")
    headroom(directory, required)
