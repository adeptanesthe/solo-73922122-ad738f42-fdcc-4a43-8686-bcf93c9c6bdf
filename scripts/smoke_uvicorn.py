"""Process-level smoke test against a real uvicorn HTTP server.

Each server run creates its own uvicorn ``Server`` with a fresh event loop in a
background thread, so the test can stop it and start a second one against the
same SQLite file. This exercises the real HTTP stack and the restart path.

Checks:
  1. create UTXOs -> withdrawal v1 -> fee bump v2 (top-up) with both inputs reserved
  2. restart the server; pending state is intact
  3. confirm the OLD version first -> only its input is spent, its change recorded,
     the top-up is released, and v2 becomes un-settleable
  4. reuse the released coin in a new withdrawal and spend it
  5. ledger order
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import uvicorn

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Server:
    def __init__(self, db: str, port: int) -> None:
        from wallet.app import create_app

        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        config = uvicorn.Config(
            create_app(db), host="127.0.0.1", port=port, log_level="warning",
            lifespan="on",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def __enter__(self) -> Server:
        self._thread.start()
        deadline = time.time() + 20
        while time.time() < deadline:
            if self._thread.is_alive() and self._server.started:
                return self
            if not self._thread.is_alive():
                break
            time.sleep(0.05)
        raise RuntimeError("uvicorn server did not start")

    def __exit__(self, *exc) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)


def call(base: str, method: str, path: str, body: dict | None = None,
         expect: int = 200) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read() or b"{}")
            status = resp.status
    except urllib.error.HTTPError as exc:
        payload = json.loads(exc.read() or b"{}")
        status = exc.code
    if status != expect:
        raise AssertionError(
            f"{method} {path}: expected {expect}, got {status}: {payload}")
    return payload


def main() -> None:
    tmp = tempfile.mkdtemp(prefix="wallet-smoke-")
    db = os.path.join(tmp, "wallet.db")
    port = free_port()

    with Server(db, port) as srv:
        base = srv.base
        u1 = call(base, "POST", "/api/utxos", {
            "txid": "aa" * 32, "vout": 0, "amount_sats": 10_000,
            "address": "bcrt1qwallet"}, expect=201)
        u2 = call(base, "POST", "/api/utxos", {
            "txid": "bb" * 32, "vout": 1, "amount_sats": 5_000,
            "address": "bcrt1qwallet"}, expect=201)
        v1 = call(base, "POST", "/api/withdrawals", {
            "to_address": "bcrt1qrecipient", "to_amount_sats": 7_000,
            "fee_sats": 1_000, "input_utxo_ids": [u1["id"]],
            "change_address": "bcrt1qchange"}, expect=201)
        v2 = call(base, "POST", f"/api/withdrawals/{v1['id']}/bump", {
            "fee_sats": 2_500, "fee_floor_sats": 2_000,
            "topup_utxo_id": u2["id"], "change_address": "bcrt1qchange"})
        assert v2["version"] == 2 and v2["fee_sats"] == 2_500
        assert v2["change_sats"] == 5_500
        assert call(base, "GET", f"/api/utxos/{u2['id']}")["status"] == "reserved"
        print("live: v1 pending, v2 pending, both inputs reserved")

    # ---- restart against the same DB file ----------------------------------
    with Server(db, free_port()) as srv:
        base = srv.base
        root = call(base, "GET", f"/api/roots/{v1['root_id']}")
        assert [v["version"] for v in root["versions"]] == [1, 2]
        assert root["reserved_utxo_ids"] == [u1["id"], u2["id"]]
        print("live: state survived restart")

        first = call(base, "POST", f"/api/withdrawals/{v1['id']}/confirm",
                     {"txid": "cc" * 32})
        assert first["confirmation"]["spent_utxo_ids"] == [u1["id"]]
        assert first["confirmation"]["released_utxo_ids"] == [u2["id"]]
        assert first["confirmation"]["change_utxo"]["amount_sats"] == 2_000
        replay = call(base, "POST", f"/api/withdrawals/{v1['id']}/confirm",
                      {"txid": "cc" * 32})
        assert replay == first
        assert call(base, "GET", f"/api/utxos/{u2['id']}")["status"] == "available"
        late = call(base, "POST", f"/api/withdrawals/{v2['id']}/confirm",
                    {"txid": "dd" * 32}, expect=409)
        assert late["error"]["code"] == "root_already_confirmed"
        print("live: v1 confirmed first, v2 superseded, top-up released")

        w = call(base, "POST", "/api/withdrawals", {
            "to_address": "bcrt1qrecipient2", "to_amount_sats": 4_000,
            "fee_sats": 900, "input_utxo_ids": [u2["id"]],
            "change_address": "bcrt1qchange"}, expect=201)
        assert w["change_sats"] == 100
        done = call(base, "POST", f"/api/withdrawals/{w['id']}/confirm",
                    {"txid": "ee" * 32})
        assert done["confirmation"]["spent_utxo_ids"] == [u2["id"]]
        assert call(base, "GET", f"/api/utxos/{u2['id']}")["status"] == "spent"
        print("live: released coin reused in a new withdrawal and spent")

        ops = [e["op"] for e in call(base, "GET", "/api/ledger")]
        assert ops == ["utxo_created", "utxo_created", "withdrawal_created",
                       "withdrawal_bumped", "withdrawal_confirmed",
                       "withdrawal_created", "withdrawal_confirmed"], ops
        print("live: ledger order is", ops)

        docs = urllib.request.urlopen(base + "/docs", timeout=5)
        assert docs.status == 200
        spec = json.loads(urllib.request.urlopen(base + "/openapi.json",
                                                 timeout=5).read())
        assert "examples" in spec["components"]["schemas"]["WithdrawalCreate"]
        print("live: /docs and embedded examples served")

    print("SMOKE OK")


if __name__ == "__main__":
    main()
