import asyncio
import hashlib
import hmac
import json
import os
import re
import socket
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from calendar_sync import CalendarSyncService
from config_store import ALARM_SONGS, ASR_PRESETS, PROVIDER_PRESETS, TTS_VOICES, ConfigStore
from phonebook import (
    format_phone_display,
    parse_batch_contacts_text,
    search_contacts,
    try_handle_phone_voice_query,
)
from voice_pipeline import (
    OpusStreamVad,
    call_user_llm,
    copy_to_mac_clipboard,
    decode_opus_frames_to_wav,
    synthesize_tts_mp3_bytes,
    synthesize_tts_opus_frames,
    transcribe_wav,
    try_handle_schedule_query_or_delete,
    try_handle_voice_switch_command,
    try_handle_weather_query,
    try_parse_voice_meeting_command,
    web_search_context,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
CST = timezone(timedelta(hours=8))
AUTH_COOKIE = "echoear_auth"


def _admin_password() -> str:
    return (os.environ.get("ADMIN_PASSWORD") or "").strip()


def _device_token() -> str:
    return (os.environ.get("DEVICE_TOKEN") or "").strip()


def _make_session_token(password: str) -> str:
    return hmac.new(password.encode("utf-8"), b"echoear-work-hub-v1", hashlib.sha256).hexdigest()


def _is_admin_authed(request: Request) -> bool:
    pw = _admin_password()
    if not pw:
        return True
    cookie_val = request.cookies.get(AUTH_COOKIE) or ""
    expected = _make_session_token(pw)
    return bool(cookie_val) and hmac.compare_digest(cookie_val, expected)


def _extract_request_device_token(headers: Any, query_params: Any) -> str:
    tok = (query_params.get("token") or "").strip()
    if tok:
        return tok
    tok = (headers.get("x-device-token") or "").strip()
    if tok:
        return tok
    auth = (headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _is_device_authed(headers: Any, query_params: Any) -> bool:
    expected = _device_token()
    if not expected:
        return True
    provided = _extract_request_device_token(headers, query_params)
    return bool(provided) and hmac.compare_digest(provided, expected)


def _request_scheme(request: Request) -> str:
    xf = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if xf in ("http", "https"):
        return xf
    return request.url.scheme or "http"


def _request_host(request: Request) -> str:
    xh = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    if xh:
        return xh
    return request.headers.get("host") or f"{get_lan_ip()}:{os.environ.get('PORT', '8765')}"


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


class HubState:
    def __init__(self):
        self.config_store = ConfigStore()
        self.seq: int = 1
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.update_event: Optional[asyncio.Event] = None

        self.last_phone_lookup: Optional[Dict[str, Any]] = None
        self.last_alarm_test: Optional[Dict[str, Any]] = None
        self.lookup_history: List[Dict[str, Any]] = []
        self.chat_history: List[Dict[str, str]] = []
        self.device_last_seen: float = 0.0
        self.device_ip: str = ""
        self.device_mac: str = ""

        self.calendar_sync = CalendarSyncService(self.config_store, self._on_calendar_change_sync)

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.update_event = asyncio.Event()

    def notify_change(self) -> None:
        self.seq += 1
        if self.loop and self.update_event:
            self.loop.call_soon_threadsafe(self._pulse_event)

    def _pulse_event(self) -> None:
        if self.update_event:
            self.update_event.set()
            self.update_event = asyncio.Event()

    def _on_calendar_change_sync(self) -> None:
        self.notify_change()

    def push_phone_lookup(self, result: Dict[str, Any]) -> Dict[str, Any]:
        card = {
            "id": f"ph-{uuid.uuid4().hex[:6]}",
            "found": bool(result.get("found", False)),
            "mode": str(result.get("mode", "forward")),
            "query": str(result.get("query", ""))[:32],
            "name": str(result.get("name", "未找到联系人"))[:24],
            "phone": str(result.get("phone", ""))[:28],
            "phone_fmt": str(result.get("phone_fmt") or format_phone_display(result.get("phone", "")))[:28],
            "note": str(result.get("note", ""))[:42],
            "time_str": datetime.now(CST).strftime("%H:%M"),
            "timestamp": int(time.time()),
        }
        self.last_phone_lookup = card
        self.lookup_history.insert(0, dict(card))
        self.lookup_history = self.lookup_history[:20]
        self.notify_change()
        return card

    def clear_phone_lookup(self) -> None:
        self.last_phone_lookup = None
        self.last_alarm_test = None
        self.notify_change()

    def trigger_alarm_test(self, song: str = "alarm_canon.ogg") -> Dict[str, Any]:
        ev = {
            "id": f"at-{uuid.uuid4().hex[:6]}",
            "song": song or "alarm_canon.ogg",
            "time_str": datetime.now(CST).strftime("%H:%M"),
            "timestamp": int(time.time()),
        }
        self.last_alarm_test = ev
        self.notify_change()
        return ev

    def build_device_snapshot(self) -> Dict[str, Any]:
        cfg = self.config_store.get()
        meetings = self.calendar_sync.get_merged_meetings()
        next_meeting = meetings[0] if meetings else None
        raw_contacts = self.config_store.get_contacts()
        device_contacts = [
            {
                "id": str(c.get("id", "")),
                "name": str(c.get("name", ""))[:24],
                "phone": str(c.get("phone", ""))[:28],
                "phone_fmt": format_phone_display(c.get("phone", ""))[:28],
                "note": str(c.get("note", ""))[:42],
            }
            for c in raw_contacts[:16]
        ]
        return {
            "seq": self.seq,
            "server_epoch": int(time.time()),
            "tz_offset_min": 480,
            "contact_count": len(raw_contacts),
            "contacts": device_contacts,
            "phone_lookup": self.last_phone_lookup,
            "alarm_test": self.last_alarm_test,
            "lead_alert_min": int(cfg.get("calendar", {}).get("lead_alert_minutes", 5)),
            "next_meeting": next_meeting,
            "meetings": meetings[:8],
            "llm_ready": bool((cfg.get("llm", {}).get("api_key") or "").strip()),
            "llm_model": cfg.get("llm", {}).get("model", ""),
        }

    def build_llm_context_summary(self) -> str:
        snap = self.build_device_snapshot()
        now_dt = datetime.now(CST)
        wk = "一二三四五六日"[now_dt.weekday()]
        lines = [
            f"当前北京时间：{now_dt.strftime('%Y年%m月%d日')} 星期{wk} {now_dt.strftime('%H:%M')}",
            "默认所在城市：河北省秦皇岛市",
            f"工作电话本已录入：{snap['contact_count']} 位联系人",
        ]
        if snap["meetings"]:
            ms = "；".join(f"{m['start_str']} {m['title']}" for m in snap["meetings"][:3])
            lines.append(f"后续日程：{ms}")
        else:
            lines.append("后续日程：今日暂无")
        return "\n".join(lines)


state = HubState()
app = FastAPI(title="EchoEar Work Companion Hub")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.middleware("http")
async def admin_auth_middleware(request: Request, call_next):
    path = request.url.path
    # Protect all management APIs when ADMIN_PASSWORD is set; keep device, healthz, and auth open
    is_admin_api = (
        path.startswith("/api/")
        and not path.startswith("/api/auth/")
        and not path.startswith("/api/device/")
    )
    if is_admin_api and not _is_admin_authed(request):
        return JSONResponse({"ok": False, "error": "请先输入管理密码登录"}, status_code=401)
    return await call_next(request)


@app.on_event("startup")
async def _startup():
    state.bind_loop(asyncio.get_running_loop())
    state.calendar_sync.start()


@app.on_event("shutdown")
async def _shutdown():
    state.calendar_sync.stop()


@app.get("/healthz")
async def healthz():
    return JSONResponse({"ok": True})


@app.get("/")
async def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


# =============================================================================
# 0. Admin Password Auth (Active when ADMIN_PASSWORD env var is set on cloud)
# =============================================================================

@app.get("/api/auth/me")
async def auth_me(request: Request):
    return JSONResponse(
        {
            "auth_required": bool(_admin_password()),
            "authenticated": _is_admin_authed(request),
        }
    )


@app.post("/api/auth/login")
async def auth_login(request: Request):
    pw = _admin_password()
    if not pw:
        return JSONResponse({"ok": True})
    body = await request.json()
    entered = str(body.get("password") or "").strip()
    if not hmac.compare_digest(entered, pw):
        return JSONResponse({"ok": False, "error": "密码不正确"}, status_code=401)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        key=AUTH_COOKIE,
        value=_make_session_token(pw),
        httponly=True,
        samesite="lax",
        secure=(_request_scheme(request) == "https"),
        max_age=30 * 86400,
    )
    return resp


@app.post("/api/auth/logout")
async def auth_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(AUTH_COOKIE)
    return resp


# =============================================================================
# 1. Xiaozhi Native OTA Endpoint (Auto HTTP/HTTPS -> WS/WSS + Device Token)
# =============================================================================

@app.post("/xiaozhi/ota/")
@app.get("/xiaozhi/ota/")
async def xiaozhi_ota(request: Request):
    if not _is_device_authed(request.headers, request.query_params):
        return JSONResponse({"error": "unauthorized device"}, status_code=401)

    host_hdr = _request_host(request)
    scheme = _request_scheme(request)
    ws_scheme = "wss" if scheme == "https" else "ws"
    mac_hdr = request.headers.get("device-id") or ""
    if mac_hdr:
        state.device_mac = mac_hdr
    fwd_for = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if fwd_for:
        state.device_ip = fwd_for
    elif request.client:
        state.device_ip = request.client.host
    state.device_last_seen = time.time()

    dev_tok = _device_token() or "echoear-work-local"
    ws_url = f"{ws_scheme}://{host_hdr}/ws/voice"
    if _device_token():
        ws_url = f"{ws_url}?token={dev_tok}"

    now_ms = int(time.time() * 1000)
    return JSONResponse(
        {
            "server_time": {"timestamp": now_ms, "timezone_offset": 480},
            "websocket": {
                "url": ws_url,
                "token": dev_tok,
                "version": 1,
            },
            "firmware": {"version": "1.2.0-echoear-cloud", "url": ""},
        }
    )


# =============================================================================
# 2. EchoEar Always-On Companion Push API (Long-Poll + Clear Lookup)
# =============================================================================

@app.get("/api/device/poll")
async def device_poll(request: Request, since: int = 0, timeout: float = 15.0):
    if not _is_device_authed(request.headers, request.query_params):
        return JSONResponse({"error": "unauthorized device"}, status_code=401)

    fwd_for = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if fwd_for:
        state.device_ip = fwd_for
    elif request.client:
        state.device_ip = request.client.host
    state.device_last_seen = time.time()

    timeout = max(1.0, min(float(timeout), 25.0))
    if since == state.seq and state.update_event is not None:
        ev = state.update_event
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
    state.device_last_seen = time.time()
    return JSONResponse(state.build_device_snapshot())


@app.post("/api/device/ack")
async def device_ack(request: Request):
    if not _is_device_authed(request.headers, request.query_params):
        return JSONResponse({"error": "unauthorized device"}, status_code=401)
    state.clear_phone_lookup()
    return JSONResponse({"ok": True, "seq": state.seq})


# =============================================================================
# 3. Xiaozhi Native Voice WebSocket (/ws/voice) — Phonebook + Calendar + LLM
# =============================================================================

def _is_meaningful_utterance(text: str) -> bool:
    """Rejects empty/punctuation/1-char noise and SenseVoice non-Chinese noise hallucinations."""
    t = str(text or "").strip()
    if not t:
        return False
    # Reject Japanese kana hallucinations from room noise when there are no CJK ideographs
    has_kana = bool(re.search(r"[\u3040-\u30ff]", t))
    has_cjk = bool(re.search(r"[\u4e00-\u9fff]", t))
    if has_kana and not has_cjk:
        return False
    core = re.sub(r"[\s.,!?;:，。！？；：、·~`'\"()（）\[\]【】\-—_]+", "", t)
    if len(core) < 2:
        return False
    if core in ("嗯嗯", "啊啊", "哦哦", "呃呃", "哈哈", "呵呵", "喂喂"):
        return False
    return True


@app.websocket("/ws/voice")
async def voice_ws(ws: WebSocket):
    if not _is_device_authed(ws.headers, ws.query_params):
        await ws.close(code=4401)
        return

    await ws.accept()
    session_id = uuid.uuid4().hex[:8]
    sample_rate = 16000
    frame_duration = 60
    vad = OpusStreamVad(sample_rate, frame_duration)
    listening = False
    speaking = False
    closing = False
    close_event = asyncio.Event()
    listen_mode = "auto"
    ignore_until = 0.0
    processing_task: Optional[asyncio.Task] = None
    silence_watchdog_task: Optional[asyncio.Task] = None

    def cancel_silence_watchdog():
        nonlocal silence_watchdog_task
        if silence_watchdog_task and not silence_watchdog_task.done():
            silence_watchdog_task.cancel()
        silence_watchdog_task = None

    async def _close_quietly():
        nonlocal closing, listening, speaking
        if closing:
            return
        closing = True
        listening = False
        speaking = False
        cancel_silence_watchdog()
        close_event.set()

    def arm_silence_watchdog(timeout_sec: float = 10.0):
        nonlocal silence_watchdog_task
        cancel_silence_watchdog()

        async def _watch():
            try:
                await asyncio.sleep(timeout_sec)
                if not closing and listening and not speaking and not vad.in_speech:
                    await _close_quietly()
            except asyncio.CancelledError:
                pass

        silence_watchdog_task = asyncio.create_task(_watch())

    async def push_schedule_sync():
        try:
            meetings = state.calendar_sync.get_merged_meetings()[:8]
            await ws.send_text(
                json.dumps(
                    {
                        "type": "schedule_sync",
                        "meetings": meetings,
                        "server_epoch": int(time.time()),
                        "tz_offset_min": 480,
                        "session_id": session_id,
                    },
                    ensure_ascii=False,
                )
            )
        except Exception:
            pass

    async def send_tts_response(
        reply_text: str,
        clipboard_override: Optional[str] = None,
        close_after: bool = False,
    ):
        nonlocal speaking, ignore_until, listening
        cancel_silence_watchdog()
        speaking = True
        listening = False
        try:
            cfg = state.config_store.get()
            clip_txt = clipboard_override if clipboard_override is not None else reply_text
            if cfg.get("llm", {}).get("copy_reply_to_clipboard", True) and clip_txt:
                copy_to_mac_clipboard(clip_txt)

            await ws.send_text(json.dumps({"type": "tts", "state": "start", "session_id": session_id}))
            await ws.send_text(
                json.dumps(
                    {
                        "type": "tts",
                        "state": "sentence_start",
                        "text": reply_text,
                        "session_id": session_id,
                    },
                    ensure_ascii=False,
                )
            )
            frames = await asyncio.to_thread(synthesize_tts_opus_frames, reply_text, cfg.get("tts", {}))
            # Pre-buffer burst first 10 frames (~600ms) then pace near 60ms real-time so buffer stays lean
            # and never gets truncated when tts stop / close fires!
            for idx, frame in enumerate(frames):
                await ws.send_bytes(frame)
                if idx < 10:
                    await asyncio.sleep(0.008)
                else:
                    await asyncio.sleep(0.056)
            # Wait for the ~600ms pre-buffer on ESP32 to finish playing cleanly before tts stop / close
            drain_wait = 0.90 if len(frames) >= 10 else max(0.35, len(frames) * 0.065)
            await asyncio.sleep(drain_wait)
            await ws.send_text(json.dumps({"type": "tts", "state": "stop", "session_id": session_id}))
            if close_after:
                # Strict wake-only rule: immediately exit voice_ws so Uvicorn closes TCP cleanly -> ESP32 enters Idle in <300ms!
                await asyncio.sleep(0.15)
                await _close_quietly()
        finally:
            vad.reset()
            speaking = False
            ignore_until = time.monotonic() + 0.45
            if not close_after and not closing and listen_mode != "manual":
                listening = True
                arm_silence_watchdog(10.0)

    async def handle_user_utterance(
        wav_bytes: Optional[bytes] = None, text_override: Optional[str] = None
    ):
        nonlocal speaking, ignore_until, listening
        cancel_silence_watchdog()
        speaking = True
        listening = False
        try:
            cfg = state.config_store.get()
            user_text = (text_override or "").strip()

            if not user_text:
                if not wav_bytes or len(wav_bytes) < 3200:
                    await _close_quietly()
                    return
                user_text, asr_err = await transcribe_wav(wav_bytes, cfg)
                if not user_text:
                    if asr_err:
                        await send_tts_response(asr_err, close_after=True)
                    else:
                        # Never interrupt with unprompted "没听清" on room noise; return quietly to Idle
                        await _close_quietly()
                    return
                if not _is_meaningful_utterance(user_text):
                    await _close_quietly()
                    return

            await ws.send_text(
                json.dumps({"type": "stt", "text": user_text, "session_id": session_id}, ensure_ascii=False)
            )

            clip_override: Optional[str] = None

            # Priority 0: Voice-on-the-fly TTS Voice Switching ('换个声音' / '换男声' / '换云健' / '换东北话')
            cur_voice = cfg.get("tts", {}).get("edge_voice") or "zh-CN-YunxiNeural"
            vs_res = try_handle_voice_switch_command(user_text, cur_voice, TTS_VOICES)
            if vs_res is not None:
                new_voice_id, reply = vs_res
                state.config_store.update({"tts": {"engine": "edge_tts", "edge_voice": new_voice_id}})
                state.notify_change()
            else:
                # Priority 1: Bidirectional Phonebook Lookup (voice readback + instant screen digits!)
                phone_res = try_handle_phone_voice_query(user_text, state.config_store.get_contacts())
                if phone_res is not None:
                    state.push_phone_lookup(phone_res)
                    if phone_res.get("found") and phone_res.get("phone"):
                        await ws.send_text(
                            json.dumps(
                                {
                                    "type": "phone_display",
                                    "phone": phone_res.get("phone_fmt") or phone_res.get("phone"),
                                    "session_id": session_id,
                                },
                                ensure_ascii=False,
                            )
                        )
                    reply = phone_res["reply"]
                    clip_override = phone_res.get("clipboard_text") or ""
                else:
                    # Priority 2: Schedule Query or Deletion ('今天有什么日程' / '取消周例会')
                    sched_msg = try_handle_schedule_query_or_delete(
                        user_text, state.config_store, state.calendar_sync
                    )
                    if sched_msg is not None:
                        state.notify_change()
                        await push_schedule_sync()
                        reply = sched_msg
                    else:
                        # Priority 3: Rich Voice Schedule / Musical Alarm Add
                        parsed_m = try_parse_voice_meeting_command(user_text)
                        if parsed_m:
                            item = state.config_store.add_manual_meeting(
                                parsed_m["title"],
                                parsed_m["start_epoch"],
                                parsed_m["duration_min"],
                                alarm_song=parsed_m["alarm_song"],
                                remind_before_min=parsed_m["remind_before_min"],
                            )
                            state.notify_change()
                            await push_schedule_sync()
                            st_dt = datetime.fromtimestamp(item["start_epoch"], tz=CST)
                            now_dt = datetime.now(CST)
                            dd = st_dt.date().toordinal() - now_dt.date().toordinal()
                            day_s = "今天" if dd == 0 else ("明天" if dd == 1 else ("后天" if dd == 2 else st_dt.strftime("%m月%d日")))
                            lead_s = f"，提前{item['remind_before_min']}分钟" if item.get("remind_before_min") else "，准点"
                            reply = f"好的，已设好{day_s} {st_dt.strftime('%H:%M')} 的「{item['title']}」{lead_s}播放{parsed_m['song_label']}提醒你。"
                        else:
                            # Priority 3.5: Real-Time Weather Lookup (default 秦皇岛, supports any city)
                            weather_reply = await try_handle_weather_query(user_text)
                            if weather_reply is not None:
                                reply = weather_reply
                            else:
                                # Priority 4: User's own LLM API Key + Automatic Real-Time Web Search
                                ctx = state.build_llm_context_summary()
                                search_block = await web_search_context(user_text, cfg)
                                if search_block:
                                    ctx = (
                                        f"{ctx}\n\n[实时联网搜索结果（请优先依据以下最新信息直接用1-3句自然口语回答，严禁说无法联网，不要读出网址）]\n"
                                        f"{search_block}"
                                    )
                                reply, _ = await call_user_llm(user_text, state.chat_history, cfg, context_summary=ctx)

            state.chat_history.append({"role": "user", "content": user_text})
            state.chat_history.append({"role": "assistant", "content": reply})
            state.chat_history = state.chat_history[-20:]
            await send_tts_response(reply, clipboard_override=clip_override, close_after=True)
        except asyncio.CancelledError:
            speaking = False
            raise
        except Exception as e:
            print(f"[voice_ws] handle_user_utterance error: {e}", flush=True)
            await _close_quietly()

    try:
        while not close_event.is_set():
            recv_task = asyncio.create_task(ws.receive())
            close_task = asyncio.create_task(close_event.wait())
            done, pending = await asyncio.wait(
                {recv_task, close_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for p in pending:
                p.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if close_task in done or close_event.is_set():
                break
            msg = recv_task.result()
            if msg["type"] == "websocket.disconnect":
                break
            if closing:
                break
            if msg.get("bytes") is not None:
                if listening and not speaking and time.monotonic() >= ignore_until:
                    vad.push(msg["bytes"])
                    # Auto/realtime end-of-speech trigger (~0.72s silence after talking!)
                    if listen_mode != "manual" and vad.should_commit():
                        wav_bytes = vad.pop_wav_and_reset()
                        listening = False
                        speaking = True
                        processing_task = asyncio.create_task(
                            handle_user_utterance(wav_bytes=wav_bytes)
                        )
                    elif not vad.in_speech and vad.total_frames >= 120:
                        # Avoid unbounded RAM if silent for a long stretch; keep noise floor fresh
                        nf = vad.noise_floor
                        vad.reset()
                        vad.noise_floor = nf
                continue

            text_data = msg.get("text")
            if not text_data:
                continue
            try:
                payload = json.loads(text_data)
            except Exception:
                continue

            mtype = payload.get("type")
            if mtype == "hello":
                ap = payload.get("audio_params", {})
                sample_rate = int(ap.get("sample_rate", 16000))
                frame_duration = int(ap.get("frame_duration", 60))
                vad.close()
                vad = OpusStreamVad(sample_rate, frame_duration)
                await ws.send_text(
                    json.dumps(
                        {
                            "type": "hello",
                            "transport": "websocket",
                            "session_id": session_id,
                            "audio_params": {
                                "format": "opus",
                                "sample_rate": 16000,
                                "channels": 1,
                                "frame_duration": 60,
                            },
                        }
                    )
                )
            elif mtype == "listen":
                st = payload.get("state")
                if st == "start":
                    listen_mode = str(payload.get("mode") or "auto")
                    if not speaking:
                        vad.reset()
                        listening = True
                        arm_silence_watchdog(10.0)
                elif st == "stop":
                    listening = False
                    cancel_silence_watchdog()
                    wav_bytes = vad.pop_wav_and_reset()
                    if processing_task and not processing_task.done():
                        processing_task.cancel()
                    if wav_bytes:
                        speaking = True
                        processing_task = asyncio.create_task(
                            handle_user_utterance(wav_bytes=wav_bytes)
                        )
                elif st == "detect":
                    wake_txt = str(payload.get("text") or "").strip()
                    vad.reset()
                    listening = False
                    cancel_silence_watchdog()
                    if processing_task and not processing_task.done():
                        processing_task.cancel()
                    if wake_txt and len(wake_txt) > 6:
                        processing_task = asyncio.create_task(
                            handle_user_utterance(text_override=wake_txt)
                        )
                    else:
                        processing_task = asyncio.create_task(
                            send_tts_response("在呢，请讲。", close_after=False)
                        )
            elif mtype == "abort":
                listening = False
                speaking = False
                vad.reset()
                cancel_silence_watchdog()
                if processing_task and not processing_task.done():
                    processing_task.cancel()
    except WebSocketDisconnect:
        pass
    finally:
        cancel_silence_watchdog()
        vad.close()
        if processing_task and not processing_task.done():
            processing_task.cancel()
        try:
            await ws.close(code=1000)
        except Exception:
            pass


# =============================================================================
# 4. Web Management Dashboard APIs (Protected by ADMIN_PASSWORD on cloud)
# =============================================================================

@app.get("/api/status")
async def api_status(request: Request):
    cfg = state.config_store.get()
    online = (time.time() - state.device_last_seen) < 35.0 if state.device_last_seen else False
    scheme = _request_scheme(request)
    host_hdr = _request_host(request)
    ota_base = f"{scheme}://{host_hdr}/xiaozhi/ota/"
    if _device_token():
        ota_base += f"?token={_device_token()}"
    return JSONResponse(
        {
            "lan_ip": get_lan_ip(),
            "port": int(os.environ.get("PORT") or cfg.get("port", 8765)),
            "is_cloud": sys.platform != "darwin",
            "auth_enabled": bool(_admin_password()),
            "device_token_enabled": bool(_device_token()),
            "gist_sync": state.config_store.gist_status(),
            "ota_url": ota_base,
            "device": {
                "online": online,
                "ip": state.device_ip,
                "mac": state.device_mac,
                "last_seen_sec_ago": int(time.time() - state.device_last_seen) if state.device_last_seen else None,
            },
            "calendar_sync": state.calendar_sync.status(),
            "snapshot": state.build_device_snapshot(),
            "all_contacts": state.config_store.get_contacts(),
            "lookup_history": state.lookup_history[:10],
            "chat_history": state.chat_history[-10:],
            "presets": PROVIDER_PRESETS,
            "asr_presets": ASR_PRESETS,
            "tts_voices": TTS_VOICES,
            "alarm_songs": ALARM_SONGS,
        }
    )


@app.get("/api/config")
async def api_get_config():
    return JSONResponse(
        {
            "config": state.config_store.get(),
            "presets": PROVIDER_PRESETS,
            "asr_presets": ASR_PRESETS,
            "tts_voices": TTS_VOICES,
            "alarm_songs": ALARM_SONGS,
        }
    )


@app.post("/api/config")
async def api_update_config(request: Request):
    patch = await request.json()
    updated = state.config_store.update(patch)
    state.notify_change()
    return JSONResponse({"ok": True, "config": updated})


@app.get("/api/backup/export")
async def api_backup_export():
    data = json.dumps(state.config_store.get(), ensure_ascii=False, indent=2).encode("utf-8")
    return Response(
        content=data,
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="echoear_config_backup.json"'},
    )


@app.post("/api/backup/import")
async def api_backup_import(request: Request):
    raw = await request.json()
    if not isinstance(raw, dict):
        return JSONResponse({"ok": False, "error": "无效的 config.json 格式"}, status_code=400)
    updated = state.config_store.replace_full_config(raw)
    state.notify_change()
    return JSONResponse(
        {
            "ok": True,
            "contacts": len(updated.get("phonebook", {}).get("contacts", [])),
            "gist_sync": state.config_store.gist_status(),
        }
    )


@app.post("/api/contacts")
async def api_add_contact(request: Request):
    body = await request.json()
    name = str(body.get("name") or "").strip()
    phone = str(body.get("phone") or "").strip()
    note = str(body.get("note") or "").strip()
    cid = str(body.get("id") or "").strip()
    if not name or not phone:
        return JSONResponse({"ok": False, "error": "姓名和电话号码不能为空"}, status_code=400)
    item = state.config_store.upsert_contact(name, phone, note, cid)
    state.notify_change()
    return JSONResponse({"ok": True, "contact": item})


@app.post("/api/contacts/batch")
async def api_batch_contacts(request: Request):
    body = await request.json()
    raw = str(body.get("text") or "")
    parsed = parse_batch_contacts_text(raw)
    imported = state.config_store.merge_contacts(parsed, drop_demo=True)
    state.notify_change()
    return JSONResponse({"ok": True, "imported": imported})


@app.delete("/api/contacts/{contact_id}")
async def api_del_contact(contact_id: str):
    ok = state.config_store.delete_contact(contact_id)
    state.notify_change()
    return JSONResponse({"ok": ok})


@app.post("/api/contacts/lookup")
async def api_lookup_contact(request: Request):
    body = await request.json()
    contact_id = str(body.get("id") or "").strip()
    query = str(body.get("query") or "").strip()
    push_to_device = bool(body.get("push", False))
    contacts = state.config_store.get_contacts()

    if contact_id:
        mode = "forward"
        matches = [c for c in contacts if c.get("id") == contact_id]
    else:
        mode, matches = search_contacts(contacts, query)

    enriched = [
        {**m, "phone_fmt": format_phone_display(m.get("phone", ""))} for m in matches[:20]
    ]
    pushed_card = None
    if push_to_device:
        if matches:
            top = matches[0]
            pushed_card = state.push_phone_lookup(
                {
                    "found": True,
                    "mode": mode,
                    "query": query or top.get("name", ""),
                    "name": top.get("name", ""),
                    "phone": top.get("phone", ""),
                    "phone_fmt": format_phone_display(top.get("phone", "")),
                    "note": top.get("note", ""),
                }
            )
        else:
            pushed_card = state.push_phone_lookup(
                {
                    "found": False,
                    "mode": mode,
                    "query": query,
                    "name": "未找到联系人",
                    "phone": query if mode == "reverse" else "",
                    "phone_fmt": format_phone_display(query) if mode == "reverse" else "未录入电话本",
                    "note": query[:28],
                }
            )
    return JSONResponse({"ok": True, "mode": mode, "matches": enriched, "pushed": pushed_card})


@app.post("/api/llm/test")
async def api_llm_test(request: Request):
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    prompt = str(body.get("prompt") or "请用一句话自我介绍，说明连接正常。")
    cfg = state.config_store.get()
    reply, err = await call_user_llm(prompt, [], cfg, context_summary=state.build_llm_context_summary())
    return JSONResponse({"ok": err is None, "reply": reply, "error": err})


@app.get("/api/debug/weather")
async def api_debug_weather(q: str = "今天天气如何"):
    ans = await try_handle_weather_query(q)
    return JSONResponse({"ok": bool(ans), "query": q, "reply": ans})


@app.post("/api/tts/preview")
async def api_tts_preview(request: Request):
    body = await request.json()
    voice = str(body.get("voice") or "zh-CN-XiaoxiaoNeural").strip()
    text = str(body.get("text") or "你好，我是小冀，你的桌面语音工作副驾，很高兴为你服务。").strip()
    mp3 = await asyncio.to_thread(synthesize_tts_mp3_bytes, text, voice)
    if not mp3:
        return JSONResponse({"ok": False, "error": "edge-tts 未安装或暂不可用"}, status_code=500)
    return Response(content=mp3, media_type="audio/mpeg")


@app.post("/api/alarm/test")
async def api_alarm_test(request: Request):
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    song = str(body.get("song") or "alarm_canon.ogg").strip()
    ev = state.trigger_alarm_test(song)
    return JSONResponse({"ok": True, "alarm_test": ev})


@app.post("/api/meetings")
async def api_add_meeting(request: Request):
    body = await request.json()
    title = str(body.get("title") or "工作日程")
    date_str = str(body.get("date") or "").strip()
    time_str = str(body.get("start_time") or "").strip()
    duration_min = int(body.get("duration_min") or 30)
    location = str(body.get("location") or "")
    alarm_song = str(body.get("alarm_song") or "alarm_canon.ogg").strip()
    remind_before_min = int(body.get("remind_before_min") or 0)

    if body.get("in_minutes"):
        start_epoch = int(time.time()) + int(body["in_minutes"]) * 60
    elif ":" in time_str:
        hh, mm = [int(x) for x in time_str.split(":")[:2]]
        now = datetime.now(CST)
        if date_str and len(date_str) == 10 and "-" in date_str:
            yy, mo, dy = [int(x) for x in date_str.split("-")[:3]]
            target = now.replace(year=yy, month=mo, day=dy, hour=hh, minute=mm, second=0, microsecond=0)
            start_epoch = int(target.timestamp())
        else:
            target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            st = int(target.timestamp())
            if st < int(time.time()) - 120:
                st += 86400
            start_epoch = st
    else:
        start_epoch = int(time.time()) + 15 * 60

    item = state.config_store.add_manual_meeting(
        title,
        start_epoch,
        duration_min,
        location,
        alarm_song=alarm_song,
        remind_before_min=remind_before_min,
    )
    state.notify_change()
    return JSONResponse({"ok": True, "meeting": item})


@app.delete("/api/meetings/{meeting_id}")
async def api_del_meeting(meeting_id: str):
    ok = state.config_store.delete_manual_meeting(meeting_id)
    state.notify_change()
    return JSONResponse({"ok": ok})


@app.post("/api/calendar/sync")
async def api_calendar_sync():
    res = await asyncio.to_thread(state.calendar_sync.sync_now)
    return JSONResponse({"ok": True, "calendar_sync": res})
