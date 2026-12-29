"""Deterministic concurrency tests for P0-01: Emergency Stop Race Condition."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from decimal import Decimal
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.base import ExchangeAdapter, MarketSpecs
from app.execution.context import ExecutionContext, VenueCredentials
from app.execution.result import ExecutionStatus
from app.execution.runner import execute_close_with_adapter, execute_open_with_adapter
from app.models import Base, ExecutionIntent, RiskEvent, Strategy, StrategyLog, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.risk.emergency_service import EmergencyScope, EmergencyService, is_emergency_stopped
from app.time_utils import utc_now


def _make_candles(n: int = 40, base_price: float = 100.0) -> list[list[float]]:
    out = []
    ts = 1700000000000
    for i in range(n):
        px = base_price + (i % 3) * 0.2
        out.append([ts + i * 900_000, px, px + 0.5, px - 0.5, px, 1000.0])
    return out


class _RaceFakeAdapter(ExchangeAdapter):
    exchange_name = "okx"

    def __init__(self, ctx, creds, *, hooks=None, place_order_result=None, fetch_order_result=None):
        super().__init__(ctx, creds)
        self.hooks = hooks or {}
        self.place_order_result = place_order_result or {
            "id": "ord-1",
            "status": "closed",
            "filled": 1.0,
            "amount": 1.0,
            "average": 100.0,
            "fee": {"cost": 0.05},
        }
        self.fetch_order_result = fetch_order_result
        self.placed_orders: list[dict] = []
        self.closed_orders: list[dict] = []
        self.tpsl_calls: list[dict] = []
        self.cancel_open_calls: list[dict] = []
        self.positions: list[dict] = []

    def _fire(self, name: str):
        fn = self.hooks.get(name)
        if fn:
            fn()

    def fetch_balance(self):
        return {"total": {"USDT": 10000.0}, "free": {"USDT": 10000.0}}

    def fetch_positions(self, symbol=None):
        self._fire("fetch_positions")
        return list(self.positions)

    def fetch_open_orders(self, symbol=None):
        self._fire("fetch_open_orders")
        return []

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        self._fire("fetch_order")
        if self.fetch_order_result is not None:
            return dict(self.fetch_order_result)
        return dict(self.place_order_result)

    def fetch_recent_fills(self, symbol, *, since_ms=None, limit=100):
        return []

    def fetch_ticker(self, symbol):
        self._fire("fetch_ticker")
        return {"last": 100.0}

    def fetch_ohlcv(self, symbol, timeframe="15m", limit=200, since=None):
        self._fire("fetch_ohlcv")
        return _make_candles(40, 100.0)

    def get_market_specs(self, symbol):
        return MarketSpecs(
            exchange="okx",
            symbol="BTC-USDT-SWAP",
            ccxt_symbol="BTC/USDT:USDT",
            base_currency="BTC",
            quote_currency="USDT",
            settle_currency="USDT",
            contract_type="linear",
            contract_size=Decimal("1"),
            tick_size=Decimal("0.1"),
            step_size=Decimal("0.1"),
            min_amount=Decimal("0.1"),
        )

    def set_leverage(self, symbol, leverage, side="long"):
        return None

    def place_order(self, symbol, side, amount, leverage, *, client_order_id="", reduce_only=False):
        self._fire("place_order_before")
        self.placed_orders.append({
            "symbol": symbol,
            "side": side,
            "amount": amount,
            "client_order_id": client_order_id,
            "reduce_only": reduce_only,
        })
        self._fire("place_order_during")
        return dict(self.place_order_result)

    def close_position(self, symbol, side, amount, *, client_order_id=""):
        self.closed_orders.append({"symbol": symbol, "side": side, "amount": amount})
        self.positions = []
        return {"id": "close-1", "status": "closed", "filled": float(amount), "average": 100.0, "fee": {"cost": 0.02}}

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price):
        self.tpsl_calls.append({"symbol": symbol, "side": side, "size": size, "tp": tp_price, "sl": sl_price})
        return {"tp_order_id": "tp-1", "sl_order_id": "sl-1", "errors": []}

    def cancel_position_tpsl(self, symbol, side):
        return 1

    def cancel_open_orders(self, symbol=None, *, entry_only=False):
        self.cancel_open_calls.append({"symbol": symbol, "entry_only": entry_only})
        return 1


class EmergencyStopRaceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(self._tmp.name, "race.db")
        self.engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        account_risk_coordinator.clear_all()
        if hasattr(account_risk_coordinator, "clear_emergency_stop"):
            account_risk_coordinator.clear_emergency_stop()

        db = self.Session()
        db.add(SystemConfig(id=1, emergency_stop_active=False))
        s = Strategy(
            name="RaceTest",
            enabled=True,
            exchange="okx",
            execution_environment="demo",
            live_enabled=False,
            prompt_template="test {symbol}",
            symbols_json='["BTC-USDT-SWAP"]',
            position_usdt=100.0,
            leverage=2,
            use_ai=True,
        )
        db.add(s)
        db.commit()
        self.strategy_id = s.id
        db.close()

        self.ctx = ExecutionContext(
            exchange="okx",
            environment="demo",
            account_id="acct-race-1",
            strategy_id=self.strategy_id,
            execution_id="execrace001",
            config_version="v1",
            started_at=utc_now(),
        )
        self.creds = VenueCredentials(
            exchange="okx",
            environment="demo",
            api_key="k",
            secret="s",
            passphrase="p",
            proxy="",
            account_id="acct-race-1",
            config_version="v1",
        )

    def tearDown(self):
        bg_errors = getattr(self, "_bg_errors", [])
        account_risk_coordinator.clear_all()
        if hasattr(account_risk_coordinator, "clear_emergency_stop"):
            account_risk_coordinator.clear_emergency_stop()
        self.engine.dispose()
        self._tmp.cleanup()
        self.assertEqual(bg_errors, [], f"Background emergency stop thread(s) raised: {bg_errors}")

    def _trigger_stop_in_thread(self, entered: threading.Event, stopped: threading.Event):
        if not hasattr(self, "_bg_errors"):
            self._bg_errors = []

        def _worker():
            entered.wait(timeout=5)
            db2 = self.Session()
            try:
                svc = EmergencyService()
                svc.pause_trading(
                    db2,
                    scope=EmergencyScope(exchanges=("okx",), environment="demo", all_configured_accounts=False),
                    reason="并发测试触发紧急停止",
                )
            except BaseException as exc:
                self._bg_errors.append(exc)
            finally:
                db2.close()
                stopped.set()

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        return t

    def test_01_emergency_stop_during_market_data_fetch_blocks_open(self):
        from app.engine import _run_strategy_for_symbol

        entered = threading.Event()
        stopped = threading.Event()
        t = self._trigger_stop_in_thread(entered, stopped)

        def on_ohlcv():
            entered.set()
            stopped.wait(timeout=5)

        adapter = _RaceFakeAdapter(self.ctx, self.creds, hooks={"fetch_ohlcv": on_ohlcv})
        db = self.Session()
        try:
            strat = db.query(Strategy).filter(Strategy.id == self.strategy_id).one()
            # Pre-load SystemConfig in same session to simulate stale ORM cache!
            _ = db.query(SystemConfig).first()
            with patch("app.engine.call_ai", return_value={
                "action": "long", "confidence": 90, "reasoning": "go",
                "tp_price": 110.0, "sl_price": 95.0,
            }):
                res = _run_strategy_for_symbol(
                    db, strat, "BTC-USDT-SWAP", 10000.0, 10000.0, [],
                    context=self.ctx, adapter=adapter,
                )
        finally:
            db.close()
            t.join(timeout=5)

        self.assertEqual(res.status, ExecutionStatus.RISK_REJECTED)
        self.assertEqual(len(adapter.placed_orders), 0)

    def test_02_emergency_stop_during_ai_inference_blocks_open(self):
        from app.engine import _run_strategy_for_symbol

        entered = threading.Event()
        stopped = threading.Event()
        t = self._trigger_stop_in_thread(entered, stopped)

        def fake_ai(strategy, prompt):
            entered.set()
            stopped.wait(timeout=5)
            return {"action": "long", "confidence": 90, "reasoning": "go", "tp_price": 110.0, "sl_price": 95.0}

        adapter = _RaceFakeAdapter(self.ctx, self.creds)
        db = self.Session()
        try:
            strat = db.query(Strategy).filter(Strategy.id == self.strategy_id).one()
            _ = db.query(SystemConfig).first()
            with patch("app.engine.call_ai", side_effect=fake_ai):
                res = _run_strategy_for_symbol(
                    db, strat, "BTC-USDT-SWAP", 10000.0, 10000.0, [],
                    context=self.ctx, adapter=adapter,
                )
        finally:
            db.close()
            t.join(timeout=5)

        self.assertEqual(res.status, ExecutionStatus.RISK_REJECTED)
        self.assertEqual(len(adapter.placed_orders), 0)

    def test_03_emergency_stop_during_fetch_open_orders_blocks_open(self):
        entered = threading.Event()
        stopped = threading.Event()
        t = self._trigger_stop_in_thread(entered, stopped)

        def on_open_orders():
            entered.set()
            stopped.wait(timeout=5)

        adapter = _RaceFakeAdapter(self.ctx, self.creds, hooks={"fetch_open_orders": on_open_orders})
        db = self.Session()
        try:
            strat = db.query(Strategy).filter(Strategy.id == self.strategy_id).one()
            log = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")
            res = execute_open_with_adapter(
                db, context=self.ctx, adapter=adapter, strategy=strat,
                symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=10000.0,
                live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0,
                confidence=90, signal_candle_ts=1700000000,
            )
        finally:
            db.close()
            t.join(timeout=5)

        self.assertEqual(res.status, ExecutionStatus.RISK_REJECTED)
        self.assertEqual(len(adapter.placed_orders), 0)
        self.assertEqual(account_risk_coordinator.reserved_notional(self.ctx.account_scope_key), Decimal("0"))

    def test_04_emergency_stop_after_risk_reservation_blocks_open(self):
        entered = threading.Event()
        stopped = threading.Event()
        t = self._trigger_stop_in_thread(entered, stopped)

        orig_reserve = account_risk_coordinator.reserve

        def hooked_reserve(*args, **kwargs):
            r = orig_reserve(*args, **kwargs)
            entered.set()
            stopped.wait(timeout=5)
            return r

        adapter = _RaceFakeAdapter(self.ctx, self.creds)
        db = self.Session()
        try:
            strat = db.query(Strategy).filter(Strategy.id == self.strategy_id).one()
            log = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")
            with patch.object(account_risk_coordinator, "reserve", side_effect=hooked_reserve):
                res = execute_open_with_adapter(
                    db, context=self.ctx, adapter=adapter, strategy=strat,
                    symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=10000.0,
                    live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0,
                    confidence=90, signal_candle_ts=1700000001,
                )
        finally:
            db.close()
            t.join(timeout=5)

        self.assertEqual(res.status, ExecutionStatus.RISK_REJECTED)
        self.assertEqual(len(adapter.placed_orders), 0)
        self.assertEqual(account_risk_coordinator.reserved_notional(self.ctx.account_scope_key), Decimal("0"))

    def test_05_emergency_stop_right_before_final_submit_blocks_open(self):
        from app.execution.order_service import order_service

        entered = threading.Event()
        stopped = threading.Event()
        t = self._trigger_stop_in_thread(entered, stopped)

        orig_get_or_create = order_service.get_or_create_intent

        def hooked_intent(*args, **kwargs):
            res = orig_get_or_create(*args, **kwargs)
            entered.set()
            stopped.wait(timeout=5)
            return res

        adapter = _RaceFakeAdapter(self.ctx, self.creds)
        db = self.Session()
        try:
            strat = db.query(Strategy).filter(Strategy.id == self.strategy_id).one()
            log = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")
            with patch.object(order_service, "get_or_create_intent", side_effect=hooked_intent):
                res = execute_open_with_adapter(
                    db, context=self.ctx, adapter=adapter, strategy=strat,
                    symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=10000.0,
                    live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0,
                    confidence=90, signal_candle_ts=1700000002,
                )
        finally:
            db.close()
            t.join(timeout=5)

        self.assertEqual(res.status, ExecutionStatus.RISK_REJECTED)
        self.assertEqual(len(adapter.placed_orders), 0)
        self.assertEqual(account_risk_coordinator.reserved_notional(self.ctx.account_scope_key), Decimal("0"))

    def test_06_emergency_stop_during_order_submission_tracks_inflight_and_protects(self):
        entered = threading.Event()
        stopped = threading.Event()
        stop_report = {}

        bg_errors: list[BaseException] = []

        def _worker():
            entered.wait(timeout=5)
            db2 = self.Session()
            try:
                svc = EmergencyService()
                stop_report.update(svc.pause_trading(
                    db2,
                    scope=EmergencyScope(exchanges=("okx",), environment="demo", all_configured_accounts=False),
                    reason="在途下单期间触发紧急停止",
                ))
            except BaseException as exc:
                bg_errors.append(exc)
            finally:
                db2.close()
                stopped.set()

        t = threading.Thread(target=_worker, daemon=True)
        t.start()

        def on_place_during():
            entered.set()
            stopped.wait(timeout=5)

        adapter = _RaceFakeAdapter(self.ctx, self.creds, hooks={"place_order_during": on_place_during})
        db = self.Session()
        try:
            strat = db.query(Strategy).filter(Strategy.id == self.strategy_id).one()
            log = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")
            res = execute_open_with_adapter(
                db, context=self.ctx, adapter=adapter, strategy=strat,
                symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=10000.0,
                live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0,
                confidence=90, signal_candle_ts=1700000003,
            )
            events = db.query(RiskEvent).filter(RiskEvent.event_type == "emergency_inflight_reconcile").all()
        finally:
            db.close()
            t.join(timeout=5)

        # Order was already in-flight -> filled qty MUST still be protected and reconciled!
        self.assertFalse(t.is_alive(), "Background emergency stop thread did not exit")
        self.assertEqual(bg_errors, [], f"Background thread raised: {bg_errors}")
        self.assertEqual(len(adapter.placed_orders), 1)
        self.assertEqual(len(adapter.tpsl_calls), 1)
        self.assertGreaterEqual(len(stop_report.get("in_flight_orders", [])), 1)
        self.assertGreaterEqual(len(events), 1)
        self.assertEqual(res.status, ExecutionStatus.SUCCESS)

    def test_07_emergency_stop_after_partial_fill_cancels_remaining_and_protects_filled(self):
        entered = threading.Event()
        stopped = threading.Event()
        t = self._trigger_stop_in_thread(entered, stopped)

        def on_place_during():
            entered.set()
            stopped.wait(timeout=5)

        partial_order = {
            "id": "ord-partial-1",
            "status": "open",
            "filled": 0.4,
            "amount": 1.0,
            "average": 100.0,
            "fee": {"cost": 0.02},
        }
        adapter = _RaceFakeAdapter(
            self.ctx, self.creds,
            hooks={"place_order_during": on_place_during},
            place_order_result=partial_order,
            fetch_order_result={
                "id": "ord-partial-1",
                "status": "canceled",
                "filled": 0.4,
                "amount": 1.0,
                "average": 100.0,
                "fee": {"cost": 0.02},
            },
        )
        db = self.Session()
        try:
            strat = db.query(Strategy).filter(Strategy.id == self.strategy_id).one()
            log = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")
            res = execute_open_with_adapter(
                db, context=self.ctx, adapter=adapter, strategy=strat,
                symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=10000.0,
                live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0,
                confidence=90, signal_candle_ts=1700000004,
            )
        finally:
            db.close()
            t.join(timeout=5)

        # Remaining open order must be cancelled, filled 0.4 must be protected, status must NOT be SUCCESS
        self.assertEqual(len(adapter.cancel_open_calls), 1)
        self.assertEqual(len(adapter.tpsl_calls), 1)
        self.assertEqual(adapter.tpsl_calls[0]["size"], Decimal("0.4"))
        self.assertEqual(res.status, ExecutionStatus.PARTIAL_SUCCESS)

    def test_08_normal_reduce_only_close_allowed_during_emergency_stop(self):
        db = self.Session()
        try:
            EmergencyService().pause_trading(
                db,
                scope=EmergencyScope(exchanges=("okx",), environment="demo", all_configured_accounts=False),
                reason="紧急停止",
            )
            strat = db.query(Strategy).filter(Strategy.id == self.strategy_id).one()
            db.add(ExecutionIntent(
                intent_id="open-em-long-1",
                idempotency_key="idem-em-long-1",
                client_order_id="jxOemlong1",
                exchange=self.ctx.exchange,
                environment=self.ctx.environment,
                account_id=self.ctx.account_id,
                strategy_id=strat.id,
                symbol="BTC-USDT-SWAP",
                action="open_long",
                side="long",
                order_state="FILLED",
                protection_state="PROTECTED",
                requested_quantity="1.0",
                filled_quantity="1.0",
            ))
            db.commit()
            adapter = _RaceFakeAdapter(self.ctx, self.creds)
            adapter.positions = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 1.0}]
            log = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")
            res = execute_close_with_adapter(
                db, context=self.ctx, adapter=adapter, strategy=strat,
                symbol="BTC-USDT-SWAP", side="long",
                live_positions=list(adapter.positions), log=log,
            )
        finally:
            db.close()

        self.assertEqual(res.status, ExecutionStatus.SUCCESS)
        self.assertEqual(len(adapter.closed_orders), 1)

    def test_09_subsequent_different_scope_stop_does_not_overwrite_previous_scope(self):
        db = self.Session()
        try:
            svc = EmergencyService()
            svc.pause_trading(
                db,
                scope=EmergencyScope(exchanges=("okx",), environment="live", all_configured_accounts=False),
                reason="停止 OKX 实盘",
            )
            svc.pause_trading(
                db,
                scope=EmergencyScope(exchanges=("bybit",), environment="demo", all_configured_accounts=False),
                reason="停止 Bybit 模拟盘",
            )
            okx_stopped, _ = is_emergency_stopped(db, exchange="okx", environment="live", account_id="acct-1")
            bybit_stopped, _ = is_emergency_stopped(db, exchange="bybit", environment="demo", account_id="acct-2")
            binance_stopped, _ = is_emergency_stopped(db, exchange="binance", environment="demo", account_id="acct-3")
        finally:
            db.close()

        self.assertTrue(okx_stopped, "OKX live stop must NOT be overwritten by Bybit demo stop")
        self.assertTrue(bybit_stopped)
        self.assertFalse(binance_stopped)


if __name__ == "__main__":
    unittest.main()
