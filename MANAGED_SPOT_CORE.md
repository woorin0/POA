# Managed spot core (development only)

Base: c5566c4cc2a4ce716f1f0d66260bd60e4f95546f. PR #36 HEAD 75e7207e8a8a3c2d46841f3ac30a9bb27ad65148 is not modified.

This module is an offline accounting candidate, NOT an enabled order route. It accepts the existing Dual Long Spot Minimal metadata and uses the transaction interface of Safe Retry Store. Only additive tables are created when instantiated. No API calls, secrets, deployment, existing source pins or legacy routes are changed.

Run: python -m pytest -q tests/test_managed_spot.py

Integration still required:
- Authenticated HTTP schema and routing, exchange/account/base shared execution ownership with Legacy orders and across processes/hosts; never assume exchange balances identify strategy ownership.
- Durable worker with original symbol/account lookup, Safe Retry order/client ID and terminal fill evidence binding; verify fees by currency, precision, minimum notional, and quote availability. Unknown status blocks automatic resend.
- Persist and resume queued orders after reconciliation, report blocked/review/dust/failed states to existing Discord path. Prevent old buys after stale exit and define explicit recovery for partial terminal sells.
- Preserve existing deployment manifest and source contracts; intentionally revise them only with the integrated changes and run full offline regression. Do not merge or deploy this core as a finished implementation.
