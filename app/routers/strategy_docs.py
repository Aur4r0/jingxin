"""Strategy Markdown documents API routes."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.models import get_db
from app.strategy_docs import (
    DocError,
    StrategyDoc,
    apply_github_docs,
    check_github_docs,
    delete_doc,
    get_raw_doc,
    import_doc_to_strategy,
    list_docs,
    load_doc,
    save_doc,
)
from app.routers.strategies import _strategy_to_out

router = APIRouter(prefix="/api/strategy-docs", tags=["strategy-docs"])


class StrategyDocSaveRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: str = ""
    version: int = Field(1, ge=1)
    exchange: str = "okx"
    symbols: list[str] = []
    interval_minutes: int = Field(15, ge=1, le=1440)
    timeframe: str = "15m"
    mode: str = "ai"
    scan_enabled: bool = False
    scan_top_n: int = Field(5, ge=1, le=50)
    scan_min_change_pct: float = Field(3.0, ge=0.0)
    scan_min_volume_usdt: float = Field(500000.0, ge=0.0)
    scan_exclude: list[str] = []
    ai_provider: str = ""
    ai_model: str = ""
    ai_base_url: str = ""
    position_usdt: float = Field(100.0, ge=1.0)
    risk_per_trade_pct: float = Field(0.0, ge=0.0, le=5.0)
    leverage: int = Field(3, ge=1, le=20)
    min_confidence: int = Field(0, ge=0, le=100)
    max_open_positions: int = Field(0, ge=0, le=50)
    cooldown_minutes: int = Field(0, ge=0)
    daily_loss_limit_pct: float = Field(0.0, ge=0.0, le=100.0)
    min_rr_ratio: float = Field(0.0, ge=0.0, le=20.0)
    prompt: str = ""


@router.get("")
def api_list_docs():
    docs, errors = list_docs()
    return {
        "docs": [d.to_dict() for d in docs],
        "errors": errors,
    }


@router.get("/{slug}")
def api_get_doc(slug: str):
    try:
        return load_doc(slug).to_dict()
    except FileNotFoundError:
        raise HTTPException(404, "策略文档不存在")
    except DocError as exc:
        raise HTTPException(400, str(exc))


@router.put("/{slug}")
def api_save_doc(slug: str, data: StrategyDocSaveRequest):
    try:
        doc = StrategyDoc(
            slug=slug,
            name=data.name,
            description=data.description,
            version=data.version,
            exchange=data.exchange,
            symbols=data.symbols,
            interval_minutes=data.interval_minutes,
            timeframe=data.timeframe,
            mode=data.mode,
            scan_enabled=data.scan_enabled,
            scan_top_n=data.scan_top_n,
            scan_min_change_pct=data.scan_min_change_pct,
            scan_min_volume_usdt=data.scan_min_volume_usdt,
            scan_exclude=data.scan_exclude,
            ai_provider=data.ai_provider,
            ai_model=data.ai_model,
            ai_base_url=data.ai_base_url,
            position_usdt=data.position_usdt,
            risk_per_trade_pct=data.risk_per_trade_pct,
            leverage=data.leverage,
            min_confidence=data.min_confidence,
            max_open_positions=data.max_open_positions,
            cooldown_minutes=data.cooldown_minutes,
            daily_loss_limit_pct=data.daily_loss_limit_pct,
            min_rr_ratio=data.min_rr_ratio,
            prompt=data.prompt,
        )
        saved = save_doc(doc)
        return saved.to_dict()
    except DocError as exc:
        raise HTTPException(400, str(exc))


@router.post("/{slug}/import")
def api_import_doc(slug: str, db: Session = Depends(get_db)):
    try:
        doc = load_doc(slug)
    except FileNotFoundError:
        raise HTTPException(404, "策略文档不存在")
    except DocError as exc:
        raise HTTPException(400, str(exc))
    strategy = import_doc_to_strategy(db, doc)
    return _strategy_to_out(strategy)


@router.delete("/{slug}")
def api_delete_doc(slug: str):
    try:
        delete_doc(slug)
        return {"message": "已删除策略文档"}
    except FileNotFoundError:
        raise HTTPException(404, "策略文档不存在")
    except DocError as exc:
        raise HTTPException(400, str(exc))


@router.get("/{slug}/raw")
def api_get_raw_doc(slug: str):
    try:
        return {"slug": slug, "raw": get_raw_doc(slug)}
    except FileNotFoundError:
        raise HTTPException(404, "策略文档不存在")
    except DocError as exc:
        raise HTTPException(400, str(exc))


class GithubSyncRequest(BaseModel):
    repo: str = Field("GhostWolfLab/PointPivot", min_length=3, max_length=200)
    branch: str = Field("main", min_length=1, max_length=100)


@router.post("/github/check")
def api_github_check(req: GithubSyncRequest):
    try:
        return check_github_docs(req.repo, branch=req.branch)
    except DocError as exc:
        raise HTTPException(400, str(exc))


@router.post("/github/apply")
def api_github_apply(req: GithubSyncRequest):
    try:
        return apply_github_docs(req.repo, branch=req.branch)
    except DocError as exc:
        raise HTTPException(400, str(exc))
