"""P0-03 tests: account/exchange/environment data isolation and daily loss circuit breaker."""

from __future__ import annotations

import unittest
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.accounting.pnl_service import (
    LedgerSyncStatus,
    compute_today_pnl_for_risk,
    record_ledger_sync_state,
)
from app.models import Base, ExecutionFill, Strategy, Trade
from app.risk_guard import check_open_risk
from app.time_utils import utc_now_naive


class AccountScopeTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def tearDown(self):
        self.engine.dispose()

    def test_account_b_loss_not_offset_by_account_a_profit_and_trips_daily_limit(self):
        db = self.Session()
        now = utc_now_naive()
        db.add_all([
            ExecutionFill(
                exchange="okx", environment="demo", account_key="account-A",
                symbol="BTC-USDT-SWAP", order_id="oA", fill_id="fA", side="sell",
                price="100", contracts="1", realized_pnl="100", fee_signed="0",
                fee_currency="USDT", filled_at=now,
            ),
            ExecutionFill(
                exchange="okx", environment="demo", account_key="account-B",
                symbol="BTC-USDT-SWAP", order_id="oB", fill_id="fB", side="sell",
                price="100", contracts="1", realized_pnl="-80", fee_signed="0",
                fee_currency="USDT", filled_at=now,
            ),
        ])
        db.commit()
        record_ledger_sync_state(
            db, exchange="okx", environment="demo", account_id="account-B",
            status=LedgerSyncStatus.OK, success_at=now, is_complete=True,
        )

        summary_b = compute_today_pnl_for_risk(
            db, exchange="okx", environment="demo", account_id="account-B", now_utc=now,
        )
        self.assertTrue(summary_b.confirmed)
        self.assertEqual(summary_b.net_pnl, Decimal("-80"))

        strat = Strategy(
            name="B-Strat", prompt_template="t", leverage=3, max_daily_loss_pct=5.0,
        )
        decision = check_open_risk(
            strategy=strat, symbol="BTC-USDT-SWAP", side="long", confidence=80,
            entry_price=100.0, tp_price=110.0, sl_price=95.0, equity=1000.0,
            all_positions=[], today_realized_pnl=float(summary_b.net_pnl),
            today_pnl_confirmed=summary_b.confirmed,
        )
        self.assertFalse(decision.allowed)
        self.assertIn("日亏损上限", decision.reason)
        db.close()

    def test_demo_profit_never_offsets_live_loss_and_exchanges_isolated(self):
        db = self.Session()
        now = utc_now_naive()
        db.add_all([
            ExecutionFill(
                exchange="okx", environment="demo", account_key="acct-1",
                symbol="BTC-USDT-SWAP", order_id="o1", fill_id="f1", side="sell",
                price="100", contracts="1", realized_pnl="500", fee_signed="0",
                fee_currency="USDT", filled_at=now,
            ),
            ExecutionFill(
                exchange="okx", environment="live", account_key="acct-1",
                symbol="BTC-USDT-SWAP", order_id="o2", fill_id="f2", side="sell",
                price="100", contracts="1", realized_pnl="-60", fee_signed="-2",
                fee_currency="USDT", filled_at=now,
            ),
            ExecutionFill(
                exchange="binance", environment="live", account_key="acct-1",
                symbol="BTC-USDT-SWAP", order_id="o3", fill_id="f3", side="sell",
                price="100", contracts="1", realized_pnl="300", fee_signed="0",
                fee_currency="USDT", filled_at=now,
            ),
            # Legacy trade with unknown attribution must NOT pollute current account
            Trade(
                strategy_id=1, symbol="BTC-USDT-SWAP", side="long", action="close",
                price=100.0, quantity=1.0, pnl=999.0, fee=0.0,
                exchange="LEGACY", environment="LEGACY", account_id="LEGACY", created_at=now,
            ),
        ])
        db.commit()
        record_ledger_sync_state(
            db, exchange="okx", environment="live", account_id="acct-1",
            status=LedgerSyncStatus.OK, success_at=now, is_complete=True,
        )

        live_okx = compute_today_pnl_for_risk(
            db, exchange="okx", environment="live", account_id="acct-1", now_utc=now,
        )
        self.assertTrue(live_okx.confirmed)
        self.assertEqual(live_okx.realized_pnl, Decimal("-60"))
        self.assertEqual(live_okx.trading_fee, Decimal("-2"))
        self.assertEqual(live_okx.net_pnl, Decimal("-62"))
        self.assertGreaterEqual(live_okx.legacy_excluded_count, 1)
        db.close()

    def test_missing_live_ledger_fails_closed_when_daily_loss_enabled(self):
        db = self.Session()
        now = utc_now_naive()
        summary = compute_today_pnl_for_risk(
            db, exchange="okx", environment="live", account_id="live-acct-no-fills",
            now_utc=now, ledger_sync_confirmed=None,
        )
        self.assertFalse(summary.confirmed)
        self.assertEqual(summary.data_status, LedgerSyncStatus.NEVER_SYNCED.value)

        strat = Strategy(name="Live", prompt_template="t", leverage=3, max_daily_loss_pct=5.0)
        decision = check_open_risk(
            strategy=strat, symbol="BTC-USDT-SWAP", side="long", confidence=80,
            entry_price=100.0, tp_price=110.0, sl_price=95.0, equity=1000.0,
            all_positions=[], today_realized_pnl=None,
            today_pnl_confirmed=summary.confirmed,
            today_pnl_unknown_reason=summary.unknown_reason,
        )
        self.assertFalse(decision.allowed)
        self.assertIn("Fail Closed", decision.reason)
        db.close()


if __name__ == "__main__":
    unittest.main()
