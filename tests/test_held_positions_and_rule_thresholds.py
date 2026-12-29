"""Tests for Loop 2:
1. Same-scope held positions auto-merged into strategy evaluation (with strict scope/strategy/LEGACY isolation).
2. Configurable pure-rules engine thresholds (zero DDL, strict validation, 100% backward compatibility).
"""

from __future__ import annotations

import math
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.base import ExchangeAdapter, MarketSpecs
from app.backtest import BacktestError, run_symbol_backtest, simulate_candles
from app.config import encrypt_value
from app.engine import _merge_held_position_symbols, _rules_engine, run_strategy
from app.execution.context import build_execution_context
from app.execution.result import ExecutionStatus
from app.models import Base, ExecutionIntent, Position, Strategy, StrategyLog, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.strategy_docs import (
    DEFAULT_RULE_THRESHOLDS,
    DocError,
    StrategyDoc,
    load_doc,
    normalize_rule_thresholds,
    parse_doc_text,
    save_doc,
)


def _flat_candles(n: int = 40, px: float = 100.0) -> list[list[float]]:
    ts = 1700000000000
    return [[ts + i * 900_000, px, px + 1.0, px - 1.0, px, 1000.0] for i in range(n)]


def _oscillating_candles(n: int = 120) -> list[list[float]]:
    ts = 1700000000000
    candles = []
    for i in range(n):
        wave = math.sin(i * 0.45) * 12.0 + math.sin(i * 0.12) * 5.0
        c = 100.0 + wave
        o = 100.0 + (math.sin((i - 1) * 0.45) * 12.0 + math.sin((i - 1) * 0.12) * 5.0)
        h = max(o, c) + 1.5
        l = min(o, c) - 1.5
        candles.append([ts + i * 900_000, round(o, 4), round(h, 4), round(l, 4), round(c, 4), 1000.0])
    return candles


class _FakeAdapter(ExchangeAdapter):
    exchange_name = "okx"

    def __init__(self, ctx, creds, *, positions=None, candles_by_symbol=None):
        super().__init__(ctx, creds)
        self.positions = list(positions or [])
        self.candles_by_symbol = dict(candles_by_symbol or {})
        self.evaluated_symbols: list[str] = []
        self.closed_orders: list[dict] = []
        self.placed_orders: list[dict] = []

    def fetch_balance(self):
        return {"total": {"USDT": 10000.0}, "free": {"USDT": 10000.0}}

    def fetch_positions(self, symbol=None):
        return list(self.positions)

    def fetch_open_orders(self, symbol=None):
        return []

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        return {"id": order_id, "status": "closed", "filled": 1.0, "amount": 1.0, "average": 100.0}

    def fetch_recent_fills(self, symbol, *, since_ms=None, limit=100):
        return []

    def fetch_ticker(self, symbol):
        candles = self.candles_by_symbol.get(symbol)
        last_px = candles[-1][4] if candles else 100.0
        return {"last": last_px}

    def fetch_ohlcv(self, symbol, timeframe="15m", limit=200, since=None):
        self.evaluated_symbols.append(symbol)
        return self.candles_by_symbol.get(symbol, _flat_candles(40, 100.0))

    def get_market_specs(self, symbol):
        return MarketSpecs(
            "okx", symbol, symbol, symbol.split("-")[0], "USDT", "USDT",
            "linear", Decimal("1"), Decimal("0.01"), Decimal("0.1"), Decimal("0.1"),
        )

    def set_leverage(self, symbol, leverage, side="long"):
        return None

    def place_order(self, symbol, side, amount, leverage, *, client_order_id="", reduce_only=False):
        self.placed_orders.append({"symbol": symbol, "side": side, "amount": amount})
        return {
            "id": f"ord-{len(self.placed_orders)}",
            "status": "closed",
            "filled": float(amount),
            "amount": float(amount),
            "average": 100.0,
            "fee": {"cost": 0.05},
        }

    def close_position(self, symbol, side, amount, *, client_order_id=""):
        self.closed_orders.append({"symbol": symbol, "side": side, "amount": amount})
        self.positions = [p for p in self.positions if p.get("symbol") != symbol]
        return {
            "id": f"close-{len(self.closed_orders)}",
            "status": "closed",
            "filled": float(amount),
            "amount": float(amount),
            "average": 100.0,
            "fee": {"cost": 0.02},
        }

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price):
        return {"tp_order_id": "tp-1", "sl_order_id": "sl-1", "errors": []}

    def cancel_position_tpsl(self, symbol, side):
        return 1

    def cancel_open_orders(self, symbol=None, *, entry_only=False):
        return 0


class TestHeldPositionsMerge(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(self._tmp.name, "held_pos.db")
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        account_risk_coordinator.clear_all()

        db = self.Session()
        cfg = SystemConfig(
            id=1,
            okx_simulated=True,
            okx_api_key_enc=encrypt_value("live-k"),
            okx_secret_key_enc=encrypt_value("live-s"),
            okx_passphrase_enc=encrypt_value("live-p"),
            okx_sim_api_key_enc=encrypt_value("sim-k"),
            okx_sim_secret_key_enc=encrypt_value("sim-s"),
            okx_sim_passphrase_enc=encrypt_value("sim-p"),
        )
        db.add(cfg)
        db.commit()
        ctx, _ = build_execution_context(cfg, exchange="okx", environment="demo", strategy_id=1)
        self.demo_account_id = ctx.account_id
        db.close()

    def tearDown(self):
        account_risk_coordinator.clear_all()
        self.engine.dispose()
        self._tmp.cleanup()

    def _create_strategy(
        self,
        *,
        name: str = "GainerRules",
        scan_enabled: bool = True,
        symbols: list[str] | None = None,
        use_ai: bool = False,
        doc_slug: str = "",
        exchange: str = "okx",
        env: str = "demo",
    ) -> int:
        db = self.Session()
        s = Strategy(
            name=name,
            enabled=True,
            exchange=exchange,
            execution_environment=env,
            live_enabled=False,
            prompt_template="rules-only",
            timeframe="15m",
            position_usdt=100.0,
            leverage=3,
            scan_enabled=scan_enabled,
            use_ai=use_ai,
            doc_slug=doc_slug,
        )
        s.symbols = list(symbols or [])
        db.add(s)
        db.commit()
        sid = s.id
        db.close()
        return sid

    def _add_position(
        self,
        *,
        strategy_id: int | None,
        symbol: str,
        side: str = "long",
        size: float = 2.0,
        exchange: str = "okx",
        environment: str = "demo",
        account_id: str | None = None,
    ) -> None:
        db = self.Session()
        db.add(Position(
            strategy_id=strategy_id,
            symbol=symbol,
            side=side,
            size=size,
            avg_price=100.0,
            exchange=exchange,
            environment=environment,
            account_id=self.demo_account_id if account_id is None else account_id,
        ))
        db.commit()
        db.close()

    def test_gainers_strategy_merges_dropped_held_position_deduped_and_preserves_order(self):
        sid = self._create_strategy(scan_enabled=True, use_ai=False)
        # SOL is still in gainers; PEPE dropped out of gainers; WIF also dropped out
        self._add_position(strategy_id=sid, symbol="SOL-USDT-SWAP", side="long", size=3.0)
        self._add_position(strategy_id=sid, symbol="PEPE-USDT-SWAP", side="long", size=5.0)
        self._add_position(strategy_id=sid, symbol="WIF-USDT-SWAP", side="short", size=2.0)
        db_seed = self.Session()
        db_seed.add(ExecutionIntent(
            intent_id="open-pepe-long-1",
            idempotency_key="idem-pepe-long-1",
            client_order_id="jxOpepe1",
            exchange="okx",
            environment="demo",
            account_id=self.demo_account_id,
            strategy_id=sid,
            symbol="PEPE-USDT-SWAP",
            action="open_long",
            side="long",
            order_state="FILLED",
            protection_state="PROTECTED",
            requested_quantity="5.0",
            filled_quantity="5.0",
        ))
        db_seed.commit()
        db_seed.close()

        fake_holder: dict[str, _FakeAdapter] = {}

        def _make_adapter(ctx, creds, public_only=False):
            adapter = _FakeAdapter(
                ctx,
                creds,
                positions=[
                    {"symbol": "PEPE-USDT-SWAP", "side": "long", "contracts": 5.0, "entryPrice": 100.0},
                ],
            )
            fake_holder["adapter"] = adapter
            return adapter

        def _fake_indicators(candles):
            # Trigger close_long for PEPE (bb_pos >= 65), hold for others without position
            return {
                "current_price": 105.0,
                "bb_upper": 110.0,
                "bb_middle": 100.0,
                "bb_lower": 90.0,
                "bb_position": 75.0,
                "rsi": 55.0,
            }

        with patch("app.engine.SessionLocal", self.Session), \
             patch("app.engine._scan_symbols_for_strategy", return_value=["DOGE-USDT-SWAP", "SOL-USDT-SWAP"]), \
             patch("app.engine.get_adapter", side_effect=_make_adapter), \
             patch("app.engine.calc_indicators", side_effect=_fake_indicators):
            res = run_strategy(sid)

        self.assertIsNotNone(res)
        self.assertEqual(
            fake_holder["adapter"].evaluated_symbols,
            ["DOGE-USDT-SWAP", "SOL-USDT-SWAP", "PEPE-USDT-SWAP", "WIF-USDT-SWAP"],
        )
        # PEPE dropped out of gainers yet still got evaluated and closed
        self.assertEqual(len(fake_holder["adapter"].closed_orders), 1)
        self.assertEqual(fake_holder["adapter"].closed_orders[0]["symbol"], "PEPE-USDT-SWAP")
        self.assertEqual(fake_holder["adapter"].closed_orders[0]["side"], "long")

    def test_gainers_empty_scan_still_evaluates_same_scope_held_position(self):
        sid = self._create_strategy(scan_enabled=True, use_ai=False)
        self._add_position(strategy_id=sid, symbol="PEPE-USDT-SWAP", side="long", size=4.0)

        fake_holder: dict[str, _FakeAdapter] = {}

        def _make_adapter(ctx, creds, public_only=False):
            adapter = _FakeAdapter(ctx, creds)
            fake_holder["adapter"] = adapter
            return adapter

        with patch("app.engine.SessionLocal", self.Session), \
             patch("app.engine._scan_symbols_for_strategy", return_value=[]), \
             patch("app.engine.get_adapter", side_effect=_make_adapter):
            res = run_strategy(sid)

        self.assertIsNotNone(res)
        self.assertEqual(fake_holder["adapter"].evaluated_symbols, ["PEPE-USDT-SWAP"])

    def test_fixed_symbol_strategy_merges_removed_held_symbol(self):
        sid = self._create_strategy(scan_enabled=False, symbols=["BTC-USDT-SWAP"], use_ai=False)
        self._add_position(strategy_id=sid, symbol="ETH-USDT-SWAP", side="short", size=1.5)

        fake_holder: dict[str, _FakeAdapter] = {}

        def _make_adapter(ctx, creds, public_only=False):
            adapter = _FakeAdapter(ctx, creds)
            fake_holder["adapter"] = adapter
            return adapter

        with patch("app.engine.SessionLocal", self.Session), \
             patch("app.engine.get_adapter", side_effect=_make_adapter):
            res = run_strategy(sid)

        self.assertIsNotNone(res)
        self.assertEqual(fake_holder["adapter"].evaluated_symbols, ["BTC-USDT-SWAP", "ETH-USDT-SWAP"])

    def test_strict_isolation_excludes_cross_env_cross_account_other_strategy_legacy_and_zero_size(self):
        sid = self._create_strategy(name="PrimaryStrat", scan_enabled=True, use_ai=False)
        other_sid = self._create_strategy(name="OtherStrat", scan_enabled=True, use_ai=False)

        # 1. Valid same-scope owned position (MUST be included)
        self._add_position(strategy_id=sid, symbol="VALID-USDT-SWAP", size=2.0)

        # 2. Cross-environment (live vs demo) — MUST be excluded
        self._add_position(strategy_id=sid, symbol="LIVE-ENV-USDT-SWAP", environment="live", size=2.0)

        # 3. Cross-exchange (binance vs okx) — MUST be excluded
        self._add_position(strategy_id=sid, symbol="BINANCE-EX-USDT-SWAP", exchange="binance", size=2.0)

        # 4. Cross-account (different account_id) — MUST be excluded
        self._add_position(strategy_id=sid, symbol="OTHER-ACCT-USDT-SWAP", account_id="acct_other_999", size=2.0)

        # 5. Other strategy in same scope — MUST be excluded
        self._add_position(strategy_id=other_sid, symbol="OTHER-STRAT-USDT-SWAP", size=2.0)

        # 6. Unattributed position (strategy_id=None) in same scope — MUST be excluded
        self._add_position(strategy_id=None, symbol="UNATTR-USDT-SWAP", size=2.0)

        # 7. LEGACY / UNKNOWN / UNCONFIGURED scopes — MUST be excluded
        self._add_position(strategy_id=sid, symbol="LEGACY-ACCT-USDT-SWAP", account_id="LEGACY", size=2.0)
        self._add_position(strategy_id=sid, symbol="LEGACY-ENV-USDT-SWAP", environment="LEGACY", size=2.0)
        self._add_position(strategy_id=sid, symbol="LEGACY-EX-USDT-SWAP", exchange="LEGACY", size=2.0)
        self._add_position(strategy_id=sid, symbol="UNKNOWN-ACCT-USDT-SWAP", account_id="UNKNOWN", size=2.0)
        self._add_position(strategy_id=sid, symbol="UNCFG-ACCT-USDT-SWAP", account_id="UNCONFIGURED:okx:demo", size=2.0)

        # 8. Zero-size and negative-size positions — MUST be excluded
        self._add_position(strategy_id=sid, symbol="ZERO-SIZE-USDT-SWAP", size=0.0)
        self._add_position(strategy_id=sid, symbol="NEG-SIZE-USDT-SWAP", size=-2.5)

        fake_holder: dict[str, _FakeAdapter] = {}

        def _make_adapter(ctx, creds, public_only=False):
            adapter = _FakeAdapter(ctx, creds)
            fake_holder["adapter"] = adapter
            return adapter

        with patch("app.engine.SessionLocal", self.Session), \
             patch("app.engine._scan_symbols_for_strategy", return_value=["SCAN-USDT-SWAP"]), \
             patch("app.engine.get_adapter", side_effect=_make_adapter):
            res = run_strategy(sid)

        self.assertIsNotNone(res)
        self.assertEqual(fake_holder["adapter"].evaluated_symbols, ["SCAN-USDT-SWAP", "VALID-USDT-SWAP"])

    def test_merge_held_positions_rejects_negative_zero_nan_and_inf_sizes(self):
        from types import SimpleNamespace

        sid = self._create_strategy(name="SizeGuardStrat", scan_enabled=True, use_ai=False)
        self._add_position(strategy_id=sid, symbol="VALID-POS-USDT-SWAP", size=1.5)
        self._add_position(strategy_id=sid, symbol="NEG-DB-USDT-SWAP", size=-2.5)
        self._add_position(strategy_id=sid, symbol="ZERO-DB-USDT-SWAP", size=0.0)

        db = self.Session()
        try:
            strategy = db.query(Strategy).filter(Strategy.id == sid).first()
            ctx = SimpleNamespace(
                exchange="okx",
                environment="demo",
                account_id=self.demo_account_id,
            )
            merged_db = _merge_held_position_symbols(db, strategy, ctx, ["SCAN-USDT-SWAP"])
            self.assertEqual(merged_db, ["SCAN-USDT-SWAP", "VALID-POS-USDT-SWAP"])
        finally:
            db.close()

        # Also verify Python-side defensive guard against non-finite (NaN/+Inf/-Inf) and negative sizes
        mock_rows = [
            SimpleNamespace(symbol="NEG-MEM-USDT-SWAP", size=-3.0, exchange="okx", environment="demo", account_id=self.demo_account_id),
            SimpleNamespace(symbol="ZERO-MEM-USDT-SWAP", size=0.0, exchange="okx", environment="demo", account_id=self.demo_account_id),
            SimpleNamespace(symbol="NAN-MEM-USDT-SWAP", size=float("nan"), exchange="okx", environment="demo", account_id=self.demo_account_id),
            SimpleNamespace(symbol="INF-MEM-USDT-SWAP", size=float("inf"), exchange="okx", environment="demo", account_id=self.demo_account_id),
            SimpleNamespace(symbol="NINF-MEM-USDT-SWAP", size=float("-inf"), exchange="okx", environment="demo", account_id=self.demo_account_id),
            SimpleNamespace(symbol="OK-MEM-USDT-SWAP", size=0.5, exchange="okx", environment="demo", account_id=self.demo_account_id),
        ]

        class _FakeQuery:
            def filter(self, *args, **kwargs):
                return self

            def order_by(self, *args, **kwargs):
                return self

            def all(self):
                return mock_rows

        class _FakeDB:
            def query(self, model):
                return _FakeQuery()

        fake_strategy = SimpleNamespace(id=sid)
        fake_ctx = SimpleNamespace(exchange="okx", environment="demo", account_id=self.demo_account_id)
        merged_mem = _merge_held_position_symbols(_FakeDB(), fake_strategy, fake_ctx, ["SCAN-USDT-SWAP"])
        self.assertEqual(merged_mem, ["SCAN-USDT-SWAP", "OK-MEM-USDT-SWAP"])


class TestRuleThresholdsConfig(unittest.TestCase):
    def _base_doc_md(self, rules_yaml: str = "") -> str:
        return (
            "---\n"
            "apiVersion: 1\n"
            "slug: custom-rules\n"
            "name: 自定义规则测试\n"
            "exchange: okx\n"
            "symbols:\n"
            "  - BTC-USDT-SWAP\n"
            "schedule:\n"
            "  interval_minutes: 15\n"
            "  timeframe: 15m\n"
            "engine:\n"
            "  mode: rules\n"
            f"{rules_yaml}"
            "---\n"
        )

    def test_doc_without_rules_defaults_to_legacy_thresholds(self):
        doc = parse_doc_text(self._base_doc_md(), fallback_slug="custom-rules")
        self.assertEqual(doc.rules, DEFAULT_RULE_THRESHOLDS)
        self.assertEqual(doc.rules["bb_high"], 80.0)
        self.assertEqual(doc.rules["bb_low"], 20.0)
        self.assertEqual(doc.rules["rsi_high"], 60.0)
        self.assertEqual(doc.rules["rsi_low"], 40.0)
        self.assertEqual(doc.rules["close_bb_pos_long"], 65.0)
        self.assertEqual(doc.rules["close_bb_pos_short"], 35.0)
        self.assertEqual(doc.to_dict()["rules"], DEFAULT_RULE_THRESHOLDS)

    def test_doc_with_partial_and_full_custom_rules_round_trips(self):
        partial_md = self._base_doc_md("rules:\n  bb_high: 85\n  rsi_high: 68\n")
        partial_doc = parse_doc_text(partial_md, fallback_slug="custom-rules")
        self.assertEqual(partial_doc.rules["bb_high"], 85.0)
        self.assertEqual(partial_doc.rules["rsi_high"], 68.0)
        self.assertEqual(partial_doc.rules["bb_low"], 20.0)
        self.assertEqual(partial_doc.rules["rsi_low"], 40.0)
        self.assertEqual(partial_doc.rules["close_bb_pos_long"], 65.0)
        self.assertEqual(partial_doc.rules["close_bb_pos_short"], 35.0)

        with tempfile.TemporaryDirectory() as tmp:
            docs_dir = Path(tmp)
            custom_rules = {
                "bb_high": 75.0,
                "bb_low": 25.0,
                "rsi_high": 55.0,
                "rsi_low": 45.0,
                "close_bb_pos_long": 50.0,
                "close_bb_pos_short": 50.0,
            }
            doc = StrategyDoc(
                slug="grid-mid",
                name="中轨平仓网格",
                mode="rules",
                symbols=["BTC-USDT-SWAP"],
                rules=custom_rules,
            )
            save_doc(doc, docs_dir=docs_dir)
            reloaded = load_doc("grid-mid", docs_dir=docs_dir)
            self.assertEqual(reloaded.rules, custom_rules)

    def test_invalid_rule_thresholds_rejected_strictly(self):
        invalid_cases = [
            "not-a-dict",
            {"unknown_key": 50},
            {"bb_high": True},
            {"rsi_low": "abc"},
            {"bb_high": float("nan")},
            {"bb_low": float("inf")},
            {"bb_high": 105},
            {"bb_low": -1},
            {"rsi_high": 100.1},
            {"rsi_low": -0.1},
            {"close_bb_pos_long": 120},
            {"close_bb_pos_short": -5},
            {"bb_low": 80, "bb_high": 80},
            {"bb_low": 85, "bb_high": 20},
            {"rsi_low": 60, "rsi_high": 60},
            {"rsi_low": 70, "rsi_high": 30},
            {"bb_low": 25, "close_bb_pos_long": 25},
            {"bb_low": 25, "close_bb_pos_long": 20},
            {"bb_high": 75, "close_bb_pos_short": 75},
            {"bb_high": 75, "close_bb_pos_short": 80},
            {"close_bb_pos_short": 60, "close_bb_pos_long": 40},
        ]
        for bad in invalid_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(DocError):
                    normalize_rule_thresholds(bad)

        # Also rejected through parse_doc_text
        bad_md = self._base_doc_md("rules:\n  bb_low: 85\n  bb_high: 20\n")
        with self.assertRaises(DocError):
            parse_doc_text(bad_md, fallback_slug="custom-rules")

    def test_rules_engine_default_backward_compatibility_and_custom_thresholds(self):
        def _ind(bb_pos: float, rsi: float) -> dict:
            return {
                "current_price": 100.0,
                "bb_upper": 110.0,
                "bb_middle": 100.0,
                "bb_lower": 90.0,
                "bb_position": bb_pos,
                "rsi": rsi,
            }

        # Default boundaries (80/20/60/40/65/35)
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(80.0, 60.0), [])["action"], "short")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(79.9, 60.0), [])["action"], "hold")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(20.0, 40.0), [])["action"], "long")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(20.1, 40.0), [])["action"], "hold")

        long_pos = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 1.0}]
        short_pos = [{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 1.0}]
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(65.0, 50.0), long_pos)["action"], "close_long")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(64.9, 50.0), long_pos)["action"], "hold")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(35.0, 50.0), short_pos)["action"], "close_short")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(35.1, 50.0), short_pos)["action"], "hold")

        # Custom relaxed thresholds
        custom = {
            "bb_high": 70.0,
            "bb_low": 30.0,
            "rsi_high": 55.0,
            "rsi_low": 45.0,
            "close_bb_pos_long": 55.0,
            "close_bb_pos_short": 45.0,
        }
        # Default holds, custom triggers short/long/close_long/close_short
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(72.0, 56.0), [])["action"], "hold")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(72.0, 56.0), [], rules=custom)["action"], "short")

        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(28.0, 44.0), [])["action"], "hold")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(28.0, 44.0), [], rules=custom)["action"], "long")

        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(58.0, 50.0), long_pos)["action"], "hold")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(58.0, 50.0), long_pos, rules=custom)["action"], "close_long")

        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(42.0, 50.0), short_pos)["action"], "hold")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", _ind(42.0, 50.0), short_pos, rules=custom)["action"], "close_short")

        # Invalid rules passed directly to _rules_engine must raise DocError
        with self.assertRaises(DocError):
            _rules_engine("BTC-USDT-SWAP", _ind(50.0, 50.0), [], rules={"bb_high": 150})

    def test_run_strategy_loads_custom_rules_from_linked_doc_slug(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs_dir = Path(tmp) / "docs"
            db_path = Path(tmp) / "rules_run.db"
            save_doc(
                StrategyDoc(
                    slug="loose-rules",
                    name="宽松规则策略",
                    mode="rules",
                    symbols=["BTC-USDT-SWAP"],
                    rules={
                        "bb_high": 70.0,
                        "bb_low": 30.0,
                        "rsi_high": 55.0,
                        "rsi_low": 45.0,
                        "close_bb_pos_long": 55.0,
                        "close_bb_pos_short": 45.0,
                    },
                ),
                docs_dir=docs_dir,
            )

            engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
            Base.metadata.create_all(bind=engine)
            Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
            account_risk_coordinator.clear_all()
            try:
                db = Session()
                db.add(SystemConfig(
                    id=1,
                    okx_simulated=True,
                    okx_sim_api_key_enc=encrypt_value("sim-k"),
                    okx_sim_secret_key_enc=encrypt_value("sim-s"),
                    okx_sim_passphrase_enc=encrypt_value("sim-p"),
                ))
                s = Strategy(
                    name="DocLinkedRules",
                    enabled=True,
                    exchange="okx",
                    execution_environment="demo",
                    prompt_template="rules-only",
                    timeframe="15m",
                    position_usdt=100.0,
                    leverage=3,
                    use_ai=False,
                    doc_slug="loose-rules",
                )
                s.symbols = ["BTC-USDT-SWAP"]
                db.add(s)
                db.commit()
                sid = s.id
                db.close()

                def _make_adapter(ctx, creds, public_only=False):
                    return _FakeAdapter(ctx, creds)

                # bb_position=72, rsi=56: default (80/60) would HOLD, custom (70/55) triggers SHORT
                mid_high_ind = {
                    "current_price": 105.0,
                    "bb_upper": 110.0,
                    "bb_middle": 100.0,
                    "bb_lower": 90.0,
                    "bb_position": 72.0,
                    "rsi": 56.0,
                }

                with patch("app.engine.SessionLocal", Session), \
                     patch("app.engine.get_adapter", side_effect=_make_adapter), \
                     patch("app.engine.calc_indicators", return_value=mid_high_ind), \
                     patch("app.strategy_docs.DEFAULT_DOCS_DIR", docs_dir), \
                     patch("app.strategy_docs.load_doc", side_effect=lambda slug: load_doc(slug, docs_dir=docs_dir)):
                    res = run_strategy(sid)

                self.assertIsNotNone(res)
                self.assertEqual(res.status, ExecutionStatus.SUCCESS)
                db = Session()
                log = db.query(StrategyLog).filter(StrategyLog.strategy_id == sid).first()
                self.assertIsNotNone(log)
                self.assertEqual(log.parsed_action, "short")
                db.close()
            finally:
                account_risk_coordinator.clear_all()
                engine.dispose()

    def test_backtest_supports_custom_rules_and_defaults_backward_compatibly(self):
        candles = _oscillating_candles(120)

        res_default = simulate_candles(candles, symbol="BTC-USDT-SWAP", position_usdt=100.0, leverage=3)
        res_explicit_default = simulate_candles(
            candles,
            symbol="BTC-USDT-SWAP",
            position_usdt=100.0,
            leverage=3,
            rules=dict(DEFAULT_RULE_THRESHOLDS),
        )
        self.assertEqual(res_default["trades"], res_explicit_default["trades"])
        self.assertEqual(res_default["total_trades"], res_explicit_default["total_trades"])
        self.assertEqual(res_default["final_equity"], res_explicit_default["final_equity"])
        self.assertEqual(res_default["net_pnl"], res_explicit_default["net_pnl"])

        # Very strict thresholds should yield fewer (or zero) trades than loose thresholds
        res_strict = simulate_candles(
            candles,
            symbol="BTC-USDT-SWAP",
            position_usdt=100.0,
            leverage=3,
            rules={
                "bb_high": 99.0,
                "bb_low": 1.0,
                "rsi_high": 95.0,
                "rsi_low": 5.0,
                "close_bb_pos_long": 65.0,
                "close_bb_pos_short": 35.0,
            },
        )
        res_loose = simulate_candles(
            candles,
            symbol="BTC-USDT-SWAP",
            position_usdt=100.0,
            leverage=3,
            rules={
                "bb_high": 65.0,
                "bb_low": 35.0,
                "rsi_high": 52.0,
                "rsi_low": 48.0,
                "close_bb_pos_long": 55.0,
                "close_bb_pos_short": 45.0,
            },
        )
        self.assertGreater(res_loose["total_trades"], res_strict["total_trades"])

        with self.assertRaises(BacktestError):
            simulate_candles(candles, rules={"bb_high": 120.0})

        # run_symbol_backtest inherits rules from doc_slug
        with tempfile.TemporaryDirectory() as tmp:
            docs_dir = Path(tmp)
            save_doc(
                StrategyDoc(
                    slug="bt-loose",
                    name="回测宽松规则",
                    mode="rules",
                    symbols=["BTC-USDT-SWAP"],
                    rules={
                        "bb_high": 65.0,
                        "bb_low": 35.0,
                        "rsi_high": 52.0,
                        "rsi_low": 48.0,
                        "close_bb_pos_long": 55.0,
                        "close_bb_pos_short": 45.0,
                    },
                ),
                docs_dir=docs_dir,
            )
            with patch("app.venues.fetch_public_ohlcv_venue", return_value=candles), \
                 patch("app.strategy_docs.load_doc", side_effect=lambda slug: load_doc(slug, docs_dir=docs_dir)):
                bt_res = run_symbol_backtest(
                    exchange="okx",
                    symbol="BTC-USDT-SWAP",
                    timeframe="15m",
                    doc_slug="bt-loose",
                    position_usdt=100.0,
                    leverage=3,
                )
            self.assertEqual(bt_res["total_trades"], res_loose["total_trades"])


if __name__ == "__main__":
    unittest.main()
