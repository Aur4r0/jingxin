"""Regression tests for the 6 frontend safety and state-sync must-fix items."""

import base64
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("ENCRYPTION_KEY", base64.urlsafe_b64encode(b"0" * 32).decode())
os.environ.setdefault("APP_USERNAME", "test-admin")
os.environ.setdefault("APP_SESSION_SECRET", "test-session-secret-only")
os.environ.setdefault("APP_PASSWORD_HASH", "test-hash")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.main import app
from app.models import Base, Strategy, StrategyLog, SystemConfig, get_db
from app.risk_overview import build_risk_overview
from app.ui_views import execution_state
from helpers import authenticated_client


class FrontendSafetyAndStateSyncTests(unittest.TestCase):
    def setUp(self):
        from app.main import AuthRequiredMiddleware

        AuthRequiredMiddleware.login_attempts.clear()
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        db = self.Session()
        try:
            db.add(SystemConfig(okx_simulated=True))
            db.commit()
        finally:
            db.close()

        def _override_db():
            session = self.Session()
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db] = _override_db
        self.client = authenticated_client()

    def tearDown(self):
        app.dependency_overrides.clear()
        Base.metadata.drop_all(self.engine)
        self.engine.dispose()

    def test_execution_state_new_statuses_and_legacy_fallback(self):
        # FILL_SYNC_PENDING / PENDING must be neutral, never negative
        pending_log = SimpleNamespace(
            execution_status="PENDING",
            risk_result="FILL_SYNC_PENDING",
            order_placed=False,
            error_message="正在分页同步历史成交，本轮暂缓平仓",
            parsed_action="close_long",
            parsed_reasoning="",
        )
        st = execution_state(pending_log)
        self.assertEqual(st["label"], "等待成交同步 · 暂缓平仓")
        self.assertEqual(st["kind"], "neutral")

        # PROTECTION_FAILED & UNKNOWN must be negative with explicit manual-action labels
        prot_log = SimpleNamespace(
            execution_status="PROTECTION_FAILED",
            risk_result="",
            order_placed=True,
            error_message="止损挂单失败",
            parsed_action="long",
            parsed_reasoning="",
        )
        st = execution_state(prot_log)
        self.assertEqual(st["label"], "保护单失败 · 需人工补挂")
        self.assertEqual(st["kind"], "negative")

        unk_log = SimpleNamespace(
            execution_status="UNKNOWN",
            risk_result="",
            order_placed=True,
            error_message="请求超时，订单状态未知",
            parsed_action="long",
            parsed_reasoning="",
        )
        st = execution_state(unk_log)
        self.assertEqual(st["label"], "状态未知 · 需人工核对")
        self.assertEqual(st["kind"], "negative")

        # PARTIAL_SUCCESS
        partial_log = SimpleNamespace(
            execution_status="PARTIAL_SUCCESS",
            risk_result="",
            order_placed=True,
            error_message="部分成交",
            parsed_action="long",
            parsed_reasoning="",
        )
        st = execution_state(partial_log)
        self.assertEqual(st["label"], "部分成交 · 保留保护单")
        self.assertEqual(st["kind"], "warning")

        # RISK_REJECTED variants
        attr_log = SimpleNamespace(
            execution_status="RISK_REJECTED",
            risk_result="ATTRIBUTION_UNPROVEN",
            order_placed=False,
            error_message="归属未证实",
            parsed_action="close_long",
            parsed_reasoning="",
        )
        self.assertEqual(execution_state(attr_log)["label"], "归属未证实 · 暂缓平仓")
        self.assertEqual(execution_state(attr_log)["kind"], "warning")

        em_log = SimpleNamespace(
            execution_status="RISK_REJECTED",
            risk_result="EMERGENCY_STOPPED",
            order_placed=False,
            error_message="已激活紧急停止",
            parsed_action="long",
            parsed_reasoning="",
        )
        self.assertEqual(execution_state(em_log)["label"], "紧急停止拦截")
        self.assertEqual(execution_state(em_log)["kind"], "warning")

        generic_rej = SimpleNamespace(
            execution_status="RISK_REJECTED",
            risk_result="CONFIDENCE_TOO_LOW",
            order_placed=False,
            error_message="置信度不足",
            parsed_action="long",
            parsed_reasoning="",
        )
        self.assertEqual(execution_state(generic_rej)["label"], "风控已拦截")
        self.assertEqual(execution_state(generic_rej)["kind"], "warning")

        # DATA_ERROR, AI_ERROR, ORDER_FAILED, HOLD, SUCCESS
        data_err = SimpleNamespace(
            execution_status="DATA_ERROR",
            risk_result="",
            order_placed=False,
            error_message="历史超窗",
            parsed_action="close_long",
            parsed_reasoning="",
        )
        self.assertEqual(execution_state(data_err)["label"], "数据同步保护拦截")
        self.assertEqual(execution_state(data_err)["kind"], "warning")

        ai_err = SimpleNamespace(
            execution_status="AI_ERROR",
            risk_result="",
            order_placed=False,
            error_message="AI 超时",
            parsed_action="hold",
            parsed_reasoning="",
        )
        self.assertEqual(execution_state(ai_err)["label"], "执行异常")
        self.assertEqual(execution_state(ai_err)["kind"], "negative")

        hold_log = SimpleNamespace(
            execution_status="HOLD",
            risk_result="",
            order_placed=False,
            error_message="",
            parsed_action="hold",
            parsed_reasoning="等待突破",
        )
        self.assertEqual(execution_state(hold_log)["label"], "观望")
        self.assertEqual(execution_state(hold_log)["kind"], "neutral")

        ok_log = SimpleNamespace(
            execution_status="SUCCESS",
            risk_result="",
            order_placed=True,
            error_message="",
            parsed_action="long",
            parsed_reasoning="突破做多",
        )
        self.assertEqual(execution_state(ok_log)["label"], "已执行")
        self.assertEqual(execution_state(ok_log)["kind"], "positive")

        # Legacy record without execution_status
        legacy = SimpleNamespace(
            order_placed=True,
            error_message="保护单未确认",
            parsed_action="long",
            parsed_reasoning="",
        )
        self.assertEqual(execution_state(legacy)["label"], "已提交 · 待核对")

    def test_risk_overview_filters_fill_sync_pending_and_flags_critical(self):
        db = self.Session()
        try:
            s = Strategy(
                name="测试策略",
                enabled=False,
                exchange="okx",
                execution_environment="demo",
                prompt_template="test",
            )
            db.add(s)
            db.flush()
            acct = "UNCONFIGURED"
            db.add_all([
                StrategyLog(
                    strategy_id=s.id,
                    exchange="okx",
                    environment="demo",
                    account_id=acct,
                    symbol="BTC-USDT-SWAP",
                    parsed_action="close_long",
                    execution_status="PENDING",
                    risk_result="FILL_SYNC_PENDING",
                    error_message="分页续读中，暂缓平仓",
                ),
                StrategyLog(
                    strategy_id=s.id,
                    exchange="okx",
                    environment="demo",
                    account_id=acct,
                    symbol="ETH-USDT-SWAP",
                    parsed_action="long",
                    execution_status="PROTECTION_FAILED",
                    risk_result="",
                    error_message="TP/SL 创建失败",
                ),
                StrategyLog(
                    strategy_id=s.id,
                    exchange="okx",
                    environment="demo",
                    account_id=acct,
                    symbol="SOL-USDT-SWAP",
                    parsed_action="short",
                    execution_status="UNKNOWN",
                    risk_result="",
                    error_message="下单超时状态未知",
                ),
            ])
            db.commit()

            ov = build_risk_overview(db, exchange="okx", environment="demo", account_id=acct)
            messages = [a["message"] for a in ov["recent_alerts"]]
            self.assertNotIn("分页续读中，暂缓平仓", messages)
            self.assertIn("TP/SL 创建失败", messages)
            self.assertIn("下单超时状态未知", messages)
            self.assertEqual(ov["global_recent_alerts_count"], 2)

            by_status = {a["execution_status"]: a for a in ov["recent_alerts"]}
            self.assertTrue(by_status["PROTECTION_FAILED"]["needs_manual_attention"])
            self.assertEqual(by_status["PROTECTION_FAILED"]["severity"], "critical")
            self.assertIn("保护单失败", by_status["PROTECTION_FAILED"]["severity_label"])
            self.assertTrue(by_status["UNKNOWN"]["needs_manual_attention"])
            self.assertEqual(by_status["UNKNOWN"]["severity"], "critical")
            self.assertIn("状态未知", by_status["UNKNOWN"]["severity_label"])
        finally:
            db.close()

    def test_positions_action_result_outside_monitor_content(self):
        resp = self.client.get("/positions")
        self.assertEqual(resp.status_code, 200)
        html = resp.text
        pos_result_idx = html.find('id="positionActionResult"')
        monitor_content_idx = html.find('id="monitorContent"')
        self.assertGreater(pos_result_idx, -1)
        self.assertGreater(monitor_content_idx, -1)
        self.assertLess(
            pos_result_idx,
            monitor_content_idx,
            "#positionActionResult must be placed outside/above #monitorContent",
        )
        self.assertIn("scope:{exchange,environment}", html)
        self.assertIn("danger:true", html)

    def test_logs_page_renders_execution_status_and_critical_hint(self):
        db = self.Session()
        try:
            s = Strategy(name="日志策略", enabled=False, prompt_template="test")
            db.add(s)
            db.flush()
            db.add_all([
                StrategyLog(
                    strategy_id=s.id,
                    symbol="BTC-USDT-SWAP",
                    parsed_action="long",
                    execution_status="PROTECTION_FAILED",
                    risk_result="",
                    error_message="止损挂单失败",
                ),
                StrategyLog(
                    strategy_id=s.id,
                    symbol="ETH-USDT-SWAP",
                    parsed_action="close_long",
                    execution_status="PENDING",
                    risk_result="FILL_SYNC_PENDING",
                    error_message="等待分页成交同步",
                ),
            ])
            db.commit()
        finally:
            db.close()

        resp = self.client.get("/logs")
        self.assertEqual(resp.status_code, 200)
        html = resp.text
        self.assertIn("保护单失败 · 需人工补挂", html)
        self.assertIn("高危处置提示：请立即核对交易所实际持仓与止盈止损挂单", html)
        self.assertIn("PROTECTION_FAILED", html)
        self.assertIn("等待成交同步 · 暂缓平仓", html)
        self.assertIn("FILL_SYNC_PENDING", html)
        self.assertIn('<p class="jx-caption">等待分页成交同步</p>', html)

    def test_strategy_edit_leverage_cap_and_live_execution_env_roundtrip(self):
        # 1. New strategy page has leverage max=20 and live execution controls
        new_resp = self.client.get("/strategies/new")
        self.assertEqual(new_resp.status_code, 200)
        new_html = new_resp.text
        self.assertIn('id="field-leverage"', new_html)
        self.assertIn('max="20"', new_html)
        self.assertNotIn('max="125"', new_html)
        self.assertIn('id="field-execution_environment"', new_html)
        self.assertIn('id="field-live_enabled"', new_html)
        self.assertIn("window.originalStrategy", new_html)

        # 2. Leverage > 20 rejected with 422 by backend schema
        bad_resp = self.client.post(
            "/api/strategies",
            json={
                "name": "高杠杆测试",
                "enabled": False,
                "exchange": "okx",
                "execution_environment": "demo",
                "live_enabled": False,
                "prompt_template": "test prompt",
                "symbols": ["BTC-USDT-SWAP"],
                "leverage": 21,
            },
        )
        self.assertEqual(bad_resp.status_code, 422)

        # 3. Create paused live strategy with live_enabled=True and leverage=20
        create_resp = self.client.post(
            "/api/strategies",
            json={
                "name": "实盘策略测试",
                "enabled": False,
                "exchange": "binance",
                "execution_environment": "live",
                "live_enabled": True,
                "prompt_template": "test prompt",
                "symbols": ["BTC-USDT-SWAP"],
                "leverage": 20,
            },
        )
        self.assertEqual(create_resp.status_code, 200, create_resp.text)
        created = create_resp.json()
        self.assertEqual(created["exchange"], "binance")
        self.assertEqual(created["execution_environment"], "live")
        self.assertTrue(created["live_enabled"])
        self.assertEqual(created["leverage"], 20)

        # 4. Edit page accurately backfills exchange, execution_environment, and live_enabled
        edit_resp = self.client.get(f"/strategies/{created['id']}/edit")
        self.assertEqual(edit_resp.status_code, 200)
        edit_html = edit_resp.text
        self.assertIn('<option value="binance" selected>Binance</option>', edit_html)
        self.assertIn('<option value="live" selected>实盘 · 真实资金</option>', edit_html)
        self.assertIn('id="field-live_enabled" name="live_enabled" checked', edit_html)

        # 5. Update back to demo + live_enabled=False
        with patch("app.routers.strategies.update_strategy_job"):
            upd_resp = self.client.put(
                f"/api/strategies/{created['id']}",
                json={"execution_environment": "demo", "live_enabled": False},
            )
        self.assertEqual(upd_resp.status_code, 200, upd_resp.text)
        updated = upd_resp.json()
        self.assertEqual(updated["execution_environment"], "demo")
        self.assertFalse(updated["live_enabled"])

    def test_soft_refresh_reinit_and_static_cache_versions(self):
        # H-1: strategy_edit must not cache detached strategyForm and must reinit on jx:content-refreshed
        edit_html = self.client.get("/strategies/new").text
        self.assertNotIn("const strategyForm = document.getElementById('strategyForm')", edit_html)
        self.assertIn("function getStrategyForm()", edit_html)
        self.assertIn("function initStrategyEditorUI()", edit_html)
        self.assertIn("window.addEventListener('jx:content-refreshed', initStrategyEditorUI)", edit_html)

        # prompt_templates also reinitializes on jx:content-refreshed
        pt_html = self.client.get("/prompt-templates").text
        self.assertIn("window.addEventListener('jx:content-refreshed', initPromptTemplatesPage)", pt_html)

        # L-1: modified static scripts carry updated cache-busting query version
        for path in ("/positions", "/logs", "/overview", "/trades"):
            self.assertIn("/static/monitor.js?v=20261230-1", self.client.get(path).text, path)
        self.assertIn("/static/strategy_docs.js?v=20261230-1", self.client.get("/strategy-docs").text)


if __name__ == "__main__":
    unittest.main()
