"""P0-05 tests: EmergencyService persistent stop, verified close-all, partial fill & idempotency."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.execution.context import ExecutionContext
from app.models import Base, Strategy, SystemConfig
from app.risk.emergency_service import EmergencyScope, EmergencyService, is_emergency_stopped
from app.time_utils import utc_now


class EmergencyServiceTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def tearDown(self):
        self.engine.dispose()

    def test_persistent_emergency_stop_survives_restart_and_never_auto_resumes(self):
        db1 = self.Session()
        db1.add(SystemConfig(id=1, okx_simulated=True))
        s = Strategy(name="S1", enabled=True, exchange="okx", execution_environment="demo", prompt_template="t")
        db1.add(s)
        db1.commit()

        stopped_jobs = []
        svc = EmergencyService(stop_job_callback=stopped_jobs.append)
        res = svc.pause_trading(
            db1,
            scope=EmergencyScope(exchanges=("okx",), environment="demo"),
            reason="manual halt",
            idempotency_key="pause-1",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(stopped_jobs, [s.id])
        db1.close()

        # Simulate app restart with fresh DB session
        db2 = self.Session()
        active, reason = is_emergency_stopped(db2, exchange="okx", environment="demo")
        self.assertTrue(active)
        self.assertEqual(reason, "manual halt")
        # Live environment was not selected in scope
        live_active, _ = is_emergency_stopped(db2, exchange="okx", environment="live")
        self.assertFalse(live_active)
        db2.close()

    def test_partial_close_preserves_tpsl_and_reports_manual_attention(self):
        db = self.Session()
        db.add(SystemConfig(id=1, okx_simulated=True))
        db.commit()

        adapter = MagicMock()
        adapter.cancel_open_orders.return_value = 1
        # Before close: 10 contracts; after close: still 4 remaining!
        adapter.fetch_positions.side_effect = [
            [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 10}],
            [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 4}],
        ]
        adapter.close_position.return_value = {"id": "c-1"}
        adapter.fetch_order.return_value = {"id": "c-1", "status": "partially_filled", "filled": 6}

        ctx = ExecutionContext("okx", "demo", "acct-1", None, "e", "v", utc_now())
        svc = EmergencyService(adapter_resolver=lambda cfg, ex, env: (ctx, adapter))
        result = svc.close_all_positions(
            db,
            scope=EmergencyScope(exchanges=("okx",), environment="demo"),
            idempotency_key="close-partial-1",
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "PARTIAL_SUCCESS")
        adapter.cancel_open_orders.assert_called_once_with(entry_only=True)
        # CRITICAL: Protection orders MUST NOT be canceled while 4 contracts remain!
        adapter.cancel_position_tpsl.assert_not_called()
        self.assertGreater(len(result["manual_attention_items"]), 0)

        # Idempotent retry returns cached result without calling close_position again
        retry = svc.close_all_positions(
            db,
            scope=EmergencyScope(exchanges=("okx",), environment="demo"),
            idempotency_key="close-partial-1",
        )
        self.assertEqual(retry["operation_id"], result["operation_id"])
        self.assertEqual(adapter.close_position.call_count, 1)
        db.close()

    def test_multi_exchange_one_failure_does_not_abort_others(self):
        db = self.Session()
        db.add(SystemConfig(id=1, okx_simulated=True))
        db.commit()

        bin_adapter = MagicMock()
        bin_adapter.cancel_open_orders.return_value = 0
        bin_adapter.fetch_positions.side_effect = [
            [{"symbol": "ETH/USDT:USDT", "side": "short", "contracts": 2}],
            [],
        ]
        bin_adapter.close_position.return_value = {"id": "b-close-1"}
        bin_adapter.fetch_order.return_value = {"id": "b-close-1", "status": "closed", "filled": 2}
        bin_adapter.cancel_position_tpsl.return_value = 1

        def resolver(cfg, ex, env):
            if ex == "okx":
                raise RuntimeError("OKX network unreachable")
            return ExecutionContext(ex, env, f"{ex}-acct", None, "e", "v", utc_now()), bin_adapter

        svc = EmergencyService(adapter_resolver=resolver)
        res = svc.close_all_positions(
            db,
            scope=EmergencyScope(exchanges=("okx", "binance"), environment="demo"),
            idempotency_key="multi-ex-1",
        )
        self.assertEqual(res["status"], "PARTIAL_SUCCESS")
        self.assertEqual(res["closed_count"], 1)
        bin_adapter.close_position.assert_called_once()
        bin_adapter.cancel_position_tpsl.assert_called_once_with("ETH-USDT-SWAP", "short")
        db.close()


if __name__ == "__main__":
    unittest.main()
