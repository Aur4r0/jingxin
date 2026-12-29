"""P0-01 tests: strict multi-exchange isolation (OKX / Binance / Bybit)."""

from __future__ import annotations

import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.base import ExchangeAdapter, MarketSpecs
from app.adapters.factory import (
    clear_adapter_factory_overrides,
    get_adapter,
    register_adapter_factory_override,
)
from app.exceptions import ConfigurationError
from app.execution.context import ExecutionContext, VenueCredentials, build_execution_context
from app.execution.runner import execute_close_with_adapter, execute_open_with_adapter
from app.models import Base, ExecutionIntent, Strategy, StrategyLog, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.time_utils import utc_now


class FakeVenueAdapter(ExchangeAdapter):
    def __init__(self, exchange_name: str, context: ExecutionContext, creds: VenueCredentials, *, specs: MarketSpecs):
        self.exchange_name = exchange_name
        super().__init__(context, creds)
        self._specs = specs
        self.calls: list[tuple[str, tuple, dict]] = []
        self.positions: list[dict] = []
        self.open_orders: list[dict] = []

    def fetch_balance(self):
        self.calls.append(("fetch_balance", (), {}))
        return {"total": {"USDT": 1000.0}, "free": {"USDT": 900.0}}

    def fetch_positions(self, symbol=None):
        self.calls.append(("fetch_positions", (symbol,), {}))
        return list(self.positions)

    def fetch_open_orders(self, symbol=None):
        self.calls.append(("fetch_open_orders", (symbol,), {}))
        return list(self.open_orders)

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        self.calls.append(("fetch_order", (order_id, symbol), {"client_order_id": client_order_id}))
        return {"id": order_id or "ord-1", "status": "closed", "filled": 1, "average": 100.0, "fee": {"cost": 0.05}}

    def fetch_recent_fills(self, symbol, *, since_ms=None, limit=100):
        return []

    def fetch_ticker(self, symbol):
        return {"last": 100.0}

    def fetch_ohlcv(self, symbol, timeframe="15m", limit=200, since=None):
        return []

    def get_market_specs(self, symbol):
        self.calls.append(("get_market_specs", (symbol,), {}))
        return self._specs

    def set_leverage(self, symbol, leverage, side="long"):
        self.calls.append(("set_leverage", (symbol, leverage, side), {}))

    def place_order(self, symbol, side, amount, leverage, *, client_order_id="", reduce_only=False):
        self.calls.append(("place_order", (symbol, side, amount, leverage), {"client_order_id": client_order_id}))
        return {"id": f"{self.exchange_name}-open-1", "status": "closed", "filled": float(amount), "average": 100.0, "fee": {"cost": 0.05}}

    def close_position(self, symbol, side, amount, *, client_order_id=""):
        self.calls.append(("close_position", (symbol, side, amount), {"client_order_id": client_order_id}))
        self.positions = []
        return {"id": f"{self.exchange_name}-close-1", "status": "closed", "filled": float(amount), "average": 100.0}

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price):
        self.calls.append(("place_tp_sl", (symbol, side, size, tp_price, sl_price), {}))
        return {"tp_order_id": f"{self.exchange_name}-tp-1", "sl_order_id": f"{self.exchange_name}-sl-1"}

    def cancel_position_tpsl(self, symbol, side):
        self.calls.append(("cancel_position_tpsl", (symbol, side), {}))
        return 1

    def cancel_open_orders(self, symbol=None, *, entry_only=False):
        self.calls.append(("cancel_open_orders", (symbol,), {"entry_only": entry_only}))
        return 0


class ExchangeIsolationTests(unittest.TestCase):
    def setUp(self):
        account_risk_coordinator.clear_all()
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def tearDown(self):
        clear_adapter_factory_overrides()
        account_risk_coordinator.clear_all()
        self.engine.dispose()

    def _make_ctx(self, exchange: str, env: str = "demo", acct: str = "acct-1"):
        creds = VenueCredentials(exchange, env, "k", "s", "p", "", acct, "v1")
        ctx = ExecutionContext(exchange, env, acct, 1, "exec-1", "v1", utc_now())
        return ctx, creds

    def test_binance_reverse_open_never_calls_okx(self):
        db = self.Session()
        strat = Strategy(
            name="Binance Rev", enabled=True, exchange="binance", execution_environment="demo",
            prompt_template="t", symbols_json='["BTC-USDT-SWAP"]', position_usdt=200.0, leverage=3,
        )
        db.add(strat)
        db.commit()

        ctx, creds = self._make_ctx("binance", "demo", "bin-acct")
        specs = MarketSpecs(
            exchange="binance", symbol="BTC-USDT-SWAP", ccxt_symbol="BTC/USDT:USDT",
            base_currency="BTC", quote_currency="USDT", settle_currency="USDT",
            contract_type="linear", contract_size=Decimal("1"),
            tick_size=Decimal("0.1"), step_size=Decimal("0.001"), min_amount=Decimal("0.001"),
        )
        binance_adapter = FakeVenueAdapter("binance", ctx, creds, specs=specs)
        binance_adapter.positions = [{"symbol": "BTC/USDT:USDT", "side": "short", "contracts": 0.5}]
        db.add(ExecutionIntent(
            intent_id="open-bin-short-1",
            idempotency_key="idem-bin-short-1",
            client_order_id="jxObinshort1",
            exchange="binance",
            environment="demo",
            account_id="bin-acct",
            strategy_id=strat.id,
            symbol="BTC-USDT-SWAP",
            action="open_short",
            side="short",
            order_state="FILLED",
            protection_state="PROTECTED",
            requested_quantity="0.5",
            filled_quantity="0.5",
        ))
        db.commit()

        log = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")
        with patch("app.exchange.get_exchange", side_effect=AssertionError("OKX get_exchange must not be called")), \
             patch("app.exchange.close_position", side_effect=AssertionError("OKX close_position must not be called")), \
             patch("app.exchange.cancel_position_tpsl", side_effect=AssertionError("OKX cancel_tpsl must not be called")), \
             patch("app.exchange.fetch_open_orders", side_effect=AssertionError("OKX fetch_open_orders must not be called")):
            res = execute_open_with_adapter(
                db, context=ctx, adapter=binance_adapter, strategy=strat,
                symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=1000.0,
                live_positions=list(binance_adapter.positions), log=log,
                ai_tp_price=110.0, ai_sl_price=95.0, confidence=80, signal_candle_ts=1700000000000,
            )

        self.assertEqual(res.status.value, "SUCCESS")
        called_methods = [c[0] for c in binance_adapter.calls]
        self.assertIn("close_position", called_methods)
        self.assertIn("cancel_position_tpsl", called_methods)
        self.assertIn("place_order", called_methods)
        self.assertIn("place_tp_sl", called_methods)
        db.close()

    def test_bybit_close_never_calls_okx(self):
        db = self.Session()
        strat = Strategy(
            name="Bybit Close", enabled=True, exchange="bybit", execution_environment="demo",
            prompt_template="t", symbols_json='["ETH-USDT-SWAP"]', position_usdt=100.0, leverage=3,
        )
        db.add(strat)
        db.commit()

        ctx, creds = self._make_ctx("bybit", "demo", "bybit-acct")
        specs = MarketSpecs(
            exchange="bybit", symbol="ETH-USDT-SWAP", ccxt_symbol="ETH/USDT:USDT",
            base_currency="ETH", quote_currency="USDT", settle_currency="USDT",
            contract_type="linear", contract_size=Decimal("1"),
            tick_size=Decimal("0.01"), step_size=Decimal("0.01"), min_amount=Decimal("0.01"),
        )
        bybit_adapter = FakeVenueAdapter("bybit", ctx, creds, specs=specs)
        bybit_adapter.positions = [{"symbol": "ETH/USDT:USDT", "side": "long", "contracts": 1.0}]
        db.add(ExecutionIntent(
            intent_id="open-bybit-long-1",
            idempotency_key="idem-bybit-long-1",
            client_order_id="jxObybitlong1",
            exchange="bybit",
            environment="demo",
            account_id="bybit-acct",
            strategy_id=strat.id,
            symbol="ETH-USDT-SWAP",
            action="open_long",
            side="long",
            order_state="FILLED",
            protection_state="PROTECTED",
            requested_quantity="1.0",
            filled_quantity="1.0",
        ))
        db.commit()

        log = StrategyLog(strategy_id=strat.id, symbol="ETH-USDT-SWAP")
        with patch("app.exchange.close_position", side_effect=AssertionError("OKX must not be called")), \
             patch("app.exchange.cancel_position_tpsl", side_effect=AssertionError("OKX must not be called")):
            res = execute_close_with_adapter(
                db, context=ctx, adapter=bybit_adapter, strategy=strat,
                symbol="ETH-USDT-SWAP", side="long", live_positions=list(bybit_adapter.positions), log=log,
            )

        self.assertEqual(res.status.value, "SUCCESS")
        self.assertIn("close_position", [c[0] for c in bybit_adapter.calls])
        self.assertIn("cancel_position_tpsl", [c[0] for c in bybit_adapter.calls])
        db.close()

    def test_unknown_exchange_rejected_before_order_flow(self):
        with self.assertRaises(ConfigurationError):
            build_execution_context(SystemConfig(id=1), exchange="ftx", environment="demo")

        bad_ctx = ExecutionContext("unknown_ex", "demo", "a", 1, "e", "v", utc_now())
        bad_creds = VenueCredentials("unknown_ex", "demo", "k", "s", "", "", "a", "v")
        with self.assertRaises(ConfigurationError):
            get_adapter(bad_ctx, bad_creds)


if __name__ == "__main__":
    unittest.main()
