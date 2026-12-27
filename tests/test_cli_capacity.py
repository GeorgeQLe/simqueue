import json
import sys

import pytest

from simqueue import cli


@pytest.mark.parametrize(
    ("isolated", "extra", "capacity", "migrate"),
    [(False, [], 1, True), (True, [], 2, False), (True, ["--max-devices", "3"], 3, False)],
)
def test_cli_queue_capacity(tmp_path, monkeypatch, capsys, isolated, extra, capacity, migrate):
    state = tmp_path / "managed"
    monkeypatch.setattr(cli, "DEFAULT_STATE", state)
    args = ["--state-dir", str(tmp_path / "isolated")] if isolated else []
    monkeypatch.setattr(sys, "argv", ["simqueue", *args, *extra, "status"])
    monkeypatch.setattr(cli, "backend_for", lambda root: object())
    monkeypatch.setattr(cli, "XCTestRuns", lambda queue: None)

    class StubQueue:
        def __init__(self, root, backend, *, max_devices, migrate_default_capacity):
            self.capacity = max_devices
            self.migrate = migrate_default_capacity

        def status(self, **kwargs):
            return {"capacity": self.capacity, "migrate": self.migrate}

    monkeypatch.setattr(cli, "Queue", StubQueue)
    cli.main()
    assert json.loads(capsys.readouterr().out) == {"capacity": capacity, "migrate": migrate}
