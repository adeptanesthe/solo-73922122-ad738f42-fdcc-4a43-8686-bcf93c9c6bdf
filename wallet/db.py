from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB_PATH = os.environ.get("WALLET_DB_PATH", "data/wallet.db")

_SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;

CREATE TABLE IF NOT EXISTS utxos (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    txid          TEXT    NOT NULL,
    vout          INTEGER NOT NULL,
    amount_sats   INTEGER NOT NULL CHECK (amount_sats > 0),
    address       TEXT    NOT NULL,
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (txid, vout)
);

CREATE TABLE IF NOT EXISTS withdrawals (
    seq                  INTEGER PRIMARY KEY AUTOINCREMENT,
    id                   TEXT    NOT NULL UNIQUE,
    root_id              TEXT    NOT NULL,
    version              INTEGER NOT NULL,
    to_address           TEXT    NOT NULL,
    to_amount_sats       INTEGER NOT NULL CHECK (to_amount_sats > 0),
    fee_sats             INTEGER NOT NULL CHECK (fee_sats > 0),
    change_sats          INTEGER NOT NULL CHECK (change_sats >= 0),
    change_address       TEXT,
    prev_withdrawal_id   TEXT    REFERENCES withdrawals(id),
    fee_floor_sats       INTEGER NOT NULL DEFAULT 0,
    merged_dust_sats     INTEGER NOT NULL DEFAULT 0,
    status               TEXT    NOT NULL CHECK (status IN ('pending', 'confirmed', 'superseded')),
    confirm_txid         TEXT,
    confirmed_at         TEXT,
    released_utxo_ids    TEXT    NOT NULL DEFAULT '[]',
    created_at           TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (root_id, version),
    CHECK (change_sats = 0 OR change_sats >= 3)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_withdrawals_confirm_txid
    ON withdrawals (confirm_txid) WHERE confirm_txid IS NOT NULL;

CREATE TABLE IF NOT EXISTS withdrawal_inputs (
    withdrawal_id  TEXT    NOT NULL REFERENCES withdrawals(id),
    utxo_id        INTEGER NOT NULL REFERENCES utxos(id),
    role           TEXT    NOT NULL CHECK (role IN ('base', 'topup')),
    amount_sats    INTEGER NOT NULL,
    PRIMARY KEY (withdrawal_id, utxo_id)
);

CREATE INDEX IF NOT EXISTS idx_withdrawal_inputs_utxo
    ON withdrawal_inputs (utxo_id);

CREATE TABLE IF NOT EXISTS withdrawal_reservations (
    utxo_id     INTEGER PRIMARY KEY REFERENCES utxos(id),
    root_id     TEXT    NOT NULL,
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_reservations_root
    ON withdrawal_reservations (root_id);

CREATE TABLE IF NOT EXISTS spends (
    utxo_id        INTEGER PRIMARY KEY REFERENCES utxos(id),
    withdrawal_id  TEXT    NOT NULL REFERENCES withdrawals(id),
    spent_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS change_outputs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    withdrawal_id  TEXT    NOT NULL REFERENCES withdrawals(id),
    change_index   INTEGER NOT NULL,
    address        TEXT    NOT NULL,
    amount_sats    INTEGER NOT NULL CHECK (amount_sats > 0),
    utxo_id        INTEGER NOT NULL REFERENCES utxos(id),
    created_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (withdrawal_id)
);

-- Append-only operation journal.  ``seq`` is the arrival/ledger order; the
-- status of every UTXO can be explained by replaying it from the start.
CREATE TABLE IF NOT EXISTS ledger (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    op             TEXT    NOT NULL,
    root_id        TEXT,
    withdrawal_id  TEXT,
    detail         TEXT    NOT NULL,
    created_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
"""


class Store:
    """Thin SQLite wrapper.

    Every write goes through ``tx()``; a failure rolls the whole transaction
    back, so a rejected request never leaves partial accounting behind.  A
    process-wide re-entrant lock serialises writers (SQLite allows one writer
    anyway) and makes each read-check-write sequence atomic with respect to
    concurrent HTTP requests, which is what makes operations take effect in
    arrival (ledger) order.
    """

    def __init__(self, path: str | os.PathLike[str] = DEFAULT_DB_PATH) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.path, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.execute("PRAGMA foreign_keys = ON")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    @contextmanager
    def locked(self) -> Iterator[sqlite3.Connection]:
        """Read several rows consistently while no writer can interleave."""
        with self._lock:
            yield self._conn
