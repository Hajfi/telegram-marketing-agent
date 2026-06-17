"""
agents/main.py
FastAPI server — receives requests from the Telegram bot.
APScheduler runs the daily post every morning.
"""

import os
import httpx
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from agents import (
    orchestrate,
    generate_daily_post,
    regenerate_post,
    approve_post,
    generate_ad,
    review_and_optimize_ad,
    list_ads,
    get_ad,
    set_ad_status,
    add_ad_metrics,
    edit_ad,
    optimize_ad,
    delete_ad,
    compare_ads,
    ingest_photo,
    update_photo_tags,
    update_photo_desc,
    update_photo_item,
    get_pending_photo,
    pick_photo_item,
    confirm_photo,
    regenerate_strategy,
    approve_strategy,
    load_strategy_for_edit,
    strategy_overview,
    mark_section_done,
    strategy_section,
    edit_strategy_section,
    strategy_title,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

DAILY_HOUR   = int(os.environ.get("DAILY_POST_HOUR", 7))
TELEGRAM_BOT = os.environ.get("TELEGRAM_BOT_INTERNAL_URL", "http://telegram-bot:8080")


# ── cron: daily post ─────────────────────────────────────────────────────────

async def run_daily_post():
    log.info("⏰ Cron: generating daily post...")
    try:
        post_id, text, photo = generate_daily_post()
        payload = {"text": text, "post_id": post_id}
        if photo:
            payload["photo"] = {"file_id": photo["file_id"]}
        async with httpx.AsyncClient(timeout=30) as http:
            await http.post(f"{TELEGRAM_BOT}/notify", json=payload)
        log.info("✅ Daily post sent.")
    except Exception as e:
        log.error(f"❌ Error during daily post: {e}")


# ── lifespan (scheduler) ──────────────────────────────────────────────────────

scheduler = AsyncIOScheduler()

@asynccontextmanager
async def lifespan(app: FastAPI):
    scheduler.add_job(
        run_daily_post,
        CronTrigger(hour=DAILY_HOUR, minute=0),
        id="daily_post",
        replace_existing=True,
    )
    scheduler.start()
    log.info(f"📅 Scheduler started — daily post at {DAILY_HOUR}:00 UTC")
    yield
    scheduler.shutdown()


app = FastAPI(title="Marketing Agents", lifespan=lifespan)


# ── request models ───────────────────────────────────────────────────────────

class AgentRequest(BaseModel):
    message: str
    user_id: int | None = None

class PostAction(BaseModel):
    post_id: str
    edit_instruction: str | None = None

class AdRequest(BaseModel):
    platform: str            # "facebook" | "instagram" | "google"
    brief: str

class AdOptimize(BaseModel):
    post_id: str
    metrics: str | None = None

class AdsList(BaseModel):
    status: str | None = None

class AdId(BaseModel):
    ad_id: str

class AdsMetrics(BaseModel):
    ad_id: str
    metrics: str

class AdsEdit(BaseModel):
    ad_id: str
    instruction: str

class AdsStatus(BaseModel):
    ad_id: str
    status: str

class PhotoIngest(BaseModel):
    photo_id: str
    path: str
    file_id: str

class PhotoTags(BaseModel):
    photo_id: str
    tags: list[str]

class PhotoDesc(BaseModel):
    photo_id: str
    description: str

class PhotoItem(BaseModel):
    photo_id: str
    menu_item: str

class PhotoId(BaseModel):
    photo_id: str

class PhotoPick(BaseModel):
    photo_id: str
    index: int

class StrategyAction(BaseModel):
    strategy_id: str
    edit_instruction: str | None = None

class SectionView(BaseModel):
    strategy_id: str
    index: int

class SectionEdit(BaseModel):
    strategy_id: str
    index: int
    instruction: str

class EditSaved(BaseModel):
    kind: str   # "longterm" | "month"


# ── general ──────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "ok"}

@app.post("/run")
def run_agent(req: AgentRequest):
    log.info(f"📨 Request from user_id={req.user_id}: {req.message[:80]}")
    try:
        return orchestrate(req.message)
    except Exception as e:
        log.error(f"❌ Agent error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ── posts ────────────────────────────────────────────────────────────────────

@app.post("/post/regenerate")
def post_regenerate(req: PostAction):
    post_id, text, photo, platform = regenerate_post(req.post_id, req.edit_instruction)
    out = {"post_id": post_id, "text": text}
    if photo:
        out["photo"] = {"file_id": photo["file_id"], "photo_id": photo["photo_id"]}
    if platform:
        out["platform"] = platform
    return out

@app.post("/post/approve")
def post_approve(req: PostAction):
    ad_id = approve_post(req.post_id)
    return {"ok": True, "ad_id": ad_id}

@app.post("/ads/list")
def ads_list(req: AdsList):
    return {"ads": list_ads(req.status)}

@app.post("/ads/get")
def ads_get(req: AdId):
    return get_ad(req.ad_id) or {}

@app.post("/ads/metrics")
def ads_metrics(req: AdsMetrics):
    return add_ad_metrics(req.ad_id, req.metrics) or {}

@app.post("/ads/edit")
def ads_edit(req: AdsEdit):
    return edit_ad(req.ad_id, req.instruction) or {}

@app.post("/ads/optimize")
def ads_optimize(req: AdId):
    return optimize_ad(req.ad_id) or {}

@app.post("/ads/status")
def ads_status(req: AdsStatus):
    return set_ad_status(req.ad_id, req.status) or {}

@app.post("/ads/delete")
def ads_delete(req: AdId):
    return {"ok": delete_ad(req.ad_id)}

@app.post("/ads/compare")
def ads_compare():
    return {"text": compare_ads()}

@app.post("/ad/generate")
def ad_generate(req: AdRequest):
    post_id, text, photo = generate_ad(req.platform, req.brief)
    out = {"post_id": post_id, "text": text}
    if photo:
        out["photo"] = {"file_id": photo["file_id"], "photo_id": photo["photo_id"]}
    return out

@app.post("/ad/optimize")
def ad_optimize_ep(req: AdOptimize):
    r = review_and_optimize_ad(req.post_id, req.metrics)
    out = {"post_id": r["post_id"], "text": r["text"], "critique": r["critique"]}
    if r.get("photo"):
        out["photo"] = {"file_id": r["photo"]["file_id"], "photo_id": r["photo"]["photo_id"]}
    return out


# ── photo library ────────────────────────────────────────────────────────────

@app.post("/photo/ingest")
def photo_ingest(req: PhotoIngest):
    return {"photo_id": req.photo_id, **ingest_photo(req.photo_id, req.path, req.file_id)}

@app.post("/photo/update_tags")
def photo_update_tags(req: PhotoTags):
    return {"photo_id": req.photo_id, **update_photo_tags(req.photo_id, req.tags)}

@app.post("/photo/update_desc")
def photo_update_desc(req: PhotoDesc):
    return {"photo_id": req.photo_id, **update_photo_desc(req.photo_id, req.description)}

@app.post("/photo/update_item")
def photo_update_item(req: PhotoItem):
    return {"photo_id": req.photo_id, **update_photo_item(req.photo_id, req.menu_item)}

@app.post("/photo/get")
def photo_get(req: PhotoId):
    return {"photo_id": req.photo_id, **(get_pending_photo(req.photo_id) or {})}

@app.post("/photo/pick_item")
def photo_pick_item(req: PhotoPick):
    return {"photo_id": req.photo_id, **pick_photo_item(req.photo_id, req.index)}

@app.post("/photo/confirm")
def photo_confirm(req: PhotoId):
    confirm_photo(req.photo_id)
    return {"ok": True}


# ── strategy ─────────────────────────────────────────────────────────────────

@app.post("/strategy/regenerate")
def strategy_regenerate(req: StrategyAction):
    sid, text = regenerate_strategy(req.strategy_id, req.edit_instruction)
    return {"strategy_id": sid, "text": text}

@app.post("/strategy/approve")
def strategy_approve(req: StrategyAction):
    return {"ok": True, "kind": approve_strategy(req.strategy_id)}

@app.post("/strategy/edit_saved")
def strategy_edit_saved(req: EditSaved):
    sid, text = load_strategy_for_edit(req.kind)
    return {"strategy_id": sid, "text": text}

@app.post("/strategy/sections")
def strategy_sections_ep(req: StrategyAction):
    items = strategy_overview(req.strategy_id)
    return {"sections": items, "count": len(items)}

@app.post("/strategy/mark_done")
def strategy_mark_done_ep(req: SectionView):
    items = mark_section_done(req.strategy_id, req.index)
    return {"sections": items, "count": len(items)}

@app.post("/strategy/section")
def strategy_section_ep(req: SectionView):
    block = strategy_section(req.strategy_id, req.index)
    return {"text": block, "title": strategy_title(block) if block else ""}

@app.post("/strategy/edit_section")
def strategy_edit_section_ep(req: SectionEdit):
    block, secs = edit_strategy_section(req.strategy_id, req.index, req.instruction)
    return {"text": block, "title": strategy_title(block) if block else "", "count": len(secs)}
