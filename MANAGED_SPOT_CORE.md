# Managed spot integration candidate (not a release)

Parent: 77e147ac8df7fc6191459ab907d5c1ba2a78812b. PR #36 is unchanged.

- Existing authenticated /order and / routes admit DualLong AUTO1 managed spot requests to a persistent queue. Disabled by default; managed requests receive 503 when disabled. Ordinary Legacy requests use the original execution body. With managed mode enabled, overlapping managed base assets are blocked for Legacy orders.
- Enable only in an isolated mock environment with MANAGED_SPOT_ENABLED and existing Safe Retry, reconciliation, duplicate protection, persistence flags. The worker uses the existing Safe Retry Manager, Adapter and Store; no production enablement performed. Supported submission candidates: Binance, Bybit, OKX, Upbit (existing Upbit safe-mode flag required). Bitget managed mode rejects; no unsafe Legacy fallback.
- Safe Retry row + terminal order + complete matching trades and explicit fee currency/cost are required before allocating inventory. Unknown or incomplete evidence blocks resubmission. An unsent entry canceled by a final exit does not buy. A known below-minimum partial does not strand a subsequent final exit.
- One process/API key per exchange account, no external or cross-host competing execution. Do not rotate the account key, disable managed mode, or restore an older database while managed positions remain. Account ownership cannot be inferred across separate keys or external manual trades.
- Added tables only; never rewrite or migrate production SQLite, auth data or API keys. Core and worker tests use temporary DB and mock Safe Retry Manager/CCXT client, not the actual full application environment.
- Known blockers: complete Safe Retry/HTTP/Legacy integration regression with actual repository and dependency stack, venue-native terminal fee evidence/market-buy units, uncertain claim before Safe Retry row (manual review), base-asset sell fees, worker throughput and shutdown, and release pins/manifests for the new authorized sources. Existing protected-release checks and installers were not weakened or rewritten. No deployment or merge.
- Tests: python -m pytest -q tests/test_managed_spot.py tests/test_managed_spot_worker.py

Additional offline evidence: 28 tests passed (8 core, 14 worker with mocked Manager, 6 using the actual Store/Manager/Adapter from byte-identical lines 1–463 of the existing safe_retry.py; CCXT venue doubles). The extracted source blob is ed635858dfbc7b7fbb6d5114c4bb950952c6181a; production Safe Retry source is unchanged. This does not exercise the complete FastAPI application, periodic reconciliation loop, or release suite.

Full local focused test command: python -m pytest -q tests/test_managed_spot.py tests/test_managed_spot_worker.py tests/test_managed_spot_safe_retry.py
