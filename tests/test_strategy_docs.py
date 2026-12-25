"""Tests for Phase 3: strategy docs library, exchange preservation, secret rejection, and safe import."""

import tempfile
import unittest
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Base, Strategy
from app.strategy_docs import (
    DEFAULT_DOCS_DIR,
    DocError,
    StrategyDoc,
    import_doc_to_strategy,
    list_docs,
    load_doc,
    parse_doc_text,
    render_doc,
    save_doc,
)


class StrategyDocsTests(unittest.TestCase):
    def test_builtin_four_strategy_docs_load_cleanly(self):
        docs, errors = list_docs(DEFAULT_DOCS_DIR)
        self.assertEqual(errors, [])
        slugs = {d.slug for d in docs}
        self.assertTrue({"simple", "scalping", "reversal-scalp", "md"}.issubset(slugs))
        md_doc = next(d for d in docs if d.slug == "md")
        self.assertTrue(md_doc.scan_enabled)
        self.assertEqual(md_doc.min_confidence, 75)
        self.assertEqual(md_doc.timeframe, "30m")

    def test_save_and_reload_preserves_exchange_and_omits_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs_dir = Path(tmp)
            doc = StrategyDoc(
                slug="binance-grid",
                name="币安网格测试",
                exchange="binance",
                symbols=["BTC-USDT-SWAP"],
                interval_minutes=5,
                timeframe="5m",
                mode="rules",
                position_usdt=80.0,
                leverage=4,
                min_confidence=60,
                min_rr_ratio=1.5,
                prompt="",
            )
            saved = save_doc(doc, docs_dir=docs_dir)
            raw_text = (docs_dir / "binance-grid.md").read_text(encoding="utf-8")
            self.assertNotIn("enabled:", raw_text.split("---", 2)[1].split("scan:")[0])
            self.assertEqual(saved.exchange, "binance")

            reloaded = load_doc("binance-grid", docs_dir=docs_dir)
            self.assertEqual(reloaded.exchange, "binance")
            self.assertEqual(reloaded.mode, "rules")
            self.assertEqual(reloaded.min_rr_ratio, 1.5)

    def test_rejects_embedded_api_key(self):
        doc = StrategyDoc(
            slug="bad-secret",
            name="含密钥文档",
            prompt="不要泄露 sk-1234567890abcdefghijklmno",
        )
        with self.assertRaises(DocError):
            parse_doc_text(render_doc(doc), fallback_slug="bad-secret")

    def test_import_doc_always_creates_disabled_strategy(self):
        engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)
        db = Session()
        try:
            doc = load_doc("scalping", docs_dir=DEFAULT_DOCS_DIR)
            strategy = import_doc_to_strategy(db, doc)
            self.assertIsInstance(strategy, Strategy)
            self.assertFalse(strategy.enabled)
            self.assertEqual(strategy.doc_slug, "scalping")
            self.assertEqual(strategy.timeframe, "5m")
            self.assertEqual(strategy.min_confidence, 55)
            self.assertEqual(strategy.min_rr_ratio, 1.2)
            self.assertEqual(strategy.max_daily_loss_pct, 5.0)
        finally:
            db.close()
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
