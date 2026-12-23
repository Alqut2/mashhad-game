"""مشهد × مشهد — سيرفر اللعبة (FastAPI + WebSocket)

لعبة اتنين: واحد بيبعت مشهد بصوته (أو تسجيل عنده)، والتاني بيخمن اسم الفيلم/المسلسل.
الملفات: main.py (السيرفر) + game.html (الصفحة) + الأيقونات.
"""

import asyncio
import json
import os
import time
import uuid
from typing import Dict, List, Optional
from urllib.parse import quote

from fastapi import (FastAPI, File, Form, HTTPException, UploadFile, WebSocket,
                     WebSocketDisconnect)
from fastapi.responses import FileResponse, JSONResponse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CLIPS_DIR = os.environ.get("CLIPS_DIR", os.path.join(BASE_DIR, "clips"))

MAX_CLIP_BYTES = 12 * 1024 * 1024   # أقصى حجم للمقطع: 12 ميجا (تسجيل موجود ممكن يبقى أطول)
MIN_ROUNDS, MAX_ROUNDS = 1, 5
COUNTDOWN_LEAD_MS = 900             # مهلة قبل ما العد يبدأ (الصفحتين يلحقوا يستعدوا)
COUNTDOWN_SECONDS = 3               # 3 2 1 وبعدها المشهد بيشتغل لوحده
ROUND_PAUSE_SECONDS = 4.5           # شاشة نتيجة الجولة قبل ما الجولة اللي بعدها تبدأ
EMPTY_ROOM_TTL = 120                # لو الاتنين قفلوا، الغرفة بتستنى دقيقتين (تحديث الصفحة ميكسرهاش)
SEAT_GRACE = int(os.environ.get("SEAT_GRACE_SECONDS", "90"))  # مكان اللاعب بيفضل محفوظ كام ثانية بعد ما يقفل
MAX_MESSAGES = 300                  # سقف رسايل الجولة عشان الذاكرة

app = FastAPI()

MANIFEST = {
    "name": "مشهد × مشهد",
    "short_name": "مشهد × مشهد",
    "description": "لعبة تخمين الفيلم من مشهد صوتي",
    "lang": "ar",
    "dir": "rtl",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "orientation": "portrait",
    "background_color": "#fff0f5",
    "theme_color": "#ff4d6d",
    "icons": [
        {"src": "/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/icons/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}

ALLOWED_ICONS = {"icon-512.png", "icon-192.png", "apple-touch-icon-180.png", "icon-32.png",
                 "icon-maskable-512.png"}


# ================= الصفحة والأيقونات =================
@app.get("/")
def home():
    # no-cache: المتصفح يسأل السيرفر كل مرة بدل ما يفتح نسخة قديمة من الكاش
    return FileResponse(os.path.join(BASE_DIR, "game.html"),
                        headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/manifest.json")
def web_manifest():
    return JSONResponse(MANIFEST, media_type="application/manifest+json")


@app.get("/icons/{name}")
def icon(name: str):
    if name not in ALLOWED_ICONS:
        raise HTTPException(status_code=404, detail="icon not found")
    return FileResponse(os.path.join(BASE_DIR, name), media_type="image/png")


@app.get("/favicon.ico")
def favicon():
    return FileResponse(os.path.join(BASE_DIR, "icon-32.png"), media_type="image/png")


@app.get("/health")
def health():
    return {"status": "Mashhad x Mashhad is running", "rooms": len(manager.rooms)}


# ================= المقاطع الصوتية =================
# بنخزن المقطع على الديسك جوه الروم، والطرف التاني بيشغله من السيرفر مباشرة.
# (الخطة المجانية في Render بتفضى الديسك لما السيرفر ينام — والغرف كمان في الرام،
#  فمفيش حاجة بتفضل مكسورة.)
def _safe_room(room_id: str) -> str:
    keep = "".join(ch for ch in room_id if ch.isalnum() or ch in "-_")
    return (keep or "room")[:48]


def _room_dir(room_id: str) -> str:
    return os.path.join(CLIPS_DIR, _safe_room(room_id))


MIME_BY_EXT = {
    ".webm": "audio/webm", ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg",
    ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".aac": "audio/aac", ".mp3": "audio/mpeg",
    ".wav": "audio/wav", ".amr": "audio/amr", ".3gp": "audio/3gpp", ".caf": "audio/x-caf",
}
EXT_BY_MIME = {
    "audio/webm": ".webm", "audio/ogg": ".ogg", "audio/mp4": ".m4a", "audio/aac": ".m4a",
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav",
    "audio/wave": ".wav", "audio/amr": ".amr", "audio/3gpp": ".3gp", "audio/x-caf": ".caf",
    "audio/flac": ".flac", "audio/x-flac": ".flac",
}


def _clean_mime(raw: str, filename: str) -> str:
    """بنطلع نوع صوتي مفهوم من اللي المتصفح بعته، وبنعتمد على امتداد الملف لو النوع عام."""
    mime = (raw or "").split(";")[0].strip().lower()
    ext = os.path.splitext(filename or "")[1].lower()
    if mime in ("", "application/octet-stream", "binary/octet-stream", "video/webm"):
        if mime == "video/webm":
            return "audio/webm"
        return MIME_BY_EXT.get(ext, "audio/webm")
    if mime.startswith("video/"):
        # بعض الأندرويد بيبعت ts/الفيديو مع الصوت
        return "audio/" + mime.split("/", 1)[1]
    if not mime.startswith("audio/"):
        return MIME_BY_EXT.get(ext, "audio/webm")
    return mime


def _public_clip(clip: Optional[dict]) -> Optional[dict]:
    if not clip:
        return None
    return {k: v for k, v in clip.items() if k not in ("file", "path")}


def purge_room_clips(room_id: str) -> None:
    folder = _room_dir(room_id)
    if os.path.isdir(folder):
        for name in os.listdir(folder):
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass
        try:
            os.rmdir(folder)
        except OSError:
            pass


# ================= حالة الروم =================
class Room:
    """كل حاجة عن غرفة: اللاعبين، النقط، الدور، الطور، المشهد، الرسايل."""

    def __init__(self, room_id: str, rounds: int):
        self.id = room_id
        self.players: List[str] = []
        self.scores: Dict[str, int] = {}
        self.rounds_total = rounds          # عدد الجولات اللي اتختار (1 لـ 5)
        self.round_no = 1
        self.phase = "waiting"              # waiting | record | countdown | guess | round_end | game_over
        self.ready: Dict[str, bool] = {}
        self.clip: Optional[dict] = None
        self.messages: List[dict] = []
        self.deciding = False               # الجولة دي فاصلة؟
        self.countdown: Optional[dict] = None
        self.last_result: Optional[dict] = None
        self.winner: Optional[str] = None
        self.online: Dict[str, bool] = {}
        self.rematch: Dict[str, bool] = {}
        self.giveup: Optional[dict] = None   # طلب «مش عارف الإجابة» الحالي
        self.giveup_used = 0                 # كام مرة الخصم داس «مش عارف» في الجولة دي
        self.created_at = time.time()
        self.task: Optional[asyncio.Task] = None
        self.cleanup_task: Optional[asyncio.Task] = None
        self.seat_tasks: Dict[str, asyncio.Task] = {}

    # ---------- الدور ----------
    @property
    def judge(self) -> Optional[str]:
        # صاحب الدور هو اللي بيبعت المشهد، والدور بيتبادل كل جولة مهما كانت النتيجة
        if len(self.players) < 2:
            return None
        return self.players[(self.round_no - 1) % 2]

    @property
    def guesser(self) -> Optional[str]:
        j = self.judge
        if j is None:
            return None
        return self.players[1] if j == self.players[0] else self.players[0]

    # ---------- الأدوار ----------
    def add_player(self, name: str) -> None:
        if name in self.players:
            self.online[name] = True
            return
        if len(self.players) >= 2:
            raise ValueError("full")
        self.players.append(name)
        self.scores[name] = 0
        self.online[name] = True
        self.ready[name] = False

    def start_round(self) -> None:
        self.phase = "record"
        self.giveup = None
        self.giveup_used = 0
        self.clip = None
        self.messages = []
        self.ready = {p: False for p in self.players}
        self.countdown = None
        self.last_result = None

    def snapshot(self) -> dict:
        return {
            "type": "state",
            "room": self.id,
            "players": self.players,
            "scores": self.scores,
            "rounds_total": self.rounds_total,
            "round_no": self.round_no,
            "phase": self.phase,
            "judge": self.judge,
            "guesser": self.guesser,
            "ready": self.ready,
            "clip": _public_clip(self.clip),
            "messages": self.messages[-MAX_MESSAGES:],
            "deciding": self.deciding,
            "countdown": self.countdown,
            "last_result": self.last_result,
            "winner": self.winner,
            "online": self.online,
            "rematch": self.rematch,
            "giveup": self.giveup,
            "giveup_used": self.giveup_used,
        }


def reset_to_lobby(room: Room, keep: Optional[List[str]] = None) -> None:
    """بنرجّع الغرفة للانتظار: مباراة جديدة من الأول (نقط صفر، جولة ١، مفيش مشهد)."""
    if room.task and not room.task.done():
        room.task.cancel()
    room.players = list(keep if keep is not None else room.players)
    room.scores = {p: 0 for p in room.players}
    room.ready = {p: False for p in room.players}
    room.online = {p: room.online.get(p, False) for p in room.players}
    room.rematch = {}
    room.giveup = None
    room.giveup_used = 0
    room.round_no = 1
    room.deciding = False
    room.winner = None
    room.phase = "waiting"
    room.clip = None
    room.messages = []
    room.countdown = None
    room.last_result = None
    purge_room_clips(room.id)


def drop_seat(room: Room, name: str) -> bool:
    """بنفك مكان اللاعب اللي مشي خلاص، والغرفة بترجع تنتظر لاعب تاني."""
    if name not in room.players:
        return False
    room.players.remove(name)
    room.scores.pop(name, None)
    room.ready.pop(name, None)
    room.online.pop(name, None)
    room.rematch.pop(name, None)
    reset_to_lobby(room)
    return True


class ConnectionManager:
    def __init__(self):
        self.rooms: Dict[str, Room] = {}
        self.connections: Dict[str, Dict[str, List[WebSocket]]] = {}

    def get_room(self, room_id: str) -> Optional[Room]:
        return self.rooms.get(room_id)

    async def send_state(self, room: Room) -> None:
        await self.broadcast(room.id, {"type": "state", **{k: v for k, v in room.snapshot().items() if k != "type"}})

    async def broadcast(self, room_id: str, payload: dict) -> None:
        text = json.dumps(payload, ensure_ascii=False)
        for ws in list(self.connections.get(room_id, {}).values()):
            for sock in list(ws):
                try:
                    await sock.send_text(text)
                except Exception:
                    pass

    def attach(self, room: Room, name: str, ws: WebSocket) -> None:
        self.connections.setdefault(room.id, {}).setdefault(name, []).append(ws)
        room.online[name] = True

    def detach(self, room: Room, name: str, ws: WebSocket) -> None:
        socks = self.connections.get(room.id, {}).get(name, [])
        if ws in socks:
            socks.remove(ws)
        if not socks:
            room.online[name] = False

    def anyone_left(self, room: Room) -> bool:
        return any(self.connections.get(room.id, {}).get(p) for p in room.players)


manager = ConnectionManager()


# ================= منطق الجولة =================
async def _after(room: Room, delay: float, fn) -> None:
    """مهمة مؤجلة واحدة للروم (بنلغي اللي قبلها لو فيه)."""
    if room.task and not room.task.done():
        room.task.cancel()

    async def runner():
        try:
            await asyncio.sleep(delay)
            await fn()
        except asyncio.CancelledError:
            return

    room.task = asyncio.create_task(runner())


async def start_countdown(room: Room) -> None:
    """الاتنين دوسوا جاهز → عد 3 2 1 → المشهد بيشتغل لوحده مرة واحدة."""
    room.phase = "countdown"
    room.countdown = {
        "nonce": uuid.uuid4().hex[:10],
        "lead_ms": COUNTDOWN_LEAD_MS,
        "seconds": COUNTDOWN_SECONDS,
        "clip_id": (room.clip or {}).get("id"),
    }
    await manager.send_state(room)

    async def to_guess():
        if room.phase != "countdown":
            return
        room.phase = "guess"
        room.countdown = None
        await manager.send_state(room)

    await _after(room, (COUNTDOWN_LEAD_MS / 1000.0) + COUNTDOWN_SECONDS + 0.25, to_guess)


async def end_round(room: Room, winner: str, reason: str) -> None:
    """الجولة خلصت: النقطة بتتحسب، وبعد شوية الجولة اللي بعدها بتبدأ."""
    if room.phase in ("round_end", "game_over"):
        return
    loser = room.guesser if winner == room.judge else room.judge
    room.scores[winner] = room.scores.get(winner, 0) + 1
    room.phase = "round_end"
    room.last_result = {
        "round_no": room.round_no,
        "winner": winner,
        "loser": loser,
        "reason": reason,               # correct | end
        "scores": dict(room.scores),
        "deciding": room.deciding,
    }
    await manager.send_state(room)

    async def next_step():
        if room.phase != "round_end":
            return
        tied = len(set(room.scores.values())) == 1
        if room.round_no >= room.rounds_total and not tied:
            room.phase = "game_over"
            best = max(room.scores.values()) if room.scores else 0
            winners = [p for p, s in room.scores.items() if s == best]
            room.winner = winners[0] if len(winners) == 1 else None
            await manager.send_state(room)
            return
        # جولة جديدة: الدور بيتبادل لوحده لأن الحكم = players[(round_no-1) % 2]
        room.deciding = bool(tied and room.round_no >= room.rounds_total)
        room.round_no += 1
        room.start_round()
        await manager.send_state(room)

    await _after(room, ROUND_PAUSE_SECONDS, next_step)


def push_message(room: Room, msg: dict) -> None:
    msg.setdefault("ts", int(time.time() * 1000))
    room.messages.append(msg)
    if len(room.messages) > MAX_MESSAGES:
        del room.messages[: len(room.messages) - MAX_MESSAGES]


def schedule_seat_drop(room: Room, name: str) -> None:
    """بنسيب مكان اللاعب محفوظ شوية (عشان تحديث الصفحة)، وبعد كده بنفكه لو مرجعش."""
    if name not in room.players:
        return
    old = room.seat_tasks.get(name)
    if old and not old.done():
        old.cancel()

    async def runner():
        try:
            await asyncio.sleep(SEAT_GRACE)
            if manager.connections.get(room.id, {}).get(name):
                return
            if drop_seat(room, name):
                await manager.send_state(room)
        except asyncio.CancelledError:
            return

    room.seat_tasks[name] = asyncio.create_task(runner())


# ================= رفع المقاطع =================
@app.post("/rooms/{room_id}/clips")
async def upload_clip(
    room_id: str,
    file: UploadFile = File(...),
    sender: str = Form("لاعب"),
    duration_ms: int = Form(0),
    kind: str = Form("scene"),
):
    room = manager.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="مفيش غرفة بالكود ده")
    if sender not in room.players:
        raise HTTPException(status_code=403, detail="انت مش في الغرفة دي")

    if kind == "scene":
        if room.phase != "record":
            raise HTTPException(status_code=409, detail="مش وقت تسجيل المشهد")
        if sender != room.judge:
            raise HTTPException(status_code=403, detail="الدور مش دورك")
    elif kind == "guess":
        if room.phase != "guess":
            raise HTTPException(status_code=409, detail="مش وقت التخمين")
        if sender != room.guesser:
            raise HTTPException(status_code=403, detail="الدور مش دورك")
    else:
        raise HTTPException(status_code=400, detail="نوع مقطع غلط")

    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="الملف فاضي")
    if len(data) > MAX_CLIP_BYTES:
        raise HTTPException(status_code=413, detail="الملف كبير أوي (الحد ١٢ ميجا)")

    mime = _clean_mime(file.content_type or "", file.filename or "")
    ext = EXT_BY_MIME.get(mime, ".webm")

    clip_id = uuid.uuid4().hex[:12]
    folder = _room_dir(room_id)
    os.makedirs(folder, exist_ok=True)
    filename = clip_id + ext
    with open(os.path.join(folder, filename), "wb") as fh:
        fh.write(data)

    clip = {
        "id": clip_id,
        "sender": sender,
        "kind": kind,
        "created_at": int(time.time() * 1000),
        "duration_ms": max(0, int(duration_ms or 0)),
        "size": len(data),
        "mime": mime,
        "url": "/rooms/%s/clips/%s" % (quote(room_id, safe=""), clip_id),
        "file": filename,
    }

    if kind == "scene":
        old = room.clip
        room.clip = clip
        # مشهد جديد: الحكم لازم يدوس جاهز تاني، لكن الخصم اللي داس جاهز مستني برضه
        room.ready[sender] = False
        if old and old.get("file") and old["file"] != filename:
            try:
                os.remove(os.path.join(folder, old["file"]))
            except OSError:
                pass
        push_message(room, {"kind": "system", "text": "🎬 المشهد جاهز", "from": sender})
    else:
        push_message(room, {"kind": "voice", "from": sender, "clip": _public_clip(clip)})

    await manager.send_state(room)
    return JSONResponse(_public_clip(clip), status_code=201)


@app.get("/rooms/{room_id}/clips/{clip_id}")
def get_clip(room_id: str, clip_id: str):
    room = manager.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="مفيش غرفة بالكود ده")
    candidates = []
    if room.clip:
        candidates.append(room.clip)
    for m in room.messages:
        if m.get("kind") == "voice" and m.get("clip"):
            candidates.append(m["clip"])
    for clip in candidates:
        if clip.get("id") == clip_id:
            path = os.path.join(_room_dir(room_id), clip["file"])
            if os.path.exists(path):
                # المقطع نفسه: بنسمح بالكاش عشان إعادة التشغيل تبقى فورية
                return FileResponse(path, media_type=clip.get("mime") or "audio/webm",
                                    headers={"Cache-Control": "private, max-age=3600"})
            break
    raise HTTPException(status_code=404, detail="المقطع مش موجود")


# ================= الويب سوكيت =================
@app.websocket("/ws/{room_id}/{player_name}")
async def websocket_endpoint(websocket: WebSocket, room_id: str, player_name: str,
                             action: str = "join", rounds: int = 3):
    await websocket.accept()
    room_id = (room_id or "").strip()[:24]
    player_name = (player_name or "").strip()[:20]

    if not room_id or not player_name:
        await websocket.send_text(json.dumps({"type": "error", "message": "اسم الغرفة أو اللاعب فاضي"}))
        await websocket.close()
        return

    if action == "create":
        rounds = max(MIN_ROUNDS, min(MAX_ROUNDS, int(rounds or 3)))
        room = manager.get_room(room_id)
        if room and any(manager.connections.get(room_id, {}).get(p) for p in room.players):
            await websocket.send_text(json.dumps(
                {"type": "error", "message": "فيه غرفة مفتوحة بالاسم ده، اختار اسم تاني أو انضم بيها"}))
            await websocket.close()
            return
        if room is None:
            room = Room(room_id, rounds)
            manager.rooms[room_id] = room
    else:
        room = manager.get_room(room_id)
        if room is None:
            await websocket.send_text(json.dumps({"type": "error", "message": "الكود غلط! مفيش غرفة بالاسم ده."}))
            await websocket.close()
            return

    try:
        room.add_player(player_name)
    except ValueError:
        await websocket.send_text(json.dumps(
            {"type": "error", "message": "الغرفة فيها اتنين خلاص. اللعبة دي لاتنين بس."}))
        await websocket.close()
        return

    if room.cleanup_task and not room.cleanup_task.done():
        room.cleanup_task.cancel()
        room.cleanup_task = None
    seat_task = room.seat_tasks.get(player_name)
    if seat_task and not seat_task.done():
        seat_task.cancel()
        room.seat_tasks.pop(player_name, None)

    manager.attach(room, player_name, websocket)

    if room.phase == "waiting" and len(room.players) == 2:
        room.start_round()
    await manager.send_state(room)

    net_left = [False]   # اللاعب قفل بنفسه؟ (ساعتها بنفك مكانه فورًا مش بعد مهلة)
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except Exception:
                continue
            sender = player_name
            mtype = data.get("type")

            if mtype == "ready":
                if room.phase != "record":
                    continue
                if sender == room.judge and not room.clip:
                    await websocket.send_text(json.dumps(
                        {"type": "notice", "message": "لازم تسجل المشهد الأول قبل ما تدوس جاهز"}))
                    continue
                room.ready[sender] = True
                if len(room.players) == 2 and all(room.ready.get(p) for p in room.players):
                    await start_countdown(room)
                else:
                    await manager.send_state(room)

            elif mtype == "unready":
                if room.phase == "record":
                    room.ready[sender] = False
                    await manager.send_state(room)

            elif mtype == "rematch":
                # مباراة جديدة بنفس الغرفة: لازم الاتنين يدوسوا «نلعب تاني»
                if room.phase != "game_over":
                    continue
                room.rematch[sender] = True
                if len(room.players) == 2 and all(room.rematch.get(p) for p in room.players):
                    reset_to_lobby(room)
                    room.start_round()
                await manager.send_state(room)

            elif mtype == "leave":
                # اللاعب قفل بنفسه: بنفك مكانه على طول عشان حد تاني يدخل الغرفة
                net_left[0] = True
                if drop_seat(room, sender):
                    await manager.send_state(room)
                try:
                    await websocket.close()
                except Exception:
                    pass
                return

            elif mtype == "giveup":
                # الخصم مش عارف الإجابة: بنقفل الكتابة عليه والحكم بيقرر
                if room.phase != "guess" or sender != room.guesser:
                    continue
                if room.giveup or room.giveup_used >= 2:
                    continue
                room.giveup_used += 1
                room.giveup = {"count": room.giveup_used, "by": sender}
                push_message(room, {"kind": "giveup", "from": sender})
                await manager.send_state(room)

            elif mtype == "guess":
                if room.phase != "guess" or sender != room.guesser:
                    continue
                if room.giveup:
                    continue
                text = (data.get("text") or "").strip()[:160]
                if not text:
                    continue
                push_message(room, {"kind": "guess", "from": sender, "text": text})
                await manager.send_state(room)

            elif mtype == "verdict":
                if room.phase != "guess" or sender != room.judge:
                    continue
                verdict = data.get("verdict")
                if room.giveup:
                    # وقت «مش عارف» مفيش غير فرصة تانية (مرة واحدة) أو إنهاء
                    if verdict == "chance" and room.giveup.get("count", 0) < 2:
                        room.giveup = None
                        push_message(room, {"kind": "verdict", "from": sender,
                                            "verdict": "chance", "text": "فرصة تانية"})
                        await manager.send_state(room)
                    elif verdict == "end":
                        push_message(room, {"kind": "verdict", "from": sender, "verdict": "end",
                                            "text": "إنهاء الجولة"})
                        await end_round(room, winner=room.judge, reason="end")
                    continue
                if verdict in ("no", "close"):
                    push_message(room, {"kind": "verdict", "from": sender, "verdict": verdict,
                                        "text": "لا" if verdict == "no" else "قربت"})
                    await manager.send_state(room)
                elif verdict == "correct":
                    push_message(room, {"kind": "verdict", "from": sender, "verdict": "correct", "text": "إجابة صحيحة"})
                    await end_round(room, winner=room.guesser, reason="correct")
                elif verdict == "end":
                    push_message(room, {"kind": "verdict", "from": sender, "verdict": "end", "text": "إنهاء الجولة"})
                    await end_round(room, winner=room.judge, reason="end")

            elif mtype == "ping":
                try:
                    await websocket.send_text(json.dumps({"type": "pong"}))
                except Exception:
                    pass

    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        manager.detach(room, player_name, websocket)
        if room.id in manager.rooms:
            # لو اللاعب عنده اتصال تاني مفتوح (تاب تاني) مش بنلمس مكانه
            still_here = bool(manager.connections.get(room.id, {}).get(player_name))
            if not still_here:
                if net_left[0]:
                    drop_seat(room, player_name)
                else:
                    schedule_seat_drop(room, player_name)
            await manager.broadcast(room.id, {"type": "state", **{k: v for k, v in room.snapshot().items() if k != "type"}})
            if not manager.anyone_left(room):
                async def cleanup():
                    try:
                        await asyncio.sleep(EMPTY_ROOM_TTL)
                        if not manager.anyone_left(room):
                            manager.rooms.pop(room.id, None)
                            manager.connections.pop(room.id, None)
                            purge_room_clips(room.id)
                    except asyncio.CancelledError:
                        return

                room.cleanup_task = asyncio.create_task(cleanup())
