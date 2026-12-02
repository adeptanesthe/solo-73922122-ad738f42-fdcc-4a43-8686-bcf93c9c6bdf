from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from .db import Store
from .schemas import (
    ChangeUtxoOut,
    ConfirmationOut,
    ConfirmRequest,
    ConfirmResult,
    RootOut,
    UtxoCreate,
    UtxoOut,
    WithdrawalBump,
    WithdrawalCreate,
    WithdrawalInputOut,
    WithdrawalOut,
)

DUST_THRESHOLD = 3  # change must be 0 or >= 3 sats

# Recursive walk of a root's version chain from one version id down to v1.
# Joining ``withdrawal_inputs`` against it yields the version's effective
# input set straight from the delta rows -- no application-level re-query per
# version.  Used by reads, bumps and confirmations.
_VERSION_CHAIN_SQL = """
WITH RECURSIVE chain(root_id, version, id) AS (
    SELECT root_id, version, id
      FROM withdrawals
     WHERE id = ?
    UNION ALL
    SELECT w.root_id, w.version, w.id
      FROM withdrawals w
      JOIN chain c ON w.root_id = c.root_id
                  AND w.version = c.version - 1
)
"""


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class WalletService:
    def __init__(self, store: Store) -> None:
        self.store = store

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _utxo_out(row: sqlite3.Row, *, reserved_root: str | None = None,
                  spent: str | None = None) -> UtxoOut:
        if spent is not None:
            status = "spent"
        elif reserved_root is not None:
            status = "reserved"
        else:
            status = "available"
        return UtxoOut(
            id=row["id"],
            txid=row["txid"],
            vout=row["vout"],
            amount_sats=row["amount_sats"],
            address=row["address"],
            status=status,
            reserved_by_root_id=reserved_root,
            spent_by_withdrawal_id=spent,
            origin="synthetic",
            change_from_withdrawal_id=None,
            created_at=row["created_at"],
        )

    @staticmethod
    def _change_utxo(conn: sqlite3.Connection, withdrawal_id: str) -> sqlite3.Row | None:
        return conn.execute(
            """
            SELECT co.utxo_id, co.address, co.amount_sats, u.txid, u.vout
              FROM change_outputs co
              JOIN utxos u ON u.id = co.utxo_id
             WHERE co.withdrawal_id = ?
            """,
            (withdrawal_id,),
        ).fetchone()

    @staticmethod
    def _version_inputs(conn: sqlite3.Connection, withdrawal_id: str
                        ) -> list[sqlite3.Row]:
        """Return the *effective* input set of a version in output order.

        ``withdrawal_inputs`` holds one row per input introduction (v1 inputs
        and per-bump top-ups); this single recursive CTE walks the version
        chain once and returns every coin the version can spend, so reads and
        confirmations never re-query version by version.  A coin is ``topup``
        only in the version that actually introduced it; every inherited coin
        -- including a top-up made by an earlier version -- is presented as
        ``base``.  Ordering matches the legacy full-copy layout: top-ups first,
        then ``base`` coins by ascending ``utxo_id`` (SQLite sorts the text
        roles so ``'topup'`` precedes ``'base'``).
        """
        return conn.execute(
            _VERSION_CHAIN_SQL
            + """
            SELECT wi.utxo_id, wi.amount_sats, u.txid, u.vout,
                   CASE WHEN wi.withdrawal_id = ? THEN wi.role
                        ELSE 'base' END AS role
              FROM chain c
              JOIN withdrawal_inputs wi ON wi.withdrawal_id = c.id
              JOIN utxos u ON u.id = wi.utxo_id
             ORDER BY role DESC, wi.utxo_id
            """,
            (withdrawal_id, withdrawal_id),
        ).fetchall()

    @staticmethod
    def _version_input_ids(conn: sqlite3.Connection, withdrawal_id: str
                           ) -> list[int]:
        """Effective input ids of a version, ascending (spend/release order)."""
        rows = conn.execute(
            _VERSION_CHAIN_SQL
            + """
            SELECT wi.utxo_id
              FROM chain c
              JOIN withdrawal_inputs wi ON wi.withdrawal_id = c.id
             ORDER BY wi.utxo_id
            """,
            (withdrawal_id,),
        ).fetchall()
        return [int(r["utxo_id"]) for r in rows]

    def _withdrawal_out(self, conn: sqlite3.Connection, row: sqlite3.Row) -> WithdrawalOut:
        inputs = self._version_inputs(conn, row["id"])
        nxt = conn.execute(
            "SELECT id, status FROM withdrawals WHERE root_id = ? AND version > ? "
            "ORDER BY version LIMIT 1",
            (row["root_id"], row["version"]),
        ).fetchone()
        superseded_by = (
            nxt["id"] if row["status"] == "superseded" and nxt is not None else None
        )
        change = self._change_utxo(conn, row["id"])
        return WithdrawalOut(
            id=row["id"],
            root_id=row["root_id"],
            version=row["version"],
            status=row["status"],
            to_address=row["to_address"],
            to_amount_sats=row["to_amount_sats"],
            fee_sats=row["fee_sats"],
            fee_floor_sats=row["fee_floor_sats"],
            merged_dust_sats=row["merged_dust_sats"],
            change_sats=row["change_sats"],
            change_address=row["change_address"],
            prev_withdrawal_id=row["prev_withdrawal_id"],
            total_input_sats=sum(i["amount_sats"] for i in inputs),
            inputs=[
                WithdrawalInputOut(
                    utxo_id=i["utxo_id"],
                    txid=i["txid"],
                    vout=i["vout"],
                    amount_sats=i["amount_sats"],
                    role=i["role"],
                )
                for i in inputs
            ],
            confirm_txid=row["confirm_txid"],
            confirmed_at=row["confirmed_at"],
            superseded_by_id=superseded_by,
            change_utxo_id=change["utxo_id"] if change else None,
            created_at=row["created_at"],
            seq=row["seq"],
        )

    @staticmethod
    def _ledger(conn: sqlite3.Connection, op: str, root_id: str | None,
                withdrawal_id: str | None, detail: dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO ledger (op, root_id, withdrawal_id, detail, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (op, root_id, withdrawal_id, _json(detail), _now()),
        )

    @staticmethod
    def _fetch_utxo(conn: sqlite3.Connection, utxo_id: int) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM utxos WHERE id = ?", (utxo_id,)).fetchone()
        if row is None:
            raise ApiError(404, "utxo_not_found", f"UTXO {utxo_id} does not exist")
        return row

    @staticmethod
    def _utxo_availability(conn: sqlite3.Connection, utxo_id: int
                           ) -> tuple[str | None, str | None]:
        spent = conn.execute(
            "SELECT withdrawal_id FROM spends WHERE utxo_id = ?", (utxo_id,)
        ).fetchone()
        if spent is not None:
            return None, spent["withdrawal_id"]
        reserved = conn.execute(
            "SELECT root_id FROM withdrawal_reservations WHERE utxo_id = ?", (utxo_id,)
        ).fetchone()
        if reserved is not None:
            return reserved["root_id"], None
        return None, None

    @staticmethod
    def _unique_inputs(ids: Iterable[int]) -> list[int]:
        ordered: list[int] = []
        for utxo_id in ids:
            if utxo_id in ordered:
                raise ApiError(400, "duplicate_input",
                               f"UTXO {utxo_id} is listed more than once")
            ordered.append(utxo_id)
        return ordered

    @staticmethod
    def _settle_change(total_in: int, to_amount: int, fee: int,
                       fold_dust: bool) -> tuple[int, int, int]:
        """Return (fee, change, merged_dust) after applying the dust rules."""
        change = total_in - to_amount - fee
        if change < 0:
            raise ApiError(
                400,
                "insufficient_inputs",
                f"inputs total {total_in} sats, but recipient amount plus fee "
                f"requires {to_amount + fee} sats",
            )
        merged = 0
        if 0 < change < DUST_THRESHOLD:
            if not fold_dust:
                raise ApiError(
                    400,
                    "dust_change",
                    f"change would be {change} sats; change must be 0 or at "
                    f"least {DUST_THRESHOLD} sats (set fold_dust=true to add it "
                    "to the fee)",
                )
            merged = change
            fee += change
            change = 0
        return fee, change, merged

    # ------------------------------------------------------------------
    # UTXOs
    # ------------------------------------------------------------------
    def create_utxo(self, body: UtxoCreate) -> UtxoOut:
        with self.store.tx() as conn:
            try:
                cur = conn.execute(
                    "INSERT INTO utxos (txid, vout, amount_sats, address, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (body.txid, body.vout, body.amount_sats, body.address, _now()),
                )
            except sqlite3.IntegrityError:
                raise ApiError(
                    409,
                    "utxo_exists",
                    f"UTXO {body.txid}:{body.vout} is already registered",
                ) from None
            utxo_id = int(cur.lastrowid)
            self._ledger(
                conn,
                "utxo_created",
                None,
                None,
                {
                    "utxo_id": utxo_id,
                    "txid": body.txid,
                    "vout": body.vout,
                    "amount_sats": body.amount_sats,
                    "address": body.address,
                },
            )
            row = self._fetch_utxo(conn, utxo_id)
            return self._utxo_out(row)

    def list_utxos(self, status: str | None = None) -> list[UtxoOut]:
        with self.store.locked() as conn:
            rows = conn.execute(
                """
                SELECT u.*,
                       s.withdrawal_id AS spent_by,
                       r.root_id       AS reserved_by,
                       co.withdrawal_id AS change_from
                  FROM utxos u
                  LEFT JOIN spends s ON s.utxo_id = u.id
                  LEFT JOIN withdrawal_reservations r ON r.utxo_id = u.id
                  LEFT JOIN change_outputs co ON co.utxo_id = u.id
                 ORDER BY u.id
                """
            ).fetchall()
            out: list[UtxoOut] = []
            for row in rows:
                item = self._utxo_out(
                    row, reserved_root=row["reserved_by"], spent=row["spent_by"]
                )
                if row["change_from"] is not None:
                    item.origin = "change"
                    item.change_from_withdrawal_id = row["change_from"]
                if status is None or item.status == status:
                    out.append(item)
            return out

    def get_utxo(self, utxo_id: int) -> UtxoOut:
        with self.store.locked() as conn:
            row = self._fetch_utxo(conn, utxo_id)
            reserved, spent = self._utxo_availability(conn, utxo_id)
            item = self._utxo_out(row, reserved_root=reserved, spent=spent)
            change = conn.execute(
                "SELECT withdrawal_id FROM change_outputs WHERE utxo_id = ?",
                (utxo_id,),
            ).fetchone()
            if change is not None:
                item.origin = "change"
                item.change_from_withdrawal_id = change["withdrawal_id"]
            return item

    # ------------------------------------------------------------------
    # withdrawals: create (version 1)
    # ------------------------------------------------------------------
    def create_withdrawal(self, body: WithdrawalCreate) -> WithdrawalOut:
        input_ids = self._unique_inputs(body.input_utxo_ids)
        with self.store.tx() as conn:
            total = 0
            rows = {}
            for utxo_id in input_ids:
                row = self._fetch_utxo(conn, utxo_id)
                reserved, spent = self._utxo_availability(conn, utxo_id)
                if spent is not None:
                    raise ApiError(
                        409, "utxo_spent",
                        f"UTXO {utxo_id} was already spent by withdrawal {spent}",
                    )
                if reserved is not None:
                    raise ApiError(
                        409, "utxo_reserved",
                        f"UTXO {utxo_id} is reserved by withdrawal root {reserved}",
                    )
                rows[utxo_id] = row
                total += int(row["amount_sats"])

            fee, change, merged = self._settle_change(
                total, body.to_amount_sats, body.fee_sats, body.fold_dust
            )
            if change > 0 and body.change_address is None:
                raise ApiError(
                    400,
                    "change_address_required",
                    f"change is {change} sats; change_address is required",
                )

            root_id = uuid.uuid4().hex
            withdrawal_id = uuid.uuid4().hex
            now = _now()
            conn.execute(
                """
                INSERT INTO withdrawals
                    (id, root_id, version, to_address, to_amount_sats, fee_sats,
                     change_sats, change_address, prev_withdrawal_id,
                     fee_floor_sats, merged_dust_sats, status, created_at)
                VALUES (?, ?, 1, ?, ?, ?, ?, ?, NULL, 0, ?, 'pending', ?)
                """,
                (
                    withdrawal_id, root_id, body.to_address, body.to_amount_sats,
                    fee, change, body.change_address if change > 0 else None,
                    merged, now,
                ),
            )
            for utxo_id in input_ids:
                conn.execute(
                    "INSERT INTO withdrawal_inputs "
                    "(withdrawal_id, utxo_id, role, amount_sats) VALUES (?, ?, 'base', ?)",
                    (withdrawal_id, utxo_id, rows[utxo_id]["amount_sats"]),
                )
                conn.execute(
                    "INSERT INTO withdrawal_reservations (utxo_id, root_id, created_at) "
                    "VALUES (?, ?, ?)",
                    (utxo_id, root_id, now),
                )
            self._ledger(
                conn, "withdrawal_created", root_id, withdrawal_id,
                {
                    "version": 1,
                    "to_address": body.to_address,
                    "to_amount_sats": body.to_amount_sats,
                    "fee_sats": fee,
                    "change_sats": change,
                    "merged_dust_sats": merged,
                    "input_utxo_ids": input_ids,
                    "total_input_sats": total,
                },
            )
            row = conn.execute(
                "SELECT * FROM withdrawals WHERE id = ?", (withdrawal_id,)
            ).fetchone()
            return self._withdrawal_out(conn, row)

    # ------------------------------------------------------------------
    # withdrawals: bump (version n+1)
    # ------------------------------------------------------------------
    def bump_withdrawal(self, withdrawal_id: str, body: WithdrawalBump) -> WithdrawalOut:
        with self.store.tx() as conn:
            prev = conn.execute(
                "SELECT * FROM withdrawals WHERE id = ?", (withdrawal_id,)
            ).fetchone()
            if prev is None:
                raise ApiError(404, "withdrawal_not_found",
                               f"withdrawal {withdrawal_id} does not exist")
            if prev["status"] == "confirmed":
                raise ApiError(409, "root_already_confirmed",
                               "the withdrawal root is already confirmed; a fee "
                               "bump is no longer possible")
            if prev["status"] == "superseded":
                raise ApiError(
                    409, "version_superseded",
                    f"withdrawal {withdrawal_id} (version {prev['version']}) has "
                    "already been superseded; bump the latest version instead",
                )
            latest = conn.execute(
                "SELECT * FROM withdrawals WHERE root_id = ? ORDER BY version DESC "
                "LIMIT 1",
                (prev["root_id"],),
            ).fetchone()
            if latest["id"] != prev["id"]:
                raise ApiError(
                    409, "not_latest_version",
                    f"withdrawal {withdrawal_id} is not the latest version of its "
                    f"root; bump {latest['id']} (version {latest['version']}) instead",
                )

            if body.to_address is not None and body.to_address != prev["to_address"]:
                raise ApiError(400, "recipient_locked",
                               "the recipient address is fixed across fee bumps")
            if (body.to_amount_sats is not None
                    and body.to_amount_sats != prev["to_amount_sats"]):
                raise ApiError(400, "recipient_locked",
                               "the recipient amount is fixed across fee bumps")
            if body.fee_sats <= prev["fee_sats"]:
                raise ApiError(
                    400, "fee_not_above_previous",
                    f"fee {body.fee_sats} sats must exceed the previous version's "
                    f"fee of {prev['fee_sats']} sats",
                )
            if body.fee_sats < body.fee_floor_sats:
                raise ApiError(
                    400, "fee_below_floor",
                    f"fee {body.fee_sats} sats is below this version's floor of "
                    f"{body.fee_floor_sats} sats",
                )

            # The effective input set is resolved through the version chain,
            # in one recursive query, instead of being copied row by row.
            base_rows = conn.execute(
                _VERSION_CHAIN_SQL
                + """
                SELECT wi.utxo_id, wi.amount_sats
                  FROM chain c
                  JOIN withdrawal_inputs wi ON wi.withdrawal_id = c.id
                 ORDER BY wi.utxo_id
                """,
                (prev["id"],),
            ).fetchall()
            base_ids = [int(r["utxo_id"]) for r in base_rows]
            total = sum(int(r["amount_sats"]) for r in base_rows)

            topup_id: int | None = None
            if body.topup_utxo_id is not None:
                topup_id = body.topup_utxo_id
                if topup_id in base_ids:
                    raise ApiError(
                        400, "topup_already_used",
                        f"UTXO {topup_id} is already an input of the previous "
                        "version and cannot be added as a top-up",
                    )
                topup = self._fetch_utxo(conn, topup_id)
                reserved, spent = self._utxo_availability(conn, topup_id)
                if spent is not None:
                    raise ApiError(409, "utxo_spent",
                                   f"UTXO {topup_id} was already spent")
                if reserved is not None:
                    raise ApiError(
                        409, "utxo_unavailable",
                        f"UTXO {topup_id} is reserved by withdrawal root {reserved}",
                    )
                total += int(topup["amount_sats"])

            fee, change, merged = self._settle_change(
                total, int(prev["to_amount_sats"]), body.fee_sats, body.fold_dust
            )
            change_address = body.change_address or prev["change_address"]
            if change > 0 and not change_address:
                raise ApiError(
                    400, "change_address_required",
                    f"change is {change} sats but this version has no "
                    "change_address; supply one in the bump request",
                )

            new_id = uuid.uuid4().hex
            now = _now()
            conn.execute(
                """
                INSERT INTO withdrawals
                    (id, root_id, version, to_address, to_amount_sats, fee_sats,
                     change_sats, change_address, prev_withdrawal_id,
                     fee_floor_sats, merged_dust_sats, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    new_id, prev["root_id"], int(prev["version"]) + 1,
                    prev["to_address"], prev["to_amount_sats"], fee, change,
                    change_address if change > 0 else None, prev["id"],
                    body.fee_floor_sats, merged, now,
                ),
            )
            # Delta write: the new version stores only the coin it introduces.
            # Inherited inputs stay in their introducing version's rows and are
            # reached via the version chain; their reservation already belongs
            # to this root, so nothing is rewritten for them.  A no-top-up bump
            # therefore adds zero input/reservation rows -- its whole footprint
            # is the fixed single-version overhead (withdrawal + ledger rows).
            if topup_id is not None:
                conn.execute(
                    "INSERT INTO withdrawal_inputs "
                    "(withdrawal_id, utxo_id, role, amount_sats) VALUES (?, ?, 'topup', ?)",
                    (new_id, topup_id, int(topup["amount_sats"])),
                )
                conn.execute(
                    "INSERT INTO withdrawal_reservations (utxo_id, root_id, created_at) "
                    "VALUES (?, ?, ?)",
                    (topup_id, prev["root_id"], now),
                )

            conn.execute(
                "UPDATE withdrawals SET status = 'superseded' WHERE id = ?",
                (prev["id"],),
            )
            self._ledger(
                conn, "withdrawal_bumped", prev["root_id"], new_id,
                {
                    "version": int(prev["version"]) + 1,
                    "prev_withdrawal_id": prev["id"],
                    "fee_sats": fee,
                    "requested_fee_sats": body.fee_sats,
                    "fee_floor_sats": body.fee_floor_sats,
                    "change_sats": change,
                    "merged_dust_sats": merged,
                    # Delta ledger: only inputs *introduced* by this version are
                    # recorded.  Bumps never introduce base coins (v1 does, in
                    # withdrawal_created), so this stays an empty list and the
                    # entry size is fixed however large the root's input set is.
                    "base_input_utxo_ids": [],
                    "topup_utxo_id": topup_id,
                    "total_input_sats": total,
                },
            )
            row = conn.execute(
                "SELECT * FROM withdrawals WHERE id = ?", (new_id,)
            ).fetchone()
            return self._withdrawal_out(conn, row)

    # ------------------------------------------------------------------
    # confirmation
    # ------------------------------------------------------------------
    def confirm_withdrawal(self, withdrawal_id: str, body: ConfirmRequest) -> ConfirmResult:
        with self.store.tx() as conn:
            w = conn.execute(
                "SELECT * FROM withdrawals WHERE id = ?", (withdrawal_id,)
            ).fetchone()
            if w is None:
                raise ApiError(404, "withdrawal_not_found",
                               f"withdrawal {withdrawal_id} does not exist")

            if w["status"] == "confirmed":
                # Same version re-reported: replay the stored result exactly.
                # A contradictory txid must not silently "succeed" as a replay.
                if body.txid != w["confirm_txid"]:
                    raise ApiError(
                        409,
                        "confirmation_txid_mismatch",
                        f"withdrawal {w['id']} was already confirmed in txid "
                        f"{w['confirm_txid']}; re-report that txid to replay the "
                        "original result",
                    )
                return self._replay_confirmation(conn, w)

            settled = conn.execute(
                "SELECT * FROM withdrawals WHERE root_id = ? AND status = 'confirmed'",
                (w["root_id"],),
            ).fetchone()
            if settled is not None:
                raise ApiError(
                    409,
                    "root_already_confirmed",
                    f"withdrawal root {w['root_id']} was already settled by "
                    f"version {settled['version']} ({settled['id']}); other "
                    "versions cannot be settled",
                )

            clash = conn.execute(
                "SELECT id, root_id FROM withdrawals WHERE confirm_txid = ?",
                (body.txid,),
            ).fetchone()
            if clash is not None:
                raise ApiError(
                    409,
                    "txid_already_used",
                    f"confirmation txid {body.txid} is already registered by "
                    f"withdrawal {clash['id']}",
                )
            used_in_utxos = conn.execute(
                "SELECT id FROM utxos WHERE txid = ? LIMIT 1", (body.txid,)
            ).fetchone()
            if used_in_utxos is not None:
                raise ApiError(
                    409,
                    "txid_conflicts_with_utxo",
                    f"txid {body.txid} already identifies an existing UTXO",
                )

            spent_ids = self._version_input_ids(conn, w["id"])
            for utxo_id in spent_ids:
                existing = conn.execute(
                    "SELECT withdrawal_id FROM spends WHERE utxo_id = ?", (utxo_id,)
                ).fetchone()
                if existing is not None:
                    raise ApiError(
                        409, "utxo_spent",
                        f"UTXO {utxo_id} was already spent by withdrawal "
                        f"{existing['withdrawal_id']}",
                    )

            reserved = conn.execute(
                "SELECT utxo_id FROM withdrawal_reservations WHERE root_id = ?",
                (w["root_id"],),
            ).fetchall()
            reserved_ids = [int(r["utxo_id"]) for r in reserved]
            released_ids = sorted(set(reserved_ids) - set(spent_ids))

            confirmed_at = _now()
            now = confirmed_at
            change_utxo: ChangeUtxoOut | None = None
            change_sats = int(w["change_sats"])
            if change_sats > 0:
                address = w["change_address"]
                assert address  # enforced at creation/bump time
                vout = self._next_vout(conn, body.txid)
                cur = conn.execute(
                    "INSERT INTO utxos (txid, vout, amount_sats, address, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (body.txid, vout, change_sats, address, now),
                )
                change_utxo_id = int(cur.lastrowid)
                conn.execute(
                    "INSERT INTO change_outputs "
                    "(withdrawal_id, change_index, address, amount_sats, utxo_id, "
                    "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (w["id"], vout, address, change_sats, change_utxo_id, now),
                )
                change_utxo = ChangeUtxoOut(
                    utxo_id=change_utxo_id, txid=body.txid, vout=vout,
                    amount_sats=change_sats, address=address,
                )

            for utxo_id in spent_ids:
                conn.execute(
                    "INSERT INTO spends (utxo_id, withdrawal_id, spent_at) "
                    "VALUES (?, ?, ?)",
                    (utxo_id, w["id"], now),
                )
            conn.execute(
                "DELETE FROM withdrawal_reservations WHERE root_id = ?",
                (w["root_id"],),
            )
            conn.execute(
                "UPDATE withdrawals SET status = 'confirmed', confirm_txid = ?, "
                "confirmed_at = ?, released_utxo_ids = ? WHERE id = ?",
                (body.txid, confirmed_at, _json(released_ids), w["id"]),
            )
            conn.execute(
                "UPDATE withdrawals SET status = 'superseded' "
                "WHERE root_id = ? AND id != ? AND status != 'confirmed'",
                (w["root_id"], w["id"]),
            )
            superseded_ids = [
                r["id"] for r in conn.execute(
                    "SELECT id FROM withdrawals WHERE root_id = ? AND id != ? "
                    "ORDER BY version",
                    (w["root_id"], w["id"]),
                ).fetchall()
            ]
            self._ledger(
                conn, "withdrawal_confirmed", w["root_id"], w["id"],
                {
                    "version": w["version"],
                    "confirm_txid": body.txid,
                    "spent_utxo_ids": spent_ids,
                    "released_utxo_ids": released_ids,
                    "change_sats": change_sats,
                    "change_utxo_id": change_utxo.utxo_id if change_utxo else None,
                    "superseded_withdrawal_ids": superseded_ids,
                },
            )
            fresh = conn.execute(
                "SELECT * FROM withdrawals WHERE id = ?", (w["id"],)
            ).fetchone()
            return ConfirmResult(
                withdrawal=self._withdrawal_out(conn, fresh),
                confirmation=ConfirmationOut(
                    txid=body.txid,
                    confirmed_at=confirmed_at,
                    spent_utxo_ids=spent_ids,
                    change_utxo=change_utxo,
                    released_utxo_ids=released_ids,
                    superseded_withdrawal_ids=superseded_ids,
                ),
            )

    def _replay_confirmation(self, conn: sqlite3.Connection,
                             w: sqlite3.Row) -> ConfirmResult:
        spent_ids = self._version_input_ids(conn, w["id"])
        change = self._change_utxo(conn, w["id"])
        released = json.loads(w["released_utxo_ids"] or "[]")
        superseded = [
            r["id"] for r in conn.execute(
                "SELECT id FROM withdrawals WHERE root_id = ? AND id != ? "
                "ORDER BY version",
                (w["root_id"], w["id"]),
            ).fetchall()
        ]
        return ConfirmResult(
            withdrawal=self._withdrawal_out(conn, w),
            confirmation=ConfirmationOut(
                txid=w["confirm_txid"],
                confirmed_at=w["confirmed_at"],
                spent_utxo_ids=spent_ids,
                change_utxo=(
                    ChangeUtxoOut(
                        utxo_id=change["utxo_id"], txid=change["txid"],
                        vout=change["vout"], amount_sats=change["amount_sats"],
                        address=change["address"],
                    ) if change else None
                ),
                released_utxo_ids=released,
                superseded_withdrawal_ids=superseded,
            ),
        )

    @staticmethod
    def _next_vout(conn: sqlite3.Connection, txid: str) -> int:
        """Pick a free output index for the change of a confirmation tx.

        The offline model does not know the real transaction's output layout,
        so the recipient is assumed to be an earlier output and change is
        assigned the next unused index.  This keeps ``(txid, vout)`` unique
        even if synthetic outputs share the txid.
        """
        vout = 1
        while conn.execute(
            "SELECT 1 FROM utxos WHERE txid = ? AND vout = ?", (txid, vout)
        ).fetchone():
            vout += 1
        return vout

    # ------------------------------------------------------------------
    # reads
    # ------------------------------------------------------------------
    def get_withdrawal(self, withdrawal_id: str) -> WithdrawalOut:
        with self.store.locked() as conn:
            row = conn.execute(
                "SELECT * FROM withdrawals WHERE id = ?", (withdrawal_id,)
            ).fetchone()
            if row is None:
                # Convenience: a root id returns that root's latest version.
                row = conn.execute(
                    "SELECT * FROM withdrawals WHERE root_id = ? "
                    "ORDER BY version DESC LIMIT 1",
                    (withdrawal_id,),
                ).fetchone()
            if row is None:
                raise ApiError(404, "withdrawal_not_found",
                               f"withdrawal {withdrawal_id} does not exist")
            return self._withdrawal_out(conn, row)

    def list_withdrawals(self, root_id: str | None = None,
                         status: str | None = None) -> list[WithdrawalOut]:
        with self.store.locked() as conn:
            sql = "SELECT * FROM withdrawals"
            clauses: list[str] = []
            params: list[Any] = []
            if root_id is not None:
                clauses.append("root_id = ?")
                params.append(root_id)
            if status is not None:
                clauses.append("status = ?")
                params.append(status)
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY seq"
            return [self._withdrawal_out(conn, r)
                    for r in conn.execute(sql, params).fetchall()]

    def get_root(self, root_id: str) -> RootOut:
        with self.store.locked() as conn:
            rows = conn.execute(
                "SELECT * FROM withdrawals WHERE root_id = ? ORDER BY version",
                (root_id,),
            ).fetchall()
            if not rows:
                raise ApiError(404, "root_not_found",
                               f"withdrawal root {root_id} does not exist")
            confirmed = next((r for r in rows if r["status"] == "confirmed"), None)
            reserved = conn.execute(
                "SELECT utxo_id FROM withdrawal_reservations WHERE root_id = ? "
                "ORDER BY utxo_id",
                (root_id,),
            ).fetchall()
            versions = [self._withdrawal_out(conn, r) for r in rows]
            return RootOut(
                root_id=root_id,
                status=confirmed["status"] if confirmed else "pending",
                confirmed_withdrawal_id=confirmed["id"] if confirmed else None,
                versions=versions,
                reserved_utxo_ids=[int(r["utxo_id"]) for r in reserved],
            )

    def ledger(self, after_seq: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        with self.store.locked() as conn:
            rows = conn.execute(
                "SELECT * FROM ledger WHERE seq > ? ORDER BY seq LIMIT ?",
                (after_seq, limit),
            ).fetchall()
            return [
                {
                    "seq": r["seq"],
                    "op": r["op"],
                    "root_id": r["root_id"],
                    "withdrawal_id": r["withdrawal_id"],
                    "detail": json.loads(r["detail"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
