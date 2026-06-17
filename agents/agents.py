"""
agents/agents.py
Orchestrator + agents: strategic (long-term / monthly) and execution.
"""

import os
import json
import re
import uuid
import base64
import anthropic
import redis as redis_lib
from datetime import datetime

# ── clients ───────────────────────────────────────────────────────────────────

client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
redis  = redis_lib.from_url(os.environ["REDIS_URL"], decode_responses=True)

LONGTERM_MODEL  = os.environ.get("LONGTERM_MODEL",  "claude-opus-4-8")
STRATEGIC_MODEL = os.environ.get("STRATEGIC_MODEL", "claude-sonnet-4-6")
EXECUTION_MODEL = os.environ.get("EXECUTION_MODEL", "claude-haiku-4-5-20251001")
AD_MODEL        = os.environ.get("AD_MODEL",        STRATEGIC_MODEL)   # ads = Sonnet by default

# ── output language ───────────────────────────────────────────────────────────
# All AI-generated content (posts, ads, strategy, photo descriptions) is written
# in this language. Set CONTENT_LANGUAGE in the environment (e.g. "en", "cs",
# "de", "fr"). The bot UI itself is always English.

CONTENT_LANGUAGE = os.environ.get("CONTENT_LANGUAGE", "en").strip().lower()

_LANGUAGE_NAMES = {
    "en": "English",  "cs": "Czech",      "sk": "Slovak",     "de": "German",
    "fr": "French",   "es": "Spanish",    "it": "Italian",    "pl": "Polish",
    "pt": "Portuguese","nl": "Dutch",     "sv": "Swedish",    "da": "Danish",
    "no": "Norwegian","fi": "Finnish",    "ro": "Romanian",   "hu": "Hungarian",
    "uk": "Ukrainian","ru": "Russian",    "tr": "Turkish",    "el": "Greek",
}

def _language_name() -> str:
    return _LANGUAGE_NAMES.get(CONTENT_LANGUAGE, CONTENT_LANGUAGE or "English")

# Appended to every system prompt so the model answers in the configured language.
_LANG_LINE = f"\n\nIMPORTANT: Write all human-readable output in {_language_name()}."

# ── business context ─────────────────────────────────────────────────────────

_menu_cache = {"mtime": None, "text": ""}

def _menu_text() -> str:
    path = "/app/data/menu.md"
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return ""
    if _menu_cache["mtime"] != mtime:
        with open(path, "r") as f:
            _menu_cache["text"] = f.read()
        _menu_cache["mtime"] = mtime
    return _menu_cache["text"]

def menu_items() -> list[str]:
    """Menu items = everything wrapped in **bold** in menu.md."""
    return [m.strip() for m in re.findall(r"\*\*(.+?)\*\*", _menu_text()) if m.strip()]

def _holiday_hours() -> str:
    """Holiday opening hours — either same as weekend/weekdays, or custom."""
    same = os.environ.get("BUSINESS_HOLIDAY_HOURS_SAME_AS", "").strip().lower()
    if same == "weekend":
        return os.environ.get("BUSINESS_OPENING_HOURS_WEEKEND", "")
    if same in ("weekday", "weekdays"):
        return os.environ.get("BUSINESS_OPENING_HOURS_WEEKDAYS", "")
    return os.environ.get("BUSINESS_OPENING_HOURS_HOLIDAYS", "")

def business_context() -> str:
    text = _menu_text()
    menu = f"\n\nCurrent menu:\n{text}" if text else ""

    lines = [
        f"Business: {os.environ.get('BUSINESS_NAME', 'Our business')}",
        f"Description: {os.environ.get('BUSINESS_DESCRIPTION', '')}",
        f"Target audience: {os.environ.get('BUSINESS_TARGET_AUDIENCE', '')}",
        f"Tone of voice: {os.environ.get('BUSINESS_TONE', '')}",
        f"Platforms: {os.environ.get('BUSINESS_SOCIAL_PLATFORMS', '')}",
        f"Location: {os.environ.get('BUSINESS_LOCATION', '')}",
        (f"Opening hours: Mon-Fri {os.environ.get('BUSINESS_OPENING_HOURS_WEEKDAYS', '')}, "
         f"Weekend {os.environ.get('BUSINESS_OPENING_HOURS_WEEKEND', '')}"),
    ]

    holiday = _holiday_hours()
    if holiday:
        lines.append(f"Holidays: {holiday}")

    highlights = os.environ.get("BUSINESS_MENU_HIGHLIGHTS", "").strip()
    if highlights:
        lines.append(f"Menu highlights: {highlights}")

    partners = os.environ.get("BUSINESS_PARTNERS", "").strip()
    if partners:
        lines.append(f"Partners / suppliers: {partners}")

    lines.append(f"Today's date: {datetime.now().strftime('%Y-%m-%d')}")

    return "\n".join(lines) + menu

# ── orchestrator ──────────────────────────────────────────────────────────────

CLASSIFIER_PROMPT = """You are the orchestrator of a small-business marketing system.
Decide what the incoming message is about:
  - "strategic_long"  — long-term strategy (6+ months, yearly plan, brand vision, long-term direction)
  - "strategic_month" — short-term strategy: a monthly plan, a campaign for a few weeks
  - "execution"       — day-to-day work: a post, caption, reply, description
  - "status"          — a question about system status or the current strategy

Answer with EXACTLY one word: strategic_long / strategic_month / execution / status
"""

def classify(message: str) -> str:
    resp = client.messages.create(
        model=EXECUTION_MODEL,
        max_tokens=10,
        system=CLASSIFIER_PROMPT,
        messages=[{"role": "user", "content": message}],
    )
    label = resp.content[0].text.strip().lower()
    valid = ("strategic_long", "strategic_month", "execution", "status")
    return label if label in valid else "execution"

def longterm_strategy() -> str:
    return redis.get("mktg:strategy:longterm") or "No long-term strategy has been set yet."

def month_strategy() -> str:
    return redis.get("mktg:strategy:month") or "No monthly plan has been set yet."

def current_strategy() -> str:
    return (f"📋 Long-term strategy:\n\n{longterm_strategy()}\n\n"
            f"────────\n\n📅 Monthly plan:\n\n{month_strategy()}")

def orchestrate(message: str) -> dict:
    intent = classify(message)

    if intent == "strategic_long":
        sid, text = generate_strategy(message, "longterm")
        return {"type": "strategic", "result": text, "strategy_id": sid}
    elif intent == "strategic_month":
        sid, text = generate_strategy(message, "month")
        return {"type": "strategic", "result": text, "strategy_id": sid}
    elif intent == "status":
        return {"type": "status", "result": current_strategy()}
    else:
        post_id, text, photo = _finalize(execution_agent(message), message)
        res = {"type": "execution", "result": text, "post_id": post_id}
        if photo:
            res["photo"] = {"file_id": photo["file_id"], "photo_id": photo["photo_id"]}
        return res

# ── strategy agent ───────────────────────────────────────────────────────────

STRATEGIC_SYSTEM = """You are an experienced marketing strategist specializing in small businesses.
You create concrete, actionable strategies tailored to the specific business.
Structure the output in Markdown — clear, with concrete actions and deadlines.
Use headings (## Section name) for the individual parts, so the strategy can be edited section by section.
Avoid generic advice; every recommendation must be specific to this business.
""" + _LANG_LINE

def _store_pending_strategy(text: str, kind: str, task: str = "") -> str:
    sid = uuid.uuid4().hex[:12]
    redis.setex(f"mktg:strategy:pending:{sid}", 7 * 24 * 3600, json.dumps({
        "text": text, "kind": kind, "task": task,
        "done": [], "date": datetime.now().isoformat(),
    }))
    return sid

def _strategy_prompt(message: str, kind: str, prev: str | None = None, edit: str | None = None) -> str:
    base = f"Business context:\n{business_context()}\n\n"
    if kind == "month":
        base += (f"LONG-TERM STRATEGY (the monthly plan must derive from and serve it):\n"
                 f"{longterm_strategy()}\n\n")
    if edit and prev:
        return base + (f"Here is the previous version of the strategy:\n\n{prev}\n\n"
                       f"Edit it according to this instruction: {edit}\n"
                       f"Return the whole revised strategy in the same structure.")
    label = "a LONG-TERM strategy (6+ months)" if kind == "longterm" else "a MONTHLY plan"
    return base + f"Brief from the owner — create {label}:\n{message}"

def _run_strategy(prompt: str, kind: str) -> str:
    model = LONGTERM_MODEL if kind == "longterm" else STRATEGIC_MODEL
    resp = client.messages.create(
        model=model, max_tokens=4096,
        system=STRATEGIC_SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )
    return resp.content[0].text

def generate_strategy(message: str, kind: str) -> tuple[str, str]:
    text = _run_strategy(_strategy_prompt(message, kind), kind)
    return _store_pending_strategy(text, kind, message), text

def regenerate_strategy(sid: str, edit_instruction: str | None = None) -> tuple[str, str]:
    raw  = redis.get(f"mktg:strategy:pending:{sid}")
    data = json.loads(raw) if raw else {}
    kind = data.get("kind", "month")
    task = data.get("task", "")
    prompt = _strategy_prompt(task, kind, prev=data.get("text"), edit=edit_instruction)
    text = _run_strategy(prompt, kind)
    return _store_pending_strategy(text, kind, task), text

def approve_strategy(sid: str) -> str:
    raw = redis.get(f"mktg:strategy:pending:{sid}")
    if not raw:
        return ""
    data = json.loads(raw)
    text, kind = data["text"], data.get("kind", "month")
    if kind == "longterm":
        redis.set("mktg:strategy:longterm", text)          # no expiry
    else:
        redis.setex("mktg:strategy:month", 60 * 60 * 24 * 45, text)   # valid ~45 days
    redis.lpush("mktg:strategy:history", json.dumps({
        "date": datetime.now().isoformat(), "kind": kind, "result": text[:500],
    }))
    redis.ltrim("mktg:strategy:history", 0, 49)
    redis.delete(f"mktg:strategy:pending:{sid}")
    return kind

def load_strategy_for_edit(kind: str) -> tuple[str, str]:
    """Load a saved strategy (longterm/month) into a new draft for section-by-section editing."""
    key = "mktg:strategy:longterm" if kind == "longterm" else "mktg:strategy:month"
    text = redis.get(key)
    if not text:
        return "", ""
    return _store_pending_strategy(text, kind, ""), text

# ── strategy: section-by-section editing ─────────────────────────────────────

def _strategy_sections(text: str) -> list[str]:
    """Split the strategy into blocks by markdown headings (## …)."""
    blocks, cur = [], []
    for ln in text.splitlines():
        if re.match(r"^\s{0,3}#{1,6}\s+\S", ln) and cur:
            blocks.append("\n".join(cur).strip())
            cur = [ln]
        else:
            cur.append(ln)
    if cur:
        blocks.append("\n".join(cur).strip())
    return [b for b in blocks if b.strip()]

def strategy_title(block: str) -> str:
    """Short block title for a button."""
    first = (block.splitlines() or [""])[0]
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", first)
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t).strip()
    return (t[:40] or "(section)")

def strategy_sections(sid: str) -> list[str]:
    raw = redis.get(f"mktg:strategy:pending:{sid}")
    return _strategy_sections(json.loads(raw)["text"]) if raw else []

def strategy_section(sid: str, idx: int) -> str:
    secs = strategy_sections(sid)
    return secs[idx] if 0 <= idx < len(secs) else ""

def _split_heading(block: str) -> tuple[str, str]:
    """Split a section block into (heading, body). If the block has no heading, heading is ''."""
    lines = block.split("\n")
    if lines and re.match(r"^\s{0,3}#{1,6}\s+\S", lines[0]):
        return lines[0], "\n".join(lines[1:]).strip()
    return "", block.strip()

def edit_strategy_section(sid: str, idx: int, instruction: str) -> tuple[str, list[str]]:
    raw = redis.get(f"mktg:strategy:pending:{sid}")
    if not raw:
        return "", []
    data = json.loads(raw)
    secs = _strategy_sections(data["text"])
    if not (0 <= idx < len(secs)):
        return "", secs
    kind  = data.get("kind", "month")
    model = LONGTERM_MODEL if kind == "longterm" else STRATEGIC_MODEL

    heading, body = _split_heading(secs[idx])
    full = "\n\n".join(secs)
    prompt = (
        f"This is the ENTIRE marketing strategy — for context only, do NOT edit it and do NOT return it:\n\n{full}\n\n"
        "You are working EXCLUSIVELY on one section"
        + (f" titled \u201e{heading}\u201c" if heading else "") + ":\n\n"
        f"{body or '(empty so far)'}\n\n"
        f"Edit instruction: {instruction}\n\n"
        "Return ONLY the new content of THIS section as plain text — WITHOUT the heading, "
        "WITHOUT the other sections, without quotes and without any commentary."
    )
    resp = client.messages.create(
        model=model, max_tokens=2048,
        system=STRATEGIC_SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )
    new_body = resp.content[0].text.strip()
    # safeguard: drop any headings from the output so the model doesn't break the section structure
    new_body = re.sub(r"(?m)^\s{0,3}#{1,6}\s+.*$", "", new_body)
    new_body = re.sub(r"\n{3,}", "\n\n", new_body).strip()

    secs[idx] = f"{heading}\n{new_body}".strip() if heading else new_body
    data["text"] = "\n\n".join(secs)
    redis.setex(f"mktg:strategy:pending:{sid}", 7 * 24 * 3600, json.dumps(data))
    return secs[idx], secs

def strategy_overview(sid: str) -> list[dict]:
    """List of sections with a done flag — for the edit menu."""
    raw = redis.get(f"mktg:strategy:pending:{sid}")
    if not raw:
        return []
    data = json.loads(raw)
    secs = _strategy_sections(data["text"])
    done = set(data.get("done", []))
    return [{"title": strategy_title(s), "done": i in done} for i, s in enumerate(secs)]

def mark_section_done(sid: str, idx: int) -> list[dict]:
    """Mark a section as done and return the updated overview."""
    raw = redis.get(f"mktg:strategy:pending:{sid}")
    if not raw:
        return []
    data = json.loads(raw)
    secs = _strategy_sections(data["text"])
    done = set(data.get("done", []))
    if 0 <= idx < len(secs):
        done.add(idx)
    data["done"] = sorted(done)
    redis.setex(f"mktg:strategy:pending:{sid}", 7 * 24 * 3600, json.dumps(data))
    return [{"title": strategy_title(s), "done": i in done} for i, s in enumerate(secs)]

# ── execution agent ──────────────────────────────────────────────────────────

EXECUTION_SYSTEM = """You are a social-media copywriter for a small business.
Match the business's tone of voice, which is described in the business context below.

STYLE:
- Write like a real human behind the counter who loves the work — not like a corporate brand.
- Lead with a short, punchy hook; you can use the product/item name as a headline.
- List ingredients or key details simply, separated by commas.
- Light, natural humor where it fits; address the reader directly.
- Use emojis sparingly, only where they add something.
- End with a few hashtags derived from the business and the topic (no fixed brand hashtags — base them on the business name and what's being posted).

RULES:
- STICK STRICTLY to the items and their contents from the MENU (the menu is in the context below). NEVER invent ingredients or item names.
- When writing about a specific item, mention only the ingredients that are actually listed for it in the menu. If the composition isn't in the menu or you're unsure, leave it out.
- No corporate filler ("we look forward to your visit").
- Keep posts SHORT BUT PUNCHY — a few lines, one idea. No long paragraphs or explanations.
- Never mention prices.

PHOTO TIP:
- At the very end, on a new line, add a visual tip for a photo in this format:
  📸 Photo tip: <a concrete shot — what's in frame, composition, lighting>  (only when there is no suitable photo for the post)
- It is not part of the caption, it's a shooting instruction. Be specific, no filler.
""" + _LANG_LINE

def execution_agent(message: str, task_override: str | None = None) -> str:
    context  = business_context()
    strategy = month_strategy()        # monthly plan (derived from the long-term strategy)
    user_msg = task_override or message

    prompt = f"""
Business context:
{context}

Current monthly plan (stick to it — it derives from the long-term strategy):
{strategy}

Task:
{user_msg}
"""
    resp = client.messages.create(
        model=EXECUTION_MODEL, max_tokens=1024,
        system=EXECUTION_SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )
    result = resp.content[0].text
    redis.lpush("mktg:posts:log", json.dumps({
        "date": datetime.now().isoformat(),
        "task": user_msg[:200], "result": result,
    }))
    redis.ltrim("mktg:posts:log", 0, 99)
    return result

# ── pending posts + approval flow ────────────────────────────────────────────

def _daily_task_text() -> str:
    today = datetime.now().strftime("%A %Y-%m-%d")
    return f"Write a draft Instagram post for today ({today}). Short, with emojis, with a call to action."

def daily_post_task() -> str:
    """Called by cron every morning — generates a daily post draft (text only)."""
    return execution_agent("", task_override=_daily_task_text())

def store_pending_post(text: str, task: str = "", photo_id: str | None = None,
                       platform: str | None = None) -> str:
    post_id = uuid.uuid4().hex[:12]
    redis.setex(f"mktg:post:pending:{post_id}", 7 * 24 * 3600, json.dumps({
        "text": text, "task": task, "photo_id": photo_id, "platform": platform,
        "date": datetime.now().isoformat(),
    }))
    return post_id

def _finalize(text: str, task: str) -> tuple[str, str, dict | None]:
    photo = select_photo(text)
    post_id = store_pending_post(text, task, photo["photo_id"] if photo else None)
    return post_id, text, photo

def generate_daily_post() -> tuple[str, str, dict | None]:
    task = _daily_task_text()
    return _finalize(execution_agent("", task_override=task), task)

def regenerate_post(post_id: str, edit_instruction: str | None = None):
    raw  = redis.get(f"mktg:post:pending:{post_id}")
    data = json.loads(raw) if raw else {}

    # ad → regenerate in the ad format for the given platform
    platform = data.get("platform")
    if platform:
        pid, text, photo = generate_ad(platform, data.get("task", ""),
                                       prev=data.get("text"), edit=edit_instruction)
        return pid, text, photo, platform

    # regular post
    prev, base_task = data.get("text"), data.get("task") or _daily_task_text()
    if edit_instruction and prev:
        task = (f"Here is the previous version of the post:\n\n{prev}\n\n"
                f"Edit it according to this instruction: {edit_instruction}\nReturn the whole revised post in the same style.")
    else:
        task = base_task
    pid, text, photo = _finalize(execution_agent("", task_override=task), base_task)
    return pid, text, photo, None

def approve_post(post_id: str) -> str | None:
    raw = redis.get(f"mktg:post:pending:{post_id}")
    if not raw:
        return None
    data = json.loads(raw)
    ad_id = None
    if data.get("platform"):         # ad → save to the ad library
        ad_id = save_ad(data["platform"], data.get("task", ""), data["text"], data.get("photo_id"))
    else:                            # organic post → learn it as a style example
        caption = data["text"].split("📸")[0].strip()
        redis.lpush("mktg:posts:approved", caption)
        redis.ltrim("mktg:posts:approved", 0, 9)
    redis.delete(f"mktg:post:pending:{post_id}")
    return ad_id

# ── ads (Facebook / Instagram / Google) ──────────────────────────────────────

AD_SYSTEM = """You are a performance copywriter for a small business.
You write PAID ads — they must grab attention within a second and drive action (a visit, an order, a follow).
Keep the business's tone of voice (from the context below), but an ad always has a clear offer and a call to action.
Follow the requested format and character limits for the given platform EXACTLY. Never mention prices. No unsupported superlatives ("the best in town") — both Google and Meta forbid them.
""" + _LANG_LINE

_AD_SPECS = {
    "facebook": """FACEBOOK ad (Meta Ads). Return exactly these parts, each on its own line with a label:

Primary text: <hook + offer, up to ~125 characters>
Headline: <up to 40 characters>
Description: <up to 30 characters>
Call to action: <pick one: Learn more / Visit / View offer / Book now>
📸 Photo tip: <which visual to use>""",

    "instagram": """INSTAGRAM ad (Meta Ads). IG is mostly visual; keep text short and punchy. Return exactly these parts:

Primary text: <hook + offer, up to ~125 characters, optionally 1-2 hashtags>
Headline: <up to 40 characters>
Call to action: <Learn more / Visit / View offer>
📸 Photo/video tip: <the key visual — IG lives on looks>""",

    "google": """GOOGLE ad (search network, responsive search ad). Return exactly these parts:

Headlines (5 variants, EACH up to 30 characters):
1.
2.
3.
4.
5.

Descriptions (3 variants, EACH up to 90 characters):
1.
2.
3.

Suggested keywords (5-8, what people search for): <e.g. coffee shop near me, lunch specials, breakfast spot>""",
}

_AD_CAMPAIGN = """

⚙️ Campaign setup:
- Campaign objective: <e.g. store visits / messages / engagement / website visits>
- Audience: <who to target — location, age, interests; for Google, more about keywords + location>
- Placement: <where to show the ad>
- Suggested daily budget: <a sensible range in your local currency>
- Run time: <a suggestion>"""

AD_REVIEW_SYSTEM = """You are a strict performance-advertising specialist (media buyer) for small businesses.
You evaluate ad drafts for EFFECTIVENESS — no empty praise, concrete and critical.
You look at: the strength of the hook in the first words, clarity of the offer, credibility, the call to action, fit with the target audience and platform, adherence to character limits, and compliance with the rules (no banned superlatives/prices).
When you receive REAL campaign DATA (impressions, clicks, CTR, spend, conversions), you judge primarily by it and look for what will improve the numbers.
Output: first a line "Score: X/10", then 3-5 concrete problems, each with a suggested fix. Concise, in bullet points. No rewrite of the ad — just the evaluation.""" + _LANG_LINE

def _ad_spec(platform: str) -> str:
    return _AD_SPECS.get(platform, _AD_SPECS["facebook"]) + _AD_CAMPAIGN

def _run_ad_model(system: str, prompt: str, max_tokens: int = 1024) -> str:
    resp = client.messages.create(
        model=AD_MODEL, max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": prompt}],
    )
    return resp.content[0].text

def _run_ad(prompt: str) -> str:
    return _run_ad_model(AD_SYSTEM, prompt)

def _ad_prompt(platform: str, brief: str, prev: str | None = None, edit: str | None = None) -> str:
    spec = _ad_spec(platform)
    base = (f"Business context:\n{business_context()}\n\n"
            f"Current monthly plan (stick to it):\n{month_strategy()}\n\n")
    if edit and prev:
        return base + (f"Here is the previous version of the ad:\n\n{prev}\n\n"
                       f"Edit it according to this instruction: {edit}\n"
                       f"Return the whole ad in the same format:\n\n{spec}")
    return base + f"What to advertise:\n{brief}\n\nFORMAT (follow exactly):\n{spec}"

def generate_ad(platform: str, brief: str,
                prev: str | None = None, edit: str | None = None) -> tuple[str, str, dict | None]:
    text  = _run_ad(_ad_prompt(platform, brief, prev=prev, edit=edit))
    photo = select_photo(text) if platform in ("facebook", "instagram") else None
    post_id = store_pending_post(text, brief, photo["photo_id"] if photo else None, platform=platform)
    redis.lpush("mktg:ads:log", json.dumps({
        "date": datetime.now().isoformat(), "platform": platform, "brief": brief[:200], "result": text,
    }))
    redis.ltrim("mktg:ads:log", 0, 99)
    return post_id, text, photo

# ── ad team: review + optimization ───────────────────────────────────────────

def ad_review(platform: str, ad_text: str, metrics: str | None = None) -> str:
    """Review agent — assesses an ad (with real data, or before launch)."""
    base = (f"Business context:\n{business_context()}\n\n"
            f"Monthly plan:\n{month_strategy()}\n\n")
    data = (f"\n\nREAL CAMPAIGN DATA (judge mainly by it):\n{metrics}"
            if metrics else
            "\n\n(No real data — review before launch, based on best practices.)")
    prompt = (base + f"Platform: {platform}\nExpected format:\n{_ad_spec(platform)}\n\n"
              f"AD DRAFT:\n{ad_text}{data}\n\nEvaluate the effectiveness.")
    return _run_ad_model(AD_REVIEW_SYSTEM, prompt, max_tokens=800)

def ad_optimize(platform: str, ad_text: str, critique: str,
                brief: str = "", metrics: str | None = None) -> str:
    """Optimization agent — rewrites the ad based on the review (and data)."""
    base = (f"Business context:\n{business_context()}\n\n"
            f"Monthly plan:\n{month_strategy()}\n\n")
    data = f"\n\nReal data:\n{metrics}" if metrics else ""
    prompt = (base + f"Original brief: {brief}\n\nORIGINAL AD:\n{ad_text}\n\n"
              f"REVIEW AND WHAT TO IMPROVE:\n{critique}{data}\n\n"
              f"Rewrite the ad to be as effective as possible — apply the feedback and keep the business's tone. "
              f"Return ONLY the final ad in the format:\n\n{_ad_spec(platform)}")
    return _run_ad_model(AD_SYSTEM, prompt)

def review_and_optimize_ad(post_id: str, metrics: str | None = None) -> dict:
    """Loop: take an ad, have it reviewed and optimized, store it as a new draft."""
    raw  = redis.get(f"mktg:post:pending:{post_id}")
    data = json.loads(raw) if raw else {}
    platform = data.get("platform") or "facebook"
    ad_text  = data.get("text", "")
    brief    = data.get("task", "")

    critique = ad_review(platform, ad_text, metrics)
    improved = ad_optimize(platform, ad_text, critique, brief, metrics)

    photo  = select_photo(improved) if platform in ("facebook", "instagram") else None
    new_id = store_pending_post(improved, brief, photo["photo_id"] if photo else None, platform=platform)
    redis.lpush("mktg:ads:log", json.dumps({
        "date": datetime.now().isoformat(), "platform": platform,
        "brief": brief[:200], "result": improved, "optimized": True,
    }))
    redis.ltrim("mktg:ads:log", 0, 99)
    return {"post_id": new_id, "text": improved, "critique": critique, "photo": photo}

# ── ad registry (library + archive) ──────────────────────────────────────────

def _ad_get(ad_id: str) -> dict | None:
    raw = redis.get(f"mktg:ad:{ad_id}")
    return json.loads(raw) if raw else None

def _ad_save(rec: dict) -> None:
    rec["updated"] = datetime.now().isoformat()
    redis.set(f"mktg:ad:{rec['ad_id']}", json.dumps(rec))

def _ad_photo(rec: dict) -> dict | None:
    pid = rec.get("photo_id")
    if not pid:
        return None
    p = get_photo(pid)
    return {"file_id": p["file_id"], "photo_id": pid} if p else None

def _ad_public(rec: dict | None) -> dict | None:
    if rec is None:
        return None
    out = dict(rec)
    out["photo"] = _ad_photo(rec)
    return out

def save_ad(platform: str, brief: str, text: str, photo_id: str | None = None) -> str:
    """Save an approved ad to the library (status active)."""
    ad_id = uuid.uuid4().hex[:12]
    now = datetime.now().isoformat()
    redis.set(f"mktg:ad:{ad_id}", json.dumps({
        "ad_id": ad_id, "platform": platform, "brief": brief, "text": text,
        "photo_id": photo_id, "status": "active",
        "metrics": "", "review": "", "created": now, "updated": now,
    }))
    redis.lpush("mktg:ad:index", ad_id)
    redis.ltrim("mktg:ad:index", 0, 199)   # max 200 ads
    return ad_id

def list_ads(status: str | None = None) -> list[dict]:
    out = []
    for ad_id in redis.lrange("mktg:ad:index", 0, -1):
        rec = _ad_get(ad_id)
        if not rec or (status and rec.get("status") != status):
            continue
        out.append({
            "ad_id": ad_id, "platform": rec.get("platform"),
            "brief": rec.get("brief", ""), "status": rec.get("status", "active"),
            "has_metrics": bool(rec.get("metrics")),
        })
    return out

def get_ad(ad_id: str) -> dict | None:
    return _ad_public(_ad_get(ad_id))

def set_ad_status(ad_id: str, status: str) -> dict | None:
    rec = _ad_get(ad_id)
    if not rec:
        return None
    rec["status"] = "archived" if status == "archived" else "active"
    _ad_save(rec)
    return _ad_public(rec)

def add_ad_metrics(ad_id: str, metrics: str) -> dict | None:
    """Save real data and have the ad reviewed (also works for archived ones)."""
    rec = _ad_get(ad_id)
    if not rec:
        return None
    rec["metrics"] = metrics
    rec["review"]  = ad_review(rec["platform"], rec["text"], metrics)
    _ad_save(rec)
    return _ad_public(rec)

def edit_ad(ad_id: str, instruction: str) -> dict | None:
    rec = _ad_get(ad_id)
    if not rec:
        return None
    platform = rec["platform"]
    rec["text"] = _run_ad(_ad_prompt(platform, rec.get("brief", ""), prev=rec["text"], edit=instruction))
    if platform in ("facebook", "instagram"):
        p = select_photo(rec["text"])
        if p:
            rec["photo_id"] = p["photo_id"]
    _ad_save(rec)
    return _ad_public(rec)

def optimize_ad(ad_id: str) -> dict | None:
    """Review and rewrite a saved ad (also uses any previously entered data)."""
    rec = _ad_get(ad_id)
    if not rec:
        return None
    platform = rec["platform"]
    metrics  = rec.get("metrics") or None
    critique = ad_review(platform, rec["text"], metrics)
    rec["text"]   = ad_optimize(platform, rec["text"], critique, rec.get("brief", ""), metrics)
    rec["review"] = critique
    if platform in ("facebook", "instagram"):
        p = select_photo(rec["text"])
        if p:
            rec["photo_id"] = p["photo_id"]
    _ad_save(rec)
    return _ad_public(rec)

def delete_ad(ad_id: str) -> bool:
    rec = _ad_get(ad_id)
    redis.delete(f"mktg:ad:{ad_id}")
    redis.lrem("mktg:ad:index", 0, ad_id)
    return rec is not None

def compare_ads() -> str:
    """Compare ads that have real results entered."""
    records = [_ad_get(a["ad_id"]) for a in list_ads()]
    withdata = [r for r in records if r and r.get("metrics")]
    if len(withdata) < 2:
        return ("There isn't data for at least two ads yet. Add results (📊 Add data) "
                "for more ads and the comparison will make sense.")
    blocks = []
    for r in withdata:
        blocks.append(
            f"Platform: {r.get('platform')}\nBrief: {r.get('brief','')}\n"
            f"Ad:\n{r.get('text','')}\nResults:\n{r.get('metrics','')}"
        )
    joined = "\n\n---\n\n".join(blocks)
    prompt = (
        f"Business context:\n{business_context()}\n\n"
        f"Below are {len(withdata)} ads with real results. Compare them for effectiveness:\n\n{joined}\n\n"
        "Return concise bullet points:\n"
        "1) ranking from most to least effective with a short why,\n"
        "2) what worked (patterns — platform, format, hook, offer, targeting),\n"
        "3) what to do differently next time."
    )
    return _run_ad_model(AD_REVIEW_SYSTEM, prompt, max_tokens=1200)

VISION_PROMPT = """Describe this business photo for social media use.
Return ONLY JSON, nothing else (no code fences), in this shape:
{
  "description": "a brief one-sentence description of the scene",
  "tags": ["tag1", "tag2"],
  "menu_item": "the EXACT name of the most likely item from the MENU, or null if it's not a specific product (interior, atmosphere, etc.)",
  "menu_candidates": ["2-4 most likely items from the MENU, ordered most-likely first; empty array if it's not a product"],
  "orientation": "vertical|horizontal|square",
  "mood": "mood / lighting",
  "suitable_for": ["post", "story"]
}
Tags lowercase. Choose menu_item and menu_candidates EXCLUSIVELY from the MENU list below (exact names), otherwise null / empty array.""" + _LANG_LINE

def _vision_tag(path: str) -> dict:
    ext   = os.path.splitext(path)[1].lower()
    media = "image/png" if ext == ".png" else "image/jpeg"
    with open(path, "rb") as f:
        img_b64 = base64.standard_b64encode(f.read()).decode()

    items = menu_items()
    menu_block = ("\n\nMENU (pick menu_item only from here):\n- " + "\n- ".join(items)) if items else ""

    vocab_tags = sorted(redis.smembers("mktg:photo:vocab:tags"))
    examples   = redis.lrange("mktg:photo:vocab:examples", 0, 4)
    hint = ""
    if vocab_tags:
        hint += f"\n\nOUR ESTABLISHED TAGS (prefer them when they fit): {', '.join(vocab_tags)}"
    if examples:
        hint += "\n\nEXAMPLES OF OUR DESCRIPTIONS (keep the same vocabulary):\n- " + "\n- ".join(examples)

    resp = client.messages.create(
        model=EXECUTION_MODEL, max_tokens=400,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": media, "data": img_b64}},
            {"type": "text",  "text": VISION_PROMPT + menu_block + hint},
        ]}],
    )
    text = resp.content[0].text.strip().strip("`")
    if text.startswith("json"):
        text = text[4:].strip()
    data = json.loads(text)
    cands = data.get("menu_candidates") or []
    if not isinstance(cands, list):
        cands = []
    data["menu_candidates"] = [str(c).strip() for c in cands if str(c).strip()][:4]
    return data

def ingest_photo(photo_id: str, path: str, file_id: str) -> dict:
    meta = _vision_tag(path) | {"file_id": file_id, "path": path}
    redis.setex(f"mktg:photo:pending:{photo_id}", 24 * 3600, json.dumps(meta))
    return meta

def update_photo_tags(photo_id: str, tags: list[str]) -> dict:
    raw  = redis.get(f"mktg:photo:pending:{photo_id}")
    meta = json.loads(raw) if raw else {}
    meta["tags"] = tags
    redis.setex(f"mktg:photo:pending:{photo_id}", 24 * 3600, json.dumps(meta))
    return meta

def update_photo_desc(photo_id: str, description: str) -> dict:
    raw  = redis.get(f"mktg:photo:pending:{photo_id}")
    meta = json.loads(raw) if raw else {}
    meta["description"] = description
    redis.setex(f"mktg:photo:pending:{photo_id}", 24 * 3600, json.dumps(meta))
    return meta

def update_photo_item(photo_id: str, menu_item: str) -> dict:
    raw  = redis.get(f"mktg:photo:pending:{photo_id}")
    meta = json.loads(raw) if raw else {}
    meta["menu_item"] = None if menu_item.strip().lower() == "none" else menu_item.strip()
    redis.setex(f"mktg:photo:pending:{photo_id}", 24 * 3600, json.dumps(meta))
    return meta

def get_pending_photo(photo_id: str) -> dict | None:
    raw = redis.get(f"mktg:photo:pending:{photo_id}")
    return json.loads(raw) if raw else None

def pick_photo_item(photo_id: str, idx: int) -> dict:
    """Pick a menu item from the offered candidates (idx < 0 = none)."""
    raw  = redis.get(f"mktg:photo:pending:{photo_id}")
    meta = json.loads(raw) if raw else {}
    cands = meta.get("menu_candidates", [])
    meta["menu_item"] = cands[idx] if 0 <= idx < len(cands) else None
    redis.setex(f"mktg:photo:pending:{photo_id}", 24 * 3600, json.dumps(meta))
    return meta

def confirm_photo(photo_id: str) -> None:
    raw = redis.get(f"mktg:photo:pending:{photo_id}")
    if not raw:
        return
    meta = json.loads(raw)
    redis.set(f"mktg:photo:{photo_id}", raw)
    redis.sadd("mktg:photo:index", photo_id)

    # remember which words we use
    for tag in meta.get("tags", []):
        redis.sadd("mktg:photo:vocab:tags", tag)
    if meta.get("description"):
        redis.lpush("mktg:photo:vocab:examples", meta["description"])
        redis.ltrim("mktg:photo:vocab:examples", 0, 9)   # keep the last 10

    redis.delete(f"mktg:photo:pending:{photo_id}")

def _photo_catalog() -> list[dict]:
    out = []
    for pid in redis.smembers("mktg:photo:index"):
        raw = redis.get(f"mktg:photo:{pid}")
        if not raw:
            continue
        m = json.loads(raw)
        out.append({
            "photo_id": pid,
            "description": m.get("description", ""),
            "tags": m.get("tags", []),
            "menu_item": m.get("menu_item"),
            "suitable_for": m.get("suitable_for", []),
            "file_id": m.get("file_id"),
        })
    return out

def get_photo(photo_id: str) -> dict | None:
    raw = redis.get(f"mktg:photo:{photo_id}")
    return (json.loads(raw) | {"photo_id": photo_id}) if raw else None

# ── photo selection for a post (hybrid: cheap text match → model fallback) ────

def post_menu_item(post_text: str) -> str | None:
    items = menu_items()
    if not items:
        return None
    prompt = (
        'Which MENU item is this post about? Return the EXACT name from the list, '
        'or "none" if it is not about a specific item. Answer with just the name or "none".\n\n'
        f"POST:\n{post_text}\n\nMENU:\n- " + "\n- ".join(items)
    )
    resp = client.messages.create(
        model=EXECUTION_MODEL, max_tokens=30,
        messages=[{"role": "user", "content": prompt}],
    )
    val = resp.content[0].text.strip().strip('"').strip()
    return None if val.lower() == "none" else val

def _item_tokens(mi: str) -> list[str]:
    return [w for w in re.split(r"\W+", mi.lower()) if len(w) >= 4]

def select_photo(post_text: str) -> dict | None:
    catalog = _photo_catalog()
    if not catalog:
        return None
    low = post_text.lower()

    # 1) cheap match in the post text (no API call)
    hits = [
        p for p in catalog
        if (p.get("menu_item") or "").strip().lower() in low
        or any(t in low for t in _item_tokens(p.get("menu_item") or ""))
    ]
    if len(hits) == 1:               # unambiguous match → done, no model call
        return get_photo(hits[0]["photo_id"])

    # 2) ambiguous / nothing matched → only now ask the model
    item = post_menu_item(post_text)
    if not item:
        return None
    target = item.strip().lower()
    for p in catalog:
        mi = (p.get("menu_item") or "").strip().lower()
        if mi and (mi == target or mi in target or target in mi):
            return get_photo(p["photo_id"])
    return None
