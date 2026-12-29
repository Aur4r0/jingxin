"""Tests for P0-02: Reverse close must be confirmed complete before opening opposite position."""

from __future__ import annotations

import os
import tempfile
import unittest
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.base import ExchangeAdapter, MarketSpecs
from app.exceptions import ExchangeConnectionError, OrderUnknownError
from app.execution.context import ExecutionContext, VenueCredentials
from app.execution.result import ExecutionStatus
from app.execution.runner import execute_open_with_adapter
from app.models import Base, ExecutionIntent, Strategy, StrategyLog, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.time_utils import utc_now


class _ReverseCloseFakeAdapter(ExchangeAdapter):
    exchange_name = "okx"

    def __init__(
        self,
        ctx,
        creds,
        *,
        initial_positions=None,
        open_orders=None,
        position_mode="net_mode",
        close_behavior="full",  # full | partial | zero | canceled | timeout | post_fetch_timeout | lag
        balance_after_close=10000.0,
    ):
        super().__init__(ctx, creds)
        self.positions = list(initial_positions or [])
        self.open_orders = list(open_orders or [])
        self.position_mode = position_mode
        self.close_behavior = close_behavior
        self.balance_after_close = balance_after_close
        self.close_calls: list[dict] = []
        self.place_calls: list[dict] = []
        self.cancel_tpsl_calls: list[tuple[str, str]] = []
        self.cancel_open_calls: list[dict] = []
        self.balance_calls = 0
        self._last_close_order: dict | None = None

    def get_position_mode(self):
        return self.position_mode

    def fetch_balance(self):
        self.balance_calls += 1
        eq = self.balance_after_close if self.close_calls else 10000.0
        return {"total": {"USDT": eq}, "free": {"USDT": eq}}

    def fetch_positions(self, symbol=None):
        if self.close_behavior == "post_fetch_timeout" and self.close_calls:
            raise ExchangeConnectionError("positions query timeout")
        return list(self.positions)

    def fetch_open_orders(self, symbol=None):
        return list(self.open_orders)

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        if self._last_close_order is not None:
            return dict(self._last_close_order)
        return {"id": order_id, "status": "closed", "filled": 1.0, "amount": 1.0, "average": 100.0}

    def fetch_recent_fills(self, symbol, *, since_ms=None, limit=100):
        return []

    def fetch_ticker(self, symbol):
        return {"last": 100.0}

    def fetch_ohlcv(self, symbol, timeframe="15m", limit=200, since=None):
        return []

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
            step_size=Decimal("0.05"),
            min_amount=Decimal("0.05"),
        )

    def set_leverage(self, symbol, leverage, side="long"):
        return None

    def place_order(self, symbol, side, amount, leverage, *, client_order_id="", reduce_only=False):
        self.place_calls.append({"symbol": symbol, "side": side, "amount": amount, "cid": client_order_id})
        return {"id": f"open-{len(self.place_calls)}", "status": "closed", "filled": float(amount), "amount": float(amount), "average": 100.0, "fee": {"cost": 0.05}}

    def close_position(self, symbol, side, amount, *, client_order_id=""):
        self.close_calls.append({"symbol": symbol, "side": side, "amount": amount, "cid": client_order_id})
        if self.close_behavior == "timeout":
            raise OrderUnknownError("close request timed out")
        if self.close_behavior == "partial":
            filled = (amount / Decimal("2")).quantize(Decimal("0.05"))
            rem = amount - filled
            self.positions = [{"symbol": symbol, "side": side, "contracts": float(rem)}]
            self._last_close_order = {
                "id": f"close-{len(self.close_calls)}",
                "status": "canceled",
                "filled": float(filled),
                "amount": float(amount),
                "average": 100.0,
                "fee": {"cost": 0.01},
            }
            return dict(self._last_close_order)
        if self.close_behavior == "zero":
            self._last_close_order = {
                "id": f"close-{len(self.close_calls)}",
                "status": "open",
                "filled": 0.0,
                "amount": float(amount),
                "average": None,
                "fee": {"cost": 0.0},
            }
            return dict(self._last_close_order)
        if self.close_behavior == "canceled":
            self._last_close_order = {
                "id": f"close-{len(self.close_calls)}",
                "status": "canceled",
                "filled": 0.0,
                "amount": float(amount),
                "average": None,
                "fee": {"cost": 0.0},
            }
            return dict(self._last_close_order)
        if self.close_behavior == "lag":
            # Order reports filled, but exchange positions snapshot still shows old 0.5!
            self._last_close_order = {
                "id": f"close-{len(self.close_calls)}",
                "status": "closed",
                "filled": float(amount),
                "amount": float(amount),
                "average": 100.0,
                "fee": {"cost": 0.02},
            }
            return dict(self._last_close_order)
        # full or post_fetch_timeout
        self.positions = [p for p in self.positions if not (p["symbol"] == symbol and p["side"] == side)]
        self._last_close_order = {
            "id": f"close-{len(self.close_calls)}",
            "status": "closed",
            "filled": float(amount),
            "amount": float(amount),
            "average": 100.0,
            "fee": {"cost": 0.02},
        }
        return dict(self._last_close_order)

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price):
        return {"tp_order_id": "tp-1", "sl_order_id": "sl-1", "errors": []}

    def cancel_position_tpsl(self, symbol, side):
        self.cancel_tpsl_calls.append((symbol, side))
        return 1

    def cancel_open_orders(self, symbol=None, *, entry_only=False):
        self.cancel_open_calls.append({"symbol": symbol, "entry_only": entry_only})
        self.open_orders = []
        return 1


class ReverseCloseVerificationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(self._tmp.name, "rev.db")
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        account_risk_coordinator.clear_all()

        db = self.Session()
        db.add(SystemConfig(id=1, emergency_stop_active=False))
        s = Strategy(
            name="RevTest",
            enabled=True,
            exchange="okx",
            execution_environment="demo",
            live_enabled=False,
            prompt_template="t",
            symbols_json='["BTC-USDT-SWAP"]',
            position_usdt=100.0,
            leverage=2,
        )
        db.add(s)
        db.commit()
        self.strategy_id = s.id
        db.add(ExecutionIntent(
            intent_id="open-rev-short-seed",
            idempotency_key="idem-rev-short-seed",
            client_order_id="jxOrevshort1",
            exchange="okx",
            environment="demo",
            account_id="acct-rev-1",
            strategy_id=self.strategy_id,
            symbol="BTC-USDT-SWAP",
            action="open_short",
            side="short",
            order_state="FILLED",
            protection_state="PROTECTED",
            requested_quantity="0.5",
            filled_quantity="0.5",
        ))
        db.commit()
        db.close()

        self.ctx = ExecutionContext(
            exchange="okx",
            environment="demo",
            account_id="acct-rev-1",
            strategy_id=self.strategy_id,
            execution_id="execrev001",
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
            account_id="acct-rev-1",
            config_version="v1",
        )

    def tearDown(self):
        account_risk_coordinator.clear_all()
        self.engine.dispose()
        self._tmp.cleanup()

    def _run_open_long(self, adapter, *, signal_ts=1700001000, live_positions=None):
        db = self.Session()
        try:
            strat = db.query(Strategy).filter(Strategy.id == self.strategy_id).one()
            log = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")
            res = execute_open_with_adapter(
                db, context=self.ctx, adapter=adapter, strategy=strat,
                symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=10000.0,
                live_positions=live_positions if live_positions is not None else list(adapter.positions),
                log=log, ai_tp_price=110.0, ai_sl_price=95.0,
                confidence=90, signal_candle_ts=signal_ts,
            )
            return res, log
        finally:
            db.close()

    def test_01_full_reverse_close_refreshes_and_opens_long(self):
        adapter = _ReverseCloseFakeAdapter(
            self.ctx, self.creds,
            initial_positions=[{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 0.5}],
            close_behavior="full",
            balance_after_close=9800.0,
        )
        res, _ = self._run_open_long(adapter, signal_ts=1)
        self.assertEqual(res.status, ExecutionStatus.SUCCESS)
        self.assertEqual(len(adapter.close_calls), 1)
        self.assertEqual(adapter.close_calls[0]["amount"], Decimal("0.5"))
        self.assertEqual(adapter.cancel_tpsl_calls, [("BTC-USDT-SWAP", "short")])
        self.assertEqual(len(adapter.place_calls), 1)
        self.assertGreaterEqual(adapter.balance_calls, 1)

    def test_02_partial_reverse_close_blocks_new_open_and_keeps_tpsl(self):
        adapter = _ReverseCloseFakeAdapter(
            self.ctx, self.creds,
            initial_positions=[{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 0.5}],
            close_behavior="partial",
        )
        res, _ = self._run_open_long(adapter, signal_ts=2)
        self.assertEqual(res.status, ExecutionStatus.PARTIAL_SUCCESS)
        self.assertEqual(len(adapter.place_calls), 0, "MUST NOT open long while 0.25 short remains!")
        self.assertEqual(len(adapter.cancel_tpsl_calls), 0, "MUST NOT cancel TP/SL for remaining short!")

    def test_03_zero_fill_reverse_close_blocks_new_open_and_keeps_tpsl(self):
        adapter = _ReverseCloseFakeAdapter(
            self.ctx, self.creds,
            initial_positions=[{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 0.5}],
            close_behavior="zero",
        )
        res, _ = self._run_open_long(adapter, signal_ts=3)
        self.assertEqual(res.status, ExecutionStatus.ORDER_FAILED)
        self.assertEqual(len(adapter.place_calls), 0)
        self.assertEqual(len(adapter.cancel_tpsl_calls), 0)

    def test_04_canceled_reverse_close_blocks_new_open_and_keeps_tpsl(self):
        adapter = _ReverseCloseFakeAdapter(
            self.ctx, self.creds,
            initial_positions=[{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 0.5}],
            close_behavior="canceled",
        )
        res, _ = self._run_open_long(adapter, signal_ts=4)
        self.assertEqual(res.status, ExecutionStatus.CANCELLED)
        self.assertEqual(len(adapter.place_calls), 0)
        self.assertEqual(len(adapter.cancel_tpsl_calls), 0)

    def test_05_close_timeout_returns_unknown_and_keeps_tpsl(self):
        adapter = _ReverseCloseFakeAdapter(
            self.ctx, self.creds,
            initial_positions=[{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 0.5}],
            close_behavior="timeout",
        )
        res, _ = self._run_open_long(adapter, signal_ts=5)
        self.assertEqual(res.status, ExecutionStatus.UNKNOWN)
        self.assertEqual(len(adapter.place_calls), 0)
        self.assertEqual(len(adapter.cancel_tpsl_calls), 0)

    def test_06_post_close_position_query_timeout_returns_unknown_and_keeps_tpsl(self):
        adapter = _ReverseCloseFakeAdapter(
            self.ctx, self.creds,
            initial_positions=[{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 0.5}],
            close_behavior="post_fetch_timeout",
        )
        res, _ = self._run_open_long(adapter, signal_ts=6)
        self.assertEqual(res.status, ExecutionStatus.UNKNOWN)
        self.assertEqual(len(adapter.place_calls), 0)
        self.assertEqual(len(adapter.cancel_tpsl_calls), 0)

    def test_07_position_data_lag_returns_unknown_and_blocks_open(self):
        adapter = _ReverseCloseFakeAdapter(
            self.ctx, self.creds,
            initial_positions=[{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 0.5}],
            close_behavior="lag",
        )
        res, _ = self._run_open_long(adapter, signal_ts=7)
        self.assertEqual(res.status, ExecutionStatus.UNKNOWN)
        self.assertEqual(len(adapter.place_calls), 0)
        self.assertEqual(len(adapter.cancel_tpsl_calls), 0)

    def test_08_retry_after_partial_close_only_closes_remaining_qty(self):
        adapter = _ReverseCloseFakeAdapter(
            self.ctx, self.creds,
            initial_positions=[{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 0.5}],
            close_behavior="partial",
        )
        res1, _ = self._run_open_long(adapter, signal_ts=8)
        self.assertEqual(res1.status, ExecutionStatus.PARTIAL_SUCCESS)
        self.assertEqual(adapter.close_calls[0]["amount"], Decimal("0.5"))
        self.assertEqual(len(adapter.place_calls), 0)

        # Now exchange fills the remaining 0.25 on retry; even if caller passes stale snapshot of 0.5,
        # runner MUST read fresh positions inside account_lock and only close 0.25!
        adapter.close_behavior = "full"
        res2, _ = self._run_open_long(
            adapter,
            signal_ts=8,
            live_positions=[{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 0.5}],  # stale!
        )
        self.assertEqual(res2.status, ExecutionStatus.SUCCESS)
        self.assertEqual(len(adapter.close_calls), 2)
        self.assertEqual(adapter.close_calls[1]["amount"], Decimal("0.25"))
        self.assertEqual(len(adapter.place_calls), 1)

    def test_09_opposite_open_entry_orders_cancelled_before_reverse_close(self):
        adapter = _ReverseCloseFakeAdapter(
            self.ctx, self.creds,
            initial_positions=[{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 0.5}],
            open_orders=[{"id": "ent-short-1", "symbol": "BTC-USDT-SWAP", "side": "sell", "remaining": 0.5, "reduceOnly": False}],
            close_behavior="full",
        )
        res, _ = self._run_open_long(adapter, signal_ts=9)
        self.assertEqual(res.status, ExecutionStatus.SUCCESS)
        self.assertGreaterEqual(len(adapter.cancel_open_calls), 1)
        self.assertTrue(adapter.cancel_open_calls[0]["entry_only"])

    def test_10_hedge_mode_and_oneway_mode_both_enforce_reverse_close_confirmation(self):
        for idx, mode in enumerate(("net_mode", "long_short_mode")):
            if idx > 0:
                # Reset mode-1 intents so each mode sub-scenario runs against a clean 0.5 short lot
                db = self.Session()
                db.query(ExecutionIntent).delete()
                db.add(ExecutionIntent(
                    intent_id=f"open-rev-short-mode-{idx}",
                    idempotency_key=f"idem-rev-short-mode-{idx}",
                    client_order_id=f"jxOrevmode{idx}",
                    exchange="okx",
                    environment="demo",
                    account_id="acct-rev-1",
                    strategy_id=self.strategy_id,
                    symbol="BTC-USDT-SWAP",
                    action="open_short",
                    side="short",
                    order_state="FILLED",
                    protection_state="PROTECTED",
                    requested_quantity="0.5",
                    filled_quantity="0.5",
                ))
                db.commit()
                db.close()
            adapter = _ReverseCloseFakeAdapter(
                self.ctx, self.creds,
                initial_positions=[{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 0.5}],
                position_mode=mode,
                close_behavior="partial",
            )
            res, _ = self._run_open_long(adapter, signal_ts=100 if mode == "net_mode" else 101)
            self.assertEqual(res.status, ExecutionStatus.PARTIAL_SUCCESS, f"Failed for mode={mode}")
            self.assertEqual(len(adapter.place_calls), 0, f"Opened in mode={mode} with remaining short")


if __name__ == "__main__":
    unittest.main()
