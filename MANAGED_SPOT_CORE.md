# Managed spot integration candidate (not a release)

Parent: 77e147ac8df7fc6191459ab907d5c1ba2a78812b. PR #36 is unchanged.

- Existing authenticated /order and / routes admit DualLong AUTO1 managed spot requests to a persistent queue. Disabled by default; managed requests receive 503 when disabled. Ordinary Legacy requests use the original execution body. With managed mode enabled, overlapping managed base assets are blocked for Legacy orders.
- Enable only in an isolated mock environment with MANAGED_SPOT_ENABLED and existing Safe Retry, reconciliation, duplicate protection, persistence flags. The worker uses the existing Safe Retry Manager, Adapter and Store; no production enablement performed. Supported submission candidates: Binance, Bybit, OKX, Upbit (existing Upbit safe-mode flag required). Bitget managed mode rejects; no unsafe Legacy fallback.
- Safe Retry row + terminal order + complete matching trades and explicit fee currency/cost are required before allocating inventory. Unknown or incomplete evidence blocks resubmission. An unsent entry canceled by a final exit does not buy. A known below-minimum partial does not strand a subsequent final exit.
- One process/API key per exchange account, no external or cross-host competing execution. Do not rotate the account key, disable managed mode, or restore an older database while managed positions remain. Account ownership cannot be inferred across separate keys or external manual trades.
- Added tables only; never rewrite or migrate production SQLite, auth data or API keys. Core and worker tests use temporary DB and mock Safe Retry Manager/CCXT client, not the actual full application environment.
- Known blockers: complete Safe Retry/HTTP/Legacy integration regression with actual repository and dependency stack, venue-native terminal fee evidence/market-buy units, uncertain claim before Safe Retry row (manual review), base-asset sell fees, worker throughput and shutdown, and release pins/manifests for the new authorized sources. Existing protected-release checks and installers were not weakened or rewritten. No deployment or merge.
- Tests: `python -m pytest -q tests/test_managed_spot.py tests/test_managed_spot_worker.py`

Additional offline evidence: 28 tests passed (8 core, 14 worker with mocked Manager, 6 using the actual Store/Manager/Adapter from byte-identical lines 1–463 of the existing safe_retry.py; CCXT venue doubles). The extracted source blob is ed635858dfbc7b7fbb6d5114c4bb950952c6181a; production Safe Retry source is unchanged. This does not exercise the complete FastAPI application, periodic reconciliation loop, or release suite.

Full local focused test command: `python -m pytest -q tests/test_managed_spot.py tests/test_managed_spot_worker.py tests/test_managed_spot_safe_retry.py`

Focused regression at d0f488ba62d9a34e5db9cfc8c4a876d2d6158ca1: baseline 28 passed; four additional cases failed before the minimal fixes and passed afterward (invalid partial blocking final exit, market-local order IDs, unnecessary Legacy account lookup, malformed lifecycle falling through to Legacy). Five FastAPI TestClient cases exercise the exact extracted HTTP handlers and order DTOs with synthetic settings, actual Safe Retry core and venue doubles. Total 37 passed locally, network and production SQLite access denied. Local FastAPI 0.128.2, Pydantic 2.13.5, HTTPX 0.28.1; not the pinned deployment stack. Main HTTP handlers and DTO excerpts matched Git blobs 9eb05237e0a24cff92ada9a9427ac4a47f4e43e6 and 1b5419905f1b11c205e369e0ee7cb18e59c76704. Safe Retry core lines 1–463 unchanged. Updated HTTP probe loader to include _legacy_order without changing its frozen expected outputs. Full legacy suite, existing 65/36 HTTP oracle, complete startup/reconciliation loop and release verification remain UNVERIFIED (repository clone DNS failure and missing dependencies); no release pin changes, no deployment, no orders. Do not enable managed mode in production based on these focused tests.

## Dual Long V1.1.5 Opt-In Configuration (Disabled by Default)

`MANAGED_SPOT_ENABLED` defaults to `False` across `Settings` and Ubuntu installer templates so Legacy `/` and `/order` routes behave identically out of the box.

To enable Dual Long V1.1.5 Spot Minimal managed execution after explicit operator review, set all of the following in `.env` (`0600`):

- `MANAGED_SPOT_ENABLED=True`
- `SAFE_RETRY_ENABLED=True` (enforced fail-closed during `main.py` startup)
- `ORDER_RECONCILIATION_ENABLED=True`
- `DUPLICATE_SIGNAL_PROTECTION=True`
- `PERSIST_ORDER_STATE=True`
- `RETRY_DISCORD_ALERTS=True`
- `SAFE_RETRY_DB_PATH=/root/POA/safe_orders.sqlite3` (or your persistent `0600` path)
- `MANAGED_SPOT_SIGNAL_TTL_SECONDS=120.0` (stale buy TTL before intake/first submit; delayed protective sells are NOT dropped on TTL)
- `MANAGED_SPOT_SIGNAL_FUTURE_SKEW_SECONDS=30.0` (max allowed future clock skew for `signal_sent_at`)
- `MANAGED_SPOT_ALLOW_MISSING_SIGNAL_SENT_AT=False` (keep `False` for V1.1.5; set `True` ONLY if running V1.1.4 alerts without `signal_sent_at`)
- `UPBIT_SAFE_RETRY_ENABLED=True` (additionally required for Upbit managed orders)
- `MANAGED_SPOT_BITGET_ENABLED=True` (additionally required for Bitget managed spot orders; keep `False` until exchange permissions/live smoke are verified)

Supported managed spot exchanges: `BINANCE`, `BYBIT`, `OKX`, `UPBIT` (`UPBIT_SAFE_RETRY_ENABLED=True`), `BITGET` (`MANAGED_SPOT_BITGET_ENABLED=True`; otherwise rejected with `409 UNSUPPORTED_MANAGED_ORDER` and never falls back to Legacy).

## Dual Long V1.1.5 TradingView Webhook Contract & Bitget Pine Patch

Expected TradingView alert template:
```json
{"amount":"{{strategy.order.contracts}}","signal_sent_at":"{{timenow}}",{{strategy.order.alert_message}}}
```
- Optional strategy suffixes `|instance=...` and `|percent_mode=...` inside `strategy_id` (`DualLong|AUTO1|...`) isolate scopes cleanly per strategy instance.
- **Bitget Pine Minimal Patch (for Dual Long V1.1.5 Pine Script)**: V1.1.5 currently blocks Bitget at the webhook guard. Enable ONLY `exchangeOK` when operator sets `MANAGED_SPOT_BITGET_ENABLED=True`:
```pine
bool exchangeOK = poaExchange == "BINANCE" or poaExchange == "BYBIT" or poaExchange == "OKX" or poaExchange == "UPBIT" or poaExchange == "BITGET"
```
(Leave all other V1.1.5 Pine logic unchanged.)

## Local Admin CLI for REVIEW / UNKNOWN / Dust / Handover (`P0-4`)

Inspect and recover stuck/REVIEW positions locally without any admin HTTP server:
```bash
.venv/bin/python -m exchange.managed_spot_cli inspect
.venv/bin/python -m exchange.managed_spot_cli balance-audit
.venv/bin/python -m exchange.managed_spot_cli plan
.venv/bin/python -m exchange.managed_spot_cli reconcile --execute
.venv/bin/python -m exchange.managed_spot_cli cleanup-sell --position <POS_ID> --cleanup-id <ID> --execute
.venv/bin/python -m exchange.managed_spot_cli track-dust --position <POS_ID> --execute
.venv/bin/python -m exchange.managed_spot_cli handover --position <POS_ID> --close-with-sell --cleanup-id <ID> --execute
```
`inspect`, `balance-audit`, `plan`, and commands without `--execute` are strictly read-only.

A recreated Dual Long V1.1.5 alert resets the simulated position. Close the old
position with verified exchange evidence before activating the new strategy
instance. Direct strategy-ID handover is blocked. Keep the old ledger so late
webhooks and duplicates cannot be applied to the new lifecycle.

Before running a CLI command with `--execute`, stop `poa.service` cleanly and
restart it after the command completes. The CLI and Worker use the same
Safe Retry process lock for the ledger. Cleanup rejects only proven-unsent
queued events and keeps uncertain orders pending for reconciliation.

Fill notifications enter the existing notification table in the same
transaction as the verified fill. The Worker retries pending delivery up to
five times with backoff and skips rows already marked sent. A crash after
Discord accepts the message and before SQLite records delivery can duplicate
the message.

## Single-Owner & Operational Constraints

- Run **one POA process** with **one dedicated API key per exchange account**. Multi-server active-active execution and external scripts/manual trades sharing the same account/asset are NOT supported and cannot infer ownership.
- While any managed spot position remains `OPEN`, `PENDING`, or `REVIEW` in `safe_orders.sqlite3`, do NOT rotate the exchange API key, disable `MANAGED_SPOT_ENABLED` without protecting the DB, or restore an older database snapshot (`main.py` also enforces Legacy asset conflict protection against `safe_orders.sqlite3` when active positions remain).
- Always quiesce/stop `poa.service` cleanly (`systemctl stop poa`) so SQLite WAL journals checkpoint and `managed_spot_*` queues remain transactionally consistent before taking backups.

## Minimal Ubuntu 22.04 / 24.04 Installation & Restore

### Ubuntu 22.04 Fresh Install (`cloud-init` Stage + Local Activation)
1. Provision a fresh Ubuntu 22.04 amd64 host using `deployment/poa_managed_spot_ubuntu22_USER_DATA.yaml` (`NEW_SERVER_STAGE_ONLY`, zero secrets, verified against `release_manifest_sha256.json`).
2. Create `/root/poa-config.json` (`chmod 600` from `/root/poa-config.example.json`) locally with your TradingView `PASSWORD`, Discord webhook, and exchange API keys, then run:
   - Default Legacy mode (`MANAGED_SPOT_ENABLED=false`):
     `sudo poa-setup fresh --config /root/poa-config.json`
   - Managed Spot opt-in mode:
     `sudo poa-setup fresh --config /root/poa-config.json --managed-spot` (add `--managed-spot-upbit` and/or `--managed-spot-bitget` if needed)
3. Verify local health (`curl http://127.0.0.1:8000/hi` -> `"hi!!"`).
4. Expose `/order` and `/` over TLS via Caddy (`sudo poa-setup publish --domain <your-domain>`).

### Preserve-First Reinstall / Migration (`restore` + `activate-restored`)
1. From a stopped/quiesced server, prepare a `0700`/`0600` backup folder containing `app/.env`, `app/notifications.sqlite3`, optional `app/safe_orders.sqlite3` (no `-wal`/`-shm` files), `db/pocketbase`, and `db/pb_data/data.db`.
2. On the staged host (refuses if `.env`, `LOCAL_READY`, or `pb_data` already exists):
   `sudo poa-setup restore --backup /root/poa-backup && sudo poa-setup activate-restored`
3. Queued managed spot exits and per-strategy balances in `safe_orders.sqlite3`, `.env` keys, `notifications.sqlite3`, and PocketBase `data.db` are preserved byte-for-byte.

### Ubuntu 24.04 (Python 3.12 External Pin Overlay)
Keep pinned `requirements.txt` unchanged (17 pins). Generate the Python 3.12-only overlay outside the checkout (`pendulum==2.1.2 => pendulum==3.2.0`):
```bash
python3 deployment/py312_requirements.py --output /opt/poa-py312-requirements.txt
python3 -m venv .venv
.venv/bin/python -m pip install --no-cache-dir pip==26.3 setuptools==84.2.1
.venv/bin/python -m pip install --no-cache-dir -r /opt/poa-py312-requirements.txt
.venv/bin/python -m pip check
```

