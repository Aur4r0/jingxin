"""W-08 manual_close & Batch A scoped manual intervention acceptance tests (M-01 through M-12).

All tests run completely offline against an isolated temporary SQLite database with
FakeAdapter overrides and strict assertions that legacy global app.exchange functions
(close_position, fetch_positions, get_exchange) are NEVER called.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.adapters.factory import (
    clear_adapter_factory_overrides,
    invalidate_adapter_cache,
    register_adapter_factory_override,
)
from app.config import encrypt_value
from app.exceptions import OrderUnknownError
from app.execution.context import build_execution_context
from app.main import AuthRequiredMiddleware, app
from app.models import (
    Base,
    ExecutionIntent,
    Position,
    RiskEvent,
    Strategy,
    SystemConfig,
    Trade,
    get_db,
)
from app.risk.emergency_service import EmergencyScope, EmergencyService, is_emergency_stopped
from app.runtime_status import clear_position_sync_provenance
from helpers import authenticated_client


def _make_wal_engine(db_path: str | Path):
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 10.0},
    )

    @event.listens_for(eng, "connect")
    def _set_pragmas(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=10000")
        cur.close()

    return eng


class _FakeScopedAdapter:
    """In-memory scoped adapter recording all calls for deterministic assertions."""

    def __init__(
        self,
        *,
        positions_sequence: list[list[dict]] | None = None,
        close_error: Exception | None = None,
        position_mode: str = "net_mode",
    ):
        self._positions_sequence = list(positions_sequence or [[]])
        self._pos_idx = 0
        self._close_error = close_error
        self.position_mode = position_mode

        self.fetch_positions_calls: list[str | None] = []
        self.close_calls: list[dict] = []
        self.cancel_tpsl_calls: list[tuple[str, str]] = []
        self.get_position_mode_calls: int = 0
        self.set_position_mode_calls: list[str] = []

    def fetch_positions(self, symbol: str | None = None) -> list[dict]:
        self.fetch_positions_calls.append(symbol)
        idx = min(self._pos_idx, len(self._positions_sequence) - 1)
        self._pos_idx += 1
        return list(self._positions_sequence[idx])

    def close_position(self, symbol: str, side: str, amount: Decimal, *, client_order_id: str = "") -> dict:
        self.close_calls.append({
            "symbol": symbol,
            "side": side,
            "amount": amount,
            "client_order_id": client_order_id,
        })
        if self._close_error is not None:
            raise self._close_error
        return {
            "id": f"ord-{len(self.close_calls)}",
            "price": 50000.0,
            "average": 50000.0,
            "fee": {"cost": 0.12},
        }

    def cancel_position_tpsl(self, symbol: str, side: str) -> int:
        self.cancel_tpsl_calls.append((symbol, side))
        return 2

    def fetch_pending_tpsl_map(self) -> dict:
        return {}

    def get_position_mode(self) -> str:
        self.get_position_mode_calls += 1
        return self.position_mode

    def set_position_mode(self, mode: str) -> str:
        self.set_position_mode_calls.append(mode)
        self.position_mode = mode
        return self.position_mode

    def close(self) -> None:
        pass


class ManualCloseScopeTests(unittest.TestCase):
    """Covers W-08 design document Section 4.3 M-01 through M-12."""

    def setUp(self):
        AuthRequiredMiddleware.login_attempts.clear()
        clear_adapter_factory_overrides()
        invalidate_adapter_cache()
        clear_position_sync_provenance()

        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "w08_test.db"
        self.engine = _make_wal_engine(self.db_path)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        def _override_get_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = _override_get_db
        self.client = authenticated_client()

        self._patch_engine_session = patch("app.engine.SessionLocal", self.Session)
        self._patch_models_session = patch("app.models.SessionLocal", self.Session)
        self._patch_legacy_close = patch(
            "app.exchange.close_position",
            side_effect=AssertionError("Global app.exchange.close_position must NEVER be called"),
        )
        self._patch_legacy_fetch = patch(
            "app.exchange.fetch_positions",
            side_effect=AssertionError("Global app.exchange.fetch_positions must NEVER be called"),
        )
        self._patch_legacy_get_ex = patch(
            "app.exchange.get_exchange",
            side_effect=AssertionError("Global app.exchange.get_exchange must NEVER be called"),
        )
        self._patch_engine_session.start()
        self._patch_models_session.start()
        self._patch_legacy_close.start()
        self._patch_legacy_fetch.start()
        self._patch_legacy_get_ex.start()

    def tearDown(self):
        self._patch_legacy_get_ex.stop()
        self._patch_legacy_fetch.stop()
        self._patch_legacy_close.stop()
        self._patch_models_session.stop()
        self._patch_engine_session.stop()
        app.dependency_overrides.pop(get_db, None)
        clear_adapter_factory_overrides()
        invalidate_adapter_cache()
        clear_position_sync_provenance()
        self.engine.dispose()
        self._tmpdir.cleanup()

    def _seed_dual_okx_config(self, *, okx_simulated: bool = False, config_revision: int = 1) -> tuple[str, str]:
        db = self.Session()
        try:
            cfg = SystemConfig(
                id=1,
                okx_simulated=okx_simulated,
                config_revision=config_revision,
                okx_sim_api_key_enc=encrypt_value("sim-api-key-001"),
                okx_sim_secret_key_enc=encrypt_value("sim-secret-001"),
                okx_sim_passphrase_enc=encrypt_value("sim-pass-001"),
                okx_api_key_enc=encrypt_value("live-api-key-001"),
                okx_secret_key_enc=encrypt_value("live-secret-001"),
                okx_passphrase_enc=encrypt_value("live-pass-001"),
            )
            db.add(cfg)
            db.commit()
            db.refresh(cfg)
            demo_ctx, _ = build_execution_context(cfg, exchange="okx", environment="demo")
            live_ctx, _ = build_execution_context(cfg, exchange="okx", environment="live")
            return demo_ctx.account_id, live_ctx.account_id
        finally:
            db.close()

    def _register_okx_adapters(self, demo_adapter: _FakeScopedAdapter, live_adapter: _FakeScopedAdapter):
        def _factory(ctx, creds, public_only=False):
            return demo_adapter if ctx.is_demo else live_adapter

        register_adapter_factory_override("okx", _factory)

    # ──────────── M-01: OKX explicit demo never touches live (RP-01) ────────────
    def test_m01_okx_explicit_demo_never_touches_live_or_legacy(self):
        demo_acct, _live_acct = self._seed_dual_okx_config(okx_simulated=False)
        db = self.Session()
        try:
            s_demo = Strategy(id=1, name="Demo-Strat", exchange="okx", execution_environment="demo", prompt_template="p")
            db.add(s_demo)
            db.flush()
            db.add(Position(
                exchange="okx", environment="demo", account_id=demo_acct,
                symbol="BTC-USDT-SWAP", side="long", size=5.0, avg_price=49000.0, strategy_id=1,
            ))
            db.commit()
        finally:
            db.close()

        demo_ad = _FakeScopedAdapter(positions_sequence=[
            [{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 5, "entryPrice": 49000.0}],
            [],  # post-close flat verification
            [],  # sync_positions refresh
        ])
        live_ad = _FakeScopedAdapter(positions_sequence=[
            [{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 99, "entryPrice": 49000.0}],
        ])
        self._register_okx_adapters(demo_ad, live_ad)

        resp = self.client.post("/api/positions/close", json={
            "symbol": "BTC-USDT-SWAP",
            "side": "long",
            "exchange": "okx",
            "environment": "demo",
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["trade_recorded"])
        self.assertEqual(body["environment"], "demo")
        self.assertEqual(body["account_id"], demo_acct)

        self.assertEqual(len(demo_ad.close_calls), 1)
        self.assertEqual(demo_ad.close_calls[0]["amount"], Decimal("5"))
        self.assertEqual(len(live_ad.close_calls), 0)

        db = self.Session()
        try:
            trades = db.query(Trade).all()
            self.assertEqual(len(trades), 1)
            self.assertEqual(trades[0].environment, "demo")
            self.assertEqual(trades[0].account_id, demo_acct)
            self.assertNotEqual(trades[0].account_id, "LEGACY")
            self.assertEqual(trades[0].strategy_id, 1)
        finally:
            db.close()

    # ──────────── M-02: Local Position cross-env & LEGACY isolation (RP-02) ────────────
    def test_m02_local_position_cross_env_and_legacy_isolation(self):
        demo_acct, live_acct = self._seed_dual_okx_config(okx_simulated=False)
        db = self.Session()
        try:
            db.add_all([
                Strategy(id=1, name="S-Demo", exchange="okx", execution_environment="demo", prompt_template="p"),
                Strategy(id=2, name="S-Live", exchange="okx", execution_environment="live", prompt_template="p"),
                Strategy(id=9, name="S-Legacy", exchange="okx", execution_environment="demo", prompt_template="p"),
            ])
            db.flush()
            db.add_all([
                Position(exchange="okx", environment="demo", account_id=demo_acct, symbol="BTC-USDT-SWAP", side="long", size=100.0, strategy_id=1),
                Position(exchange="LEGACY", environment="LEGACY", account_id="LEGACY", symbol="BTC-USDT-SWAP", side="long", size=50.0, strategy_id=9),
                Position(exchange="okx", environment="live", account_id=live_acct, symbol="BTC-USDT-SWAP", side="long", size=2.0, strategy_id=2),
            ])
            db.commit()
        finally:
            db.close()

        demo_ad = _FakeScopedAdapter(positions_sequence=[[{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 100}]])
        live_ad = _FakeScopedAdapter(positions_sequence=[
            [{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 2, "entryPrice": 51000.0}],
            [],
            [],
        ])
        self._register_okx_adapters(demo_ad, live_ad)

        resp = self.client.post("/api/positions/close", json={
            "symbol": "BTC-USDT-SWAP",
            "side": "long",
            "exchange": "okx",
            "environment": "live",
            "confirm_live": True,
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(len(live_ad.close_calls), 1)
        self.assertEqual(live_ad.close_calls[0]["amount"], Decimal("2"))
        self.assertEqual(len(demo_ad.close_calls), 0)

        db = self.Session()
        try:
            trades = db.query(Trade).all()
            self.assertEqual(len(trades), 1)
            self.assertEqual(trades[0].strategy_id, 2)
            self.assertEqual(trades[0].account_id, live_acct)
            self.assertEqual(trades[0].environment, "live")
            # demo & LEGACY local rows remain completely intact
            demo_pos = db.query(Position).filter(Position.account_id == demo_acct).all()
            legacy_pos = db.query(Position).filter(Position.account_id == "LEGACY").all()
            self.assertEqual(len(demo_pos), 1)
            self.assertEqual(demo_pos[0].size, 100.0)
            self.assertEqual(len(legacy_pos), 1)
            self.assertEqual(legacy_pos[0].size, 50.0)
        finally:
            db.close()

    # ──────────── M-03: Stale local row but exchange is flat -> 404 & scoped sync ────────────
    def test_m03_stale_local_row_when_exchange_flat_aborts_and_syncs_scope(self):
        demo_acct, live_acct = self._seed_dual_okx_config(okx_simulated=True)
        db = self.Session()
        try:
            db.add_all([
                Position(exchange="okx", environment="demo", account_id=demo_acct, symbol="BTC-USDT-SWAP", side="long", size=10.0),
                Position(exchange="okx", environment="live", account_id=live_acct, symbol="BTC-USDT-SWAP", side="long", size=3.0),
                Position(exchange="LEGACY", environment="LEGACY", account_id="LEGACY", symbol="BTC-USDT-SWAP", side="long", size=7.0),
            ])
            db.commit()
        finally:
            db.close()

        demo_ad = _FakeScopedAdapter(positions_sequence=[[], []])
        live_ad = _FakeScopedAdapter(positions_sequence=[[]])
        self._register_okx_adapters(demo_ad, live_ad)

        resp = self.client.post("/api/positions/close", json={
            "symbol": "BTC-USDT-SWAP",
            "side": "long",
            "exchange": "okx",
            "environment": "demo",
        })
        self.assertEqual(resp.status_code, 404, resp.text)
        self.assertEqual(len(demo_ad.close_calls), 0)
        self.assertEqual(len(live_ad.close_calls), 0)

        db = self.Session()
        try:
            # demo stale row cleaned by scoped sync; live & LEGACY untouched
            self.assertEqual(db.query(Position).filter(Position.account_id == demo_acct).count(), 0)
            self.assertEqual(db.query(Position).filter(Position.account_id == live_acct).count(), 1)
            self.assertEqual(db.query(Position).filter(Position.account_id == "LEGACY").count(), 1)
        finally:
            db.close()

    # ──────────── M-04: LEGACY position_id Fail-Closed ────────────
    def test_m04_legacy_position_id_fail_closed(self):
        self._seed_dual_okx_config(okx_simulated=True)
        db = self.Session()
        try:
            db.add(Position(
                id=99, exchange="LEGACY", environment="LEGACY", account_id="LEGACY",
                symbol="BTC-USDT-SWAP", side="long", size=5.0,
            ))
            db.commit()
        finally:
            db.close()

        demo_ad = _FakeScopedAdapter(positions_sequence=[[{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 5}]])
        live_ad = _FakeScopedAdapter(positions_sequence=[])
        self._register_okx_adapters(demo_ad, live_ad)

        resp = self.client.post("/api/positions/close", json={
            "symbol": "BTC-USDT-SWAP",
            "side": "long",
            "position_id": 99,
        })
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertIn("LEGACY", resp.json()["detail"])
        self.assertEqual(len(demo_ad.close_calls), 0)
        self.assertEqual(len(live_ad.close_calls), 0)

        db = self.Session()
        try:
            self.assertEqual(db.query(Trade).count(), 0)
        finally:
            db.close()

    # ──────────── M-05: Live implicit call & missing confirm_live Fail-Closed ────────────
    def test_m05_live_implicit_and_unconfirmed_fail_closed(self):
        self._seed_dual_okx_config(okx_simulated=False)
        demo_ad = _FakeScopedAdapter(positions_sequence=[[]])
        live_ad = _FakeScopedAdapter(positions_sequence=[[{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 2}]])
        self._register_okx_adapters(demo_ad, live_ad)

        # (a) Omitting environment while okx_simulated=False -> 409
        r1 = self.client.post("/api/positions/close", json={
            "symbol": "BTC-USDT-SWAP",
            "side": "long",
        })
        self.assertEqual(r1.status_code, 409, r1.text)

        # (b) Explicit environment="live" without confirm_live=True -> 409
        r2 = self.client.post("/api/positions/close", json={
            "symbol": "BTC-USDT-SWAP",
            "side": "long",
            "exchange": "okx",
            "environment": "live",
        })
        self.assertEqual(r2.status_code, 409, r2.text)
        self.assertIn("confirm_live=true", r2.json()["detail"])

        self.assertEqual(len(live_ad.close_calls), 0)
        self.assertEqual(len(live_ad.fetch_positions_calls), 0)
        self.assertEqual(len(demo_ad.close_calls), 0)

    # ──────────── M-06: Config revision & account_id TOCTOU protection (RP-03) ────────────
    def test_m06_config_revision_and_account_id_toctou_blocked(self):
        self._seed_dual_okx_config(okx_simulated=True, config_revision=2)
        demo_ad = _FakeScopedAdapter(positions_sequence=[[{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 2}]])
        live_ad = _FakeScopedAdapter(positions_sequence=[])
        self._register_okx_adapters(demo_ad, live_ad)

        # (a) Stale expected_config_revision
        r1 = self.client.post("/api/positions/close", json={
            "symbol": "BTC-USDT-SWAP",
            "side": "long",
            "exchange": "okx",
            "environment": "demo",
            "expected_config_revision": 1,
        })
        self.assertEqual(r1.status_code, 409, r1.text)

        # (b) Mismatched account_id after key rotation
        r2 = self.client.post("/api/positions/close", json={
            "symbol": "BTC-USDT-SWAP",
            "side": "long",
            "exchange": "okx",
            "environment": "demo",
            "account_id": "stale-old-account-id",
            "expected_config_revision": 2,
        })
        self.assertEqual(r2.status_code, 409, r2.text)

        self.assertEqual(len(demo_ad.close_calls), 0)
        self.assertEqual(len(demo_ad.fetch_positions_calls), 0)

    # ──────────── M-07: side normalization & invalid side rejection ────────────
    def test_m07_side_normalization_and_invalid_side_rejected(self):
        self._seed_dual_okx_config(okx_simulated=True)
        demo_ad = _FakeScopedAdapter(positions_sequence=[
            [{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 3}],
            [],
            [],
        ])
        live_ad = _FakeScopedAdapter(positions_sequence=[])
        self._register_okx_adapters(demo_ad, live_ad)

        # (b) Invalid side values rejected with 400
        for bad_side in ("buy", "invalid", ""):
            r_bad = self.client.post("/api/positions/close", json={
                "symbol": "BTC-USDT-SWAP",
                "side": bad_side,
                "exchange": "okx",
                "environment": "demo",
            })
            self.assertEqual(r_bad.status_code, 400, f"bad_side={bad_side!r}: {r_bad.text}")
        self.assertEqual(len(demo_ad.close_calls), 0)

        # (a) Uppercase "LONG" normalized to "long"
        r_ok = self.client.post("/api/positions/close", json={
            "symbol": "BTC-USDT-SWAP",
            "side": "LONG",
            "exchange": "okx",
            "environment": "demo",
        })
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertEqual(len(demo_ad.close_calls), 1)
        self.assertEqual(demo_ad.close_calls[0]["side"], "long")

    # ──────────── M-08: Scoped strategy attribution & unconditional RiskEvent audit ────────────
    def test_m08_scoped_strategy_attribution_and_unconditional_risk_event(self):
        demo_acct, live_acct = self._seed_dual_okx_config(okx_simulated=False)
        db = self.Session()
        try:
            db.add_all([
                Strategy(id=1, name="S-Demo-Short", exchange="okx", execution_environment="demo", prompt_template="p"),
                Strategy(id=2, name="S-Live-Long", exchange="okx", execution_environment="live", prompt_template="p"),
            ])
            db.flush()
            # Only demo short & live long open trades exist; NO live short open trade
            db.add_all([
                Trade(
                    strategy_id=1, symbol="BTC-USDT-SWAP", side="short", action="open",
                    price=50000.0, quantity=1.0, exchange="okx", environment="demo", account_id=demo_acct,
                ),
                Trade(
                    strategy_id=2, symbol="BTC-USDT-SWAP", side="long", action="open",
                    price=50000.0, quantity=1.0, exchange="okx", environment="live", account_id=live_acct,
                ),
            ])
            db.commit()
        finally:
            db.close()

        demo_ad = _FakeScopedAdapter(positions_sequence=[[]])
        live_ad = _FakeScopedAdapter(positions_sequence=[
            [{"symbol": "BTC/USDT:USDT", "side": "short", "contracts": 4}],
            [],
            [],
        ])
        self._register_okx_adapters(demo_ad, live_ad)

        resp = self.client.post("/api/positions/close", json={
            "symbol": "BTC-USDT-SWAP",
            "side": "short",
            "exchange": "okx",
            "environment": "live",
            "confirm_live": True,
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertFalse(body["trade_recorded"])

        db = self.Session()
        try:
            close_trades = db.query(Trade).filter(Trade.action == "close").all()
            self.assertEqual(len(close_trades), 0)

            events = db.query(RiskEvent).filter(RiskEvent.event_type == "manual_close").all()
            self.assertEqual(len(events), 1)
            ev = events[0]
            self.assertEqual(ev.exchange, "okx")
            self.assertEqual(ev.environment, "live")
            self.assertEqual(ev.account_id, live_acct)
            self.assertEqual(ev.symbol, "BTC-USDT-SWAP")
            self.assertIsNone(ev.strategy_id)
            self.assertEqual(ev.severity, "critical")
        finally:
            db.close()

    # ──────────── M-09: OrderUnknownError returns 202 UNKNOWN, writes critical RiskEvent, keeps TP/SL ────────────
    def test_m09_order_unknown_error_returns_unknown_and_keeps_tpsl(self):
        demo_acct, _ = self._seed_dual_okx_config(okx_simulated=True)
        demo_ad = _FakeScopedAdapter(
            positions_sequence=[[{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 2}]],
            close_error=OrderUnknownError("network timeout"),
        )
        live_ad = _FakeScopedAdapter(positions_sequence=[[]])
        self._register_okx_adapters(demo_ad, live_ad)

        resp = self.client.post("/api/positions/close", json={
            "symbol": "BTC-USDT-SWAP",
            "side": "long",
            "exchange": "okx",
            "environment": "demo",
            "idempotency_key": "idem-timeout-01",
        })
        self.assertEqual(resp.status_code, 202, resp.text)
        body = resp.json()
        self.assertEqual(body["status"], "UNKNOWN")
        self.assertIn("切勿盲目重复平仓", body["message"])
        self.assertEqual(len(demo_ad.cancel_tpsl_calls), 0)

        db = self.Session()
        try:
            events = db.query(RiskEvent).filter(RiskEvent.event_type == "manual_close_unknown").all()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].severity, "critical")
            self.assertEqual(events[0].account_id, demo_acct)
        finally:
            db.close()

    # ──────────── M-10: Flat cancels TP/SL vs partial fill preserves TP/SL with warning ────────────
    def test_m10_tpsl_cleanup_only_when_confirmed_flat(self):
        self._seed_dual_okx_config(okx_simulated=True)

        # (a) Confirmed flat after close -> cancels TP/SL
        demo_flat = _FakeScopedAdapter(positions_sequence=[
            [{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 2}],
            [],  # post-close check: flat
            [],  # sync_positions
        ])
        self._register_okx_adapters(demo_flat, _FakeScopedAdapter())

        r_flat = self.client.post("/api/positions/close", json={
            "symbol": "BTC-USDT-SWAP",
            "side": "long",
            "exchange": "okx",
            "environment": "demo",
        })
        self.assertEqual(r_flat.status_code, 200, r_flat.text)
        self.assertEqual(demo_flat.cancel_tpsl_calls, [("BTC-USDT-SWAP", "long")])
        self.assertEqual(r_flat.json()["canceled_tpsl"], 2)

        # (b) Remaining 1.0 contract after close -> preserves TP/SL and warns
        demo_partial = _FakeScopedAdapter(positions_sequence=[
            [{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 2}],
            [{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1}],  # still open!
            [{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1}],
        ])
        self._register_okx_adapters(demo_partial, _FakeScopedAdapter())

        r_partial = self.client.post("/api/positions/close", json={
            "symbol": "BTC-USDT-SWAP",
            "side": "long",
            "exchange": "okx",
            "environment": "demo",
        })
        self.assertEqual(r_partial.status_code, 200, r_partial.text)
        self.assertEqual(demo_partial.cancel_tpsl_calls, [])
        self.assertEqual(r_partial.json()["canceled_tpsl"], 0)
        self.assertIn("已保留原有保护单", r_partial.json()["warning"])

    # ──────────── M-11: PUT /api/system/position-mode scoped & Fail-Closed on live ────────────
    def test_m11_position_mode_scoped_and_fail_closed_on_live(self):
        demo_acct, _live_acct = self._seed_dual_okx_config(okx_simulated=False, config_revision=3)
        demo_ad = _FakeScopedAdapter(position_mode="net_mode")
        live_ad = _FakeScopedAdapter(position_mode="net_mode")
        self._register_okx_adapters(demo_ad, live_ad)

        # (a) Explicit environment="demo" modifies ONLY demo adapter
        r_demo = self.client.put("/api/system/position-mode", json={
            "mode": "long_short_mode",
            "environment": "demo",
            "expected_config_revision": 3,
        })
        self.assertEqual(r_demo.status_code, 200, r_demo.text)
        self.assertEqual(r_demo.json()["environment"], "demo")
        self.assertEqual(r_demo.json()["account_id"], demo_acct)
        self.assertEqual(demo_ad.set_position_mode_calls, ["long_short_mode"])
        self.assertEqual(live_ad.set_position_mode_calls, [])

        # (b) Omitting environment while okx_simulated=False -> Fail-Closed 409
        r_implicit = self.client.put("/api/system/position-mode", json={
            "mode": "long_short_mode",
        })
        self.assertEqual(r_implicit.status_code, 409, r_implicit.text)
        self.assertEqual(live_ad.set_position_mode_calls, [])

        # Stale config_revision also blocked with 409
        r_stale = self.client.put("/api/system/position-mode", json={
            "mode": "net_mode",
            "environment": "demo",
            "expected_config_revision": 1,
        })
        self.assertEqual(r_stale.status_code, 409, r_stale.text)

    # ──────────── M-12: POST /api/risk/resume scoped isolation ────────────
    def test_m12_risk_resume_scoped_isolation_preserves_live_lock(self):
        self._seed_dual_okx_config(okx_simulated=True)
        db = self.Session()
        try:
            svc = EmergencyService()
            svc.pause_trading(
                db,
                scope=EmergencyScope(exchanges=("okx",), environment="demo", all_configured_accounts=False),
                reason="pause demo",
            )
            svc.pause_trading(
                db,
                scope=EmergencyScope(exchanges=("okx",), environment="live", all_configured_accounts=False),
                reason="pause live",
            )
            self.assertTrue(is_emergency_stopped(db, exchange="okx", environment="demo")[0])
            self.assertTrue(is_emergency_stopped(db, exchange="okx", environment="live")[0])
        finally:
            db.close()

        # Resume ONLY okx/demo
        r_resume = self.client.post("/api/risk/resume", json={
            "exchanges": ["okx"],
            "environment": "demo",
            "clear_all": False,
        })
        self.assertEqual(r_resume.status_code, 200, r_resume.text)
        body = r_resume.json()
        self.assertTrue(body["emergency_stop_active"])

        db = self.Session()
        try:
            demo_stopped, _ = is_emergency_stopped(db, exchange="okx", environment="demo")
            live_stopped, _ = is_emergency_stopped(db, exchange="okx", environment="live")
            self.assertFalse(demo_stopped)
            self.assertTrue(live_stopped)
        finally:
            db.close()

    # ──────────── B-01 Regression 1: global lock split -> env=None -> demo resume preserves live lock ────────────
    def test_m12_b01_global_split_then_exchange_demo_resume_preserves_live(self):
        self._seed_dual_okx_config(okx_simulated=True)
        db = self.Session()
        try:
            svc = EmergencyService()
            svc.pause_trading(
                db,
                scope=EmergencyScope(all_configured_accounts=True),
                reason="global pause",
            )
        finally:
            db.close()

        # First resume okx (no environment) -> leaves binance/bybit with environment=None
        r1 = self.client.post("/api/risk/resume", json={"exchanges": ["okx"], "clear_all": False})
        self.assertEqual(r1.status_code, 200, r1.text)
        # Second resume binance/demo ONLY -> binance/live, bybit/demo, bybit/live MUST remain locked
        r2 = self.client.post("/api/risk/resume", json={
            "exchanges": ["binance"],
            "environment": "demo",
            "clear_all": False,
        })
        self.assertEqual(r2.status_code, 200, r2.text)

        db = self.Session()
        try:
            self.assertFalse(is_emergency_stopped(db, exchange="binance", environment="demo")[0])
            self.assertTrue(is_emergency_stopped(db, exchange="binance", environment="live")[0])
            self.assertTrue(is_emergency_stopped(db, exchange="bybit", environment="demo")[0])
            self.assertTrue(is_emergency_stopped(db, exchange="bybit", environment="live")[0])
        finally:
            db.close()

    # ──────────── B-01 Regression 2: global lock split -> env=None -> env-only demo resume preserves live ────────────
    def test_m12_b01_global_split_then_env_only_demo_resume_preserves_live(self):
        self._seed_dual_okx_config(okx_simulated=True)
        db = self.Session()
        try:
            svc = EmergencyService()
            svc.pause_trading(
                db,
                scope=EmergencyScope(all_configured_accounts=True),
                reason="global pause",
            )
        finally:
            db.close()

        r1 = self.client.post("/api/risk/resume", json={"exchanges": ["okx"], "clear_all": False})
        self.assertEqual(r1.status_code, 200, r1.text)
        r2 = self.client.post("/api/risk/resume", json={"environment": "demo", "clear_all": False})
        self.assertEqual(r2.status_code, 200, r2.text)

        db = self.Session()
        try:
            self.assertFalse(is_emergency_stopped(db, exchange="binance", environment="demo")[0])
            self.assertFalse(is_emergency_stopped(db, exchange="bybit", environment="demo")[0])
            self.assertTrue(is_emergency_stopped(db, exchange="binance", environment="live")[0])
            self.assertTrue(is_emergency_stopped(db, exchange="bybit", environment="live")[0])
        finally:
            db.close()

    # ──────────── B-01 Regression 3: single account_id resume never clears account_id=None lock ────────────
    def test_m12_b01_single_account_resume_does_not_clear_all_accounts_scope(self):
        self._seed_dual_okx_config(okx_simulated=True)
        db = self.Session()
        try:
            svc = EmergencyService()
            svc.pause_trading(
                db,
                scope=EmergencyScope(exchanges=("okx",), environment="live", account_id=None, all_configured_accounts=False),
                reason="live all-accounts pause",
            )
        finally:
            db.close()

        r1 = self.client.post("/api/risk/resume", json={
            "exchanges": ["okx"],
            "environment": "live",
            "account_id": "acct-A",
            "clear_all": False,
        })
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertTrue(r1.json()["emergency_stop_active"])

        db = self.Session()
        try:
            self.assertTrue(is_emergency_stopped(db, exchange="okx", environment="live")[0])
            self.assertTrue(is_emergency_stopped(db, exchange="okx", environment="live", account_id="acct-A")[0])
            self.assertTrue(is_emergency_stopped(db, exchange="okx", environment="live", account_id="acct-B")[0])
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
