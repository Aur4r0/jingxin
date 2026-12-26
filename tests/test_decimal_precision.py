"""P1-05 tests: exact Decimal precision, tick/step sizing, low-price tokens, and invalid inputs."""

from __future__ import annotations

import math
import unittest
from decimal import Decimal

from app.adapters.base import MarketSpecs
from app.decimal_utils import normalize_amount, normalize_price, require_positive_decimal, to_decimal
from app.execution.runner import adjust_tpsl_decimal


class DecimalPrecisionTests(unittest.TestCase):
    def test_low_price_high_precision_token_never_rounded_to_zero(self):
        pepe_specs = MarketSpecs(
            exchange="okx", symbol="PEPE-USDT-SWAP", ccxt_symbol="PEPE/USDT:USDT",
            base_currency="PEPE", quote_currency="USDT", settle_currency="USDT",
            contract_type="linear", contract_size=Decimal("10000000"),
            tick_size=Decimal("0.00000001"), step_size=Decimal("1"), min_amount=Decimal("1"),
        )
        price = Decimal("0.00001234")
        adjusted = adjust_tpsl_decimal(
            specs=pepe_specs, side="long", current_price=price,
            raw_tp="0.00001357", raw_sl="0.00001111",
        )
        self.assertIsNotNone(adjusted)
        tp, sl = adjusted
        self.assertEqual(tp, Decimal("0.00001357"))
        self.assertEqual(sl, Decimal("0.00001111"))

    def test_parameterized_contract_specs_across_exchanges_and_boundaries(self):
        cases = [
            # (name, specs, budget, price, expected_qty)
            (
                "OKX BTC 0.01 ctVal",
                MarketSpecs("okx", "BTC-USDT-SWAP", "BTC/USDT:USDT", "BTC", "USDT", "USDT",
                            "linear", Decimal("0.01"), Decimal("0.1"), Decimal("1"), Decimal("1")),
                Decimal("1000"), Decimal("50000"), Decimal("2"),
            ),
            (
                "Binance BTC 1.0 ctVal",
                MarketSpecs("binance", "BTC-USDT-SWAP", "BTC/USDT:USDT", "BTC", "USDT", "USDT",
                            "linear", Decimal("1"), Decimal("0.1"), Decimal("0.001"), Decimal("0.001"), Decimal("5")),
                Decimal("1000"), Decimal("50000"), Decimal("0.02"),
            ),
            (
                "OKX ETH 0.1 ctVal",
                MarketSpecs("okx", "ETH-USDT-SWAP", "ETH/USDT:USDT", "ETH", "USDT", "USDT",
                            "linear", Decimal("0.1"), Decimal("0.01"), Decimal("1"), Decimal("1")),
                Decimal("500"), Decimal("2000"), Decimal("2"),
            ),
            (
                "Below min_notional returns 0",
                MarketSpecs("binance", "ETH-USDT-SWAP", "ETH/USDT:USDT", "ETH", "USDT", "USDT",
                            "linear", Decimal("1"), Decimal("0.01"), Decimal("0.001"), Decimal("0.001"), Decimal("20")),
                Decimal("10"), Decimal("2000"), Decimal("0"),
            ),
            (
                "Tiny budget below min_amount returns 0",
                MarketSpecs("okx", "BTC-USDT-SWAP", "BTC/USDT:USDT", "BTC", "USDT", "USDT",
                            "linear", Decimal("0.01"), Decimal("0.1"), Decimal("1"), Decimal("1")),
                Decimal("100"), Decimal("50000"), Decimal("0"),
            ),
        ]
        for name, specs, budget, price, expected in cases:
            with self.subTest(name=name):
                qty = specs.size_for_budget(budget, price)
                self.assertEqual(qty, expected)

    def test_rejects_inverse_contract_and_invalid_numbers(self):
        inverse = MarketSpecs(
            "okx", "BTC-USD-SWAP", "BTC/USD:BTC", "BTC", "USD", "BTC",
            "inverse", Decimal("100"), Decimal("0.1"), Decimal("1"), Decimal("1"),
        )
        with self.assertRaises(ValueError):
            inverse.size_for_budget(Decimal("1000"), Decimal("50000"))

        for bad in (float("nan"), float("inf"), float("-inf"), -1, 0, "NaN", "Infinity", "", None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    require_positive_decimal(bad, "test_val")

        self.assertEqual(normalize_price("100.126", "0.05"), Decimal("100.15"))
        self.assertEqual(normalize_amount("1.999", "0.1", min_amount="0.5"), Decimal("1.9"))


if __name__ == "__main__":
    unittest.main()
