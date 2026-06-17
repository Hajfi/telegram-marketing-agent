"""
Telegram bot + a small FastAPI server that receives notifications from the agents (cron).
"""

import os
import re
import uuid
import asyncio
import logging
import httpx
import uvicorn
from fastapi import FastAPI
from pydantic import BaseModel
from dotenv import load_dotenv
from telegram import (
    Update,
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger(__name__)

TOKEN        = os.environ["TELEGRAM_BOT_TOKEN"]
AGENTS_URL   = os.environ.get("AGENTS_INTERNAL_URL", "http://agents:8000")
ALLOWED_IDS  = set(
    int(x.strip())
    for x in os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "").split(",")
    if x.strip()
)

PHOTO_DIR = os.environ.get("PHOTO_DIR", "/app/data/photos")
os.makedirs(PHOTO_DIR, exist_ok=True)

# Shared state: what the bot is waiting for as the next text message.
#   chat_id -> ("post", post_id)   ... text will be the post edit
#   chat_id -> ("tags", photo_id)  ... text will be the new tags
pending_input: dict[int, tuple[str, str]] = {}

# One shared HTTP client (connection pooling instead of a new client per message).
_http = httpx.AsyncClient(timeout=httpx.Timeout(120.0))


async def agents_post(path: str, payload: dict) -> dict:
    """POST to the agents service via the shared client, returns JSON."""
    resp = await _http.post(f"{AGENTS_URL}{path}", json=payload)
    resp.raise_for_status()
    return resp.json()


# ── helpery ───────────────────────────────────────────────────────────────────

def is_allowed(user_id: int) -> bool:
    return not ALLOWED_IDS or user_id in ALLOWED_IDS


def approval_keyboard(post_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Approve",       callback_data=f"papprove:{post_id}"),
        InlineKeyboardButton("🔄 Regenerate",   callback_data=f"pregen:{post_id}"),
        InlineKeyboardButton("✏️ Edit",         callback_data=f"pedit:{post_id}"),
    ]])


def ad_keyboard(post_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Approve",       callback_data=f"papprove:{post_id}"),
         InlineKeyboardButton("🔄 Regenerate",   callback_data=f"pregen:{post_id}"),
         InlineKeyboardButton("✏️ Edit",         callback_data=f"pedit:{post_id}")],
        [InlineKeyboardButton("🔬 Review & improve", callback_data=f"adopt:{post_id}")],
        [InlineKeyboardButton("📊 Optimize by results", callback_data=f"admetrics:{post_id}")],
    ])


def ads_list_keyboard(ads: list[dict], status: str) -> InlineKeyboardMarkup:
    short = {"facebook": "FB", "instagram": "IG", "google": "GG"}
    rows = []
    for a in ads:
        plat = short.get(a.get("platform"), (a.get("platform") or "?")[:2].upper())
        mark = " 📊" if a.get("has_metrics") else ""
        label = f"[{plat}] {(a.get('brief') or '(bez popisu)')[:32]}{mark}"
        rows.append([InlineKeyboardButton(label, callback_data=f"adview:{a['ad_id']}")])
    rows.append([InlineKeyboardButton("📈 Compare results", callback_data="adcompare:all")])
    if status == "active":
        rows.append([InlineKeyboardButton("📦 Archive", callback_data="adlist:archived")])
    else:
        rows.append([InlineKeyboardButton("🟢 Active", callback_data="adlist:active")])
    return InlineKeyboardMarkup(rows)


def ad_detail_keyboard(ad_id: str, status: str) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton("📊 Add data & review", callback_data=f"addata:{ad_id}")]]
    if status == "archived":
        rows += [
            [InlineKeyboardButton("✏️ Edit",      callback_data=f"adedit:{ad_id}"),
             InlineKeyboardButton("♻️ Aktivovat", callback_data=f"adact:{ad_id}")],
            [InlineKeyboardButton("🗑 Smazat",         callback_data=f"addel:{ad_id}"),
             InlineKeyboardButton("⬅️ Back to list", callback_data="adlist:archived")],
        ]
    else:
        rows += [
            [InlineKeyboardButton("🔬 Improve", callback_data=f"adimprove:{ad_id}"),
             InlineKeyboardButton("✏️ Edit",     callback_data=f"adedit:{ad_id}")],
            [InlineKeyboardButton("📦 Archivovat", callback_data=f"adarch:{ad_id}"),
             InlineKeyboardButton("🗑 Smazat",     callback_data=f"addel:{ad_id}")],
            [InlineKeyboardButton("⬅️ Back to list", callback_data="adlist:active")],
        ]
    return InlineKeyboardMarkup(rows)


def strategy_keyboard(sid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💾 Save",         callback_data=f"sapprove:{sid}"),
         InlineKeyboardButton("🔄 Regenerate",   callback_data=f"sregen:{sid}")],
        [InlineKeyboardButton("✏️ Edit whole",   callback_data=f"sedit:{sid}"),
         InlineKeyboardButton("📑 By section",   callback_data=f"ssecmenu:{sid}")],
    ])


def section_menu_keyboard(sid: str, sections: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for i, s in enumerate(sections):
        mark = "✅ " if s.get("done") else ""
        rows.append([InlineKeyboardButton(
            f"{mark}{i+1}. {s.get('title', '(section)')}", callback_data=f"ssec:{sid}:{i}"
        )])
    rows.append([InlineKeyboardButton("💾 Save all", callback_data=f"sapprove:{sid}")])
    return InlineKeyboardMarkup(rows)


def section_view_keyboard(sid: str, idx: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Edit again",            callback_data=f"ssecedit:{sid}:{idx}")],
        [InlineKeyboardButton("✓ Done, back to sections", callback_data=f"ssecdone:{sid}:{idx}")],
        [InlineKeyboardButton("⬅️ Back (no mark)",        callback_data=f"ssecmenu:{sid}"),
         InlineKeyboardButton("💾 Save all",              callback_data=f"sapprove:{sid}")],
    ])


def _section_menu_text(sections: list[dict]) -> str:
    total = len(sections)
    done  = sum(1 for s in sections if s.get("done"))
    if total and done == total:
        return f"📑 Done {done}/{total} — all sections done, you can save 💾"
    return f"📑 Done {done}/{total}. Pick a section to edit:"


def tags_keyboard(photo_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Approve", callback_data=f"ptagok:{photo_id}")],
        [
            InlineKeyboardButton("✏️ Tags",    callback_data=f"ptagedit:{photo_id}"),
            InlineKeyboardButton("✏️ Description", callback_data=f"pdescedit:{photo_id}"),
            InlineKeyboardButton("🍽 Item",     callback_data=f"pitemchoose:{photo_id}"),
        ],
    ])


def item_choice_keyboard(photo_id: str, candidates: list[str]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(f"🍽 {c[:40]}", callback_data=f"pitemset:{photo_id}:{i}")]
            for i, c in enumerate(candidates)]
    rows.append([InlineKeyboardButton("🚫 None (not a product)", callback_data=f"pitemset:{photo_id}:n")])
    rows.append([InlineKeyboardButton("✏️ Type manually", callback_data=f"pitemwrite:{photo_id}")])
    if candidates:
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"pitemback:{photo_id}")])
    return InlineKeyboardMarkup(rows)


def format_meta(m: dict) -> str:
    return (
        "📷 Suggested tags:\n\n"
        f"Description: {m.get('description', '—')}\n"
        f"Tags: {', '.join(m.get('tags', []))}\n"
        f"Item: {m.get('menu_item') or '—'}\n"
        f"Orientation: {m.get('orientation', '—')} · "
        f"Suitable for: {', '.join(m.get('suitable_for', []))}"
    )


def split_message(text: str, limit: int = 4000) -> list[str]:
    """Split long text into Telegram-sized chunks."""
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut == -1:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts


def clean_md(text: str) -> str:
    """Strip Markdown markers Telegram can't handle (then we send without parse_mode)."""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)        # **bold**
    text = re.sub(r"__(.+?)__", r"\1", text)            # __bold__
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", text)   # ## nadpisy
    return text


async def send_post(bot, chat_id: int, text: str, post_id: str, photo: dict | None = None):
    """Send the generated post with approval buttons — with a photo if one was returned."""
    kb = approval_keyboard(post_id)
    file_id = (photo or {}).get("file_id")
    if file_id:
        # a photo caption is limited to 1024 chars → send a longer post separately
        if len(text) <= 1024:
            await bot.send_photo(chat_id=chat_id, photo=file_id, caption=text, reply_markup=kb)
        else:
            await bot.send_photo(chat_id=chat_id, photo=file_id)
            await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)
    else:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)


async def send_ad(bot, chat_id: int, text: str, post_id: str, photo: dict | None = None):
    """Like send_post, but with the ad keyboard (Review & improve / By results)."""
    kb = ad_keyboard(post_id)
    file_id = (photo or {}).get("file_id")
    if file_id and len(text) <= 1024:
        await bot.send_photo(chat_id=chat_id, photo=file_id, caption=text, reply_markup=kb)
    elif file_id:
        await bot.send_photo(chat_id=chat_id, photo=file_id)
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)
    else:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)


async def send_ad_detail(bot, chat_id: int, rec: dict):
    """Detail of a saved library ad + actions (data, improve, edit, archive)."""
    names  = {"facebook": "Facebook", "instagram": "Instagram", "google": "Google"}
    plat   = names.get(rec.get("platform"), rec.get("platform"))
    status = "📦 archived" if rec.get("status") == "archived" else "🟢 active"
    parts  = [rec.get("text", "")]
    if rec.get("metrics"):
        parts.append("📊 Data:\n" + rec["metrics"])
    if rec.get("review"):
        parts.append("🔬 Review:\n" + rec["review"])
    parts.append(f"— {plat} · {status}")
    chunks = split_message(clean_md("\n\n".join(parts))) or [" "]
    kb = ad_detail_keyboard(rec["ad_id"], rec.get("status", "active"))
    photo = rec.get("photo") or {}
    if photo.get("file_id"):
        await bot.send_photo(chat_id=chat_id, photo=photo["file_id"])
    for chunk in chunks[:-1]:
        await bot.send_message(chat_id=chat_id, text=chunk)
    await bot.send_message(chat_id=chat_id, text=chunks[-1], reply_markup=kb)


async def send_strategy(bot, chat_id: int, text: str, sid: str):
    """Send the strategy (possibly long) with Save / Regenerate / Edit buttons."""
    chunks = split_message(clean_md(text)) or [" "]
    for chunk in chunks[:-1]:
        await bot.send_message(chat_id=chat_id, text=chunk)
    await bot.send_message(chat_id=chat_id, text=chunks[-1], reply_markup=strategy_keyboard(sid))


# ── commands ─────────────────────────────────────────────────────────────────

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🤖 *Marketing Bot*\n\n"
        "Send me a task and I'll handle it through AI agents.\n"
        "You can also send me a *photo* — I'll tag it and save it to the library, "
        "which I then pick photos from for posts.\n\n"
        "Examples:\n"
        "• _Create a marketing strategy for July_\n"
        "• _Write an Instagram post about our new summer offer_\n"
        "• _What does the current strategy look like?_\n\n"
        "Commands:\n"
        "/strategy — show the current strategy (and edit it by section)\n"
        "/ad — create an ad for Facebook, Instagram or Google\n"
        "/ads — ad library (edits, data, archive)\n"
        "/log — the last 5 generated posts",
        parse_mode="Markdown",
    )


async def cmd_strategy(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    await update.message.reply_text("📋 Loading strategy...")
    result = (await agents_post(
        "/run", {"message": "Show the current strategy", "user_id": update.effective_user.id}
    ))["result"]
    for chunk in split_message(clean_md(result)):
        await update.message.reply_text(chunk)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Edit long-term by section", callback_data="seditsaved:longterm")],
        [InlineKeyboardButton("✏️ Edit monthly by section",   callback_data="seditsaved:month")],
    ])
    await update.message.reply_text("Want to edit one of the strategies by section?", reply_markup=kb)


async def cmd_ad(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📘 Facebook",  callback_data="adplat:facebook")],
        [InlineKeyboardButton("📸 Instagram", callback_data="adplat:instagram")],
        [InlineKeyboardButton("🔍 Google",    callback_data="adplat:google")],
    ])
    await update.message.reply_text("Which platform is the ad for?", reply_markup=kb)


async def cmd_ads(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    r = await agents_post("/ads/list", {"status": "active"})
    ads = r.get("ads", [])
    if not ads:
        await update.message.reply_text(
            "No saved ads yet. Create an ad via /ad and tap ✅ Approve.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📦 Archive", callback_data="adlist:archived")]]),
        )
        return
    await update.message.reply_text("🗂 Saved ads (active):", reply_markup=ads_list_keyboard(ads, "active"))


async def cmd_log(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    import redis as redis_lib, json
    r = redis_lib.from_url(os.environ["REDIS_URL"], decode_responses=True)
    items = r.lrange("mktg:posts:log", 0, 4)
    if not items:
        await update.message.reply_text("No records.")
        return
    text = "📝 Last 5 posts:\n\n"
    for raw in items:
        item = json.loads(raw)
        date = item["date"][:16].replace("T", " ")
        preview = clean_md(item["result"])[:200]
        text += f"{date}\n{preview}…\n\n"
    await update.message.reply_text(text)


# ── text handling ────────────────────────────────────────────────────────────

async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_allowed(user.id):
        log.warning(f"Unauthorized access: user_id={user.id}")
        return

    chat_id = update.effective_chat.id
    text = update.message.text

    # 1) Is the bot waiting for a post edit or new tags? Then the text belongs here.
    if chat_id in pending_input:
        kind, target_id = pending_input.pop(chat_id)
        try:
            if kind == "post":
                await update.message.reply_text("✏️ Editing…")
                data = await agents_post(
                    "/post/regenerate", {"post_id": target_id, "edit_instruction": text}
                )
                send = send_ad if data.get("platform") else send_post
                await send(ctx.bot, chat_id, data["text"], data["post_id"], data.get("photo"))
            elif kind == "ad_brief":
                await update.message.reply_text("📝 Creating the ad…")
                data = await agents_post(
                    "/ad/generate", {"platform": target_id, "brief": text}
                )
                await send_ad(ctx.bot, chat_id, data["text"], data["post_id"], data.get("photo"))
            elif kind == "ad_metrics":
                await update.message.reply_text("🔬 Evaluating by data and optimizing…")
                data = await agents_post(
                    "/ad/optimize", {"post_id": target_id, "metrics": text}
                )
                for chunk in split_message(clean_md("🔬 Review by data:\n\n" + data.get("critique", ""))):
                    await ctx.bot.send_message(chat_id=chat_id, text=chunk)
                await send_ad(ctx.bot, chat_id, data["text"], data["post_id"], data.get("photo"))
            elif kind == "ad_data":
                await update.message.reply_text("🔬 Evaluating by data…")
                rec = await agents_post("/ads/metrics", {"ad_id": target_id, "metrics": text})
                if rec.get("ad_id"):
                    await send_ad_detail(ctx.bot, chat_id, rec)
                else:
                    await update.message.reply_text("Ad not found.")
            elif kind == "ad_recordedit":
                await update.message.reply_text("✏️ Editing the ad…")
                rec = await agents_post("/ads/edit", {"ad_id": target_id, "instruction": text})
                if rec.get("ad_id"):
                    await send_ad_detail(ctx.bot, chat_id, rec)
                else:
                    await update.message.reply_text("Ad not found.")
            elif kind == "strategy":
                await update.message.reply_text("✏️ Editing the strategy…")
                data = await agents_post(
                    "/strategy/regenerate", {"strategy_id": target_id, "edit_instruction": text}
                )
                await send_strategy(ctx.bot, chat_id, data["text"], data["strategy_id"])
            elif kind == "section":
                sid, _, idx = target_id.partition(":")
                await update.message.reply_text("✏️ Editing this section…")
                r = await agents_post(
                    "/strategy/edit_section",
                    {"strategy_id": sid, "index": int(idx), "instruction": text},
                )
                chunks = split_message(clean_md(r.get("text") or "(empty)")) or ["(empty)"]
                for chunk in chunks[:-1]:
                    await ctx.bot.send_message(chat_id=chat_id, text=chunk)
                await ctx.bot.send_message(
                    chat_id=chat_id, text=chunks[-1],
                    reply_markup=section_view_keyboard(sid, int(idx)),
                )
            elif kind == "tags":
                tags = [t.strip() for t in text.split(",") if t.strip()]
                m = await agents_post("/photo/update_tags", {"photo_id": target_id, "tags": tags})
                await update.message.reply_text(
                    format_meta(m), reply_markup=tags_keyboard(target_id)
                )
            elif kind == "desc":
                m = await agents_post(
                    "/photo/update_desc", {"photo_id": target_id, "description": text}
                )
                await update.message.reply_text(
                    format_meta(m), reply_markup=tags_keyboard(target_id)
                )
            elif kind == "item":
                m = await agents_post(
                    "/photo/update_item", {"photo_id": target_id, "menu_item": text}
                )
                await update.message.reply_text(
                    format_meta(m), reply_markup=tags_keyboard(target_id)
                )
        except Exception as e:
            log.error(f"Error during edit: {e}")
            await update.message.reply_text(f"❌ Error: {e}")
        return

    # 2) Normal task → orchestrator
    log.info(f"📩 {user.username} ({user.id}): {text[:80]}")
    thinking = await update.message.reply_text("⏳ Got it, working on it…")

    try:
        data = await agents_post("/run", {"message": text, "user_id": user.id})

        intent = data["type"]
        result = data["result"]

        label = {
            "strategic": "🧠 Strategy ready",
            "execution": "✍️ Here you go",
            "status":    "📋 System status",
        }.get(intent, "✅ Hotovo")
        await thinking.edit_text(label)

        # Execution post → send with buttons (and a photo if the agent picked one)
        if intent == "execution" and data.get("post_id"):
            await send_post(ctx.bot, chat_id, result, data["post_id"], data.get("photo"))
        elif intent == "strategic" and data.get("strategy_id"):
            await send_strategy(ctx.bot, chat_id, result, data["strategy_id"])
        else:
            for chunk in split_message(clean_md(result)):
                await update.message.reply_text(chunk)

    except Exception as e:
        log.error(f"Error: {e}")
        await thinking.edit_text(f"❌ Error: {e}")


# ── photo handling ───────────────────────────────────────────────────────────

async def handle_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_allowed(user.id):
        return

    photo = update.message.photo[-1]   # largest available resolution
    file = await ctx.bot.get_file(photo.file_id)

    photo_id = uuid.uuid4().hex[:12]
    path = os.path.join(PHOTO_DIR, f"{photo_id}.jpg")
    await file.download_to_drive(path)

    msg = await update.message.reply_text("📷 Saved, analyzing…")
    try:
        m = await agents_post(
            "/photo/ingest", {"photo_id": photo_id, "path": path, "file_id": photo.file_id}
        )
        if m.get("menu_candidates"):
            await msg.edit_text(
                format_meta(m) + "\n\n🍽 Which item is it?",
                reply_markup=item_choice_keyboard(photo_id, m["menu_candidates"]),
            )
        else:
            await msg.edit_text(format_meta(m), reply_markup=tags_keyboard(photo_id))
    except Exception as e:
        log.error(f"Error during tagging: {e}")
        await msg.edit_text(f"❌ Error during analysis: {e}")


# ── button callbacks ─────────────────────────────────────────────────────────

async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not is_allowed(q.from_user.id):
        return

    action, target_id = q.data.split(":", 1)
    chat_id = q.message.chat_id

    try:
        if action == "papprove":
            r = await agents_post("/post/approve", {"post_id": target_id})
            await q.edit_message_reply_markup(reply_markup=None)
            if r.get("ad_id"):
                await q.message.reply_text("✅ Approved and saved to ads — find it in /ads.")
            else:
                await q.message.reply_text("✅ Approved.")

        elif action == "pregen":
            await q.edit_message_reply_markup(reply_markup=None)
            await q.message.reply_text("🔄 Generating a new version…")
            data = await agents_post("/post/regenerate", {"post_id": target_id})
            send = send_ad if data.get("platform") else send_post
            await send(ctx.bot, chat_id, data["text"], data["post_id"], data.get("photo"))

        elif action == "pedit":
            pending_input[chat_id] = ("post", target_id)
            await q.message.reply_text("✏️ Tell me what to change:")

        elif action == "adopt":
            await q.edit_message_reply_markup(reply_markup=None)
            await q.message.reply_text("🔬 Reviewing and improving the ad…")
            data = await agents_post("/ad/optimize", {"post_id": target_id})
            for chunk in split_message(clean_md("🔬 Review:\n\n" + data.get("critique", ""))):
                await ctx.bot.send_message(chat_id=chat_id, text=chunk)
            await send_ad(ctx.bot, chat_id, data["text"], data["post_id"], data.get("photo"))

        elif action == "admetrics":
            pending_input[chat_id] = ("ad_metrics", target_id)
            await q.message.reply_text(
                "📊 Paste the results from Meta/Google (just copy them — impressions, clicks, CTR, spend, conversions):"
            )

        # ── ad library (/ads) ──
        elif action == "adlist":
            status = target_id   # active | archived
            r = await agents_post("/ads/list", {"status": status})
            ads = r.get("ads", [])
            if status == "active":
                title = "🗂 Saved ads (active):" if ads else "No active ads."
            else:
                title = "📦 Ad archive:" if ads else "The archive is empty."
            await q.message.reply_text(title, reply_markup=ads_list_keyboard(ads, status))

        elif action == "adview":
            rec = await agents_post("/ads/get", {"ad_id": target_id})
            if rec.get("ad_id"):
                await send_ad_detail(ctx.bot, chat_id, rec)
            else:
                await q.message.reply_text("Ad not found.")

        elif action == "addata":
            pending_input[chat_id] = ("ad_data", target_id)
            await q.message.reply_text(
                "📊 Paste the ad results (impressions, clicks, CTR, spend, conversions):"
            )

        elif action == "adedit":
            pending_input[chat_id] = ("ad_recordedit", target_id)
            await q.message.reply_text("✏️ Tell me what to change about the ad:")

        elif action == "adimprove":
            await q.edit_message_reply_markup(reply_markup=None)
            await q.message.reply_text("🔬 Evaluating and improving…")
            rec = await agents_post("/ads/optimize", {"ad_id": target_id})
            if rec.get("ad_id"):
                await send_ad_detail(ctx.bot, chat_id, rec)
            else:
                await q.message.reply_text("Ad not found.")

        elif action == "adarch":
            rec = await agents_post("/ads/status", {"ad_id": target_id, "status": "archived"})
            await q.edit_message_reply_markup(reply_markup=None)
            await q.message.reply_text("📦 Ad moved to the archive.")
            if rec.get("ad_id"):
                await send_ad_detail(ctx.bot, chat_id, rec)

        elif action == "adact":
            rec = await agents_post("/ads/status", {"ad_id": target_id, "status": "active"})
            await q.edit_message_reply_markup(reply_markup=None)
            await q.message.reply_text("🟢 The ad is active again.")
            if rec.get("ad_id"):
                await send_ad_detail(ctx.bot, chat_id, rec)

        elif action == "adcompare":
            await q.message.reply_text("📈 Comparing ad results…")
            r = await agents_post("/ads/compare", {})
            for chunk in (split_message(clean_md(r.get("text", ""))) or [" "]):
                await ctx.bot.send_message(chat_id=chat_id, text=chunk)

        elif action == "addel":
            await q.edit_message_reply_markup(reply_markup=None)
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("🗑 Ano, smazat", callback_data=f"addelyes:{target_id}"),
                InlineKeyboardButton("↩️ Cancel",      callback_data=f"adview:{target_id}"),
            ]])
            await q.message.reply_text("Really delete this ad? This cannot be undone.", reply_markup=kb)

        elif action == "addelyes":
            await agents_post("/ads/delete", {"ad_id": target_id})
            await q.edit_message_reply_markup(reply_markup=None)
            await q.message.reply_text("🗑 Ad deleted.")
            r = await agents_post("/ads/list", {"status": "active"})
            ads = r.get("ads", [])
            title = "🗂 Saved ads (active):" if ads else "No active ads."
            await ctx.bot.send_message(chat_id=chat_id, text=title, reply_markup=ads_list_keyboard(ads, "active"))

        elif action == "sapprove":
            r = await agents_post("/strategy/approve", {"strategy_id": target_id})
            name = {"longterm": "Long-term strategy", "month": "Monthly plan"}.get(r.get("kind"), "Strategy")
            await q.edit_message_reply_markup(reply_markup=None)
            await q.message.reply_text(f"💾 {name} saved.")

        elif action == "sregen":
            await q.edit_message_reply_markup(reply_markup=None)
            await q.message.reply_text("🔄 Generating a new version…")
            data = await agents_post("/strategy/regenerate", {"strategy_id": target_id})
            await send_strategy(ctx.bot, chat_id, data["text"], data["strategy_id"])

        elif action == "sedit":
            pending_input[chat_id] = ("strategy", target_id)
            await q.message.reply_text("✏️ Tell me what to change in the strategy:")

        elif action == "seditsaved":
            kind = target_id   # "longterm" | "month"
            r = await agents_post("/strategy/edit_saved", {"kind": kind})
            sid = r.get("strategy_id")
            if not sid:
                name = "long-term strategy" if kind == "longterm" else "monthly plan"
                await q.message.reply_text(
                    f"There is no saved {name} to edit yet. Generate and save it first."
                )
            else:
                await q.message.reply_text("📋 Loaded for editing — edit by section and save at the end:")
                await send_strategy(ctx.bot, chat_id, r["text"], sid)

        elif action == "adplat":
            names = {"facebook": "Facebook", "instagram": "Instagram", "google": "Google"}
            pending_input[chat_id] = ("ad_brief", target_id)
            await q.message.reply_text(
                f"Ad for {names.get(target_id, target_id)} — tell me what you want to advertise "
                "(a product, a promotion or a goal):"
            )

        elif action == "ssecmenu":
            r = await agents_post("/strategy/sections", {"strategy_id": target_id})
            sections = r.get("sections", [])
            if not sections:
                await q.message.reply_text(
                    "This strategy is no longer available as a draft (drafts expire after a few days). "
                    "Please generate it again."
                )
            else:
                await q.message.reply_text(
                    _section_menu_text(sections),
                    reply_markup=section_menu_keyboard(target_id, sections),
                )

        elif action == "ssecdone":
            sid, _, idx = target_id.partition(":")
            r = await agents_post("/strategy/mark_done", {"strategy_id": sid, "index": int(idx)})
            sections = r.get("sections", [])
            await q.edit_message_reply_markup(reply_markup=None)
            await q.message.reply_text(
                _section_menu_text(sections),
                reply_markup=section_menu_keyboard(sid, sections),
            )

        elif action == "ssec":
            sid, _, idx = target_id.partition(":")
            r = await agents_post("/strategy/section", {"strategy_id": sid, "index": int(idx)})
            chunks = split_message(clean_md(r.get("text") or "(empty)")) or ["(empty)"]
            for chunk in chunks[:-1]:
                await ctx.bot.send_message(chat_id=chat_id, text=chunk)
            await ctx.bot.send_message(
                chat_id=chat_id, text=chunks[-1], reply_markup=section_view_keyboard(sid, int(idx))
            )

        elif action == "ssecedit":
            sid, _, idx = target_id.partition(":")
            pending_input[chat_id] = ("section", f"{sid}:{idx}")
            await q.message.reply_text("✏️ Tell me what to change in this section:")

        elif action == "ptagok":
            await agents_post("/photo/confirm", {"photo_id": target_id})
            await q.edit_message_text((q.message.text or "") + "\n\n— ✅ Saved to the library")

        elif action == "ptagedit":
            pending_input[chat_id] = ("tags", target_id)
            await q.message.reply_text("✏️ Type the new tags separated by commas:")

        elif action == "pdescedit":
            pending_input[chat_id] = ("desc", target_id)
            await q.message.reply_text("✏️ Type a new photo description:")

        elif action == "pitemchoose":
            m = await agents_post("/photo/get", {"photo_id": target_id})
            cands = (m or {}).get("menu_candidates", [])
            await q.edit_message_text(
                format_meta(m or {}) + "\n\n🍽 Which item is it?",
                reply_markup=item_choice_keyboard(target_id, cands),
            )

        elif action == "pitemset":
            pid, _, i = target_id.partition(":")
            idx = -1 if i == "n" else int(i)
            m = await agents_post("/photo/pick_item", {"photo_id": pid, "index": idx})
            await q.edit_message_text(format_meta(m or {}), reply_markup=tags_keyboard(pid))

        elif action == "pitemwrite":
            pending_input[chat_id] = ("item", target_id)
            await q.message.reply_text("✏️ Type the item name (exactly as it should be):")

        elif action == "pitemback":
            m = await agents_post("/photo/get", {"photo_id": target_id})
            await q.edit_message_text(format_meta(m or {}), reply_markup=tags_keyboard(target_id))

    except Exception as e:
        log.error(f"Error in callback: {e}")
        await q.message.reply_text(f"❌ Error: {e}")


# ── FastAPI server pro notifikace ─────────────────────────────────────────────

notify_app = FastAPI()
_telegram_app: Application | None = None


class NotifyRequest(BaseModel):
    text: str
    post_id: str | None = None    # when set, the post arrives with approval buttons
    photo: dict | None = None     # {"file_id": "..."} → the post is also sent with a photo


@notify_app.post("/notify")
async def notify(req: NotifyRequest):
    """The agents service calls here with the daily post result."""
    global _telegram_app
    if _telegram_app is None:
        return {"status": "bot not ready"}
    for uid in ALLOWED_IDS:
        if req.post_id:
            await send_post(_telegram_app.bot, uid, req.text, req.post_id, req.photo)
        else:
            for chunk in split_message(clean_md(req.text)):
                await _telegram_app.bot.send_message(chat_id=uid, text=chunk)
    return {"status": "sent"}


@notify_app.get("/health")
async def health():
    return {"status": "ok"}


# ── main ──────────────────────────────────────────────────────────────────────

async def main():
    global _telegram_app

    application = Application.builder().token(TOKEN).build()
    _telegram_app = application

    application.add_handler(CommandHandler("start",    cmd_start))
    application.add_handler(CommandHandler("strategy", cmd_strategy))
    application.add_handler(CommandHandler("ad",       cmd_ad))
    application.add_handler(CommandHandler("ads",      cmd_ads))
    application.add_handler(CommandHandler("log",      cmd_log))
    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    await application.bot.set_my_commands([
        BotCommand("start",    "Welcome and help"),
        BotCommand("strategy", "Show and edit the strategy"),
        BotCommand("ad",       "Ad for FB / IG / Google"),
        BotCommand("ads",      "Ad library (edits, data, archive)"),
        BotCommand("log",      "The last 5 generated posts"),
    ])

    config = uvicorn.Config(notify_app, host="0.0.0.0", port=8080, log_level="warning")
    server = uvicorn.Server(config)

    async with application:
        await application.start()
        await application.updater.start_polling(drop_pending_updates=True)
        log.info("🤖 Telegram bot started.")
        await server.serve()   # blokuje
        await application.updater.stop()
        await application.stop()


if __name__ == "__main__":
    asyncio.run(main())
