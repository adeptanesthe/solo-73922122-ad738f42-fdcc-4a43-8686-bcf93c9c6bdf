from __future__ import annotations

import os
import sqlite3
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .db import DEFAULT_DB_PATH, Store
from .schemas import (
    ConfirmRequest,
    ConfirmResult,
    ErrorResponse,
    RootOut,
    UtxoCreate,
    UtxoOut,
    WithdrawalBump,
    WithdrawalCreate,
    WithdrawalOut,
)
from .service import ApiError, WalletService

DESCRIPTION = """
离线（合成）UTXO 钱包 API：整数聪记账、提币、加费替换、确认结算。

## 核心规则

* **整数聪**：所有金额字段都是严格整数聪，浮点数或数字字符串会被拒绝。
* **合成 UTXO**：`POST /api/utxos` 录入，`(txid, vout)` 唯一。
* **提币**：指定一个或多个输入，收款地址 / 收款额固定；找零 = 输入总额 − 收款额 − 手续费。
  找零必须为 0 或 ≥ 3 聪；1–2 聪的零碎找零可设置 `fold_dust=true` 并入手续费。
* **加费（bump）**：新版本沿用上一版本的全部输入，收款地址与收款额不可改；
  新手续费必须 **高于上一版** 且 **≥ `fee_floor_sats`**。可额外补一枚当时可用的 UTXO（`topup_utxo_id`），
  也可把零碎找零并入手续费。版本形成单链，只能对最新版本加费。
* **增量落盘（delta storage）**：`withdrawal_inputs` 只存每个版本**新引入**的输入——
  v1 的输入存为 `base`，某次加费补进的币仅在该版存一行 `topup`。任一版本的完整输入集由版本链
  用一条递归 CTE 直接解析，无需逐版回查；补进的币**当版为 `topup`，下一版起为 `base`**。
  因此无补币加费的落盘增量是固定的单版开销（一行版本 + 一行流水），与提币单已有多少输入无关；
  只有补币时才多写该币的输入与占款行。旧版（全量复制输入的）SQLite 卷启动时自动归一化到该布局，可直接续用。
* **占款**：确认前，所有版本用过的输入都由该提币单（root）占用，其他提币不能使用。
* **确认**：登记任一版本的确认时，只花掉该版本的输入、按该版本记录找零，
  并释放该单其他版本占用的输入；root 内其余待定版本随之作废，不能再结算。
  同一版本重复上报返回原结果（幂等）；root 已完成结算后，其他版本上报返回 409。
* **顺序与持久化**：加费、确认、录入/发起按入账顺序串行生效；任何失败整体回滚，
  不会留下半截账。SQLite 落盘（WAL + FULL），进程重启后可继续操作。

## 合成示例（可直接复制到 Swagger UI 的 “Try it out”）

### 1. 录入两枚 UTXO

```http
POST /api/utxos
{"txid": "aaaa...aa", "vout": 0, "amount_sats": 10000, "address": "bcrt1qwallet"}
POST /api/utxos
{"txid": "bbbb...bb", "vout": 1, "amount_sats": 5000,  "address": "bcrt1qwallet"}
```

假设返回的 `id` 分别为 `1`、`2`。

### 2. 发起提币 v1（输入 1，收款 7000，手续费 1000，找零 2000）

```http
POST /api/withdrawals
{
  "to_address": "bcrt1qrecipient",
  "to_amount_sats": 7000,
  "fee_sats": 1000,
  "input_utxo_ids": [1],
  "change_address": "bcrt1qchange"
}
```

### 3. 加费到 v2（沿用输入 1，再补输入 2；手续费 2500，下限 2000）

```http
POST /api/withdrawals/{v1_id}/bump
{
  "fee_sats": 2500,
  "fee_floor_sats": 2000,
  "topup_utxo_id": 2,
  "change_address": "bcrt1qchange"
}
```

v2 输入总额 15000，找零 15000 − 7000 − 2500 = 5500。
此时输入 1 与输入 2 都被该提币单占用。输入 2 在 v2 标记为 `topup`。

### 3b. 再加费到 v3（不补币，只提高手续费到 3000）

```http
POST /api/withdrawals/{v2_id}/bump
{"fee_sats": 3000, "fee_floor_sats": 2800, "change_address": "bcrt1qchange"}
```

v3 不引入新输入：存储上**不新增任何输入/占款行**，只有固定的一行版本与一行流水；
查询 v3 时仍直接返回该版本的完整输入集，且输入 2 自此版起标记为 `base`。

### 4. 假设 **旧版 v1 先上链**，登记 v1 确认

```http
POST /api/withdrawals/{v1_id}/confirm
{"txid": "cccc...cc"}
```

结果：只花掉 v1 的输入 1，按 v1 记录找零 2000；v2 的补币输入 2 被释放为可用，
v2 状态变为 superseded，且之后无法再结算。随后即可用输入 2 发起新的提币。

### 5. 再次上报同一版本

同一 `POST /api/withdrawals/{v1_id}/confirm` 重放会返回完全相同的原始结果。
"""


def create_app(db_path: str | os.PathLike[str] | None = None) -> FastAPI:
    path = str(db_path) if db_path is not None else DEFAULT_DB_PATH
    store = Store(path)
    service = WalletService(store)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        store.close()

    app = FastAPI(
        title="Offline UTXO Wallet — Fee-Bump Withdrawals",
        version="1.0.0",
        description=DESCRIPTION,
        lifespan=lifespan,
    )
    app.state.store = store
    app.state.service = service

    # ------------------------------------------------------------------
    # error handling: every failure is a JSON envelope and a rolled-back tx
    # ------------------------------------------------------------------
    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "request body failed validation",
                    "details": jsonable_encoder(exc.errors()),
                }
            },
        )

    @app.exception_handler(sqlite3.IntegrityError)
    async def _integrity_error(_: Request, exc: sqlite3.IntegrityError) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={"error": {"code": "constraint_violation", "message": str(exc)}},
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": "http_error", "message": str(exc.detail)}},
        )

    # ------------------------------------------------------------------
    # health
    # ------------------------------------------------------------------
    @app.get("/healthz", tags=["meta"])
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    # ------------------------------------------------------------------
    # UTXOs
    # ------------------------------------------------------------------
    @app.post(
        "/api/utxos",
        response_model=UtxoOut,
        status_code=201,
        tags=["utxos"],
        summary="录入一枚合成 UTXO",
        responses={409: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
    )
    def create_utxo(body: UtxoCreate) -> UtxoOut:
        return service.create_utxo(body)

    @app.get(
        "/api/utxos",
        response_model=list[UtxoOut],
        tags=["utxos"],
        summary="列出 UTXO（可按 status 过滤）",
    )
    def list_utxos(
        status: str | None = Query(
            default=None, pattern="^(available|reserved|spent)$"
        ),
    ) -> list[UtxoOut]:
        return service.list_utxos(status)

    @app.get(
        "/api/utxos/{utxo_id}",
        response_model=UtxoOut,
        tags=["utxos"],
        summary="查看单枚 UTXO 及其占用情况",
        responses={404: {"model": ErrorResponse}},
    )
    def get_utxo(utxo_id: int) -> UtxoOut:
        return service.get_utxo(utxo_id)

    # ------------------------------------------------------------------
    # withdrawals
    # ------------------------------------------------------------------
    @app.post(
        "/api/withdrawals",
        response_model=WithdrawalOut,
        status_code=201,
        tags=["withdrawals"],
        summary="用指定输入发起提币（版本 1）",
        responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse},
                   409: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
    )
    def create_withdrawal(body: WithdrawalCreate) -> WithdrawalOut:
        return service.create_withdrawal(body)

    @app.get(
        "/api/withdrawals",
        response_model=list[WithdrawalOut],
        tags=["withdrawals"],
        summary="列出提币版本（可按 root_id / status 过滤）",
    )
    def list_withdrawals(
        root_id: str | None = Query(default=None),
        status: str | None = Query(default=None, pattern="^(pending|confirmed|superseded)$"),
    ) -> list[WithdrawalOut]:
        return service.list_withdrawals(root_id, status)

    @app.get(
        "/api/withdrawals/{withdrawal_id}",
        response_model=WithdrawalOut,
        tags=["withdrawals"],
        summary="查看提币版本详情（也可传 root_id，返回最新版本）",
        responses={404: {"model": ErrorResponse}},
    )
    def get_withdrawal(withdrawal_id: str) -> WithdrawalOut:
        return service.get_withdrawal(withdrawal_id)

    @app.post(
        "/api/withdrawals/{withdrawal_id}/bump",
        response_model=WithdrawalOut,
        tags=["withdrawals"],
        summary="加费：生成沿用旧输入、手续费更高的新版本",
        responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse},
                   409: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
    )
    def bump_withdrawal(withdrawal_id: str, body: WithdrawalBump) -> WithdrawalOut:
        return service.bump_withdrawal(withdrawal_id, body)

    @app.post(
        "/api/withdrawals/{withdrawal_id}/confirm",
        response_model=ConfirmResult,
        tags=["withdrawals"],
        summary="登记某版本上链确认（幂等；释放其他版本占用）",
        responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse},
                   422: {"model": ErrorResponse}},
    )
    def confirm_withdrawal(withdrawal_id: str, body: ConfirmRequest) -> ConfirmResult:
        return service.confirm_withdrawal(withdrawal_id, body)

    # ------------------------------------------------------------------
    # roots / ledger
    # ------------------------------------------------------------------
    @app.get(
        "/api/roots/{root_id}",
        response_model=RootOut,
        tags=["roots"],
        summary="查看一个提币单（root）的全部版本与占款",
        responses={404: {"model": ErrorResponse}},
    )
    def get_root(root_id: str) -> RootOut:
        return service.get_root(root_id)

    @app.get(
        "/api/ledger",
        response_model=list[dict[str, Any]],
        tags=["meta"],
        summary="按入账顺序查看操作流水（after_seq 增量拉取）",
    )
    def get_ledger(
        after_seq: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=1000),
    ) -> list[dict[str, Any]]:
        return service.ledger(after_seq, limit)

    return app
