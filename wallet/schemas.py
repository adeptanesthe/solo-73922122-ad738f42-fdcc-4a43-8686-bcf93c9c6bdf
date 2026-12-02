from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

# ---------------------------------------------------------------------------
# Shared annotated types.  ``StrictInt`` means JSON floats or numeric strings
# are rejected: all amounts are integer satoshis, as required.
# ---------------------------------------------------------------------------
Sats = Annotated[StrictInt, Field(gt=0)]
NonNegativeSats = Annotated[StrictInt, Field(ge=0)]
NonNegativeIndex = Annotated[StrictInt, Field(ge=0)]
UtxoId = Annotated[StrictInt, Field(gt=0)]


def _clean(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("must not be blank")
    return value


class UtxoCreate(BaseModel):
    """Register a synthetic, off-chain UTXO controlled by this wallet."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "summary": "10 000 sat output",
                    "value": {
                        "txid": "aa" * 32,
                        "vout": 0,
                        "amount_sats": 10_000,
                        "address": "bcrt1qexample0wallet",
                    },
                },
                {
                    "summary": "5 000 sat output",
                    "value": {
                        "txid": "bb" * 32,
                        "vout": 1,
                        "amount_sats": 5_000,
                        "address": "bcrt1qexample0wallet",
                    },
                },
            ]
        },
    )

    txid: str = Field(min_length=1, max_length=128)
    vout: NonNegativeIndex
    amount_sats: Sats
    address: str = Field(min_length=1, max_length=256)

    @field_validator("txid", "address")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        return _clean(value)


class WithdrawalCreate(BaseModel):
    """Start a new withdrawal (version 1 of a new root)."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "summary": "Spend one 10 000 sat UTXO, pay 7 000 sats, 1 000 sats fee",
                    "value": {
                        "to_address": "bcrt1qrecipient",
                        "to_amount_sats": 7_000,
                        "fee_sats": 1_000,
                        "input_utxo_ids": [1],
                        "change_address": "bcrt1qchange",
                        "fold_dust": False,
                    },
                }
            ]
        },
    )

    to_address: str = Field(min_length=1, max_length=256)
    to_amount_sats: Sats
    fee_sats: Sats
    input_utxo_ids: list[UtxoId] = Field(min_length=1)
    change_address: str | None = Field(default=None, min_length=1, max_length=256)
    #: If the raw change is 1 or 2 sats, add it to the fee instead of failing.
    fold_dust: bool = False

    @field_validator("to_address")
    @classmethod
    def _not_blank_to(cls, value: str) -> str:
        return _clean(value)

    @field_validator("change_address")
    @classmethod
    def _not_blank_change(cls, value: str | None) -> str | None:
        return None if value is None else _clean(value)


class WithdrawalBump(BaseModel):
    """Replace the latest pending version with a higher-fee version.

    Recipient address and amount always come from the previous version.  They
    may be echoed back for an explicit equality check, but cannot be changed.
    """

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "summary": "Raise fee to 2 500 sats and top up with a 5 000 sat UTXO",
                    "value": {
                        "fee_sats": 2_500,
                        "fee_floor_sats": 2_000,
                        "topup_utxo_id": 2,
                        "change_address": "bcrt1qchange",
                        "fold_dust": False,
                    },
                },
                {
                    "summary": "Raise fee without a top-up; fold 1-2 sats of dust into fee",
                    "value": {
                        "fee_sats": 2_999,
                        "fee_floor_sats": 2_900,
                        "fold_dust": True,
                    },
                },
            ]
        },
    )

    fee_sats: Sats
    #: Minimum fee required by the caller for this replacement version.
    fee_floor_sats: NonNegativeSats = 0
    #: At most one additional available UTXO may be added.
    topup_utxo_id: UtxoId | None = None
    change_address: str | None = Field(default=None, min_length=1, max_length=256)
    fold_dust: bool = False
    #: Optional assertions; a mismatching value is rejected.
    to_address: str | None = Field(default=None, min_length=1, max_length=256)
    to_amount_sats: Sats | None = None

    @field_validator("change_address", "to_address")
    @classmethod
    def _not_blank_optional(cls, value: str | None) -> str | None:
        return None if value is None else _clean(value)


class ConfirmRequest(BaseModel):
    """Register the txid in which a withdrawal version confirmed."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "summary": "Confirmation txid",
                    "value": {"txid": "cc" * 32},
                }
            ]
        },
    )

    txid: str = Field(min_length=1, max_length=128)

    @field_validator("txid")
    @classmethod
    def _not_blank_txid(cls, value: str) -> str:
        return _clean(value)


# ---------------------------------------------------------------------------
# Responses
# ---------------------------------------------------------------------------
class UtxoOut(BaseModel):
    id: int
    txid: str
    vout: int
    amount_sats: int
    address: str
    status: str  # available | reserved | spent
    reserved_by_root_id: str | None = None
    spent_by_withdrawal_id: str | None = None
    origin: str  # synthetic | change
    change_from_withdrawal_id: str | None = None
    created_at: str


class WithdrawalInputOut(BaseModel):
    utxo_id: int
    txid: str
    vout: int
    amount_sats: int
    role: str  # base | topup


class WithdrawalOut(BaseModel):
    id: str
    root_id: str
    version: int
    status: str  # pending | confirmed | superseded
    to_address: str
    to_amount_sats: int
    fee_sats: int
    fee_floor_sats: int
    merged_dust_sats: int
    change_sats: int
    change_address: str | None
    prev_withdrawal_id: str | None
    total_input_sats: int
    inputs: list[WithdrawalInputOut]
    confirm_txid: str | None
    confirmed_at: str | None
    superseded_by_id: str | None
    change_utxo_id: int | None
    created_at: str
    seq: int


class ChangeUtxoOut(BaseModel):
    utxo_id: int
    txid: str
    vout: int
    amount_sats: int
    address: str


class ConfirmationOut(BaseModel):
    txid: str
    confirmed_at: str
    spent_utxo_ids: list[int]
    change_utxo: ChangeUtxoOut | None
    released_utxo_ids: list[int]
    superseded_withdrawal_ids: list[str]


class ConfirmResult(BaseModel):
    withdrawal: WithdrawalOut
    confirmation: ConfirmationOut


class RootOut(BaseModel):
    root_id: str
    status: str
    confirmed_withdrawal_id: str | None
    versions: list[WithdrawalOut]
    reserved_utxo_ids: list[int]


class LedgerEntryOut(BaseModel):
    seq: int
    op: str
    root_id: str | None
    withdrawal_id: str | None
    detail: dict
    created_at: str


class ErrorBody(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorBody
