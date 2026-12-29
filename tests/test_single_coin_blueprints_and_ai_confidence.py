"""Tests for Loop 3: single-coin blueprints (btc/eth/sol) and AI confidence normalization."""

from __future__ import annotations

import json
import math
import re
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.ai_client as ai_client
import app.engine as engine_mod
from app.models import Base, Strategy
from app.risk_guard import MAX_HARD_LEVERAGE
from app.strategy_docs import (
    DEFAULT_DOCS_DIR,
    SECRET_RE,
    get_raw_doc,
    import_doc_to_strategy,
    list_docs,
    load_doc,
    parse_doc_text,
    render_doc,
    split_front_matter,
)


SINGLE_COIN_SPECS = {
    "btc": {
        "symbol": "BTC-USDT-SWAP",
        "interval_minutes": 5,
        "timeframe": "5m",
        "leverage": 5,
    },
    "eth": {
        "symbol": "ETH-USDT-SWAP",
        "interval_minutes": 15,
        "timeframe": "15m",
        "leverage": 5,
    },
    "sol": {
        "symbol": "SOL-USDT-SWAP",
        "interval_minutes": 30,
        "timeframe": "15m",
        "leverage": 3,
    },
}


def _sample_engine_template_vars(symbol: str, timeframe: str = "4h") -> dict:
    """Mirror the exact template_vars keys built in app/engine.py."""
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "klines": "01-01 00:00 | 100.00 | 102.00 | 99.00 | 101.00 | 1234.50",
        "current_time": "2026-12-29 09:00:00",
        "current_price": "101.00",
        "bb_upper": "105.00",
        "bb_middle": "100.00",
        "bb_lower": "95.00",
        "bb_position": "60.0",
        "rsi": "55.5",
        "macd": "0.4500",
        "macd_signal": "0.3200",
        "macd_histogram": "0.1300",
        "macd_cross": "金叉",
        "avg_volume": "1000.0",
        "last_volume": "1500.0",
        "volume_change": "50.0",
        "volume_trend": "放量",
        "upper_shadow_ratio": "0.5",
        "lower_shadow_ratio": "12.5",
        "trend_20": "上涨",
        "change_20_pct": 2.35,
        "equity": "1000.0",
        "available_balance": "900.0",
        "position_info": "无持仓",
        "indicators": "{}",
        "bb_width_pct": 10.0,
        "volume_ratio": 1.5,
        "account_balance": "1000.0",
        "position_notional_usdt": "100.0",
    }


class SingleCoinBlueprintsTests(unittest.TestCase):
    def test_all_builtin_docs_including_single_coin_load_cleanly(self):
        docs, errors = list_docs(DEFAULT_DOCS_DIR)
        self.assertEqual(errors, [])
        slugs = {d.slug for d in docs}
        expected = {"simple", "scalping", "reversal-scalp", "md", "btc", "eth", "sol"}
        self.assertTrue(expected.issubset(slugs))

    def test_single_coin_docs_metadata_safety_and_prompt_formatting(self):
        unformatted_placeholder_re = re.compile(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}")

        for slug, spec in SINGLE_COIN_SPECS.items():
            with self.subTest(slug=slug):
                raw_text = get_raw_doc(slug, docs_dir=DEFAULT_DOCS_DIR)
                self.assertIsNone(SECRET_RE.search(raw_text))

                meta, _body = split_front_matter(raw_text)
                self.assertNotIn("enabled", meta, f"{slug}.md must not declare top-level YAML enabled")
                header_before_scan = raw_text.split("---", 2)[1].split("scan:")[0]
                self.assertNotIn("enabled:", header_before_scan)

                doc = load_doc(slug, docs_dir=DEFAULT_DOCS_DIR)
                self.assertEqual(doc.slug, slug)
                self.assertEqual(doc.exchange, "okx")
                self.assertEqual(doc.mode, "ai")
                self.assertTrue(doc.use_ai)
                self.assertFalse(doc.scan_enabled)
                self.assertEqual(doc.symbols, [spec["symbol"]])
                self.assertEqual(doc.interval_minutes, spec["interval_minutes"])
                self.assertEqual(doc.timeframe, spec["timeframe"])
                self.assertEqual(doc.leverage, spec["leverage"])
                self.assertGreaterEqual(doc.leverage, 1)
                self.assertLessEqual(doc.leverage, MAX_HARD_LEVERAGE)
                self.assertEqual(doc.ai_provider, "")
                self.assertEqual(doc.ai_model, "")
                self.assertEqual(doc.ai_base_url, "")

                # Prompt requires tp_price & sl_price, uses dynamic {timeframe}, and uses Loop 1 indicators cleanly
                self.assertIn("tp_price", doc.prompt)
                self.assertIn("sl_price", doc.prompt)
                self.assertIn("【周期】{timeframe}", doc.prompt)
                self.assertNotIn("【周期】5m", doc.prompt)
                self.assertNotIn("【周期】15m", doc.prompt)
                self.assertIn("{bb_width_pct}", doc.prompt)
                self.assertIn("{macd_cross}", doc.prompt)
                self.assertIn("{trend_20}", doc.prompt)
                self.assertIn("{change_20_pct}", doc.prompt)

                # Must format cleanly with engine template_vars without KeyError across timeframes
                for tf in ("4h", "15m"):
                    rendered_prompt = doc.prompt.format(
                        **_sample_engine_template_vars(spec["symbol"], timeframe=tf)
                    )
                    self.assertNotRegex(rendered_prompt, unformatted_placeholder_re)
                    self.assertIn(f"【周期】{tf}", rendered_prompt)
                    self.assertNotIn("【周期】{timeframe}", rendered_prompt)
                    self.assertIn(spec["symbol"], rendered_prompt)
                    self.assertIn("金叉", rendered_prompt)
                    self.assertIn("上涨", rendered_prompt)

                # Round-trip serialization preserves fields and never emits top-level enabled
                re_rendered = render_doc(doc)
                re_meta, _ = split_front_matter(re_rendered)
                self.assertNotIn("enabled", re_meta)
                reparsed = parse_doc_text(re_rendered, fallback_slug=slug)
                self.assertEqual(reparsed.exchange, "okx")
                self.assertEqual(reparsed.leverage, spec["leverage"])
                self.assertEqual(reparsed.symbols, [spec["symbol"]])

    def test_import_single_coin_docs_enforces_demo_disabled_isolation(self):
        engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)
        db = Session()
        try:
            for slug, spec in SINGLE_COIN_SPECS.items():
                with self.subTest(slug=slug):
                    doc = load_doc(slug, docs_dir=DEFAULT_DOCS_DIR)
                    strategy = import_doc_to_strategy(db, doc)
                    self.assertIsInstance(strategy, Strategy)
                    self.assertFalse(strategy.enabled)
                    self.assertEqual(strategy.execution_environment, "demo")
                    self.assertFalse(strategy.live_enabled)
                    self.assertEqual(strategy.exchange, "okx")
                    self.assertEqual(strategy.doc_slug, slug)
                    self.assertTrue(strategy.use_ai)
                    self.assertEqual(strategy.timeframe, spec["timeframe"])
                    self.assertEqual(strategy.interval_minutes, spec["interval_minutes"])
                    self.assertEqual(strategy.leverage, spec["leverage"])
                    self.assertEqual(json.loads(strategy.symbols_json), [spec["symbol"]])
        finally:
            db.close()
            engine.dispose()

    def test_engine_run_symbol_renders_dynamic_timeframe_in_single_coin_prompts(self):
        """Verify app/engine.py injects timeframe into template_vars and formats without KeyError."""
        base_ts = 1700000000000
        candles = [
            [base_ts + i * 3600_000, 100.0 + i * 0.1, 102.0 + i * 0.1, 99.0 + i * 0.1, 101.0 + i * 0.1, 1000.0 + i]
            for i in range(60)
        ]

        class _FakeAdapter:
            def fetch_ohlcv(self, symbol, timeframe="15m", limit=200):
                return candles

            def fetch_ticker(self, symbol):
                return {"last": candles[-1][4]}

        engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)
        db = Session()
        try:
            for slug, spec in SINGLE_COIN_SPECS.items():
                doc = load_doc(slug, docs_dir=DEFAULT_DOCS_DIR)
                for tf in ("4h", "15m"):
                    with self.subTest(slug=slug, timeframe=tf):
                        strategy = import_doc_to_strategy(db, doc)
                        strategy.timeframe = tf
                        db.commit()

                        captured: list[str] = []

                        def _fake_call_ai(_strategy, prompt_text):
                            captured.append(prompt_text)
                            return {
                                "action": "hold",
                                "symbol": spec["symbol"],
                                "confidence": 0,
                                "reasoning": "test",
                                "tp_price": None,
                                "sl_price": None,
                            }

                        with patch.object(engine_mod, "call_ai", side_effect=_fake_call_ai):
                            engine_mod._run_strategy_for_symbol(
                                db=db,
                                strategy=strategy,
                                symbol=spec["symbol"],
                                equity=1000.0,
                                available=900.0,
                                all_positions=[],
                                adapter=_FakeAdapter(),
                            )

                        self.assertEqual(len(captured), 1)
                        rendered = captured[0]
                        self.assertIn(f"【周期】{tf}", rendered)
                        self.assertNotIn("【周期】{timeframe}", rendered)
                        self.assertNotIn("{timeframe}", rendered)
                        # Escaped JSON braces {{ / }} only resolve when str.format() succeeds without KeyError
                        self.assertNotIn("{{", rendered)
                        self.assertNotIn("}}", rendered)
        finally:
            db.close()
            engine.dispose()


class AIConfidenceNormalizationTests(unittest.TestCase):
    def test_normalize_confidence_valid_and_clamped_values(self):
        cases = [
            (0, 0),
            (1, 1),
            (50, 50),
            (85, 85),
            (100, 100),
            (0.0, 0),
            (72.4, 72),
            (72.9, 72),
            (99.9, 99),
            (100.0, 100),
            ("0", 0),
            ("85", 85),
            (" 85.7 ", 85),
            ("+60", 60),
            ("100", 100),
            ("100.0", 100),
            ("85%", 85),
            (" 85.4% ", 85),
            ("85 %", 85),
            ("85％", 85),
            ("+75%", 75),
            ("0%", 0),
            ("100%", 100),
            # Clamping negative -> 0
            (-1, 0),
            (-50.5, 0),
            ("-10", 0),
            ("-15%", 0),
            (-1e308, 0),
            # Clamping >100 -> 100
            (101, 100),
            (150.5, 100),
            ("120", 100),
            ("150%", 100),
            (1e308, 100),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                actual = ai_client._normalize_confidence(raw)
                self.assertEqual(actual, expected)
                self.assertIs(type(actual), int)

    def test_normalize_confidence_booleans_non_finite_and_invalid_fallback_to_zero(self):
        invalid_cases = [
            True,
            False,
            None,
            float("nan"),
            float("inf"),
            float("-inf"),
            "NaN",
            "nan",
            "inf",
            "-inf",
            "+inf",
            "Infinity",
            "-Infinity",
            "nan%",
            "inf%",
            "",
            "   ",
            "%",
            "％",
            "85%%",
            "high",
            "N/A",
            [],
            {},
            object(),
        ]
        for raw in invalid_cases:
            with self.subTest(raw=raw):
                actual = ai_client._normalize_confidence(raw)
                self.assertEqual(actual, 0)
                self.assertIs(type(actual), int)

    def test_parse_ai_response_normalizes_confidence_and_preserves_contract(self):
        payload_cases = [
            (85, 85),
            (88.6, 88),
            ("76", 76),
            ("85%", 85),
            (" 92.5 % ", 92),
            (-12, 0),
            ("-5%", 0),
            (135, 100),
            ("120%", 100),
            (True, 0),
            (False, 0),
            (None, 0),
            ("NaN", 0),
            ("inf", 0),
            ("invalid", 0),
        ]
        for raw_conf, expected_conf in payload_cases:
            with self.subTest(raw_conf=raw_conf):
                body = json.dumps(
                    {
                        "action": "long",
                        "symbol": "BTC-USDT-SWAP",
                        "confidence": raw_conf,
                        "reasoning": "突破中轨",
                        "tp_price": 105000.0,
                        "sl_price": 98000.0,
                    },
                    ensure_ascii=False,
                )
                parsed = ai_client._parse_ai_response(f"```json\n{body}\n```")
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed["action"], "long")
                self.assertEqual(parsed["symbol"], "BTC-USDT-SWAP")
                self.assertEqual(parsed["confidence"], expected_conf)
                self.assertIs(type(parsed["confidence"]), int)
                self.assertEqual(parsed["reasoning"], "突破中轨")
                self.assertEqual(parsed["tp_price"], 105000.0)
                self.assertEqual(parsed["sl_price"], 98000.0)

    def test_parse_ai_response_handles_missing_confidence_and_malformed_root(self):
        parsed = ai_client._parse_ai_response(
            '{"action": "hold", "symbol": "ETH-USDT-SWAP", "reasoning": "观望"}'
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["confidence"], 0)
        self.assertIsNone(parsed["tp_price"])
        self.assertIsNone(parsed["sl_price"])

        self.assertIsNone(ai_client._parse_ai_response("[1, 2, 3]"))
        self.assertIsNone(ai_client._parse_ai_response('{"action": null, "confidence": 80}'))
        self.assertIsNone(ai_client._parse_ai_response('{"action": "invalid_op", "confidence": 80}'))

    def test_call_ai_preserves_tls_verify_true_and_normalizes_percentage_confidence(self):
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "action": "short",
                                "symbol": "SOL-USDT-SWAP",
                                "confidence": "85%",
                                "reasoning": "跌破中轨",
                                "tp_price": 120.0,
                                "sl_price": 132.0,
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }
        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.__exit__.return_value = False
        mock_client.post.return_value = mock_resp

        fake_strategy = SimpleNamespace(id=999)
        fake_cfg = {
            "provider": "deepseek",
            "api_key": "dummy-test-key",
            "base_url": "https://example.invalid/v1",
            "model": "deepseek-chat",
        }

        with (
            patch.object(ai_client, "_get_ai_config", return_value=fake_cfg),
            patch.object(ai_client.httpx, "Client", return_value=mock_client) as client_cls,
        ):
            result = ai_client.call_ai(fake_strategy, "test prompt")

        client_cls.assert_called_once()
        _, kwargs = client_cls.call_args
        self.assertIs(kwargs.get("verify"), True)
        self.assertIs(kwargs.get("trust_env"), False)
        self.assertEqual(result["action"], "short")
        self.assertEqual(result["confidence"], 85)
        self.assertEqual(result["tp_price"], 120.0)
        self.assertEqual(result["sl_price"], 132.0)


if __name__ == "__main__":
    unittest.main()
