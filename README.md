# 离线 UTXO 钱包：可加费的提币 API

FastAPI + SQLite 实现的离线合成 UTXO 钱包。核心场景：**给待确认的提币加费后，
旧版本仍可能先上链**——API 用“提币单（root）+ 多版本”的单链模型保证旧版先确认时
只花旧版输入、释放新版补进来的币，且其他版本此后不能再结算。

## 快速开始

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

数据保存在命名卷 `wallet-data` 里的 SQLite 文件（WAL 模式），`docker compose restart`
或重建容器后账本仍在。

本地不用 Docker：

```bash
python3 -m pip install -r requirements.txt
WALLET_DB_PATH=data/wallet.db uvicorn main:app --port 8000
```

测试：

```bash
python3 -m pytest -q                  # 接口/业务规则 + 增量存储/旧卷迁移测试
python3 -I scripts/run_smoke.py       # 真实 uvicorn 进程 + 重启 + 旧版先确认
```

## 数据模型

| 表 | 作用 |
| --- | --- |
| `utxos` | 合成 UTXO；提币确认产生的找零也写入这里（`change_outputs` 记录来源） |
| `withdrawals` | 每次提币版本一行；`root_id` 相同视为同一提币单，`version` 递增 |
| `withdrawal_inputs` | **增量存储**：每个版本只存它*新引入*的输入（v1 为 `base`，加费补币为 `topup`）；完整输入集经版本链递归解析 |
| `withdrawal_reservations` | **按 root 占用**：确认前，任一本版用过的输入都归该单占用；同样按引入增量写入 |
| `spends` | 已确认花掉的输入（每个 UTXO 只能花一次） |
| `ledger` | 追加式操作流水，`seq` 即入账顺序；加费流水只记录当版新引入的币，不重复继承币号 |

### 增量落盘（delta storage）

旧实现把每个版本的全部输入复制进 `withdrawal_inputs`，于是连续加费时同一批币号被反复写入
版本明细和流水，落盘量随“版本数 × 输入数”膨胀。现在：

- `withdrawal_inputs` 每个版本**只写当版引入的输入**：v1 写入它的 `base` 输入；
  一次加费至多写一行 `topup`（补进的那枚币）。继承的输入保留在引入版本的行里，
  由一条递归 CTE 沿版本链直接取到任一版本的完整输入集，**无需逐版回查**。
- 补进的币**当版标记 `topup`，下一版起标记 `base`**（角色在解析时按是否为本版引入确定）。
- 因此**无补币加费的落盘增量是固定的单版开销**（`withdrawals` 一行 + `ledger` 一行），
  与该单已积累多少输入无关；补币加费只额外增加该币的一行输入与一行占款。
- 占款表 `withdrawal_reservations` 同样只在新币引入时写入；流水 `withdrawal_bumped`
  的 `base_input_utxo_ids` 恒为空、只在 `topup_utxo_id` 记录本次补币，字段与顺序保持不变。
- **旧 SQLite 卷直接续用**：打开旧卷时启动迁移会把全量复制的输入行按“每币保留最早引入版本”
  归一化为增量布局（幂等，事务内完成），历史流水原样保留，之后的加费即按增量方式写入。

状态机：`pending → confirmed`，或被新版本/其他版本确认时 `pending → superseded`。

## 业务规则

### 金额

- 所有金额为**严格整数聪**（`StrictInt`）；`1.5`、`"100"` 均 422 拒绝。
- 找零 = 输入总额 − 收款额 − 手续费，必须 **为 0 或 ≥ 3 聪**。
- 找零为 1–2 聪时：默认 400 `dust_change`；请求带 `fold_dust=true`
  则把零碎找零并入手续费（响应里的 `merged_dust_sats` 记录并入额）。
- 找零 > 0 必须提供 `change_address`（可沿用上一版）。

### 加费（bump）

`POST /api/withdrawals/{id}/bump`

- 只能对**同一提币单的最新待定版本**加费；旧版本 409 `version_superseded`。
- 收款地址、收款额**固定**，请求里回传不同值会 400 `recipient_locked`（回传相同值仅作校验）。
- 手续费必须 **> 上一版**（`fee_not_above_previous`）且 **≥ `fee_floor_sats`**
  （`fee_below_floor`，下限由本次请求给出）。
- 沿用上一版全部输入（经版本链解析，不再逐版复制）；可通过 `topup_utxo_id` **补一枚**当时可用的 UTXO，
  不能重复使用已有输入（`topup_already_used`），也不能占用其他提币单预留的币
  （`utxo_unavailable`）。补进的币当版为 `topup`，下一版起为 `base`。
- 新版本生成后，上一版标记 `superseded`，但**它用过的输入仍由本单占用**。
- 无补币加费只产生固定的单版落盘开销（一行版本 + 一行流水）；补币才额外写该币的输入与占款行。

### 确认

`POST /api/withdrawals/{id}/confirm`，body `{"txid": "..."}`。

- 登记**任一版本**的确认：
  - 只把**该版本**的输入记入 `spends`；
  - 只按**该版本**的 `change_sats` / `change_address` 生成找零 UTXO；
  - 释放本单内**其他版本**占用的、且未被花掉的输入；
  - 同单其余待定版本标记 `superseded`，不能再结算（409 `root_already_confirmed`）。
- **同版本重复上报幂等**：返回与首次完全一致的结果，不再生成第二份找零；
  若上报的 txid 与首次不一致，409 `confirmation_txid_mismatch`。
- 确认 txid 全局唯一，且不能与已有 UTXO 的 txid 冲突。

### 顺序、回滚、持久化

- 每个写操作都在 `BEGIN IMMEDIATE` 事务中完成，进程内串行化；失败整体 `ROLLBACK`，
  不会留下“占了一半币”的中间状态。
- 加费、确认、录入/发起提币都按请求入账顺序生效；`/api/ledger?after_seq=N`
  可按顺序增量拉取流水。
- SQLite WAL + `synchronous=FULL`；进程重启后待定版本、占款、流水全部可继续操作。
- 生产请保持 **单 worker**（compose 已固定 `--workers 1`），因为顺序语义依赖进程内锁。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/utxos` | 录入合成 UTXO |
| GET | `/api/utxos?status=` | 列出 UTXO（available/reserved/spent） |
| GET | `/api/utxos/{id}` | UTXO 详情与占用方 |
| POST | `/api/withdrawals` | 用指定输入发起提币（v1） |
| GET | `/api/withdrawals?root_id=&status=` | 列出提币版本 |
| GET | `/api/withdrawals/{id}` | 版本详情（传 root_id 返回最新版） |
| POST | `/api/withdrawals/{id}/bump` | 加费生成新版本 |
| POST | `/api/withdrawals/{id}/confirm` | 登记确认（幂等） |
| GET | `/api/roots/{root_id}` | 提币单全部版本 + 当前占款 |
| GET | `/api/ledger?after_seq=&limit=` | 入账顺序流水 |

所有错误统一为 `{"error": {"code": "...", "message": "..."}}`。

## /docs 合成示例

OpenAPI 里每个请求体都内嵌了可直接 “Try it out” 的示例，完整走查（录入两枚 UTXO →
发起 v1 → 加费 v2 补币 → **旧版 v1 先确认** → 重报幂等 → 用释放的币再发一笔）
见 `/docs` 页面顶部的接口描述。

## 目录

```
wallet/
  app.py       FastAPI 路由、错误处理、/docs 文案
  service.py   业务规则（提币、加费、确认）
  db.py        SQLite 连接与 schema
  schemas.py   Pydantic 请求/响应模型（含示例）
tests/test_wallet.py
scripts/run_smoke.py + scripts/smoke_uvicorn.py
Dockerfile, docker-compose.yml
```
