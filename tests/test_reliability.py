import unittest
from unittest.mock import MagicMock, patch
import ccxt
from app.security import hash_password, verify_password
from app.engine import sync_positions
from app.runtime_status import snapshot
from app.exchange_errors import explain

class ReliabilityTests(unittest.TestCase):
    def _make_scoped_db(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from app.config import encrypt_value
        from app.execution.context import build_execution_context
        from app.models import Base, Position, SystemConfig

        eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(eng)
        Session = sessionmaker(bind=eng)
        db = Session()
        cfg = SystemConfig(
            id=1,
            okx_simulated=True,
            okx_sim_api_key_enc=encrypt_value("rel-sim-k"),
            okx_sim_secret_key_enc=encrypt_value("rel-sim-s"),
            okx_sim_passphrase_enc=encrypt_value("rel-sim-p"),
        )
        db.add(cfg)
        db.commit()
        ctx, _ = build_execution_context(cfg, exchange="okx", environment="demo")
        db.add(Position(
            exchange="okx", environment="demo", account_id=ctx.account_id,
            symbol="BTC-USDT-SWAP", side="long", size=1.0, avg_price=90000.0,
        ))
        db.commit()
        db.close()
        return eng, Session

    def test_failed_fetch_does_not_clear_positions(self):
        from app.adapters.factory import (
            clear_adapter_factory_overrides,
            invalidate_adapter_cache,
            register_adapter_factory_override,
        )
        from app.models import Position

        eng, Session = self._make_scoped_db()
        fake = MagicMock()
        fake.fetch_positions.side_effect = RuntimeError("网络连接失败")
        register_adapter_factory_override("okx", lambda ctx, creds, pub: fake)
        try:
            with patch("app.engine.SessionLocal", Session):
                self.assertFalse(sync_positions())
            check_db = Session()
            try:
                self.assertEqual(check_db.query(Position).count(), 1)
            finally:
                check_db.close()
            self.assertFalse(snapshot()["positions"]["ok"])
        finally:
            clear_adapter_factory_overrides()
            invalidate_adapter_cache()
            eng.dispose()

    def test_empty_success_clears_positions(self):
        from app.adapters.factory import (
            clear_adapter_factory_overrides,
            invalidate_adapter_cache,
            register_adapter_factory_override,
        )
        from app.models import Position

        eng, Session = self._make_scoped_db()
        fake = MagicMock()
        fake.fetch_positions.return_value = []
        fake.fetch_pending_tpsl_map.return_value = {}
        register_adapter_factory_override("okx", lambda ctx, creds, pub: fake)
        try:
            with patch("app.engine.SessionLocal", Session):
                self.assertTrue(sync_positions())
            check_db = Session()
            try:
                self.assertEqual(check_db.query(Position).count(), 0)
            finally:
                check_db.close()
            self.assertTrue(snapshot()["positions"]["ok"])
        finally:
            clear_adapter_factory_overrides()
            invalidate_adapter_cache()
            eng.dispose()
    def test_password_hash(self):
        encoded=hash_password('test-password-123')
        self.assertTrue(verify_password('test-password-123',encoded))
        self.assertFalse(verify_password('wrong',encoded))
        self.assertFalse(verify_password('wrong','invalid'))
    def test_errors_redacted(self):
        self.assertIn('网络',explain(ccxt.NetworkError('secret-token')))
        self.assertNotIn('secret-token',explain(ccxt.AuthenticationError('secret-token')))
    def test_missing_market_data_never_calls_ai_or_places_order(self):
        from app.engine import _run_strategy_for_symbol
        from types import SimpleNamespace
        db=MagicMock()
        with patch('app.engine.fetch_ohlcv',return_value=[]),patch('app.engine.fetch_ticker',return_value={}),patch('app.engine.call_ai') as ai,patch('app.engine.place_order') as order:
            _run_strategy_for_symbol(db,SimpleNamespace(id=1),'BTC-USDT-SWAP',100,100,[])
        ai.assert_not_called();order.assert_not_called();db.commit.assert_called_once()
    def test_strategy_execution_is_mutually_exclusive(self):
        from app.engine import run_strategy, _strategy_execution_locks
        from threading import Lock
        lock=Lock();lock.acquire();_strategy_execution_locks[123456]=lock
        with patch('app.engine._run_strategy_impl') as execute:
            run_strategy(123456)
            execute.assert_not_called()
        lock.release()
    def test_session_source_check(self):
        from fastapi.testclient import TestClient
        from app.main import app
        client=TestClient(app)
        response=client.post('/login',data={'username':'x','password':'x'},headers={'origin':'https://unrelated.invalid'})
        self.assertEqual(response.status_code,403)
    def test_instance_lock_excludes_second_holder(self):
        import tempfile,os
        from app.instance_lock import acquire
        with tempfile.TemporaryDirectory() as folder:
            old=os.getcwd()
            try:
                os.chdir(folder)
                first=acquire()
                try:
                    with self.assertRaises(RuntimeError):acquire()
                finally:first.close()
                acquire().close()
            finally:os.chdir(old)
