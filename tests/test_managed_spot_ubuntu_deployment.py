from decimal import Decimal, ROUND_DOWN
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for p in (str(TESTS_DIR), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from harness import setup  # noqa: E402

setup()

from deployment import py312_requirements  # noqa: E402
from deployment import ubuntu22_operational as op  # noqa: E402
from deployment import ubuntu22_release_handoff as handoff  # noqa: E402
from deployment import ubuntu22_turnkey_build as turnkey  # noqa: E402
from exchange import safe_retry  # noqa: E402
from exchange.managed_spot import ManagedSpot, key as spot_key  # noqa: E402


def _make_sqlite(path: Path, table: str, value: str) -> None:
    con = sqlite3.connect(str(path))
    try:
        con.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, val TEXT)")
        con.execute(f"INSERT INTO {table} (val) VALUES (?)", (value,))
        con.commit()
    finally:
        con.close()
    path.chmod(0o600)


def test_fresh_env_disables_managed_spot_by_default(tmp_path: Path, monkeypatch):
    app = tmp_path / "app"
    db = tmp_path / "db"
    app.mkdir(mode=0o700)
    db.mkdir(mode=0o700)
    stage_result = tmp_path / "POA_INSTALL_RESULT.json"
    stage_result.write_text('{"status":"STAGED_NOT_LIVE","commit":"' + ("a" * 40) + '"}')
    stage_result.chmod(0o600)

    cfg = tmp_path / "poa-config.json"
    cfg.write_text(
        json.dumps(
            {
                "domain": "example.org",
                "db_admin_email": "admin@example.org",
                "credentials": {
                    "PASSWORD": "fake-tv-password",
                    "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/test",
                    "UPBIT_KEY": "fake-upbit-key",
                    "UPBIT_SECRET": "fake-upbit-secret",
                },
            }
        ),
        encoding="utf-8",
    )
    cfg.chmod(0o600)

    monkeypatch.setattr(op, "APP", app)
    monkeypatch.setattr(op, "DB", db)
    monkeypatch.setattr(op, "STAGE_RESULT", stage_result)
    monkeypatch.setattr(op, "SERVICE_DIR", tmp_path / "systemd")
    monkeypatch.setattr(op, "_stage_ready", lambda: {"status": "STAGED_NOT_LIVE"})
    monkeypatch.setattr(op, "_legacy_binary_for_fresh", lambda: True)
    monkeypatch.setattr(
        op,
        "_start_services",
        lambda *, fresh, admin_email="", admin_password="", resume=False: {
            "state": "LOCAL_RUNNING_NO_PUBLIC_WEBHOOK",
            "fresh": fresh,
        },
    )

    result = op.fresh(cfg)
    assert result["state"] == "LOCAL_RUNNING_NO_PUBLIC_WEBHOOK"
    env_path = app / ".env"
    assert env_path.is_file()
    assert (env_path.stat().st_mode & 0o077) == 0
    env_text = env_path.read_text(encoding="utf-8")
    assert "MANAGED_SPOT_ENABLED=false\n" in env_text
    assert "SAFE_RETRY_ENABLED=false\n" in env_text
    assert "ORDER_RECONCILIATION_ENABLED=false\n" in env_text
    assert f'VERIFIED_NOTIFICATIONS_DB_PATH={json.dumps(str(app / "notifications.sqlite3"))}' in env_text
    assert 'WHITELIST=["127.0.0.1"]' in env_text


def _create_consistent_backup(tmp_path: Path, env_extra: str = ""):
    backup = tmp_path / "backup"
    src_app = backup / "app"
    src_db = backup / "db"
    pb_data = src_db / "pb_data"
    backup.mkdir(mode=0o700)
    src_app.mkdir(mode=0o700)
    src_db.mkdir(mode=0o700)
    pb_data.mkdir(mode=0o700)

    env_file = src_app / ".env"
    env_file.write_text(
        'PASSWORD="fake-tv-password"\n'
        'BINANCE_KEY="fake-binance-key"\n'
        'BINANCE_SECRET="fake-binance-secret"\n'
        'DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/1/test"\n'
        'DB_ID="admin@example.org"\n'
        'DB_PASSWORD="fake-db-password"\n'
        f"{env_extra}",
        encoding="utf-8",
    )
    env_file.chmod(0o600)

    notif_db = src_app / "notifications.sqlite3"
    _make_sqlite(notif_db, "notifications", "sample-notif")

    safe_db = src_app / "safe_orders.sqlite3"
    store = safe_retry.Store(safe_db)
    spot = ManagedSpot(store)
    round_step = lambda d: d.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
    strat = "DualLong|AUTO1|DEPLOY"
    life = f"{strat}|HL|1700000000|1"
    acct = "fake-acct"
    asset = spot_key("BINANCE", acct, "BTC")
    ev1, st1 = spot.enqueue(
        exchange="BINANCE",
        account=acct,
        base="BTC",
        quote="USDT",
        strategy_id=strat,
        lifecycle=life,
        signal_id=f"{life}|HL_ENTRY|ENTRY",
        order_name=f"HL_ENTRY|{life}|ENTRY",
        side="buy",
        amount=Decimal("0.012"),
    )
    assert st1 == "QUEUED"
    c1 = spot.claim(asset, round_step, Decimal("1.0"))
    assert c1 == (ev1, "buy", Decimal("0.012000"))
    spot.settle(
        c1[0],
        order_id="ord-1",
        filled=Decimal("0.0118"),
        base_fee=Decimal("0.00001"),
    )
    ev2, st2 = spot.enqueue(
        exchange="BINANCE",
        account=acct,
        base="BTC",
        quote="USDT",
        strategy_id=strat,
        lifecycle=life,
        signal_id=f"{life}|SL|FULL",
        order_name=f"HL_SL|{life}|SL",
        side="sell",
        amount=Decimal("0.0118"),
    )
    assert st2 == "QUEUED"
    del spot, store
    con = sqlite3.connect(str(safe_db))
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.execute("PRAGMA journal_mode=DELETE")
        con.commit()
    finally:
        con.close()
    safe_db.chmod(0o600)

    pb_bin = src_db / "pocketbase"
    pb_bin.write_bytes(b"#!/bin/sh\necho pocketbase version 0.16.6\n")
    pb_bin.chmod(0o600)
    seed_pb = tmp_path / "pb_seed.sqlite3"
    _make_sqlite(seed_pb, "pb_meta", "v0.16.6")
    seed_pb.replace(pb_data / "data.db")

    return backup, src_app, src_db, (asset, round_step, ev2)


def test_restore_preserves_env_notifications_safe_orders_and_pb_data(tmp_path: Path, monkeypatch):
    app = tmp_path / "target_app"
    db = tmp_path / "target_db"
    app.mkdir(mode=0o700)
    db.mkdir(mode=0o700)
    (db / "pocketbase").write_bytes(b"staged-pb-0.22.48")
    (db / "pocketbase").chmod(0o700)

    backup, src_app, src_db, (asset, round_step, ev2) = _create_consistent_backup(
        tmp_path, env_extra="MANAGED_SPOT_ENABLED=True\n"
    )

    monkeypatch.setattr(op, "APP", app)
    monkeypatch.setattr(op, "DB", db)
    monkeypatch.setattr(op, "_stage_ready", lambda: {"status": "STAGED_NOT_LIVE"})
    orig_ro = handoff._sqlite_read_only
    # conftest/sitecustomize audit guards forbid sqlite3.connect on any file named 'data.db';
    # keep full SQLite PRAGMA integrity_check active for notifications.sqlite3 & safe_orders.sqlite3.
    monkeypatch.setattr(
        handoff, "_sqlite_read_only", lambda p: None if Path(p).name == "data.db" else orig_ro(p)
    )

    res = op.restore(backup)
    assert res["state"] == "RESTORED_NOT_STARTED"
    assert res["safe_orders_preserved"] is True
    assert res["original_pocketbase_binary"] == "PRESERVED"

    for name in (".env", "notifications.sqlite3", "safe_orders.sqlite3"):
        assert hashlib.sha256((src_app / name).read_bytes()).digest() == hashlib.sha256(
            (app / name).read_bytes()
        ).digest()
    assert hashlib.sha256((src_db / "pb_data" / "data.db").read_bytes()).digest() == hashlib.sha256(
        (db / "pb_data" / "data.db").read_bytes()
    ).digest()

    assert (db / "pocketbase.stage-0.22.48").read_bytes() == b"staged-pb-0.22.48"
    assert (db / "pocketbase").read_bytes() == (src_db / "pocketbase").read_bytes()

    monkeypatch.setattr(
        op,
        "_start_services",
        lambda *, fresh, admin_email="", admin_password="", resume=False: {
            "state": "LOCAL_RUNNING_NO_PUBLIC_WEBHOOK",
            "fresh": fresh,
        },
    )
    act_res = op.activate_restored()
    assert act_res["state"] == "LOCAL_RUNNING_NO_PUBLIC_WEBHOOK"
    assert act_res["fresh"] is False

    (db / "pocketbase.stage-0.22.48").unlink()
    cmp_res = handoff.compare_restored_backup(src_app, app, src_db, db)
    assert cmp_res["api_key_file_preserved_byte_for_byte"] == handoff.PASS
    assert cmp_res["notifications_db_preserved_byte_for_byte"] == handoff.PASS
    assert cmp_res["safe_orders_db_preserved_byte_for_byte"] == handoff.PASS
    assert cmp_res["pocketbase_binary_and_data_bytes_equal"] == handoff.PASS
    assert cmp_res["restored_sqlite_integrity_check"] == handoff.PASS

    # Check queue & remaining balance restoration on restored safe_orders.sqlite3
    restored_spot = ManagedSpot(safe_retry.Store(app / "safe_orders.sqlite3"))
    queued = restored_spot.claim(asset, round_step, Decimal("0.01179"))
    assert queued == (ev2, "sell", Decimal("0.011790"))


def test_restore_blocks_existing_install_wal_and_corrupt_sqlite(tmp_path: Path, monkeypatch):
    app = tmp_path / "target_app"
    db = tmp_path / "target_db"
    app.mkdir(mode=0o700)
    db.mkdir(mode=0o700)
    (db / "pocketbase").write_bytes(b"staged")
    (db / "pocketbase").chmod(0o700)

    backup, src_app, _, _ = _create_consistent_backup(tmp_path)
    monkeypatch.setattr(op, "APP", app)
    monkeypatch.setattr(op, "DB", db)
    monkeypatch.setattr(op, "_stage_ready", lambda: {"status": "STAGED_NOT_LIVE"})
    orig_ro = handoff._sqlite_read_only
    monkeypatch.setattr(
        handoff, "_sqlite_read_only", lambda p: None if Path(p).name == "data.db" else orig_ro(p)
    )

    # Guard 1: existing .env blocks restore
    (app / ".env").write_text("EXISTING=1\n", encoding="utf-8")
    with pytest.raises(op.SetupBlocked, match="EXISTING_CONFIG_OR_SERVICE_PRESERVED"):
        op.restore(backup)
    (app / ".env").unlink()

    # Guard 2: existing pb_data blocks restore
    (db / "pb_data").mkdir(mode=0o700)
    with pytest.raises(op.SetupBlocked, match="POCKETBASE_DATA_ALREADY_PRESENT"):
        op.restore(backup)
    (db / "pb_data").rmdir()

    # Guard 3: uncheckpointed WAL blocks restore
    wal = src_app / "safe_orders.sqlite3-wal"
    wal.write_bytes(b"wal")
    wal.chmod(0o600)
    with pytest.raises(op.SetupBlocked, match="RESTORE_SNAPSHOT_WAL_UNCHECKPOINTED"):
        op.restore(backup)
    wal.unlink()

    # Guard 4: corrupt SQLite fails integrity check before copying
    (src_app / "safe_orders.sqlite3").write_bytes(b"not-a-valid-sqlite-database")
    with pytest.raises(handoff.PreserveBlocked, match="OFFLINE_SQLITE_INTEGRITY_FAILED"):
        op.restore(backup)


def test_release_handoff_inspect_source_77_manifest():
    res = handoff.inspect_source(ROOT)
    assert res["manifest_77"] == handoff.PASS
    assert res["manifest_entries"] == 77
    assert res["python3_10_original_pins"] == handoff.PASS
    assert len(res["release_sha"]) == 40


def test_fresh_env_managed_spot_explicit_opt_in(tmp_path: Path, monkeypatch):
    app = tmp_path / "app"
    db = tmp_path / "db"
    app.mkdir(mode=0o700)
    db.mkdir(mode=0o700)
    cfg = tmp_path / "poa-config.json"
    cfg.write_text(
        json.dumps(
            {
                "domain": "example.org",
                "db_admin_email": "admin@example.org",
                "credentials": {
                    "PASSWORD": "fake-tv-password",
                    "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/test",
                    "BITGET_KEY": "fake-bitget-key",
                    "BITGET_SECRET": "fake-bitget-secret",
                    "BITGET_PASSPHRASE": "fake-bitget-pass",
                },
            }
        ),
        encoding="utf-8",
    )
    cfg.chmod(0o600)
    monkeypatch.setattr(op, "APP", app)
    monkeypatch.setattr(op, "DB", db)
    monkeypatch.setattr(op, "_stage_ready", lambda: {"status": "STAGED_NOT_LIVE"})
    monkeypatch.setattr(op, "_legacy_binary_for_fresh", lambda: True)
    monkeypatch.setattr(
        op,
        "_start_services",
        lambda *, fresh, admin_email="", admin_password="", resume=False: {
            "state": "LOCAL_RUNNING_NO_PUBLIC_WEBHOOK",
            "fresh": fresh,
        },
    )

    op.fresh(cfg, managed_spot=True, managed_upbit=True, managed_bitget=True)
    env_text = (app / ".env").read_text(encoding="utf-8")
    assert "MANAGED_SPOT_ENABLED=true\n" in env_text
    assert "SAFE_RETRY_ENABLED=true\n" in env_text
    assert "ORDER_RECONCILIATION_ENABLED=true\n" in env_text
    assert "DUPLICATE_SIGNAL_PROTECTION=true\n" in env_text
    assert "PERSIST_ORDER_STATE=true\n" in env_text
    assert "UPBIT_SAFE_RETRY_ENABLED=true\n" in env_text
    assert "MANAGED_SPOT_BITGET_ENABLED=true\n" in env_text
    assert "MANAGED_SPOT_SIGNAL_TTL_SECONDS=120.0\n" in env_text
    assert "MANAGED_SPOT_SIGNAL_FUTURE_SKEW_SECONDS=30.0\n" in env_text
    assert "MANAGED_SPOT_ALLOW_MISSING_SIGNAL_SENT_AT=false\n" in env_text


def test_py312_requirements_overlay_exact_single_pin_and_guards(tmp_path: Path):
    before_bytes = (ROOT / "requirements.txt").read_bytes()
    out = tmp_path / "requirements-py312.txt"
    res = py312_requirements.create_overlay(out)
    assert res["python_target"] == "3.12"
    assert res["exact_pin_override"] == "pendulum==2.1.2 => pendulum==3.2.0"
    assert res["all_other_pins_unchanged"] is True
    assert res["original_requirements_modified"] is False
    lines = out.read_text(encoding="ascii").splitlines()
    assert len(lines) == 17
    assert "pendulum==3.2.0" in lines
    assert "pendulum==2.1.2" not in lines
    assert (ROOT / "requirements.txt").read_bytes() == before_bytes

    with pytest.raises(py312_requirements.CompatibilityBlocked, match="DO_NOT_WRITE_IN_REPOSITORY"):
        py312_requirements.create_overlay(ROOT / "requirements-py312.txt")
    with pytest.raises(py312_requirements.CompatibilityBlocked, match="OUTPUT_MUST_NOT_EXIST"):
        py312_requirements.create_overlay(out)


def test_turnkey_build_compact_no_secrets_matches_manifest_and_env_default():
    manifest_digest = hashlib.sha256((ROOT / "release_manifest_sha256.json").read_bytes()).hexdigest()
    commit = "b" * 40
    rendered = turnkey.create(commit)
    assert len(rendered.encode("utf-8")) <= 16000
    assert rendered.startswith("#cloud-config\n")
    data = yaml.safe_load(rendered)
    files = {entry["path"]: entry for entry in data["write_files"]}
    stage_input = json.loads(files["/root/poa-stage-input.json"]["content"])
    assert stage_input["install_mode"] == "NEW_SERVER_STAGE_ONLY"
    assert stage_input["repo_ref"] == commit
    assert stage_input["release_manifest_sha256"] == manifest_digest

    hashes = json.loads(files["/usr/local/lib/poa/verified_script_hashes.json"]["content"])
    assert set(hashes) == set(turnkey.SCRIPTS)
    for name, digest in hashes.items():
        expected = hashlib.sha256((ROOT / "deployment" / name).read_bytes()).hexdigest()
        assert digest == expected

    example = json.loads(files["/root/poa-config.example.json"]["content"])
    assert example["credentials"]["UPBIT_KEY"] == "CHANGE_ME_UPBIT_KEY"
    assert "MANAGED_SPOT_ENABLED=True" not in rendered
    assert "MANAGED_SPOT_ENABLED=true" not in rendered
