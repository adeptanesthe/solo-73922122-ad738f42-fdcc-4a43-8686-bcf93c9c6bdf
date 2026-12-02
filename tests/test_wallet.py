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
