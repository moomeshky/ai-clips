import base64
import io
import json
import os
import re
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import List, Optional

import requests
from dotenv import dotenv_values, set_key
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE_DIR = Path(r"d:\AntiGravProj\engWithAIclips")
ENV_PATH = BASE_DIR / ".env"
META_PATH = BASE_DIR / "episodes_meta.json"
BGM_DIR = BASE_DIR / "shared_assets" / "bgm"
STATIC_DIR = Path(__file__).parent / "static"

app = FastAPI(title="EngWithAI Clips Studio")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def load_env() -> dict:
    if ENV_PATH.exists():
        return dotenv_values(str(ENV_PATH))
    return {}


def load_meta() -> dict:
    if META_PATH.exists():
        return json.loads(META_PATH.read_text(encoding="utf-8"))
    return {"episodes": {}, "queue": []}


def save_meta(data: dict) -> None:
    META_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def find_thumbnail(ep_dir: Path) -> Optional[str]:
    candidates = [
        ep_dir / ".hyperframes" / "snapshots" / "frame-00-at-1s.png",
        ep_dir / "assets" / "images" / "cafe_hook.jpg",
    ]
    for c in candidates:
        if c.exists():
            rel = c.relative_to(ep_dir).as_posix()
            return f"/media/{ep_dir.name}/{rel}"
    img_dir = ep_dir / "assets" / "images"
    if img_dir.exists():
        for f in sorted(img_dir.iterdir()):
            if f.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                return f"/media/{ep_dir.name}/assets/images/{f.name}"
    return None


def find_video(ep_dir: Path) -> Optional[Path]:
    out_dir = ep_dir / "out"
    if not out_dir.exists():
        return None
    exact = out_dir / f"{ep_dir.name}.mp4"
    if exact.exists():
        return exact
    mp4s = sorted(out_dir.glob("*.mp4"))
    return mp4s[0] if mp4s else None


class EpisodeInsights(BaseModel):
    views: int = 0
    likes: int = 0
    comments: int = 0
    shares: int = 0
    saves: int = 0
    follows: int = 0
    avg_watch_sec: Optional[float] = None
    hook_retention_pct: Optional[float] = None


class CarouselZipRequest(BaseModel):
    episode_id: str
    slides: List[str]


class EpisodeMetaUpdate(BaseModel):
    title: Optional[str] = None
    idiom: Optional[str] = None
    meaning: Optional[str] = None
    level: Optional[str] = None
    format: Optional[str] = None
    bgm: Optional[str] = None
    caption: Optional[str] = None
    status: Optional[str] = None
    insights: Optional[EpisodeInsights] = None


def compute_format_stats(episodes_list: list) -> dict:
    stats = {}
    for fmt in ("idiom", "challenge", "compare"):
        tracked = [
            e for e in episodes_list
            if e.get("format", "idiom") == fmt and (e.get("insights") or {}).get("views", 0) > 0
        ]
        if not tracked:
            stats[fmt] = {
                "count": 0,
                "avg_views": 0,
                "share_rate": 0.0,
                "save_rate": 0.0,
                "comment_rate": 0.0,
                "total_follows": 0,
                "avg_watch_sec": None,
                "avg_hook_retention_pct": None,
            }
            continue
        total_views = sum(e["insights"]["views"] for e in tracked)
        total_shares = sum(e["insights"].get("shares", 0) for e in tracked)
        total_saves = sum(e["insights"].get("saves", 0) for e in tracked)
        total_comments = sum(e["insights"].get("comments", 0) for e in tracked)
        total_follows = sum(e["insights"].get("follows", 0) for e in tracked)
        watch_vals = [
            float(e["insights"]["avg_watch_sec"])
            for e in tracked
            if e["insights"].get("avg_watch_sec") is not None
        ]
        hook_vals = [
            float(e["insights"]["hook_retention_pct"])
            for e in tracked
            if e["insights"].get("hook_retention_pct") is not None
        ]
        stats[fmt] = {
            "count": len(tracked),
            "avg_views": round(total_views / len(tracked)),
            "share_rate": round((total_shares / total_views) * 100, 2) if total_views else 0.0,
            "save_rate": round((total_saves / total_views) * 100, 2) if total_views else 0.0,
            "comment_rate": round((total_comments / total_views) * 100, 2) if total_views else 0.0,
            "total_follows": total_follows,
            "avg_watch_sec": round(sum(watch_vals) / len(watch_vals), 2) if watch_vals else None,
            "avg_hook_retention_pct": round(sum(hook_vals) / len(hook_vals), 2) if hook_vals else None,
        }
    return stats


class SettingsUpdate(BaseModel):
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None


class QueueItemCreate(BaseModel):
    title: str
    idiom: str
    level: str = "مبتدی"
    format: str = "idiom"


@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/media/{episode_id}/{file_path:path}")
def serve_media(episode_id: str, file_path: str):
    target = (BASE_DIR / episode_id / file_path).resolve()
    ep_root = (BASE_DIR / episode_id).resolve()
    if not str(target).startswith(str(ep_root)) or not target.exists():
        raise HTTPException(status_code=404, detail="Media file not found")
    return FileResponse(str(target))


@app.get("/bgm/{file_name}")
def serve_bgm(file_name: str):
    target = (BGM_DIR / file_name).resolve()
    if not str(target).startswith(str(BGM_DIR.resolve())) or not target.exists():
        raise HTTPException(status_code=404, detail="BGM file not found")
    return FileResponse(str(target), media_type="audio/mpeg")


@app.get("/api/episodes")
def list_episodes():
    meta = load_meta()
    episodes_meta = meta.get("episodes", {})
    result = []

    for item in sorted(BASE_DIR.iterdir()):
        if not item.is_dir() or not re.match(r"^episode-\d+", item.name):
            continue
        ep_id = item.name
        info = episodes_meta.get(ep_id, {})
        video_path = find_video(item)
        video_url = (
            f"/media/{ep_id}/{video_path.relative_to(item).as_posix()}"
            if video_path
            else None
        )
        size_mb = round(video_path.stat().st_size / (1024 * 1024), 2) if video_path else 0
        result.append(
            {
                "id": ep_id,
                "title": info.get("title", ep_id),
                "idiom": info.get("idiom", ""),
                "meaning": info.get("meaning", ""),
                "level": info.get("level", "مبتدی"),
                "format": info.get("format", "idiom"),
                "bgm": info.get("bgm", "bgm_cafe.mp3"),
                "status": info.get("status", "ready" if video_path else "draft"),
                "caption": info.get("caption", ""),
                "sent_at": info.get("sent_at"),
                "ig_published_at": info.get("ig_published_at"),
                "video_url": video_url,
                "size_mb": size_mb,
                "thumbnail_url": find_thumbnail(item),
                "insights": info.get("insights", {}),
            }
        )

    bgm_tracks = []
    if BGM_DIR.exists():
        for f in sorted(BGM_DIR.glob("*.mp3")):
            bgm_tracks.append({"name": f.name, "url": f"/bgm/{f.name}"})

    return {
        "episodes": result,
        "queue": meta.get("queue", []),
        "bgm_tracks": bgm_tracks,
        "account_insights": meta.get("account_insights", {}),
        "format_stats": compute_format_stats(result),
    }


@app.post("/api/episodes/{episode_id}/meta")
def update_episode_meta(episode_id: str, payload: EpisodeMetaUpdate):
    meta = load_meta()
    episodes = meta.setdefault("episodes", {})
    ep = episodes.setdefault(episode_id, {})
    for field, val in payload.model_dump(exclude_none=True).items():
        ep[field] = val
    save_meta(meta)
    return {"ok": True, "episode": ep}


@app.post("/api/episodes/{episode_id}/insights")
def update_episode_insights(episode_id: str, payload: EpisodeInsights):
    meta = load_meta()
    episodes = meta.setdefault("episodes", {})
    ep = episodes.setdefault(episode_id, {})
    ep["insights"] = payload.model_dump()
    save_meta(meta)
    return {"ok": True, "insights": ep["insights"]}


@app.post("/api/carousel/zip")
def export_carousel_zip(payload: CarouselZipRequest):
    if not payload.slides or len(payload.slides) > 10:
        raise HTTPException(status_code=400, detail="تعداد اسلایدها باید بین ۱ تا ۱۰ باشد.")
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", payload.episode_id) or "episode"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx, data_url in enumerate(payload.slides, start=1):
            b64 = data_url.split(",", 1)[1] if "," in data_url else data_url
            try:
                img_bytes = base64.b64decode(b64)
            except Exception:
                raise HTTPException(status_code=400, detail=f"داده تصویر اسلاید {idx} نامعتبر است.")
            zf.writestr(f"slide-{idx:02d}.png", img_bytes)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{safe_id}-carousel.zip"'},
    )


@app.post("/api/episodes/{episode_id}/generate-caption")
def generate_caption(episode_id: str):
    env = load_env()
    api_key = env.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise HTTPException(status_code=400, detail="GEMINI_API_KEY در فایل .env تنظیم نشده است.")

    meta = load_meta()
    ep = meta.get("episodes", {}).get(episode_id, {})
    idiom = ep.get("idiom", "It's on me!")
    meaning = ep.get("meaning", "حسابش با من!")
    level = ep.get("level", "مبتدی")
    title = ep.get("title", "")
    fmt = ep.get("format", "idiom")

    format_guides = {
        "idiom": "فرمت «اصطلاح نیتیو در موقعیت واقعی ایرانی» (داستان کوتاه آریا و سارا). یک جمله کاربردی واقعی + یک محرک اشتراک‌گذاری (Share) برای فرستادن به دوست + یک سؤال کامنتی خیلی ساده (یک‌کلمه‌ای یا جای خالی).",
        "challenge": "فرمت «چالش ۲ ثانیه‌ای». با یک موقعیت آشنا شروع کن، جواب نیتیو و یک مثال کوتاه بده، بعد بپرس «تو ۲ ثانیه درست حدس زدی؟ تو کامنت بنویس آره یا نه!» تا کامنت گرفتن خیلی راحت باشد.",
        "compare": "فرمت «مقایسه مبتدی vs نیتیو (کتابی vs خیابانی)». مقایسه مستقیم عبارت کتابی ❌ با عبارت نیتیو ✅ را بنویس و از مخاطب بپرس «قبلاً کدومشو می‌گفتی؟ ۱ یا ۲؟».",
    }
    fmt_instruction = format_guides.get(fmt, format_guides["idiom"])

    from google import genai

    client = genai.Client(api_key=api_key)
    prompt = f"""یک کپشن جذاب، کوتاه، طبیعی و کامنت‌گیر برای ریلز اینستاگرام آموزش زبان انگلیسی به فارسی‌زبانان بنویس.
موضوع: {title}
اصطلاح انگلیسی: {idiom}
معنی فارسی: {meaning}
سطح: {level}
راهنمای فرمت این قسمت: {fmt_instruction}

ساختار کپشن:
1. یک خط هوک کوتاه و تیز با یک ایموجی مرتبط (از جملات تکراری پرهیز کن)
2. توضیح کوتاه و صمیمی + یک مثال کاربردی انگلیسی و ترجمه فارسی روان
3. یک خط کوتاه و طبیعی برای **Save** با دلیل واقعی برای تمرین بعدی (مثلاً: «🔖 ذخیره کن که دفعه بعدی تو [موقعیت مرتبط] سریع مرور کنی!»)
4. یک خط کوتاه محرک **Share** طبیعی (مثلاً: «📩 بفرست برای اون دوستت که همیشه...»)
5. یک محرک **Comment** بسیار آسان و کم‌اصطکاک — متناسب با موضوع این قسمت یکی از این دو مدل را انتخاب کن:
   - مدل **Comment-to-DM**: دعوت به کامنت کردن یک کلمه کلیدی ساده فارسی مرتبط با همین موضوع برای گرفتن خلاصه/چیت‌شیت یا تمرین بیشتر در دایرکت (مثلاً: «کلمه «[کلمه مرتبط]» رو کامنت کن تا خلاصه و مثال‌های بیشترش برات بیاد»)
   - یا یک سؤال کامنتی فوق‌ساده یک‌کلمه‌ای / انتخاب ۱ یا ۲ (بدون اصرار کلیشه‌ای به لایک یا فالو)
6. در خط آخر: «➕ @english.ba.clip»
7. دقیقاً 4 یا 5 هشتگ متنوع و مرتبط با همین موضوع (ترکیبی از فارسی و انگلیسی، نه هشتگ‌های تکراری و کلیشه‌ای)
فقط خود کپشن را خروجی بده بدون توضیح اضافه."""

    last_err = None
    for model_id in ["gemini-3.8-flash", "gemini-3.5-flash-lite"]:
        try:
            resp = client.models.generate_content(model=model_id, contents=prompt)
            caption_text = resp.text.strip()
            meta.setdefault("episodes", {}).setdefault(episode_id, {})["caption"] = caption_text
            save_meta(meta)
            return {"ok": True, "caption": caption_text, "model": model_id}
        except Exception as e:
            last_err = str(e)
    raise HTTPException(status_code=500, detail=f"خطا در تولید کپشن: {last_err}")


@app.get("/api/settings")
def get_settings():
    env = load_env()
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = env.get("TELEGRAM_CHAT_ID", "")
    return {
        "has_telegram_token": bool(token),
        "telegram_token_preview": f"{token[:6]}...{token[-4:]}" if len(token) > 12 else ("تنظیم شده" if token else ""),
        "telegram_chat_id": chat_id,
        "has_gemini_key": bool(env.get("GEMINI_API_KEY")),
    }


@app.post("/api/settings")
def update_settings(payload: SettingsUpdate):
    if not ENV_PATH.exists():
        ENV_PATH.write_text("", encoding="utf-8")
    if payload.telegram_bot_token is not None and payload.telegram_bot_token.strip():
        set_key(str(ENV_PATH), "TELEGRAM_BOT_TOKEN", payload.telegram_bot_token.strip())
    if payload.telegram_chat_id is not None:
        set_key(str(ENV_PATH), "TELEGRAM_CHAT_ID", payload.telegram_chat_id.strip())
    return {"ok": True}


@app.post("/api/telegram/test")
def test_telegram():
    env = load_env()
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="ابتدا توکن ربات تلگرام را در تنظیمات وارد کنید.")
    r = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=15)
    data = r.json()
    if not data.get("ok"):
        raise HTTPException(status_code=400, detail=f"خطای تلگرام: {data.get('description', 'نامشخص')}")
    bot_user = data["result"].get("username", "")
    return {"ok": True, "bot_username": bot_user}


@app.post("/api/episodes/{episode_id}/send-telegram")
def send_to_telegram(episode_id: str):
    env = load_env()
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = env.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise HTTPException(
            status_code=400,
            detail="لطفاً ابتدا توکن ربات تلگرام و آیدی چت/کانال را در بخش تنظیمات ذخیره کنید.",
        )

    ep_dir = BASE_DIR / episode_id
    video_path = find_video(ep_dir)
    if not video_path:
        raise HTTPException(status_code=404, detail="فایل ویدیوی MP4 برای این قسمت پیدا نشد.")

    meta = load_meta()
    ep = meta.setdefault("episodes", {}).setdefault(episode_id, {})
    caption = ep.get("caption", "").strip()

    # Telegram sendVideo caption limit is 1024 characters
    video_caption = caption[:1024] if caption else f"{ep.get('title', episode_id)} - {ep.get('idiom', '')}"

    with open(video_path, "rb") as vf:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendVideo",
            data={
                "chat_id": chat_id,
                "caption": video_caption,
                "supports_streaming": "true",
            },
            files={"video": (video_path.name, vf, "video/mp4")},
            timeout=120,
        )
    data = resp.json()
    if not data.get("ok"):
        raise HTTPException(status_code=400, detail=f"ارسال ناموفق: {data.get('description', 'خطای تلگرام')}")

    # If caption exceeded 1024 chars, send full caption as a clean follow-up text message
    if len(caption) > 1024:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": caption},
            timeout=20,
        )

    ep["status"] = "sent_telegram"
    ep["sent_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    save_meta(meta)
    return {"ok": True, "sent_at": ep["sent_at"]}


@app.post("/api/queue")
def add_queue_item(item: QueueItemCreate):
    meta = load_meta()
    queue = meta.setdefault("queue", [])
    new_item = {
        "id": f"q-{int(datetime.now().timestamp())}",
        "title": item.title,
        "idiom": item.idiom,
        "level": item.level,
        "format": item.format,
        "status": "planned",
    }
    queue.append(new_item)
    save_meta(meta)
    return {"ok": True, "item": new_item}


@app.delete("/api/queue/{item_id}")
def delete_queue_item(item_id: str):
    meta = load_meta()
    queue = meta.get("queue", [])
    meta["queue"] = [q for q in queue if q.get("id") != item_id]
    save_meta(meta)
    return {"ok": True}