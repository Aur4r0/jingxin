"""Strategy Markdown document library (strategies/*.md).

Design constraints (fixing drift found in upstream PointPivot):
- Documents are templates & parameter specs only; they NEVER auto-enable live trading.
- Importing a document into the DB always sets Strategy.enabled = False.
- The `exchange` field is first-class and always preserved across load/save round-trips.
- Secrets (API keys) are rejected from strategy documents.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from app.risk_guard import MAX_HARD_LEVERAGE

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DOCS_DIR = BASE_DIR / "strategies"

VALID_EXCHANGES = {"okx", "binance", "bybit"}
VALID_TIMEFRAMES = {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"}
VALID_MODES = {"ai", "rules"}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SECRET_RE = re.compile(r"(sk-[A-Za-z0-9]{20,}|Bearer\s+[A-Za-z0-9._-]{20,})", re.IGNORECASE)

DEFAULT_RULE_THRESHOLDS: dict[str, float] = {
    "bb_high": 80.0,
    "bb_low": 20.0,
    "rsi_high": 60.0,
    "rsi_low": 40.0,
    "close_bb_pos_long": 65.0,
    "close_bb_pos_short": 35.0,
}

DEFAULT_MIN_BB_WIDTH_PCT: float = 0.0
DEFAULT_TREND_FILTER: bool = False
DEFAULT_TREND_EMA_PERIOD: int = 50
DEFAULT_TREND_SLOPE_BARS: int = 5
DEFAULT_TREND_SLOPE_THRESHOLD_PCT: float = 0.5
DEFAULT_SL_BAND_MULTIPLIER: float = 0.30

OPTIONAL_RULE_DEFAULTS: dict[str, Any] = {
    "min_bb_width_pct": DEFAULT_MIN_BB_WIDTH_PCT,
    "trend_filter": DEFAULT_TREND_FILTER,
    "trend_ema_period": DEFAULT_TREND_EMA_PERIOD,
    "trend_slope_bars": DEFAULT_TREND_SLOPE_BARS,
    "trend_slope_threshold_pct": DEFAULT_TREND_SLOPE_THRESHOLD_PCT,
    "sl_band_multiplier": DEFAULT_SL_BAND_MULTIPLIER,
}

ALLOWED_RULE_KEYS: frozenset[str] = frozenset(DEFAULT_RULE_THRESHOLDS.keys()) | frozenset(OPTIONAL_RULE_DEFAULTS.keys())


class DocError(ValueError):
    """Raised when a strategy document fails parsing or validation."""


def normalize_rule_thresholds(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate and normalize optional pure-rules configuration.

    Returns a new dict with all six core thresholds filled (defaulting unspecified keys
    to 80/20/60/40/65/35), plus any explicitly provided optional filter/SL fields:
    - min_bb_width_pct: float in [0.0, 100.0] (default 0.0)
    - trend_filter: bool (default False)
    - trend_ema_period: int in [10, 400] (default 50)
    - trend_slope_bars: int in [2, 50] (default 5)
    - trend_slope_threshold_pct: float in [0.0, 20.0] (default 0.5)
    - sl_band_multiplier: float in (0.0, 2.0] (default 0.30)

    Raises DocError on any non-mapping, unknown key, wrong type/bool/non-finite value,
    out-of-range value, or inverted threshold pair.
    """
    if raw is None:
        return dict(DEFAULT_RULE_THRESHOLDS)
    if not isinstance(raw, dict):
        raise DocError("rules 配置块必须为键值映射对象")

    unknown = sorted(set(raw.keys()) - ALLOWED_RULE_KEYS)
    if unknown:
        raise DocError(f"rules 配置包含未知字段: {', '.join(unknown)}")

    resolved: dict[str, Any] = {}
    for key, default_val in DEFAULT_RULE_THRESHOLDS.items():
        if key not in raw or raw[key] is None:
            resolved[key] = default_val
            continue
        val = raw[key]
        if isinstance(val, bool):
            raise DocError(f"rules.{key} 必须为 0–100 之间的有限数值，不能为布尔值")
        try:
            num = float(val)
        except (TypeError, ValueError) as exc:
            raise DocError(f"rules.{key} 必须为 0–100 之间的有限数值") from exc
        if not math.isfinite(num) or not (0.0 <= num <= 100.0):
            raise DocError(f"rules.{key} 超出有效范围 [0, 100]: {val}")
        resolved[key] = num

    if resolved["bb_low"] >= resolved["bb_high"]:
        raise DocError(
            f"rules 配置无效：bb_low ({resolved['bb_low']:g}) 必须小于 bb_high ({resolved['bb_high']:g})"
        )
    if resolved["rsi_low"] >= resolved["rsi_high"]:
        raise DocError(
            f"rules 配置无效：rsi_low ({resolved['rsi_low']:g}) 必须小于 rsi_high ({resolved['rsi_high']:g})"
        )
    if resolved["close_bb_pos_long"] <= resolved["bb_low"]:
        raise DocError(
            f"rules 配置无效：close_bb_pos_long ({resolved['close_bb_pos_long']:g}) 必须大于 bb_low ({resolved['bb_low']:g})"
        )
    if resolved["close_bb_pos_short"] >= resolved["bb_high"]:
        raise DocError(
            f"rules 配置无效：close_bb_pos_short ({resolved['close_bb_pos_short']:g}) 必须小于 bb_high ({resolved['bb_high']:g})"
        )
    if resolved["close_bb_pos_short"] > resolved["close_bb_pos_long"]:
        raise DocError(
            f"rules 配置无效：close_bb_pos_short ({resolved['close_bb_pos_short']:g}) "
            f"不能大于 close_bb_pos_long ({resolved['close_bb_pos_long']:g})"
        )

    # Optional field: min_bb_width_pct (float in [0.0, 100.0])
    if "min_bb_width_pct" in raw and raw["min_bb_width_pct"] is not None:
        val = raw["min_bb_width_pct"]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise DocError("rules.min_bb_width_pct 必须为 0–100 之间的有限数值，不能为布尔值或字符串")
        num = float(val)
        if not math.isfinite(num) or not (0.0 <= num <= 100.0):
            raise DocError(f"rules.min_bb_width_pct 超出有效范围 [0.0, 100.0]: {val}")
        resolved["min_bb_width_pct"] = num

    # Optional field: trend_filter (strict bool)
    if "trend_filter" in raw and raw["trend_filter"] is not None:
        val = raw["trend_filter"]
        if not isinstance(val, bool):
            raise DocError(f"rules.trend_filter 必须为布尔值（true/false）: {val!r}")
        resolved["trend_filter"] = val

    # Optional field: trend_ema_period (strict int in [10, 400])
    if "trend_ema_period" in raw and raw["trend_ema_period"] is not None:
        val = raw["trend_ema_period"]
        if isinstance(val, bool) or not isinstance(val, int):
            raise DocError(f"rules.trend_ema_period 必须为 [10, 400] 之间的整数: {val!r}")
        if not (10 <= val <= 400):
            raise DocError(f"rules.trend_ema_period 超出有效范围 [10, 400]: {val}")
        resolved["trend_ema_period"] = val

    # Optional field: trend_slope_bars (strict int in [2, 50])
    if "trend_slope_bars" in raw and raw["trend_slope_bars"] is not None:
        val = raw["trend_slope_bars"]
        if isinstance(val, bool) or not isinstance(val, int):
            raise DocError(f"rules.trend_slope_bars 必须为 [2, 50] 之间的整数: {val!r}")
        if not (2 <= val <= 50):
            raise DocError(f"rules.trend_slope_bars 超出有效范围 [2, 50]: {val}")
        resolved["trend_slope_bars"] = val

    # Optional field: trend_slope_threshold_pct (float in [0.0, 20.0])
    if "trend_slope_threshold_pct" in raw and raw["trend_slope_threshold_pct"] is not None:
        val = raw["trend_slope_threshold_pct"]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise DocError("rules.trend_slope_threshold_pct 必须为 [0.0, 20.0] 之间的有限数值，不能为布尔值或字符串")
        num = float(val)
        if not math.isfinite(num) or not (0.0 <= num <= 20.0):
            raise DocError(f"rules.trend_slope_threshold_pct 超出有效范围 [0.0, 20.0]: {val}")
        resolved["trend_slope_threshold_pct"] = num

    # Optional field: sl_band_multiplier (float in (0.0, 2.0])
    if "sl_band_multiplier" in raw and raw["sl_band_multiplier"] is not None:
        val = raw["sl_band_multiplier"]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise DocError("rules.sl_band_multiplier 必须为 (0.0, 2.0] 之间的有限数值，不能为布尔值或字符串")
        num = float(val)
        if not math.isfinite(num) or not (0.0 < num <= 2.0):
            raise DocError(f"rules.sl_band_multiplier 超出有效范围 (0.0, 2.0]: {val}")
        resolved["sl_band_multiplier"] = num

    return resolved


@dataclass
class StrategyDoc:
    slug: str
    name: str
    description: str = ""
    version: int = 1
    exchange: str = "okx"
    symbols: list[str] = field(default_factory=list)
    interval_minutes: int = 15
    timeframe: str = "15m"
    mode: str = "ai"  # "ai" | "rules"
    scan_enabled: bool = False
    scan_top_n: int = 5
    scan_min_change_pct: float = 3.0
    scan_min_volume_usdt: float = 500000.0
    scan_exclude: list[str] = field(default_factory=list)
    ai_provider: str = ""
    ai_model: str = ""
    ai_base_url: str = ""
    position_usdt: float = 100.0
    risk_per_trade_pct: float = 0.0
    leverage: int = 3
    min_confidence: int = 0
    max_open_positions: int = 0
    cooldown_minutes: int = 0
    daily_loss_limit_pct: float = 0.0
    min_rr_ratio: float = 0.0
    rules: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_RULE_THRESHOLDS))
    prompt: str = ""
    sha256: str = ""

    @property
    def use_ai(self) -> bool:
        return self.mode != "rules"

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "exchange": self.exchange,
            "symbols": list(self.symbols),
            "schedule": {
                "interval_minutes": self.interval_minutes,
                "timeframe": self.timeframe,
            },
            "engine": {"mode": self.mode},
            "scan": {
                "enabled": self.scan_enabled,
                "top_n": self.scan_top_n,
                "min_change_pct": self.scan_min_change_pct,
                "min_volume_usdt": self.scan_min_volume_usdt,
                "exclude": list(self.scan_exclude),
            },
            "ai": {
                "provider": self.ai_provider,
                "model": self.ai_model,
                "base_url": self.ai_base_url,
            },
            "risk": {
                "position_usdt": self.position_usdt,
                "risk_per_trade_pct": self.risk_per_trade_pct,
                "leverage": self.leverage,
                "min_confidence": self.min_confidence,
                "max_open_positions": self.max_open_positions,
                "cooldown_minutes": self.cooldown_minutes,
                "daily_loss_limit_pct": self.daily_loss_limit_pct,
                "min_rr_ratio": self.min_rr_ratio,
            },
            "rules": dict(self.rules),
            "prompt": self.prompt,
            "sha256": self.sha256,
        }


def validate_slug(slug: str) -> str:
    clean = str(slug or "").strip().lower()
    if not SLUG_RE.fullmatch(clean):
        raise DocError("策略标识（slug）仅支持小写字母、数字、短横线和下划线，长度 1–64")
    return clean


def split_front_matter(text: str) -> tuple[dict[str, Any], str]:
    normalized = text.replace("\r\n", "\n").lstrip("\ufeff")
    if not normalized.startswith("---\n"):
        raise DocError("策略文档缺少 YAML Front-Matter 头部（需以 --- 开头）")
    end_idx = normalized.find("\n---", 4)
    if end_idx == -1:
        raise DocError("策略文档 YAML Front-Matter 未正确闭合（缺少结束 ---）")
    header_raw = normalized[4:end_idx]
    body = normalized[end_idx + 4:].lstrip("\n")
    try:
        meta = yaml.safe_load(header_raw) or {}
    except yaml.YAMLError as exc:
        raise DocError(f"YAML 格式错误: {exc}") from exc
    if not isinstance(meta, dict):
        raise DocError("YAML Front-Matter 必须为键值映射对象")
    return meta, body


def parse_doc_text(text: str, fallback_slug: str = "") -> StrategyDoc:
    if SECRET_RE.search(text or ""):
        raise DocError("策略文档中疑似包含 API 密钥，已拒绝保存或加载")

    meta, body = split_front_matter(text)
    slug = validate_slug(meta.get("slug") or fallback_slug)
    name = str(meta.get("name") or slug).strip()
    if not name or len(name) > 200:
        raise DocError("策略名称长度需在 1–200 字符之间")

    exchange = str(meta.get("exchange") or "okx").strip().lower()
    if exchange not in VALID_EXCHANGES:
        raise DocError(f"不支持的交易所: {exchange}（支持 {', '.join(sorted(VALID_EXCHANGES))}）")

    schedule = meta.get("schedule") if isinstance(meta.get("schedule"), dict) else {}
    interval_minutes = int(schedule.get("interval_minutes", 15))
    if not (1 <= interval_minutes <= 1440):
        raise DocError("调度间隔 interval_minutes 需在 1–1440 分钟之间")

    timeframe = str(schedule.get("timeframe") or "15m").strip()
    if timeframe not in VALID_TIMEFRAMES:
        raise DocError(f"不支持的 K 线周期: {timeframe}")

    engine_cfg = meta.get("engine") if isinstance(meta.get("engine"), dict) else {}
    mode = str(engine_cfg.get("mode") or "ai").strip().lower()
    if mode not in VALID_MODES:
        raise DocError(f"不支持的执行模式: {mode}（仅支持 ai 或 rules）")

    scan = meta.get("scan") if isinstance(meta.get("scan"), dict) else {}
    ai = meta.get("ai") if isinstance(meta.get("ai"), dict) else {}
    risk = meta.get("risk") if isinstance(meta.get("risk"), dict) else {}
    rules = normalize_rule_thresholds(meta.get("rules"))

    leverage = int(risk.get("leverage", 3))
    if not (1 <= leverage <= MAX_HARD_LEVERAGE):
        raise DocError(f"杠杆需在 1–{MAX_HARD_LEVERAGE} 倍之间")

    position_usdt = float(risk.get("position_usdt", 100.0))
    if position_usdt < 1:
        raise DocError("单笔名义仓位 position_usdt 不能小于 1 USDT")

    raw_risk_pct = risk.get("risk_per_trade_pct", 0.0)
    if raw_risk_pct is None:
        risk_per_trade_pct = 0.0
    else:
        if isinstance(raw_risk_pct, bool) or not isinstance(raw_risk_pct, (int, float)):
            raise DocError("risk.risk_per_trade_pct 必须为 [0.0, 5.0] 之间的有限数值，不能为布尔值或字符串")
        risk_per_trade_pct = float(raw_risk_pct)
        if not math.isfinite(risk_per_trade_pct) or not (0.0 <= risk_per_trade_pct <= 5.0):
            raise DocError(f"risk.risk_per_trade_pct 超出有效范围 [0.0, 5.0]: {raw_risk_pct}")

    symbols = [str(s).strip().upper() for s in (meta.get("symbols") or []) if str(s).strip()]
    scan_exclude = [str(s).strip().upper() for s in (scan.get("exclude") or []) if str(s).strip()]

    prompt = body.strip()
    if mode == "ai" and not prompt:
        raise DocError("AI 模式策略必须包含提示词正文")

    return StrategyDoc(
        slug=slug,
        name=name,
        description=str(meta.get("description") or "").strip(),
        version=max(1, int(meta.get("version", 1))),
        exchange=exchange,
        symbols=symbols,
        interval_minutes=interval_minutes,
        timeframe=timeframe,
        mode=mode,
        scan_enabled=bool(scan.get("enabled", False)),
        scan_top_n=max(1, min(50, int(scan.get("top_n", 5)))),
        scan_min_change_pct=float(scan.get("min_change_pct", 3.0)),
        scan_min_volume_usdt=max(0.0, float(scan.get("min_volume_usdt", 500000.0))),
        scan_exclude=scan_exclude,
        ai_provider=str(ai.get("provider") or "").strip(),
        ai_model=str(ai.get("model") or "").strip(),
        ai_base_url=str(ai.get("base_url") or "").strip(),
        position_usdt=position_usdt,
        risk_per_trade_pct=risk_per_trade_pct,
        leverage=leverage,
        min_confidence=max(0, min(100, int(risk.get("min_confidence", 0)))),
        max_open_positions=max(0, min(50, int(risk.get("max_open_positions", 0)))),
        cooldown_minutes=max(0, int(risk.get("cooldown_minutes", 0))),
        daily_loss_limit_pct=max(0.0, min(100.0, float(risk.get("daily_loss_limit_pct", 0.0)))),
        min_rr_ratio=max(0.0, float(risk.get("min_rr_ratio", 0.0))),
        rules=rules,
        prompt=prompt,
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
    )


def render_doc(doc: StrategyDoc) -> str:
    """Serialize a StrategyDoc back to YAML front-matter + Markdown body (no enabled field)."""
    meta = {
        "apiVersion": 1,
        "slug": validate_slug(doc.slug),
        "name": doc.name,
        "version": doc.version,
        "exchange": doc.exchange,
        "description": doc.description,
        "symbols": list(doc.symbols),
        "schedule": {
            "interval_minutes": doc.interval_minutes,
            "timeframe": doc.timeframe,
        },
        "engine": {"mode": doc.mode},
        "scan": {
            "enabled": doc.scan_enabled,
            "top_n": doc.scan_top_n,
            "min_change_pct": doc.scan_min_change_pct,
            "min_volume_usdt": doc.scan_min_volume_usdt,
            "exclude": list(doc.scan_exclude),
        },
        "ai": {
            "provider": doc.ai_provider,
            "model": doc.ai_model,
            "base_url": doc.ai_base_url,
        },
        "risk": {
            "position_usdt": doc.position_usdt,
            "risk_per_trade_pct": doc.risk_per_trade_pct,
            "leverage": doc.leverage,
            "min_confidence": doc.min_confidence,
            "max_open_positions": doc.max_open_positions,
            "cooldown_minutes": doc.cooldown_minutes,
            "daily_loss_limit_pct": doc.daily_loss_limit_pct,
            "min_rr_ratio": doc.min_rr_ratio,
        },
        "rules": normalize_rule_thresholds(doc.rules),
    }
    header = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip()
    body = (doc.prompt or "").strip()
    return f"---\n{header}\n---\n\n{body}\n"


def list_docs(docs_dir: Path = DEFAULT_DOCS_DIR) -> tuple[list[StrategyDoc], list[dict[str, str]]]:
    docs: list[StrategyDoc] = []
    errors: list[dict[str, str]] = []
    if not docs_dir.exists():
        return docs, errors
    for path in sorted(docs_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
            docs.append(parse_doc_text(text, fallback_slug=path.stem))
        except Exception as exc:
            errors.append({"file": path.name, "error": str(exc)})
    return docs, errors


def load_doc(slug: str, docs_dir: Path = DEFAULT_DOCS_DIR) -> StrategyDoc:
    clean = validate_slug(slug)
    path = docs_dir / f"{clean}.md"
    if not path.exists():
        raise FileNotFoundError(f"策略文档不存在: {clean}")
    return parse_doc_text(path.read_text(encoding="utf-8"), fallback_slug=clean)


def save_doc(doc: StrategyDoc, docs_dir: Path = DEFAULT_DOCS_DIR) -> StrategyDoc:
    clean = validate_slug(doc.slug)
    doc.slug = clean
    rendered = render_doc(doc)
    # Re-parse to enforce all validation rules (including secret scan) before writing
    validated = parse_doc_text(rendered, fallback_slug=clean)
    docs_dir.mkdir(parents=True, exist_ok=True)
    target = docs_dir / f"{clean}.md"
    tmp = docs_dir / f".{clean}.md.tmp"
    tmp.write_text(rendered, encoding="utf-8")
    os.replace(tmp, target)
    return validated


def delete_doc(slug: str, docs_dir: Path = DEFAULT_DOCS_DIR) -> None:
    clean = validate_slug(slug)
    target = docs_dir / f"{clean}.md"
    if not target.exists():
        raise FileNotFoundError(f"策略文档不存在: {clean}")
    target.unlink()


def get_raw_doc(slug: str, docs_dir: Path = DEFAULT_DOCS_DIR) -> str:
    clean = validate_slug(slug)
    target = docs_dir / f"{clean}.md"
    if not target.exists():
        raise FileNotFoundError(f"策略文档不存在: {clean}")
    return target.read_text(encoding="utf-8")


def _validate_github_repo(repo: str) -> str:
    clean = str(repo or "").strip().strip("/")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", clean):
        raise DocError("GitHub 仓库格式无效，应为 owner/repo（例如 GhostWolfLab/PointPivot）")
    return clean


def check_github_docs(
    repo: str,
    branch: str = "main",
    docs_dir: Path = DEFAULT_DOCS_DIR,
) -> dict[str, Any]:
    """List remote strategies/*.md files from a public GitHub repo without modifying local files."""
    import httpx

    clean_repo = _validate_github_repo(repo)
    clean_branch = str(branch or "main").strip() or "main"
    api_url = f"https://api.github.com/repos/{clean_repo}/contents/strategies"
    try:
        with httpx.Client(timeout=15) as client:
            resp = client.get(
                api_url,
                params={"ref": clean_branch},
                headers={"Accept": "application/vnd.github+json", "User-Agent": "jingxin-workbench"},
            )
            if resp.status_code == 404:
                raise DocError(f"仓库 {clean_repo} ({clean_branch}) 中未找到 strategies/ 目录")
            resp.raise_for_status()
            items = resp.json()
    except DocError:
        raise
    except Exception as exc:
        raise DocError(f"连接 GitHub 失败: {exc}") from exc

    local_slugs = {p.stem.lower() for p in docs_dir.glob("*.md")} if docs_dir.exists() else set()
    remote_files = []
    new_files = []
    for item in items if isinstance(items, list) else []:
        name = str(item.get("name", ""))
        if not name.endswith(".md"):
            continue
        slug = name[:-3].lower()
        if not SLUG_RE.fullmatch(slug):
            continue
        entry = {
            "slug": slug,
            "name": name,
            "download_url": item.get("download_url") or "",
            "exists_locally": slug in local_slugs,
        }
        remote_files.append(entry)
        if slug not in local_slugs:
            new_files.append(entry)

    return {
        "repo": clean_repo,
        "branch": clean_branch,
        "remote_count": len(remote_files),
        "new_count": len(new_files),
        "new_files": new_files,
        "remote_files": remote_files,
    }


def apply_github_docs(
    repo: str,
    branch: str = "main",
    docs_dir: Path = DEFAULT_DOCS_DIR,
) -> dict[str, Any]:
    """Download ONLY new strategies/*.md files from GitHub. Strictly never overwrites local files."""
    import httpx

    info = check_github_docs(repo, branch=branch, docs_dir=docs_dir)
    added = []
    skipped = []
    errors = []
    docs_dir.mkdir(parents=True, exist_ok=True)

    with httpx.Client(timeout=15) as client:
        for item in info["new_files"]:
            slug = item["slug"]
            target = docs_dir / f"{slug}.md"
            if target.exists():
                skipped.append(slug)
                continue
            url = item.get("download_url")
            if not url:
                errors.append({"slug": slug, "error": "缺少下载链接"})
                continue
            try:
                r = client.get(url, headers={"User-Agent": "jingxin-workbench"})
                r.raise_for_status()
                raw_text = r.text
                # Validate & normalize through StrategyDoc (drops misleading enabled, rejects secrets)
                doc = parse_doc_text(raw_text, fallback_slug=slug)
                save_doc(doc, docs_dir=docs_dir)
                added.append(slug)
            except Exception as exc:
                errors.append({"slug": slug, "error": str(exc)})

    return {
        "repo": info["repo"],
        "branch": info["branch"],
        "added": added,
        "skipped": skipped,
        "errors": errors,
        "message": f"已新增 {len(added)} 份策略文档（本地已有文档均未覆盖）",
    }


def import_doc_to_strategy(db, doc: StrategyDoc):
    """Create a disabled Strategy DB row from a StrategyDoc (never auto-enables)."""
    from app.models import Strategy

    strategy = Strategy(
        name=doc.name,
        enabled=False,  # 产品铁律：导入文档绝不自动开启实盘/模拟盘执行
        exchange=doc.exchange,
        execution_environment="demo",  # 产品铁律：导入文档强制隔离在模拟盘
        live_enabled=False,  # 产品铁律：导入文档绝不自动开放实盘权限
        ai_provider=doc.ai_provider,
        ai_base_url=doc.ai_base_url,
        ai_model=doc.ai_model,
        prompt_template=doc.prompt or "rules-only",
        symbols_json=json.dumps(doc.symbols),
        interval_minutes=doc.interval_minutes,
        timeframe=doc.timeframe,
        position_usdt=doc.position_usdt,
        risk_per_trade_pct=doc.risk_per_trade_pct,
        leverage=doc.leverage,
        min_confidence=doc.min_confidence,
        cooldown_minutes=doc.cooldown_minutes,
        max_open_positions=doc.max_open_positions,
        max_daily_loss_pct=doc.daily_loss_limit_pct,
        min_rr_ratio=doc.min_rr_ratio,
        scan_enabled=doc.scan_enabled,
        scan_top_n=doc.scan_top_n,
        scan_min_change_pct=doc.scan_min_change_pct,
        scan_min_volume_usdt=doc.scan_min_volume_usdt,
        scan_exclude_symbols=json.dumps(doc.scan_exclude),
        use_ai=doc.use_ai,
        doc_slug=doc.slug,
    )
    db.add(strategy)
    db.commit()
    db.refresh(strategy)
    return strategy
