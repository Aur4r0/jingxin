"""P0-02 tests: strict demo vs live execution context and client cache isolation."""

from __future__ import annotations

import threading
import unittest
from dataclasses import FrozenInstanceError
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.factory import get_adapter, invalidate_adapter_cache
from app.config import encrypt_value
from app.exceptions import ExchangeAuthenticationError
from app.execution.context import (
    build_execution_context,
    load_venue_credentials,
    resolve_strategy_environment,
)
from app.models import Base, Strategy, SystemConfig


class EnvironmentIsolationTests(unittest.TestCase):
    def setUp(self):
        invalidate_adapter_cache()
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def tearDown(self):
        invalidate_adapter_cache()
        self.engine.dispose()

    def _make_cfg(self):
        return SystemConfig(
            id=1,
            okx_simulated=True,
            okx_sim_api_key_enc=encrypt_value("sim-key-1"),
            okx_sim_secret_key_enc=encrypt_value("sim-sec-1"),
            okx_sim_passphrase_enc=encrypt_value("sim-pass-1"),
            okx_api_key_enc=encrypt_value("live-key-1"),
            okx_secret_key_enc=encrypt_value("live-sec-1"),
            okx_passphrase_enc=encrypt_value("live-pass-1"),
        )

    def test_execution_context_is_immutable(self):
        cfg = self._make_cfg()
        ctx, _ = build_execution_context(cfg, exchange="okx", environment="demo", strategy_id=1)
        with self.assertRaises(FrozenInstanceError):
            ctx.environment = "live"  # type: ignore[misc]

    def test_demo_and_live_get_distinct_clients_and_never_mutate_in_place(self):
        cfg = self._make_cfg()
        demo_ctx, demo_creds = build_execution_context(cfg, exchange="okx", environment="demo")
        live_ctx, live_creds = build_execution_context(cfg, exchange="okx", environment="live")

        demo_adapter = get_adapter(demo_ctx, demo_creds)
        live_adapter = get_adapter(live_ctx, live_creds)

        self.assertIsNot(demo_adapter, live_adapter)
        self.assertIsNot(demo_adapter.client, live_adapter.client)
        self.assertEqual(demo_adapter.client.apiKey, "sim-key-1")
        self.assertEqual(demo_adapter.client.headers.get("x-simulated-trading"), "1")
        self.assertEqual(live_adapter.client.apiKey, "live-key-1")
        self.assertNotIn("x-simulated-trading", live_adapter.client.headers)

        # Updating credentials must create a NEW adapter without mutating the old one
        cfg.okx_sim_api_key_enc = encrypt_value("sim-key-2")
        demo_ctx2, demo_creds2 = build_execution_context(cfg, exchange="okx", environment="demo")
        demo_adapter2 = get_adapter(demo_ctx2, demo_creds2)
        self.assertIsNot(demo_adapter, demo_adapter2)
        self.assertEqual(demo_adapter.client.apiKey, "sim-key-1")
        self.assertEqual(demo_adapter2.client.apiKey, "sim-key-2")

    def test_missing_demo_creds_never_fall_back_to_live_and_vice_versa(self):
        live_only_cfg = SystemConfig(
            id=1,
            okx_simulated=True,
            okx_api_key_enc=encrypt_value("live-only-key"),
            okx_secret_key_enc=encrypt_value("live-only-sec"),
            okx_passphrase_enc=encrypt_value("live-only-pass"),
        )
        demo_creds = load_venue_credentials(live_only_cfg, "okx", "demo")
        self.assertFalse(demo_creds.is_complete)
        self.assertEqual(demo_creds.api_key, "")
        with self.assertRaises(ExchangeAuthenticationError):
            demo_creds.require_complete()

        demo_only_cfg = SystemConfig(
            id=1,
            okx_simulated=False,
            okx_sim_api_key_enc=encrypt_value("demo-only-key"),
            okx_sim_secret_key_enc=encrypt_value("demo-only-sec"),
            okx_sim_passphrase_enc=encrypt_value("demo-only-pass"),
        )
        live_creds = load_venue_credentials(demo_only_cfg, "okx", "live")
        self.assertFalse(live_creds.is_complete)
        self.assertEqual(live_creds.api_key, "")
        with self.assertRaises(ExchangeAuthenticationError):
            live_creds.require_complete()

    def test_switching_ui_view_mode_does_not_flip_demo_strategy_to_live(self):
        cfg = self._make_cfg()
        strat = Strategy(
            name="Demo Strat", enabled=True, exchange="okx", execution_environment="demo",
            prompt_template="t", symbols_json='["BTC-USDT-SWAP"]',
        )
        cfg.okx_simulated = False  # User switched UI view to live
        self.assertEqual(resolve_strategy_environment(strat, cfg), "demo")

    def test_concurrent_demo_and_live_adapter_access_isolated(self):
        cfg = self._make_cfg()
        results: dict[str, tuple[str, str | None]] = {}
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def worker(env: str):
            try:
                barrier.wait(timeout=5.0)
                ctx, creds = build_execution_context(cfg, exchange="okx", environment=env)
                adapter = get_adapter(ctx, creds)
                results[env] = (adapter.client.apiKey, adapter.client.headers.get("x-simulated-trading"))
            except BaseException as exc:
                errors.append(exc)
                barrier.abort()

        t1 = threading.Thread(target=worker, args=("demo",))
        t2 = threading.Thread(target=worker, args=("live",))
        t1.start(); t2.start(); t1.join(timeout=10.0); t2.join(timeout=10.0)

        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results["demo"], ("sim-key-1", "1"))
        self.assertEqual(results["live"], ("live-key-1", None))


if __name__ == "__main__":
    unittest.main()
