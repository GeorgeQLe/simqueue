import contextlib
import json
import os
import uuid

import pytest

from simqueue.backend import Attention
from simqueue.core import CoordinatorBusy, Queue


class Backend:
    def __init__(self):
        self.items = {}
        self.deleted = []
        self.fail_create = False
        self.fail_delete = False
        self.fail_inventory = False

    def operation_budget(self, seconds=None):
        return contextlib.nullcontext()

    def validate_created(self, uid, runtime):
        pass

    def validate(self, device_type, runtime):
        if (device_type, runtime) != ("phone", "ios"):
            raise ValueError("Unavailable runtime or device type")

    def inventory(self):
        return {"devices": self.devices()}

    def devices(self):
        if self.fail_inventory:
            raise Attention("Inventory unavailable")
        return dict(self.items)

    def create(self, name, device_type, runtime):
        uid = str(uuid.uuid4()).upper()
        self.items[uid] = {
            "udid": uid,
            "name": name,
            "runtime": runtime,
            "deviceTypeIdentifier": device_type,
            "state": "Shutdown",
        }
        if self.fail_create:
            raise Attention("Create timed out after side effect")
        return uid

    def data_exists(self, uid):
        return uid in self.items

    def boot(self, uid):
        self.items[uid]["state"] = "Booted"
        self.wait_ready(uid)

    def wait_ready(self, uid):
        pass

    def shutdown(self, uid):
        self.items[uid]["state"] = "Shutdown"

    def delete(self, uid):
        if self.fail_delete:
            raise Attention("Deletion blocked")
        self.deleted.append(uid)
        del self.items[uid]


class Processes:
    def __init__(self):
        self.dead = set()
        self.unknown = set()

    def fingerprint(self, pid):
        return None if pid in self.dead else f"start-{pid}"

    def alive(self, pid, stamp):
        if pid in self.unknown:
            raise Attention("Process identity unavailable")
        return pid not in self.dead and stamp == self.fingerprint(pid)


@pytest.fixture
def setup(tmp_path):
    b, p, now = Backend(), Processes(), [1000]
    q = Queue(tmp_path / "state", b, p, clock=lambda: now[0], max_devices=1)
    return q, b, p, now


def acquire(q, **kwargs):
    return q.acquire("agent", "test", "phone", "ios", **kwargs)


def test_lock_contention_is_retryable_with_the_same_lease(setup, monkeypatch):
    q, _, _, _ = setup
    first = acquire(q)
    token = acquire(q)["lease_token"]
    with q.locked(read_only=True), monkeypatch.context() as patch:
        ticks = iter([0, 9])
        patch.setattr("simqueue.core.time.monotonic", lambda: next(ticks))
        with pytest.raises(CoordinatorBusy):
            q.poll(token, renew=True)
    q.release(first["lease_token"])
    assert q.poll(token, renew=True)["state"] == "granted"


def test_poll_lock_timeout_after_create_requires_attention(setup, monkeypatch):
    q, backend, processes, _ = setup
    with q.locked():
        _, token = q.new_request("agent", "test", 900, "phone", "ios")
    peer = Queue(q.root, backend, processes, clock=q.clock, max_devices=1)

    with contextlib.ExitStack() as locks, monkeypatch.context() as patch:

        def block_finalization(uid, runtime):
            assert uid in backend.items
            locks.enter_context(peer.locked(read_only=True))
            ticks = iter([0, 9])
            patch.setattr("simqueue.core.time.monotonic", lambda: next(ticks))

        patch.setattr(backend, "validate_created", block_finalization)
        with pytest.raises(Attention, match="Coordinator busy") as error:
            q.poll(token, renew=True)
        assert not isinstance(error.value, CoordinatorBusy)

    assert len(backend.items) == 1
    with q.locked(read_only=True):
        request = q.request(token)
        assert request["state"] == "creating"
        assert q.state["devices"][request["device_id"]]["operation"]["kind"] == "create"


def test_fifo_shared_last_holder_and_boot(setup):
    q, b, _, _ = setup
    first = acquire(q, share=True)
    joined = q.join(first["share_token"], "other", "test")
    second, third = acquire(q), acquire(q)
    assert (second["queue_position"], third["queue_position"]) == (1, 2)
    q.boot(first["lease_token"])
    assert b.items[first["uuid"]]["state"] == "Booted"
    q.release(first["lease_token"])
    assert first["uuid"] in b.items
    q.release(joined["lease_token"])
    assert first["uuid"] in b.deleted
    assert q.poll(second["lease_token"])["state"] == "granted"
    assert q.poll(third["lease_token"])["state"] == "queued"
    q.release(second["lease_token"])
    q.release(third["lease_token"])
    assert not b.items


def test_history_queue_positions_match_individual_status(setup):
    q, _, _, _ = setup
    granted = acquire(q)["request_id"]
    first = acquire(q)
    second = acquire(q)["request_id"]

    requests = {r["request_id"]: r for r in q.status()["requests"]}
    assert {rid: r["queue_position"] for rid, r in requests.items()} == {
        granted: None,
        first["request_id"]: 1,
        second: 2,
    }
    assert all(r == q.request_status(rid) for rid, r in requests.items())

    q.release(first["lease_token"])
    requests = {r["request_id"]: r for r in q.status()["requests"]}
    assert requests[first["request_id"]]["queue_position"] is None
    assert requests[second]["queue_position"] == 1


def test_compact_queue_positions_with_mixed_states_and_truncation(setup):
    q, b, _, _ = setup
    q.capacity = 2
    released = acquire(q)
    q.release(released["lease_token"])
    granted = acquire(q)

    def uncertain(*args):
        raise Attention("No known outcome")

    b.create = uncertain
    creating = acquire(q)
    queued = [acquire(q) for _ in range(22)]

    status = q.status(compact=True)
    assert status["active_count"] == 24
    assert status["queued_count"] == 22
    rows = status["requests"]
    assert [row["request_id"] for row in rows] == [
        r["request_id"] for r in [granted, creating, *queued[:18]]
    ]
    assert [row["state"] for row in rows] == ["granted", "creating"] + ["queued"] * 18
    assert [row.get("queue_position") for row in rows] == [None, None, *range(1, 19)]
    assert q.request_status(queued[-1]["request_id"])["queue_position"] == 22
    assert q.request_status(released["request_id"])["state"] == "released"

    q.release(queued[0]["lease_token"])
    status = q.status(compact=True)
    assert status["queued_count"] == 21
    assert status["requests"][2]["request_id"] == queued[1]["request_id"]
    assert status["requests"][2]["queue_position"] == 1


def test_capabilities_redacted_cancel_idempotent(setup):
    q, b, _, _ = setup
    a = acquire(q, share=True)
    queued = acquire(q)
    q.release(queued["lease_token"])
    q.release(queued["lease_token"])
    status = json.dumps(q.status())
    assert a["lease_token"] not in status and a["share_token"] not in status
    with pytest.raises(ValueError):
        q.release("wrong")
    assert len(b.items) == 1
    q.release(a["lease_token"])
    with pytest.raises(ValueError):
        q.join(a["share_token"], "late", "test")


def test_expiry_live_unknown_dead_owners(setup):
    q, b, p, now = setup
    a = acquire(q, ttl=60)
    now[0] += 61
    assert q.poll(a["lease_token"])["state"] == "stale-held"
    p.unknown.add(os.getpid())
    assert q.poll(a["lease_token"])["state"] == "stale-held"
    assert b.items
    p.unknown.clear()
    p.dead.add(os.getpid())
    assert q.poll(a["lease_token"])["state"] == "expired"
    assert not b.items


def test_registered_process_holds_after_release(setup):
    q, b, p, _ = setup
    a = acquire(q)
    q.track_process(a["lease_token"], 1234)
    result = q.release(a["lease_token"])
    assert result["attention"] and b.items
    p.dead.add(1234)
    q.status(sweep=True)
    assert not b.items


def test_uncertain_create_reconciles_without_duplicate(setup):
    q, b, _, _ = setup
    b.fail_create = True
    a = acquire(q)
    assert a["state"] == "creating" and len(b.items) == 1
    b.fail_create = False
    assert q.poll(a["lease_token"])["state"] == "granted"
    assert len(b.items) == 1
    q.release(a["lease_token"])
    assert not b.items


def test_unresolved_intent_reserves_capacity(setup):
    q, b, _, _ = setup

    def uncertain(*args):
        raise Attention("No known outcome")

    b.create = uncertain
    a = acquire(q)
    other = acquire(q)
    assert a["state"] == "creating" and other["state"] == "queued"
    assert q.release(a["lease_token"])["attention"]
    assert q.poll(other["lease_token"])["state"] == "queued"


def test_delete_failure_retry_and_identity_protection(setup):
    q, b, _, _ = setup
    a = acquire(q)
    b.items[a["uuid"]]["name"] = "regular working device"
    result = q.release(a["lease_token"])
    assert "identity changed" in result["attention"] and not b.deleted
    b.items[a["uuid"]]["name"] = q.status()["devices"][0]["name"]
    b.fail_delete = True
    assert q.poll(a["lease_token"])["attention"]
    b.fail_delete = False
    assert q.poll(a["lease_token"])["device_state"] == "deleted"


def test_inventory_failure_returns_capability_and_heartbeat(setup):
    q, b, _, now = setup
    b.fail_inventory = True
    a = acquire(q)
    assert a["lease_token"] and a["attention"]
    b.fail_inventory = False
    now[0] += 30
    result = q.poll(a["lease_token"], renew=True)
    assert result["expires"] == now[0] + 900 and result["state"] == "granted"


def test_cross_instance_and_corrupt_state(setup):
    q, b, p, now = setup
    a = acquire(q)
    other = Queue(q.root, b, p, clock=lambda: now[0], max_devices=1)
    assert other.poll(a["lease_token"])["uuid"] == a["uuid"]
    path = q.root / "state.json"
    state = json.loads(path.read_text())
    state["devices"][next(iter(state["devices"]))]["name"] = "ordinary device"
    path.write_text(json.dumps(state))
    with pytest.raises(Attention):
        other.release(a["lease_token"])
    assert not b.deleted


def test_expired_creating_request_cleanup(setup):
    q, b, p, now = setup
    b.fail_create = True
    a = acquire(q, ttl=60)
    now[0] += 61
    p.dead.add(os.getpid())
    assert q.poll(a["lease_token"])["state"] == "expired"
    assert not b.items


def test_symlink_and_capacity_mismatch(setup, tmp_path):
    q, b, p, _ = setup
    a = acquire(q)
    with pytest.raises(Attention):
        Queue(q.root, b, p, max_devices=2).status(sweep=True)
    link = tmp_path / "link"
    link.symlink_to(q.root)
    with pytest.raises(Attention):
        Queue(link, b, p).status(sweep=True)
    assert len(b.items) == 1
    q.release(a["lease_token"])


def test_default_capacity_waits_for_legacy_lease_cleanup(tmp_path):
    backend, processes = Backend(), Processes()
    old = Queue(tmp_path / "state", backend, processes, max_devices=2)
    lease = acquire(old)
    path = old.root / "state.json"
    state = json.loads(path.read_text())
    state["version"] = 1
    path.write_text(json.dumps(state))
    new = Queue(old.root, backend, processes, max_devices=1, migrate_default_capacity=True)
    assert new.status()["capacity"] == 2
    assert new.status(sweep=True)["capacity"] == 2
    assert json.loads(path.read_text())["version"] == 1
    with pytest.raises(Attention, match="Previous simqueue clients"):
        acquire(new)
    assert old.release(lease["lease_token"])["device_state"] == "deleted"
    assert new.status(sweep=True)["capacity"] == 1
    assert json.loads(path.read_text())["version"] == 2


def test_create_uuid_known_but_inventory_uncertain(setup):
    q, b, _, _ = setup
    original = b.create

    def create(*args):
        uid = original(*args)
        b.fail_inventory = True
        return uid

    b.create = create
    a = acquire(q)
    assert a["state"] == "creating"
    b.fail_inventory = False
    assert q.poll(a["lease_token"])["state"] == "granted"
    assert len(b.items) == 1 and not b.deleted
    q.release(a["lease_token"])


def test_registered_process_unknown_and_pid_reuse(setup):
    q, b, p, _ = setup
    a = acquire(q)
    q.track_process(a["lease_token"], 1234)
    p.unknown.add(1234)
    assert q.release(a["lease_token"])["attention"]
    assert b.items
    p.unknown.clear()
    p.fingerprint = lambda pid: "new-start"
    q.status(sweep=True)
    assert not b.items


def test_prune_retains_active_and_unresolved_records(setup):
    q, _b, _, now = setup
    a = acquire(q)
    q.release(a["lease_token"])
    now[0] += 10 * 86400
    assert not q.status()["requests"]
    assert not q.status()["devices"]


def test_prune_retains_shared_history_until_all_holders_are_past_cutoff(setup):
    q, b, _, now = setup
    first = acquire(q, share=True, ttl=900)
    joined = q.join(first["share_token"], "other", "test", ttl=1800)
    q.release(first["lease_token"])
    q.release(joined["lease_token"])
    assert b.deleted == [first["uuid"]]

    journal = q.root / "state.json"
    saved = journal.read_bytes()
    now[0] = joined["expires"] + 7 * 86400
    retained = q.status()
    assert {request["request_id"] for request in retained["requests"]} == {
        first["request_id"],
        joined["request_id"],
    }
    assert len(retained["devices"]) == 1

    now[0] += 1
    pruned = q.status()
    assert not pruned["requests"] and not pruned["devices"]
    assert journal.read_bytes() == saved
    assert b.deleted == [first["uuid"]]


def test_shutdown_not_confirmed_never_deletes_booted_device(setup):
    q, b, _, _ = setup
    a = acquire(q)
    q.boot(a["lease_token"])
    b.shutdown = lambda uid: None
    result = q.release(a["lease_token"])
    assert "not shut down" in result["attention"]
    assert a["uuid"] in b.items and not b.deleted


def test_missing_device_with_remaining_data_blocks_capacity(setup):
    q, b, _, _ = setup
    a = acquire(q)
    del b.items[a["uuid"]]
    b.data_exists = lambda uid: True
    result = q.release(a["lease_token"])
    assert "directory remains" in result["attention"]
    assert acquire(q)["state"] == "queued"


def test_sweeper_skips_protected_ready_devices(setup):
    q, b, _, _ = setup
    held = acquire(q)
    b.fail_inventory = True
    result = q.status(sweep=True)
    assert result["attention"] is None
    assert result["requests"][0]["state"] == "granted"
    b.fail_inventory = False
    assert q.release(held["lease_token"])["device_state"] == "deleted"
