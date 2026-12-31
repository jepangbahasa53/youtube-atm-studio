import os
import json
import time
import re
import secrets
from pathlib import Path
from typing import List, Optional, Dict, Any
from urllib.parse import urlparse, parse_qs

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from dotenv import load_dotenv
from google import genai
import httpx
import yt_dlp

load_dotenv()

BASE_DIR = Path(__file__).parent

app = FastAPI(title="YouTube ATM & Agen Auto-Benahi Studio")

# Tanpa CORS terbuka: dashboard dan API satu origin yang sama.
# Bila APP_ACCESS_TOKEN diisi (wajib bila Space bisa diakses orang lain),
# semua endpoint /api/ meminta header X-App-Token yang sama.
APP_ACCESS_TOKEN = os.getenv("APP_ACCESS_TOKEN", "").strip()


@app.middleware("http")
async def require_app_token(request: Request, call_next):
    if APP_ACCESS_TOKEN and request.url.path.startswith("/api/"):
        supplied = request.headers.get("x-app-token", "")
        if not secrets.compare_digest(supplied, APP_ACCESS_TOKEN):
            return JSONResponse(
                status_code=401,
                content={"detail": "Token akses aplikasi salah atau belum diisi."},
            )
    return await call_next(request)


@app.get("/healthz")
def healthz():
    return {"ok": True, "auth_required": bool(APP_ACCESS_TOKEN)}


class GeminiKeyPool:
    def __init__(self, extra_keys: str = "", mode: str = ""):
        raw_keys = os.getenv("GEMINI_API_KEYS", "")
        self.keys: List[Dict[str, Any]] = []
        self.mode = mode if mode in ("round_robin", "sequential") else os.getenv("GEMINI_ROTATION_MODE", "round_robin")
        self.model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
        self.current_index = 0
        # Key dari env hosting + key yang disimpan browser pengguna
        # (header X-Gemini-Keys). Di hosting serverless memori proses
        # tidak menetap, jadi key panel tidak boleh hidup di server saja.
        for k in [x.strip() for x in (raw_keys + "," + extra_keys).split(",") if x.strip()][:20]:
            self.add_key(k)

    def add_key(self, api_key: str):
        api_key = api_key.strip()
        if not api_key or any(item["key"] == api_key for item in self.keys):
            return
        self.keys.append({
            "key": api_key,
            "masked": f"...{api_key[-4:]}" if len(api_key) > 4 else "****",
            "status": "ready",
            "cooldown_until": 0.0,
            "requests": 0,
            "last_error": None,
        })

    def remove_key(self, index: int):
        if 0 <= index < len(self.keys):
            self.keys.pop(index)
            self.current_index = 0

    def _refresh_statuses(self):
        now = time.time()
        for item in self.keys:
            if item["status"] in ("cooldown", "exhausted") and item["cooldown_until"] and now >= item["cooldown_until"]:
                item["status"] = "ready"
                item["cooldown_until"] = 0.0

    def get_status(self) -> List[Dict[str, Any]]:
        self._refresh_statuses()
        now = time.time()
        out = []
        for idx, item in enumerate(self.keys):
            rem = max(0, int(item["cooldown_until"] - now)) if item["status"] == "cooldown" else 0
            out.append({
                "index": idx + 1,
                "masked": item["masked"],
                "status": item["status"],
                "cooldown_remaining_sec": rem,
                "requests": item["requests"],
                "last_error": item["last_error"],
            })
        return out

    def generate(self, prompt: str, system_instruction: Optional[str] = None) -> Dict[str, Any]:
        self._refresh_statuses()
        if not self.keys:
            raise HTTPException(
                status_code=400,
                detail="Belum ada Gemini API Key. Tambahkan minimal 1 API Key di panel atas."
            )

        total = len(self.keys)
        attempts = 0
        start_idx = self.current_index % total

        while attempts < total:
            idx = (start_idx + attempts) % total
            key_obj = self.keys[idx]
            attempts += 1

            if key_obj["status"] != "ready":
                continue

            try:
                client = genai.Client(api_key=key_obj["key"])
                config = {"system_instruction": system_instruction} if system_instruction else None
                response = client.models.generate_content(
                    model=self.model,
                    contents=prompt,
                    config=config,
                )
                if not (response.text or "").strip():
                    raise RuntimeError("Gemini mengembalikan teks kosong")
                key_obj["requests"] += 1
                key_obj["last_error"] = None

                if self.mode == "round_robin":
                    self.current_index = (idx + 1) % total
                else:
                    self.current_index = idx

                return {
                    "text": response.text,
                    "used_key": key_obj["masked"],
                    "key_index": idx + 1,
                }
            except Exception as e:
                err_msg = str(e)
                # Jangan tampilkan pesan error mentah ke browser.
                if "429" in err_msg or "RESOURCE_EXHAUSTED" in err_msg.upper():
                    key_obj["last_error"] = "Kuota Gemini habis / rate limit (429)"
                    if any(x in err_msg.upper() for x in ("DAILY", "PER DAY", "PERDAY", "LIMIT: 0")):
                        key_obj["status"] = "exhausted"
                        key_obj["cooldown_until"] = time.time() + 3600
                    else:
                        key_obj["status"] = "cooldown"
                        key_obj["cooldown_until"] = time.time() + 60
                elif "API_KEY_INVALID" in err_msg.upper() or "401" in err_msg:
                    key_obj["last_error"] = "API key tidak valid"
                    key_obj["status"] = "invalid"
                else:
                    key_obj["last_error"] = "Error Gemini, key diistirahatkan 30 detik"
                    key_obj["status"] = "cooldown"
                    key_obj["cooldown_until"] = time.time() + 30

        reasons = sorted({k["last_error"] for k in self.keys if k["last_error"]})
        raise HTTPException(
            status_code=503,
            detail=f"Gemini ({self.model}) belum bisa dipakai: " + ("; ".join(reasons) if reasons else "semua key sedang cooldown") + ". Key baru pun bisa cooldown bila kuota proyeknya 0/habis; periksa rate limit proyek di Google AI Studio."
        )


key_pool = GeminiKeyPool()


def pool_for(request: Request) -> GeminiKeyPool:
    return GeminiKeyPool(
        extra_keys=request.headers.get("x-gemini-keys", "")[:5000],
        mode=request.headers.get("x-rotation-mode", ""),
    )


def validate_youtube_metadata(title: Any, description: Any, tags: Any) -> Dict[str, Any]:
    title = title if isinstance(title, str) else str(title or "")
    description = description if isinstance(description, str) else str(description or "")
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    elif isinstance(tags, list):
        tags = [str(t) for t in tags if str(t).strip()]
    else:
        tags = []
    warnings, errors = [], []
    if len(title) > 100:
        errors.append(f"Judul terlalu panjang ({len(title)}/100 karakter).")
    if len(title) > 65:
        warnings.append("Judul > 65 karakter berpotensi terpotong di layar HP.")
    hashtags = re.findall(r"#\w+", description)
    if len(hashtags) > 15:
        errors.append(f"Terlalu banyak hashtag ({len(hashtags)}/15).")
    elif len(hashtags) > 5:
        warnings.append(f"Ada {len(hashtags)} hashtag; idealnya 3-5 hashtag paling relevan.")
    tags_str = ",".join(tags)
    if len(tags_str) > 500:
        errors.append(f"Total karakter tags melebihi 500 ({len(tags_str)}).")
    return {"safe": len(errors) == 0, "errors": errors, "warnings": warnings}


class KeyAddRequest(BaseModel):
    api_key: str = Field(max_length=5000)

class ModeRequest(BaseModel):
    mode: str = Field(max_length=32)

class ScrapeRequest(BaseModel):
    channel_url: str = Field(max_length=500)
    limit: int = Field(default=12, ge=1, le=30)

class ATMGenerateRequest(BaseModel):
    mode: str = Field(max_length=16)
    target_channel: str = Field(max_length=500)
    niche: str = Field(max_length=300)
    audience: str = Field(default="Global / Indonesia", max_length=200)
    my_channel_info: str = Field(default="", max_length=2000)
    scraped_summary: str = Field(default="", max_length=8000)

class RewriteRequest(BaseModel):
    title: str = Field(max_length=300)
    description: str = Field(max_length=8000)
    tags: str = Field(max_length=1000)
    target_style: str = Field(default="", max_length=500)

class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    context: Optional[str] = Field(default="", max_length=4000)


@app.get("/api/keys/status")
def api_keys_status(request: Request):
    pool = pool_for(request)
    return {"mode": pool.mode, "model": pool.model, "keys": pool.get_status()}


@app.post("/api/keys/add")
def api_keys_add(req: KeyAddRequest, request: Request):
    # Key panel disimpan browser pengguna (localStorage) dan dikirim
    # sebagai header tiap request, jadi tetap nempel di serverless.
    pool = GeminiKeyPool(extra_keys=request.headers.get("x-gemini-keys", "") + "," + req.api_key)
    return {"ok": True, "keys": pool.get_status()}


@app.delete("/api/keys/{idx}")
def api_keys_delete(idx: int, request: Request):
    pool = pool_for(request)
    pool.remove_key(idx - 1)
    return {"ok": True, "keys": pool.get_status()}


@app.post("/api/keys/mode")
def api_keys_mode(req: ModeRequest):
    mode = req.mode if req.mode in ("round_robin", "sequential") else "round_robin"
    return {"ok": True, "mode": mode}


YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}


def _iso8601_duration_seconds(value: str) -> int:
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value or "")
    if not m:
        return 0
    h, mi, s = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + s


def youtube_api_scrape(channel_url: str, limit: int, api_key: str) -> Dict[str, Any]:
    """Data resmi YouTube Data API v3 memakai key milik pengguna."""
    parsed = urlparse(channel_url.strip())
    qs = parse_qs(parsed.query)
    path = parsed.path.strip("/")
    parts = [p for p in path.split("/") if p]

    def call(resource: str, **params: Any) -> Dict[str, Any]:
        params["key"] = api_key
        r = httpx.get(f"https://www.googleapis.com/youtube/v3/{resource}", params=params, timeout=20)
        if r.status_code != 200:
            raise HTTPException(status_code=502, detail="YouTube API menolak permintaan. Periksa YouTube API key dan kuotanya, lalu coba lagi.")
        return r.json()

    channel_id = ""
    if parts and parts[0].startswith("@"):
        items = call("channels", part="id", forHandle=parts[0]).get("items") or []
        channel_id = items[0]["id"] if items else ""
    elif len(parts) >= 2 and parts[0] == "channel":
        channel_id = parts[1]
    elif qs.get("v"):
        items = call("videos", part="snippet", id=qs["v"][0]).get("items") or []
        channel_id = items[0]["snippet"]["channelId"] if items else ""
    elif (parsed.hostname or "").lower() == "youtu.be" and parts:
        items = call("videos", part="snippet", id=parts[0]).get("items") or []
        channel_id = items[0]["snippet"]["channelId"] if items else ""
    elif qs.get("list"):
        items = call("playlists", part="snippet", id=qs["list"][0]).get("items") or []
        channel_id = items[0]["snippet"]["channelId"] if items else ""
    if not channel_id:
        raise HTTPException(status_code=400, detail="Channel tidak ditemukan dari URL itu. Pakai URL channel, @handle, video, atau playlist YouTube.")

    channels = call("channels", part="snippet,statistics,contentDetails", id=channel_id).get("items") or []
    if not channels:
        raise HTTPException(status_code=404, detail="Channel YouTube tidak ditemukan.")
    ch = channels[0]
    uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]
    playlist = call("playlistItems", part="contentDetails", playlistId=uploads, maxResults=limit).get("items") or []
    video_ids = [i["contentDetails"]["videoId"] for i in playlist]
    videos = []
    if video_ids:
        details = call("videos", part="snippet,statistics,contentDetails", id=",".join(video_ids)).get("items") or []
        by_id = {v["id"]: v for v in details}
        for vid in video_ids:
            v = by_id.get(vid)
            if not v:
                continue
            stats = v.get("statistics") or {}
            videos.append({
                "id": vid,
                "title": v["snippet"].get("title") or "(tanpa judul)",
                "url": f"https://www.youtube.com/watch?v={vid}",
                "view_count": int(stats.get("viewCount") or 0),
                "like_count": int(stats.get("likeCount") or 0),
                "comment_count": int(stats.get("commentCount") or 0),
                "duration": _iso8601_duration_seconds((v.get("contentDetails") or {}).get("duration", "")),
                "published_at": v["snippet"].get("publishedAt") or "",
            })
    stats = ch.get("statistics") or {}
    return {
        "channel": ch["snippet"].get("title") or "Channel Target",
        "channel_id": channel_id,
        "subscriber_count": int(stats.get("subscriberCount") or 0),
        "channel_view_count": int(stats.get("viewCount") or 0),
        "video_count": int(stats.get("videoCount") or 0),
        "source": "youtube_api",
        "total": len(videos),
        "videos": videos,
    }


@app.post("/api/scrape-channel")
def api_scrape_channel(req: ScrapeRequest, request: Request):
    parsed = urlparse(req.channel_url.strip())
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in YOUTUBE_HOSTS:
        raise HTTPException(status_code=400, detail="URL harus https://www.youtube.com/... (channel, playlist, atau video YouTube).")
    yt_key = request.headers.get("x-youtube-api-key", "").strip()[:200] or os.getenv("YOUTUBE_API_KEY", "").strip()
    if yt_key:
        return youtube_api_scrape(req.channel_url, req.limit, yt_key)
    ydl_opts = {
        "extract_flat": True,
        "playlistend": req.limit,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 20,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(req.channel_url.strip(), download=False) or {}
            entries = info.get("entries") or [info]
            videos = []
            for e in entries[: req.limit]:
                if not e:
                    continue
                vid = e.get("id")
                url = e.get("webpage_url") or e.get("url") or ""
                if not url.startswith("https://") and vid:
                    url = f"https://www.youtube.com/watch?v={vid}"
                videos.append({
                    "id": vid,
                    "title": e.get("title") or "(tanpa judul)",
                    "url": url,
                    "view_count": e.get("view_count") or 0,
                    "duration": e.get("duration") or 0,
                })
            return {"channel": info.get("channel") or info.get("title") or "Channel Target", "total": len(videos), "videos": videos}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="Gagal mengambil data YouTube. Periksa URL channel-nya, lalu coba lagi.")


def parse_ai_json(raw: Any) -> Optional[Dict[str, Any]]:
    text = (raw or "").strip() if isinstance(raw, str) else ""
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(as_text(v) for v in value)
    return str(value)


@app.post("/api/generate-atm")
def api_generate_atm(req: ATMGenerateRequest, request: Request):
    mode_desc = (
        "MODE A: PEMBUATAN CHANNEL BARU DARI NOL (berikan rekomendasi nama channel, handle, bio SEO, banner, dan 3 playlist awal)"
        if req.mode == "new"
        else f"MODE B: PEMBENAHAN CHANNEL SUDAH ADA (Data channel saat ini: {req.my_channel_info}; berikan audit masalah & langkah perbaikan konkret)"
    )
    prompt = f"""Kamu adalah Strategis YouTube ATM (Amati, Tiru, Modifikasi).
{mode_desc}
Channel Target ATM: {req.target_channel}
Niche: {req.niche}
Target Audiens: {req.audience}
Data Scrape Channel Target:
{req.scraped_summary or 'Gunakan analisa pola umum terbaik di niche ini.'}

Balas WAJIB dalam format JSON valid (tanpa markdown ```json) dengan 5 key persis berikut:
{{
  "blok0": "Rekomendasi Setup Channel Baru / Audit Pembenahan Channel lengkap...",
  "blok1": "Blueprint ATM: Pola Juara (Tiru) & Celah Diferensiasi (Modifikasi)...",
  "blok2": "Paket SEO Video: 5 Judul Modifikasi (<65 char), Deskripsi SEO + 3-5 Hashtag, dan Tags (<500 char)...",
  "blok3": "Prompt Visual: Prompt Thumbnail (gaya, warna, teks) & Prompt Scene Video...",
  "blok4": "Prompt Audio / Musik / Skrip & Struktur Chapter Timestamp..."
}}"""
    res = pool_for(request).generate(prompt)
    parsed = parse_ai_json(res["text"])
    if parsed is None:
        blocks = {"blok0": as_text(res["text"]), "blok1": "", "blok2": "", "blok3": "", "blok4": ""}
    else:
        blocks = {f"blok{i}": as_text(parsed.get(f"blok{i}")) for i in range(5)}
    return {"blocks": blocks, "used_key": res["used_key"]}


@app.post("/api/rewrite-video")
def api_rewrite_video(req: RewriteRequest, request: Request):
    prompt = f"""Racik ulang metadata video YouTube ini agar CTR dan SEO-nya jauh lebih tajam.
Judul Lama: {req.title}
Deskripsi Lama: {req.description}
Tags Lama: {req.tags}
Acuan Gaya ATM: {req.target_style or 'Niche serupa yang performanya tinggi'}

Balas WAJIB dalam format JSON valid (tanpa markdown ```json) dengan key:
{{
  "title": "Judul baru tajam maks 65 karakter",
  "description": "Deskripsi SEO menarik + chapter + 3-5 hashtag relevan",
  "tags": ["tag1", "tag2", "tag3", "tag4", "tag5"],
  "pinned_comment": "Komentar pancingan CTA untuk di-pin"
}}"""
    res = pool_for(request).generate(prompt)
    parsed = parse_ai_json(res["text"]) or {
        "title": req.title, "description": as_text(res["text"]), "tags": [], "pinned_comment": ""
    }
    tags = parsed.get("tags", [])
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    elif isinstance(tags, list):
        tags = [str(t) for t in tags if str(t).strip()]
    else:
        tags = []
    result = {
        "title": as_text(parsed.get("title")) or req.title,
        "description": as_text(parsed.get("description")),
        "tags": tags,
        "pinned_comment": as_text(parsed.get("pinned_comment")),
    }
    guard = validate_youtube_metadata(result["title"], result["description"], result["tags"])
    return {"result": result, "guard": guard, "used_key": res["used_key"]}


@app.post("/api/chat")
def api_chat(req: ChatRequest, request: Request):
    sys_prompt = (
        "Kamu adalah Agen Strategi YouTube & Auto-Benahi. Jawab singkat, taktis, langsung ke aksi. "
        f"Konteks dashboard saat ini:\n{req.context}"
    )
    return pool_for(request).generate(req.message, system_instruction=sys_prompt)


@app.get("/")
def serve_home():
    return FileResponse(str(BASE_DIR / "index.html"))
