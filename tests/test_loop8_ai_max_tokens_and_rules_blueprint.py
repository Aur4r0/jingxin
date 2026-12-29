"""Tests for Loop 8: configurable AI max_tokens, reasoning truncation diagnostics, and rules-4h-trend blueprint."""

from __future__ import annotations

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.ai_client as ai_client
from app.ai_client import (
    DEFAULT_AI_MAX_TOKENS,
    MAX_AI_MAX_TOKENS,
    MIN_AI_MAX_TOKENS,
    normalize_ai_max_tokens,
)
from app.engine import _resolve_strategy_rule_thresholds, _rules_engine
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


EXPECTED_B_C1_BW_1_5_RULES = {
    "bb_high": 85.0,
    "bb_low": 15.0,
    "rsi_high": 65.0,
    "rsi_low": 35.0,
    "close_bb_pos_long": 65.0,
    "close_bb_pos_short": 35.0,
    "trend_filter": True,
    "trend_ema_period": 50,
    "trend_slope_bars": 5,
    "trend_slope_threshold_pct": 0.5,
    "min_bb_width_pct": 1.5,
    "sl_band_multiplier": 0.3,
}

EXPECTED_SYMBOLS = [
    "BTC-USDT-SWAP",
    "ETH-USDT-SWAP",
    "SOL-USDT-SWAP",
]


def _make_mock_http_client(response_json: dict) -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = response_json

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = False
    mock_client.post.return_value = mock_resp
    return mock_client


def _fake_ai_cfg() -> dict:
    return {
        "provider": "deepseek",
        "api_key": "dummy-test-key",
        "base_url": "https://example.invalid/v1",
        "model": "deepseek-reasoner",
    }


def _valid_ai_response_json(confidence="85%") -> dict:
    return {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "content": json.dumps(
                        {
                            "action": "long",
                            "symbol": "BTC-USDT-SWAP",
                            "confidence": confidence,
                            "reasoning": "趋势顺势超卖反弹",
                            "tp_price": 105000.0,
                            "sl_price": 97000.0,
                        },
                        ensure_ascii=False,
                    )
                },
            }
        ]
    }


class AIMaxTokensAndTruncationTests(unittest.TestCase):
    def test_default_max_tokens_is_2048_and_preserves_http_and_confidence_contract(self):
        mock_client = _make_mock_http_client(_valid_ai_response_json(confidence="92.8%"))
        fake_strategy = SimpleNamespace(id=801)

        with (
            patch.dict(os.environ, {}, clear=False),
            patch.object(ai_client, "_get_ai_config", return_value=_fake_ai_cfg()),
            patch.object(ai_client.httpx, "HTTPTransport") as transport_cls,
            patch.object(ai_client.httpx, "Client", return_value=mock_client) as client_cls,
        ):
            os.environ.pop("AI_MAX_TOKENS", None)
            result = ai_client.call_ai(fake_strategy, "analyze BTC")

        transport_cls.assert_called_once_with(retries=2)
        client_cls.assert_called_once()
        _, client_kwargs = client_cls.call_args
        self.assertIs(client_kwargs.get("verify"), True)
        self.assertIs(client_kwargs.get("trust_env"), False)
        self.assertEqual(client_kwargs.get("timeout"), 60.0)

        _, post_kwargs = mock_client.post.call_args
        payload = post_kwargs["json"]
        self.assertEqual(payload["max_tokens"], 2048)
        self.assertEqual(payload["temperature"], 0.3)

        self.assertIsNotNone(result)
        self.assertEqual(result["action"], "long")
        self.assertEqual(result["confidence"], 92)

    def test_env_var_and_explicit_param_override_max_tokens(self):
        fake_strategy = SimpleNamespace(id=802)

        for env_val, expected in [("256", 256), ("4096", 4096), ("16384", 16384), (" 3072 ", 3072)]:
            with self.subTest(env_val=env_val):
                mock_client = _make_mock_http_client(_valid_ai_response_json())
                with (
                    patch.dict(os.environ, {"AI_MAX_TOKENS": env_val}, clear=False),
                    patch.object(ai_client, "_get_ai_config", return_value=_fake_ai_cfg()),
                    patch.object(ai_client.httpx, "Client", return_value=mock_client),
                ):
                    result = ai_client.call_ai(fake_strategy, "analyze ETH")
                self.assertIsNotNone(result)
                self.assertEqual(mock_client.post.call_args[1]["json"]["max_tokens"], expected)

        # Explicit max_tokens argument overrides AI_MAX_TOKENS env var
        mock_client = _make_mock_http_client(_valid_ai_response_json())
        with (
            patch.dict(os.environ, {"AI_MAX_TOKENS": "4096"}, clear=False),
            patch.object(ai_client, "_get_ai_config", return_value=_fake_ai_cfg()),
            patch.object(ai_client.httpx, "Client", return_value=mock_client),
        ):
            result = ai_client.call_ai(fake_strategy, "analyze SOL", max_tokens=1024)
        self.assertIsNotNone(result)
        self.assertEqual(mock_client.post.call_args[1]["json"]["max_tokens"], 1024)

    def test_max_tokens_bounds_and_optional_settings_fallback(self):
        self.assertEqual(DEFAULT_AI_MAX_TOKENS, 2048)
        self.assertEqual(MIN_AI_MAX_TOKENS, 256)
        self.assertEqual(MAX_AI_MAX_TOKENS, 16384)

        self.assertEqual(normalize_ai_max_tokens(3000), 3000)
        self.assertEqual(normalize_ai_max_tokens("not-a-number"), 2048)
        self.assertEqual(normalize_ai_max_tokens(99999), 2048)

        mock_client = _make_mock_http_client(_valid_ai_response_json())
        fake_strategy = SimpleNamespace(id=803)
        fake_settings = SimpleNamespace(ai_max_tokens=4096)
        with (
            patch.dict(os.environ, {}, clear=False),
            patch.object(ai_client, "settings", fake_settings),
            patch.object(ai_client, "_get_ai_config", return_value=_fake_ai_cfg()),
            patch.object(ai_client.httpx, "Client", return_value=mock_client),
        ):
            os.environ.pop("AI_MAX_TOKENS", None)
            ai_client.call_ai(fake_strategy, "analyze BTC")
        self.assertEqual(mock_client.post.call_args[1]["json"]["max_tokens"], 4096)

    def test_invalid_max_tokens_safely_falls_back_to_2048(self):
        invalid_values = [
            0,
            -500,
            255,
            16385,
            100000,
            True,
            False,
            2048.5,
            float("nan"),
            "abc",
            "2048.5",
            "0",
            "-1",
            "255",
            "16385",
            "",
            "   ",
        ]
        for bad in invalid_values:
            with self.subTest(bad=bad):
                self.assertEqual(normalize_ai_max_tokens(bad), 2048)
                self.assertEqual(ai_client._resolve_max_tokens(bad), 2048)

        # Invalid env var falls back to 2048 even inside call_ai
        for bad_env in ["abc", "100", "20000", "-10", "2048.5"]:
            with self.subTest(bad_env=bad_env):
                mock_client = _make_mock_http_client(_valid_ai_response_json())
                with (
                    patch.dict(os.environ, {"AI_MAX_TOKENS": bad_env}, clear=False),
                    patch.object(ai_client, "_get_ai_config", return_value=_fake_ai_cfg()),
                    patch.object(ai_client.httpx, "Client", return_value=mock_client),
                ):
                    result = ai_client.call_ai(SimpleNamespace(id=804), "prompt")
                self.assertIsNotNone(result)
                self.assertEqual(mock_client.post.call_args[1]["json"]["max_tokens"], 2048)

    def test_empty_content_with_length_or_reasoning_content_raises_diagnostic_error(self):
        fake_strategy = SimpleNamespace(id=805)
        cases = [
            (
                "finish_reason_length_only",
                {
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {"content": ""},
                        }
                    ]
                },
                ["max_tokens=1024", "finish_reason=length", "推理 token"],
            ),
            (
                "reasoning_content_only_with_null_content",
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": None,
                                "reasoning_content": "先分析布林带位置与RSI指标，再判断仓位...",
                            },
                        }
                    ]
                },
                ["max_tokens=1024", "reasoning_content_chars=", "推理 token"],
            ),
            (
                "both_length_and_reasoning_content",
                {
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {
                                "content": "   ",
                                "reasoning_content": "长链式思考占满了输出额度...",
                            },
                        }
                    ]
                },
                ["max_tokens=1024", "finish_reason=length", "reasoning_content_chars=", "截断"],
            ),
        ]

        for label, resp_json, expected_substrings in cases:
            with self.subTest(case=label):
                mock_client = _make_mock_http_client(resp_json)
                with (
                    patch.object(ai_client, "_get_ai_config", return_value=_fake_ai_cfg()),
                    patch.object(ai_client.httpx, "Client", return_value=mock_client),
                ):
                    with self.assertRaises(ai_client.AIResponseTruncatedError) as ctx:
                        ai_client.call_ai(fake_strategy, "prompt", max_tokens=1024)
                err_msg = str(ctx.exception)
                for sub in expected_substrings:
                    self.assertIn(sub, err_msg)

    def test_non_empty_content_with_reasoning_content_succeeds_and_plain_empty_returns_none(self):
        fake_strategy = SimpleNamespace(id=806)

        # Reasoning model succeeds when max_tokens is sufficient and content has valid JSON
        resp_with_reasoning_and_content = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "reasoning_content": "经过分析，当前超买信号明确。",
                        "content": json.dumps(
                            {
                                "action": "short",
                                "symbol": "ETH-USDT-SWAP",
                                "confidence": 80,
                                "reasoning": "超买回落",
                                "tp_price": 3000.0,
                                "sl_price": 3250.0,
                            },
                            ensure_ascii=False,
                        ),
                    },
                }
            ]
        }
        mock_client = _make_mock_http_client(resp_with_reasoning_and_content)
        with (
            patch.object(ai_client, "_get_ai_config", return_value=_fake_ai_cfg()),
            patch.object(ai_client.httpx, "Client", return_value=mock_client),
        ):
            result = ai_client.call_ai(fake_strategy, "prompt")
        self.assertIsNotNone(result)
        self.assertEqual(result["action"], "short")
        self.assertEqual(result["confidence"], 80)

        # Plain empty content without length/reasoning stays backward-compatible (returns None)
        plain_empty_resp = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": ""},
                }
            ]
        }
        mock_client_empty = _make_mock_http_client(plain_empty_resp)
        with (
            patch.object(ai_client, "_get_ai_config", return_value=_fake_ai_cfg()),
            patch.object(ai_client.httpx, "Client", return_value=mock_client_empty),
        ):
            self.assertIsNone(ai_client.call_ai(fake_strategy, "prompt"))


class Rules4hTrendBlueprintTests(unittest.TestCase):
    def test_rules_4h_trend_loads_validates_and_matches_b_c1_bw_1_5_spec(self):
        docs, errors = list_docs(DEFAULT_DOCS_DIR)
        self.assertEqual(errors, [])
        slugs = {d.slug for d in docs}
        self.assertIn("rules-4h-trend", slugs)

        raw_text = get_raw_doc("rules-4h-trend", docs_dir=DEFAULT_DOCS_DIR)
        self.assertIsNone(SECRET_RE.search(raw_text))

        meta, _body = split_front_matter(raw_text)
        self.assertNotIn("enabled", meta)
        header_before_scan = raw_text.split("---", 2)[1].split("scan:")[0]
        self.assertNotIn("enabled:", header_before_scan)

        doc = load_doc("rules-4h-trend", docs_dir=DEFAULT_DOCS_DIR)
        self.assertEqual(doc.slug, "rules-4h-trend")
        self.assertEqual(doc.exchange, "okx")
        self.assertEqual(doc.mode, "rules")
        self.assertFalse(doc.use_ai)
        self.assertEqual(doc.timeframe, "4h")
        self.assertEqual(doc.leverage, 2)
        self.assertGreaterEqual(doc.leverage, 1)
        self.assertLessEqual(doc.leverage, MAX_HARD_LEVERAGE)
        self.assertEqual(doc.symbols, EXPECTED_SYMBOLS)
        self.assertFalse(doc.scan_enabled)
        self.assertEqual(doc.ai_provider, "")
        self.assertEqual(doc.ai_model, "")
        self.assertEqual(doc.ai_base_url, "")
        self.assertEqual(doc.rules, EXPECTED_B_C1_BW_1_5_RULES)

        # Round-trip render_doc -> parse_doc_text preserves all 12 rules keys and omits top-level enabled
        rendered = render_doc(doc)
        re_meta, _ = split_front_matter(rendered)
        self.assertNotIn("enabled", re_meta)
        reparsed = parse_doc_text(rendered, fallback_slug="rules-4h-trend")
        self.assertEqual(reparsed.exchange, "okx")
        self.assertEqual(reparsed.mode, "rules")
        self.assertEqual(reparsed.timeframe, "4h")
        self.assertEqual(reparsed.leverage, 2)
        self.assertEqual(reparsed.symbols, EXPECTED_SYMBOLS)
        self.assertEqual(reparsed.rules, EXPECTED_B_C1_BW_1_5_RULES)

    def test_import_rules_4h_trend_enforces_demo_disabled_and_engine_passthrough(self):
        engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)
        db = Session()
        try:
            doc = load_doc("rules-4h-trend", docs_dir=DEFAULT_DOCS_DIR)
            strategy = import_doc_to_strategy(db, doc)

            self.assertIsInstance(strategy, Strategy)
            self.assertFalse(strategy.enabled)
            self.assertEqual(strategy.execution_environment, "demo")
            self.assertFalse(strategy.live_enabled)
            self.assertEqual(strategy.exchange, "okx")
            self.assertFalse(strategy.use_ai)
            self.assertEqual(strategy.doc_slug, "rules-4h-trend")
            self.assertEqual(strategy.timeframe, "4h")
            self.assertEqual(strategy.leverage, 2)
            self.assertEqual(json.loads(strategy.symbols_json), EXPECTED_SYMBOLS)

            resolved_rules = _resolve_strategy_rule_thresholds(strategy)
            self.assertEqual(resolved_rules, EXPECTED_B_C1_BW_1_5_RULES)

            # 1) Threshold precision: bb_pos=82, rsi=62 would short under default (80/60) but holds under 85/65
            mid_overbought = {
                "current_price": 108.0,
                "bb_upper": 110.0,
                "bb_middle": 100.0,
                "bb_lower": 90.0,
                "bb_position": 82.0,
                "bb_width_pct": 20.0,
                "rsi": 62.0,
                "trend_ema": 100.0,
                "ema_slope_pct": 0.1,
            }
            res_hold = _rules_engine("BTC-USDT-SWAP", mid_overbought, [], rules=resolved_rules)
            self.assertEqual(res_hold["action"], "hold")

            # 2) Valid short entry at bb_pos=86, rsi=66 with neutral trend -> SL uses sl_band_multiplier=0.3
            strong_overbought = dict(mid_overbought, bb_position=86.0, rsi=66.0)
            res_short = _rules_engine("BTC-USDT-SWAP", strong_overbought, [], rules=resolved_rules)
            self.assertEqual(res_short["action"], "short")
            self.assertAlmostEqual(res_short["tp_price"], 100.0)
            # band_width = 110 - 90 = 20; sl = 110 + 20 * 0.3 = 116.0
            self.assertAlmostEqual(res_short["sl_price"], 116.0)

            # 3) Narrow bandwidth (< 1.5%) blocks entry
            narrow_band = dict(strong_overbought, bb_width_pct=1.2)
            res_narrow = _rules_engine("BTC-USDT-SWAP", narrow_band, [], rules=resolved_rules)
            self.assertEqual(res_narrow["action"], "hold")
            self.assertIn("1.5%", res_narrow["reasoning"])

            # 4) Strong uptrend (slope >= 0.5% and price > ema) blocks counter-trend short
            strong_uptrend = dict(strong_overbought, ema_slope_pct=0.8, trend_ema=100.0, current_price=108.0)
            res_trend_block = _rules_engine("BTC-USDT-SWAP", strong_uptrend, [], rules=resolved_rules)
            self.assertEqual(res_trend_block["action"], "hold")
            self.assertIn("趋势过滤", res_trend_block["reasoning"])

            # 5) Close signal (close_bb_pos_long=65) is NEVER blocked by narrow band or strong trend
            held_long = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 1}]
            close_indicators = dict(narrow_band, bb_position=66.0, ema_slope_pct=-1.5, current_price=95.0)
            res_close = _rules_engine("BTC-USDT-SWAP", close_indicators, held_long, rules=resolved_rules)
            self.assertEqual(res_close["action"], "close_long")
        finally:
            db.close()
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
