"""Use fixture output only. No host inspection or network calls."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.src.modules.inventory import Inventory, data_port_blocks


def listener(address):
    return f"LISTEN  0  4096  {address}  0.0.0.0:*\n".encode()


def test_only_data_blocks_no_addresses_or_process_names():
    data = b"".join(
        listener(v)
        for v in (
            "10.77.0.1:28000",
            "127.0.0.1:28031",
            "*:28032",
            "[::]:28095",
            "0.0.0.0:27999",
            "[::]:58015",
            "0.0.0.0:58016",
        )
    )
    assert data_port_blocks(data) == [28000, 28032, 28064, 57984]
    assert data_port_blocks(b"") == []


@pytest.mark.parametrize(
    "data", [b"unknown", b"LISTEN 1 1 missing *", listener("*:0"), listener("*:65536")]
)
def test_malformed_listener_never_implies_free(data):
    with pytest.raises(ValueError):
        data_port_blocks(data)


@pytest.mark.parametrize(
    "data,code,expected",
    [
        (listener("10.77.0.1:28000"), 0, [28000]),
        (b"bad", 0, None),
        (b"", 1, None),
        (b"x" * 524289, 0, None),
    ],
)
def test_snapshot_is_local_and_bounded(data, code, expected):
    proc = SimpleNamespace(
        pid=123, returncode=code, stdout=AsyncMock(), wait=AsyncMock(return_value=code)
    )
    proc.stdout.read.side_effect = [data[:5], data[5:], b""]
    runner = SimpleNamespace(
        spawn=AsyncMock(return_value=proc),
        environment={"PATH": "/fixture"},
        kill_group=Mock(),
    )
    inventory = Inventory(None, None, runner, None)
    assert asyncio.run(inventory.occupied_blocks()) == expected
    assert runner.spawn.call_args.args == ("ss", "-H", "-ltn")


def test_oversized_sample_kills_and_drains_only_own_reader():
    proc = SimpleNamespace(
        pid=888, returncode=None, stdout=AsyncMock(), communicate=AsyncMock()
    )
    proc.stdout.read.return_value = b"x" * 16384
    runner = SimpleNamespace(
        spawn=AsyncMock(return_value=proc),
        environment={"PATH": "/fixture"},
        kill_group=Mock(),
    )
    inventory = Inventory(None, None, runner, None)
    assert asyncio.run(inventory.occupied_blocks()) is None
    runner.kill_group.assert_called_once_with(888)
    proc.communicate.assert_awaited_once()
