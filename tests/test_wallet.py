from __future__ import annotations

import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from wallet.app import create_app


@pytest.fixture()
def client(tmp_path):
    db = tmp_path / "wallet.db"
    app = create_app(db)
    with TestClient(app) as c:
        yield c


def add_utxo(c: TestClient, txid_byte: str, vout: int, amount: int,
             address: str = "bcrt1qwallet") -> dict:
    r = c.post("/api/utxos", json={
        "txid": txid_byte * 32, "vout": vout, "amount_sats": amount,
        "address": address,
    })
    assert r.status_code == 201, r.text
    return r.json()


def withdraw(c: TestClient, inputs: list[int], to_amount: int, fee: int,
             change_address: str | None = "bcrt1qchange",
             to_address: str = "bcrt1qrecipient", fold_dust: bool = False):
    body = {
        "to_address": to_address,
        "to_amount_sats": to_amount,
        "fee_sats": fee,
        "input_utxo_ids": inputs,
        "fold_dust": fold_dust,
    }
    if change_address is not None:
        body["change_address"] = change_address
    return c.post("/api/withdrawals", json=body)


def bump(c: TestClient, wid: str, fee: int, floor: int = 0,
         topup: int | None = None, **extra):
    body = {"fee_sats": fee, "fee_floor_sats": floor, **extra}
    if topup is not None:
        body["topup_utxo_id"] = topup
    return c.post(f"/api/withdrawals/{wid}/bump", json=body)


# ---------------------------------------------------------------------------
# UTXO + validation
# ---------------------------------------------------------------------------
def test_utxo_registration_and_duplicate(client):
    u = add_utxo(client, "aa", 0, 10_000)
    assert u["status"] == "available" and u["amount_sats"] == 10_000
    dup = client.post("/api/utxos", json={
        "txid": "aa" * 32, "vout": 0, "amount_sats": 1, "address": "x"})
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "utxo_exists"


@pytest.mark.parametrize("amount", [0, -1])
def test_non_positive_amounts_rejected(client, amount):
    r = client.post("/api/utxos", json={
        "txid": "aa" * 32, "vout": 0, "amount_sats": amount, "address": "x"})
    assert r.status_code == 422


def test_fractional_sats_rejected(client):
    r = client.post("/api/utxos", json={
        "txid": "aa" * 32, "vout": 0, "amount_sats": 1.5, "address": "x"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"


class TestChangeRules:
    def test_change_zero_allowed_without_address(self, client):
        add_utxo(client, "aa", 0, 10_000)
        r = withdraw(client, [1], 9_000, 1_000, change_address=None)
        assert r.status_code == 201
        assert r.json()["change_sats"] == 0
        assert r.json()["change_address"] is None

    def test_change_three_sats_allowed(self, client):
        add_utxo(client, "aa", 0, 10_000)
        r = withdraw(client, [1], 6_997, 3_000)
        assert r.status_code == 201
        assert r.json()["change_sats"] == 3

    @pytest.mark.parametrize("dust", [1, 2])
    def test_dust_rejected_without_fold(self, client, dust):
        add_utxo(client, "aa", 0, 10_000)
        r = withdraw(client, [1], 10_000 - 1_000 - dust, 1_000)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "dust_change"

    @pytest.mark.parametrize("dust", [1, 2])
    def test_dust_folded_into_fee(self, client, dust):
        add_utxo(client, "aa", 0, 10_000)
        r = withdraw(client, [1], 10_000 - 1_000 - dust, 1_000, fold_dust=True)
        assert r.status_code == 201
        body = r.json()
        assert body["change_sats"] == 0
        assert body["merged_dust_sats"] == dust
        assert body["fee_sats"] == 1_000 + dust

    def test_insufficient_inputs(self, client):
        add_utxo(client, "aa", 0, 1_000)
        r = withdraw(client, [1], 900, 200)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "insufficient_inputs"

    def test_change_address_required(self, client):
        add_utxo(client, "aa", 0, 10_000)
        r = withdraw(client, [1], 5_000, 1_000, change_address=None)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "change_address_required"

    def test_ledger_unchanged_on_failure(self, client):
        add_utxo(client, "aa", 0, 1_000)
        before = client.get("/api/ledger").json()
        withdraw(client, [1], 900, 200)  # insufficient
        after = client.get("/api/ledger").json()
        assert [e["seq"] for e in before] == [e["seq"] for e in after]
        assert client.get("/api/utxos/1").json()["status"] == "available"


# ---------------------------------------------------------------------------
# bump rules
# ---------------------------------------------------------------------------
class TestBumpRules:
    def setup_chain(self, client):
        add_utxo(client, "aa", 0, 10_000)
        add_utxo(client, "bb", 1, 5_000)
        v1 = withdraw(client, [1], 7_000, 1_000).json()
        return v1

    def test_bump_keeps_recipient_and_inputs_and_raises_fee(self, client):
        v1 = self.setup_chain(client)
        r = bump(client, v1["id"], 2_000)
        assert r.status_code == 200, r.text
        v2 = r.json()
        assert v2["version"] == 2
        assert v2["to_address"] == v1["to_address"]
        assert v2["to_amount_sats"] == v1["to_amount_sats"]
        assert [i["utxo_id"] for i in v2["inputs"]] == [1]
        assert v2["fee_sats"] == 2_000
        assert v2["change_sats"] == 10_000 - 7_000 - 2_000
        assert v2["prev_withdrawal_id"] == v1["id"]
        assert client.get(f"/api/withdrawals/{v1['id']}").json()["status"] == "superseded"

    def test_fee_must_exceed_previous(self, client):
        v1 = self.setup_chain(client)
        r = bump(client, v1["id"], 1_000)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "fee_not_above_previous"

    def test_fee_must_reach_floor(self, client):
        v1 = self.setup_chain(client)
        r = bump(client, v1["id"], 1_500, floor=2_000)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "fee_below_floor"

    def test_recipient_is_locked(self, client):
        v1 = self.setup_chain(client)
        r = bump(client, v1["id"], 2_000, to_address="bcrt1qattacker")
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "recipient_locked"
        r = bump(client, v1["id"], 2_000, to_amount_sats=1_000)
        assert r.status_code == 400

    def test_topup_adds_exactly_one_available_utxo(self, client):
        v1 = self.setup_chain(client)
        v2 = bump(client, v1["id"], 2_500, floor=2_000, topup=2).json()
        assert v2["total_input_sats"] == 15_000
        assert [i["role"] for i in v2["inputs"]] == ["topup", "base"]
        assert v2["change_sats"] == 15_000 - 7_000 - 2_500
        assert client.get("/api/utxos/2").json()["status"] == "reserved"

    def test_topup_cannot_repeat_base_input(self, client):
        v1 = self.setup_chain(client)
        r = bump(client, v1["id"], 2_000, topup=1)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "topup_already_used"

    def test_topup_cannot_steal_reserved_utxo(self, client):
        add_utxo(client, "aa", 0, 10_000)
        add_utxo(client, "bb", 1, 5_000)
        add_utxo(client, "cc", 2, 5_000)
        v1 = withdraw(client, [1], 7_000, 1_000).json()
        other = withdraw(client, [2], 3_000, 1_000).json()
        r = bump(client, v1["id"], 2_000, topup=2)
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "utxo_unavailable"
        assert other["change_sats"] == 1_000  # untouched

    def test_only_latest_version_can_be_bumped(self, client):
        v1 = self.setup_chain(client)
        v2 = bump(client, v1["id"], 2_000).json()
        r = bump(client, v1["id"], 3_000)
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "version_superseded"
        r = bump(client, v2["id"], 3_000)
        assert r.status_code == 200
        assert r.json()["version"] == 3

    def test_bump_dust_can_be_folded(self, client):
        add_utxo(client, "aa", 0, 10_000)
        # v1: 10 000 - 8 000 - 1 000 = 2 000 change.
        v1 = withdraw(client, [1], 8_000, 1_000).json()
        # v2 fee 1 999 -> raw change is 1 sat, folded into the fee.
        r = bump(client, v1["id"], 1_999, fold_dust=True)
        assert r.status_code == 200, r.text
        v2 = r.json()
        assert v2["change_sats"] == 0
        assert v2["merged_dust_sats"] == 1
        assert v2["fee_sats"] == 2_000
        assert v2["change_address"] is None

    def test_bump_dust_rejected_without_fold(self, client):
        add_utxo(client, "aa", 0, 10_000)
        v1 = withdraw(client, [1], 8_000, 1_000).json()
        r = bump(client, v1["id"], 1_999)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "dust_change"

    def test_bump_rejected_when_root_confirmed(self, client):
        v1 = self.setup_chain(client)
        client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "dd" * 32})
        r = bump(client, v1["id"], 2_000)
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "root_already_confirmed"

    def test_failed_bump_changes_nothing(self, client):
        v1 = self.setup_chain(client)
        before = client.get(f"/api/roots/{v1['root_id']}").json()
        r = bump(client, v1["id"], 2_000, topup=2, to_address="evil")
        assert r.status_code == 400
        after = client.get(f"/api/roots/{v1['root_id']}").json()
        assert len(after["versions"]) == len(before["versions"]) == 1
        assert after["reserved_utxo_ids"] == [1]
        assert client.get("/api/utxos/2").json()["status"] == "available"


# ---------------------------------------------------------------------------
# confirmation semantics
# ---------------------------------------------------------------------------
class TestConfirmation:
    def setup_v1_v2(self, client):
        add_utxo(client, "aa", 0, 10_000)
        add_utxo(client, "bb", 1, 5_000)
        v1 = withdraw(client, [1], 7_000, 1_000).json()
        v2 = bump(client, v1["id"], 2_500, floor=2_000, topup=2).json()
        return v1, v2

    def test_both_versions_reserve_inputs_before_confirm(self, client):
        v1, _ = self.setup_v1_v2(client)
        assert client.get("/api/utxos/1").json()["status"] == "reserved"
        assert client.get("/api/utxos/2").json()["status"] == "reserved"
        root = client.get(f"/api/roots/{v1['root_id']}").json()
        assert root["reserved_utxo_ids"] == [1, 2]

    def test_old_version_confirms_first(self, client):
        v1, v2 = self.setup_v1_v2(client)
        r = client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "cc" * 32})
        assert r.status_code == 200, r.text
        res = r.json()
        # Only v1's input is spent.
        assert res["confirmation"]["spent_utxo_ids"] == [1]
        assert res["confirmation"]["released_utxo_ids"] == [2]
        assert res["confirmation"]["change_utxo"]["amount_sats"] == 2_000
        assert res["confirmation"]["change_utxo"]["address"] == "bcrt1qchange"
        # v2 is no longer settleable.
        assert client.get(f"/api/withdrawals/{v2['id']}").json()["status"] == "superseded"
        late = client.post(f"/api/withdrawals/{v2['id']}/confirm", json={"txid": "dd" * 32})
        assert late.status_code == 409
        assert late.json()["error"]["code"] == "root_already_confirmed"
        # No spend/change was recorded for v2.
        assert client.get("/api/utxos/1").json()["status"] == "spent"
        assert client.get("/api/utxos/2").json()["status"] == "available"

    def test_old_version_first_then_reuse_released_coin(self, client):
        """The requested self-check: confirm old version, release the top-up,
        then spend that freed coin in a fresh withdrawal."""
        v1, _ = self.setup_v1_v2(client)
        client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "cc" * 32})
        freed = client.get("/api/utxos/2").json()
        assert freed["status"] == "available" and freed["reserved_by_root_id"] is None

        # The change output created by v1 is also available.
        change = client.get("/api/utxos", params={"status": "available"}).json()
        change_ids = [u["id"] for u in change]
        assert 2 in change_ids and 3 in change_ids

        r = withdraw(client, [2], 4_000, 900)
        assert r.status_code == 201, r.text
        w = r.json()
        assert w["change_sats"] == 100
        # Freed coin is now reserved by the new root, not the old one.
        u2 = client.get("/api/utxos/2").json()
        assert u2["status"] == "reserved"
        assert u2["reserved_by_root_id"] == w["root_id"]

        ok = client.post(f"/api/withdrawals/{w['id']}/confirm", json={"txid": "ee" * 32})
        assert ok.status_code == 200
        assert client.get("/api/utxos/2").json()["status"] == "spent"

    def test_new_version_confirms_first(self, client):
        v1, v2 = self.setup_v1_v2(client)
        r = client.post(f"/api/withdrawals/{v2['id']}/confirm", json={"txid": "cc" * 32})
        assert r.status_code == 200, r.text
        res = r.json()
        assert res["confirmation"]["spent_utxo_ids"] == [1, 2]
        assert res["confirmation"]["released_utxo_ids"] == []
        assert res["confirmation"]["change_utxo"]["amount_sats"] == 5_500
        # v1 cannot settle afterwards.
        late = client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "dd" * 32})
        assert late.status_code == 409

    def test_same_version_replay_is_identical(self, client):
        v1, _ = self.setup_v1_v2(client)
        first = client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "cc" * 32})
        second = client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "cc" * 32})
        assert second.status_code == 200
        assert second.json() == first.json()
        # Replay does not create a second change UTXO.
        utxos = client.get("/api/utxos").json()
        assert len([u for u in utxos if u["origin"] == "change"]) == 1

    def test_replay_with_different_txid_rejected(self, client):
        v1, _ = self.setup_v1_v2(client)
        client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "cc" * 32})
        r = client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "dd" * 32})
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "confirmation_txid_mismatch"

    def test_confirm_txid_collision_rejected_and_rolled_back(self, client):
        v1, _ = self.setup_v1_v2(client)
        client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "cc" * 32})
        add_utxo(client, "ff", 0, 9_000)
        w = withdraw(client, [4], 5_000, 1_000).json()
        r = client.post(f"/api/withdrawals/{w['id']}/confirm", json={"txid": "cc" * 32})
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "txid_already_used"
        assert client.get(f"/api/withdrawals/{w['id']}").json()["status"] == "pending"
        assert client.get("/api/utxos/4").json()["status"] == "reserved"

    def test_confirm_unknown_withdrawal(self, client):
        r = client.post("/api/withdrawals/nope/confirm", json={"txid": "cc" * 32})
        assert r.status_code == 404

    def test_zero_change_confirmation_has_no_change_utxo(self, client):
        add_utxo(client, "aa", 0, 10_000)
        w = withdraw(client, [1], 9_000, 1_000, change_address=None).json()
        r = client.post(f"/api/withdrawals/{w['id']}/confirm", json={"txid": "cc" * 32})
        assert r.status_code == 200
        assert r.json()["confirmation"]["change_utxo"] is None


# ---------------------------------------------------------------------------
# ordering, concurrency, durability
# ---------------------------------------------------------------------------
def test_operations_are_serialised_in_arrival_order(client):
    add_utxo(client, "aa", 0, 10_000)
    v1 = withdraw(client, [1], 7_000, 1_000).json()
    results: list[tuple[str, int]] = []
    lock = threading.Lock()

    def bump_worker(fee: int) -> None:
        r = bump(client, v1["id"], fee)
        with lock:
            results.append((f"bump{fee}", r.status_code))

    def confirm_worker() -> None:
        r = client.post(f"/api/withdrawals/{v1['id']}/confirm",
                        json={"txid": "cc" * 32})
        with lock:
            results.append(("confirm", r.status_code))

    threads = [threading.Thread(target=confirm_worker)]
    threads += [threading.Thread(target=bump_worker, args=(f,))
                for f in (2_000, 3_000, 4_000)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    statuses = [code for _, code in results]
    # Exactly one confirmation can win; every bump either succeeds before it
    # (200) or is refused after it (409) -- never a 500 or partial state.
    assert statuses.count(200) >= 1
    assert all(code in (200, 409) for code in statuses)
    root = client.get(f"/api/roots/{v1['root_id']}").json()
    assert root["status"] == "confirmed"
    assert len([v for v in root["versions"] if v["status"] == "confirmed"]) == 1
    ledger_ops = [e["op"] for e in client.get("/api/ledger").json()]
    assert ledger_ops.count("withdrawal_confirmed") == 1


def test_timeout_like_failure_rolls_back_whole_operation(client, monkeypatch):
    """Simulate the DB failing midway through a bump and assert nothing stuck."""
    add_utxo(client, "aa", 0, 10_000)
    add_utxo(client, "bb", 1, 5_000)
    v1 = withdraw(client, [1], 7_000, 1_000).json()
    before_root = client.get(f"/api/roots/{v1['root_id']}").json()

    import wallet.service as service_mod

    original = service_mod.WalletService._ledger

    def explode(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(service_mod.WalletService, "_ledger", staticmethod(explode))
    with pytest.raises(sqlite3.OperationalError):
        bump(client, v1["id"], 2_000, topup=2)
    monkeypatch.setattr(service_mod.WalletService, "_ledger",
                        staticmethod(original))

    after_root = client.get(f"/api/roots/{v1['root_id']}").json()
    assert after_root["versions"] == before_root["versions"]
    assert after_root["reserved_utxo_ids"] == [1]
    assert client.get("/api/utxos/2").json()["status"] == "available"


def test_state_survives_restart(tmp_path):
    db = tmp_path / "wallet.db"
    app1 = create_app(db)
    with TestClient(app1) as c1:
        c1.post("/api/utxos", json={"txid": "aa" * 32, "vout": 0,
                                    "amount_sats": 10_000, "address": "w"})
        v1 = c1.post("/api/withdrawals", json={
            "to_address": "r", "to_amount_sats": 7_000, "fee_sats": 1_000,
            "input_utxo_ids": [1], "change_address": "ch"}).json()
        v2 = c1.post(f"/api/withdrawals/{v1['id']}/bump",
                     json={"fee_sats": 2_000}).json()

    app2 = create_app(db)
    with TestClient(app2) as c2:
        root = c2.get(f"/api/roots/{v1['root_id']}").json()
        assert [v["version"] for v in root["versions"]] == [1, 2]
        assert root["reserved_utxo_ids"] == [1]
        # A pending version can still be bumped after restart.
        v3 = c2.post(f"/api/withdrawals/{v2['id']}/bump",
                     json={"fee_sats": 3_000})
        assert v3.status_code == 200
        assert v3.json()["version"] == 3
        # And confirmation still works.
        r = c2.post(f"/api/withdrawals/{v3.json()['id']}/confirm",
                    json={"txid": "cc" * 32})
        assert r.status_code == 200
        assert r.json()["confirmation"]["spent_utxo_ids"] == [1]
        assert c2.get("/api/utxos/1").json()["status"] == "spent"


def test_openapi_and_docs_available(client):
    assert client.get("/openapi.json").status_code == 200
    docs = client.get("/docs")
    assert docs.status_code == 200
    spec = client.get("/openapi.json").json()
    assert "/api/withdrawals/{withdrawal_id}/bump" in spec["paths"]
    # Examples are embedded for Swagger "Try it out".
    schema = spec["components"]["schemas"]["WithdrawalCreate"]
    assert "examples" in schema


# ---------------------------------------------------------------------------
# delta storage: per-bump writes scale with new coins only
# ---------------------------------------------------------------------------
def _table_count(client, table: str) -> int:
    return client.app.state.store._conn.execute(
        f"SELECT COUNT(*) FROM {table}").fetchone()[0]


class TestDeltaInputStorage:
    def _chain_with_topups(self, client):
        add_utxo(client, "aa", 0, 10_000)
        add_utxo(client, "bb", 1, 5_000)
        add_utxo(client, "cc", 2, 7_000)
        v1 = withdraw(client, [1], 7_000, 1_000).json()
        v2 = bump(client, v1["id"], 2_500, floor=2_000, topup=2).json()
        v3 = bump(client, v2["id"], 3_000, floor=2_800, topup=3,
                  change_address="bcrt1qchange").json()
        return v1, v2, v3

    def test_stored_rows_tracker_only_introduced_inputs(self, client):
        v1, v2, v3 = self._chain_with_topups(client)
        # One row per introduction: v1 base coin, v2 top-up, v3 top-up.
        assert _table_count(client, "withdrawal_inputs") == 3
        stored = client.app.state.store._conn.execute(
            "SELECT withdrawal_id, utxo_id, role FROM withdrawal_inputs "
            "ORDER BY withdrawal_id, utxo_id").fetchall()
        by_version = {row["withdrawal_id"]: (row["utxo_id"], row["role"])
                      for row in stored}
        assert by_version[v1["id"]] == (1, "base")
        assert by_version[v2["id"]] == (2, "topup")
        assert by_version[v3["id"]] == (3, "topup")

    def test_no_topup_bump_adds_zero_input_and_reservation_rows(self, client):
        add_utxo(client, "aa", 0, 10_000)
        v1 = withdraw(client, [1], 7_000, 1_000).json()
        inputs_before = _table_count(client, "withdrawal_inputs")
        reservations_before = _table_count(client, "withdrawal_reservations")
        wid = v1["id"]
        for k in range(1, 8):
            r = bump(client, wid, 1_000 + k * 100)
            assert r.status_code == 200, r.text
            wid = r.json()["id"]
        assert _table_count(client, "withdrawal_inputs") == inputs_before
        assert _table_count(client, "withdrawal_reservations") == reservations_before
        # One withdrawal row + one ledger row per bump is the fixed overhead.
        assert _table_count(client, "withdrawals") == 8
        assert _table_count(client, "ledger") == 9

    def test_topup_is_topup_in_introducing_version_and_base_after(self, client):
        _, v2, v3 = self._chain_with_topups(client)
        # Effective view: coin 2 topped up at v2, inherited as base at v3.
        roles_v2 = {i["utxo_id"]: i["role"] for i in v2["inputs"]}
        assert roles_v2 == {1: "base", 2: "topup"}
        v3_fresh = client.get(f"/api/withdrawals/{v3['id']}").json()
        roles_v3 = {i["utxo_id"]: i["role"] for i in v3_fresh["inputs"]}
        assert roles_v3 == {1: "base", 2: "base", 3: "topup"}
        # Output ordering preserved: top-up first, then base by utxo id.
        assert [(i["utxo_id"], i["role"]) for i in v3_fresh["inputs"]] == [
            (3, "topup"), (1, "base"), (2, "base")]
        assert v3_fresh["total_input_sats"] == 22_000

    def test_every_version_resolves_full_input_set_directly(self, client):
        v1, v2, v3 = self._chain_with_topups(client)
        assert [i["utxo_id"] for i in
                client.get(f"/api/withdrawals/{v1['id']}").json()["inputs"]] == [1]
        assert sorted(i["utxo_id"] for i in
                      client.get(f"/api/withdrawals/{v2['id']}").json()["inputs"]) == [1, 2]
        assert sorted(i["utxo_id"] for i in
                      client.get(f"/api/withdrawals/{v3['id']}").json()["inputs"]) == [1, 2, 3]

    def test_bump_ledger_entries_do_not_repeat_inherited_ids(self, client):
        v1, _, _ = self._chain_with_topups(client)
        entries = client.get("/api/ledger").json()
        bumped = [e for e in entries if e["op"] == "withdrawal_bumped"]
        # Bump journal entries stay compact: no inherited base ids, same shape.
        for e in bumped:
            assert e["detail"]["base_input_utxo_ids"] == []
        assert [e["detail"]["topup_utxo_id"] for e in bumped] == [2, 3]
        # The v1 creation entry still carries every original input id.
        created = next(e for e in entries if e["op"] == "withdrawal_created")
        assert created["detail"]["input_utxo_ids"] == [1]
        assert created["root_id"] == v1["root_id"]
        # after_seq paging keeps the original format and order.
        page = client.get("/api/ledger", params={"after_seq": 4}).json()
        assert [e["seq"] for e in page] == [5, 6]
        assert all(set(e) == {"seq", "op", "root_id", "withdrawal_id",
                              "detail", "created_at"} for e in page)

    def test_failed_bump_writes_no_version_reservation_or_journal(self, client):
        add_utxo(client, "aa", 0, 10_000)
        add_utxo(client, "bb", 1, 5_000)
        v1 = withdraw(client, [1], 7_000, 1_000).json()
        counts = {t: _table_count(client, t) for t in
                  ("withdrawals", "withdrawal_inputs",
                   "withdrawal_reservations", "ledger")}
        r = bump(client, v1["id"], 2_000, topup=2, to_address="evil")
        assert r.status_code == 400
        for table, n in counts.items():
            assert _table_count(client, table) == n
        assert client.get("/api/utxos/2").json()["status"] == "available"


# ---------------------------------------------------------------------------
# legacy (full-copy) volume migration
# ---------------------------------------------------------------------------
LEGACY_SCHEMA = """
CREATE TABLE utxos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    txid TEXT NOT NULL, vout INTEGER NOT NULL, amount_sats INTEGER NOT NULL,
    address TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (txid, vout));
CREATE TABLE withdrawals (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE, root_id TEXT NOT NULL, version INTEGER NOT NULL,
    to_address TEXT NOT NULL, to_amount_sats INTEGER NOT NULL,
    fee_sats INTEGER NOT NULL, change_sats INTEGER NOT NULL,
    change_address TEXT, prev_withdrawal_id TEXT,
    fee_floor_sats INTEGER NOT NULL DEFAULT 0,
    merged_dust_sats INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK (status IN ('pending','confirmed','superseded')),
    confirm_txid TEXT, confirmed_at TEXT,
    released_utxo_ids TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (root_id, version), CHECK (change_sats = 0 OR change_sats >= 3));
CREATE UNIQUE INDEX idx_withdrawals_confirm_txid
    ON withdrawals (confirm_txid) WHERE confirm_txid IS NOT NULL;
CREATE TABLE withdrawal_inputs (
    withdrawal_id TEXT NOT NULL REFERENCES withdrawals(id),
    utxo_id INTEGER NOT NULL REFERENCES utxos(id),
    role TEXT NOT NULL CHECK (role IN ('base','topup')),
    amount_sats INTEGER NOT NULL,
    PRIMARY KEY (withdrawal_id, utxo_id));
CREATE INDEX idx_withdrawal_inputs_utxo ON withdrawal_inputs (utxo_id);
CREATE TABLE withdrawal_reservations (
    utxo_id INTEGER PRIMARY KEY REFERENCES utxos(id), root_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
CREATE INDEX idx_reservations_root ON withdrawal_reservations (root_id);
CREATE TABLE spends (
    utxo_id INTEGER PRIMARY KEY REFERENCES utxos(id),
    withdrawal_id TEXT NOT NULL REFERENCES withdrawals(id),
    spent_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
CREATE TABLE change_outputs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    withdrawal_id TEXT NOT NULL REFERENCES withdrawals(id),
    change_index INTEGER NOT NULL, address TEXT NOT NULL,
    amount_sats INTEGER NOT NULL, utxo_id INTEGER NOT NULL REFERENCES utxos(id),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (withdrawal_id));
CREATE TABLE ledger (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, op TEXT NOT NULL, root_id TEXT,
    withdrawal_id TEXT, detail TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
"""


def _build_legacy_db(path, n_versions=3):
    """Reproduce the pre-delta layout: every version copies every input."""
    import uuid

    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    now = "2026-12-01T00:00:00.000Z"
    ids = []
    for k in range(n_versions):
        cur = conn.execute(
            "INSERT INTO utxos (txid, vout, amount_sats, address, created_at) "
            "VALUES (?, 0, 10000, 'bcrt1qwallet', ?)",
            (f"{k:02x}" * 32, now))
        ids.append(cur.lastrowid)
    root = uuid.uuid4().hex
    prev = None
    wids = []
    for ver in range(1, n_versions + 1):
        wid = uuid.uuid4().hex
        fee = 1_000 + ver * 100
        total = 10_000 * ver
        change = total - 7_000 - fee
        conn.execute(
            "INSERT INTO withdrawals (id, root_id, version, to_address,"
            " to_amount_sats, fee_sats, change_sats, change_address,"
            " prev_withdrawal_id, fee_floor_sats, merged_dust_sats, status,"
            " created_at) VALUES (?,?,?, 'bcrt1qrecipient', 7000, ?,?,"
            " 'bcrt1qchange', ?, 0, 0, 'pending', ?)",
            (wid, root, ver, fee, change, prev, now))
        for idx, utxo_id in enumerate(ids[:ver]):
            role = "topup" if idx == ver - 1 and ver > 1 else "base"
            conn.execute(
                "INSERT INTO withdrawal_inputs (withdrawal_id, utxo_id, role,"
                " amount_sats) VALUES (?,?,?,10000)", (wid, utxo_id, role))
            conn.execute(
                "INSERT OR IGNORE INTO withdrawal_reservations (utxo_id, root_id,"
                " created_at) VALUES (?,?,?)", (utxo_id, root, now))
        conn.execute(
            "INSERT INTO ledger (op, root_id, withdrawal_id, detail, created_at) "
            "VALUES (?,?,?,?,?)",
            ("withdrawal_created" if ver == 1 else "withdrawal_bumped",
             root, wid, "{}", now))
        if prev is not None:
            conn.execute(
                "UPDATE withdrawals SET status='superseded' WHERE id=?", (prev,))
        wids.append(wid)
        prev = wid
    conn.commit()
    conn.close()
    return root, wids, ids


class TestLegacyVolumeMigration:
    def test_full_copy_volume_opens_and_normalises(self, tmp_path):
        db = tmp_path / "legacy.db"
        root, wids, ids = _build_legacy_db(str(db))
        with TestClient(create_app(db)) as c:
            store = c.app.state.store
            assert store._conn.execute(
                "PRAGMA user_version").fetchone()[0] == 1
            # 1 + 2 + 3 full copies collapse to one row per introduced coin.
            assert _table_count(c, "withdrawal_inputs") == 3
            root_resp = c.get(f"/api/roots/{root}").json()
            assert root_resp["reserved_utxo_ids"] == ids
            latest = c.get(f"/api/withdrawals/{wids[-1]}").json()
            assert sorted(i["utxo_id"] for i in latest["inputs"]) == ids
            assert [i["role"] for i in latest["inputs"]
                    if i["utxo_id"] == ids[-1]] == ["topup"]
            assert all(i["role"] == "base" for i in latest["inputs"]
                       if i["utxo_id"] != ids[-1])

    def test_migrated_volume_old_version_confirm_release_replay(self, tmp_path):
        db = tmp_path / "legacy.db"
        _root, wids, ids = _build_legacy_db(str(db))
        with TestClient(create_app(db)) as c:
            # Confirm the oldest version on the migrated volume.
            r = c.post(f"/api/withdrawals/{wids[0]}/confirm",
                       json={"txid": "dd" * 32})
            assert r.status_code == 200, r.text
            res = r.json()
            assert res["confirmation"]["spent_utxo_ids"] == [ids[0]]
            assert res["confirmation"]["released_utxo_ids"] == ids[1:]
            replay = c.post(f"/api/withdrawals/{wids[0]}/confirm",
                            json={"txid": "dd" * 32})
            assert replay.json() == res
            # Released coins remain historically attributable and are reusable.
            freed = c.get(f"/api/utxos/{ids[1]}").json()
            assert freed["status"] == "available"
            hist = c.get(f"/api/withdrawals/{wids[-1]}").json()
            assert len(hist["inputs"]) == 3
            reuse = withdraw(c, [ids[1]], 8_000, 1_000)
            assert reuse.status_code == 201, reuse.text

    def test_migration_is_idempotent_across_restarts(self, tmp_path):
        db = tmp_path / "legacy.db"
        _build_legacy_db(str(db))
        with TestClient(create_app(db)) as c:
            assert _table_count(c, "withdrawal_inputs") == 3
        with TestClient(create_app(db)) as c:
            assert c.app.state.store._conn.execute(
                "PRAGMA user_version").fetchone()[0] == 1
            assert _table_count(c, "withdrawal_inputs") == 3
            ledger = c.get("/api/ledger").json()
            assert [e["op"] for e in ledger] == [
                "withdrawal_created", "withdrawal_bumped", "withdrawal_bumped"]
            assert [e["seq"] for e in ledger] == [1, 2, 3]

