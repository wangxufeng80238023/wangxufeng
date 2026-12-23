import asyncio
import base64
import ctypes
import ctypes.util
import io
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import wave
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import httpx

try:
    import edge_tts as _edge_tts_mod
except Exception:
    _edge_tts_mod = None

CST = timezone(timedelta(hours=8))
FFMPEG_BIN = "/opt/homebrew/bin/ffmpeg" if os.path.exists("/opt/homebrew/bin/ffmpeg") else (shutil.which("ffmpeg") or "ffmpeg")
APPLE_ASR_BIN = str(Path(__file__).resolve().parent / "apple_asr")
_SHARED_HTTP_CLIENT: Optional[httpx.AsyncClient] = None


def _get_http_client() -> httpx.AsyncClient:
    global _SHARED_HTTP_CLIENT
    if _SHARED_HTTP_CLIENT is None or _SHARED_HTTP_CLIENT.is_closed:
        _SHARED_HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(28.0, connect=12.0),
            limits=httpx.Limits(
                max_connections=20,
                max_keepalive_connections=4,
                keepalive_expiry=3.0,
            ),
        )
    return _SHARED_HTTP_CLIENT


async def _reset_http_client() -> None:
    global _SHARED_HTTP_CLIENT
    old = _SHARED_HTTP_CLIENT
    _SHARED_HTTP_CLIENT = None
    if old is not None and not old.is_closed:
        try:
            await old.aclose()
        except Exception:
            pass


def _render_edge_tts_to_file(text: str, voice: str, out_mp3: str) -> bool:
    """Uses in-process edge_tts library (saves ~500ms vs spawning Python CLI)."""
    if _edge_tts_mod is not None:
        try:
            async def _go():
                comm = _edge_tts_mod.Communicate(text=text, voice=voice, rate="+8%")
                await comm.save(out_mp3)

            asyncio.run(_go())
            if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 100:
                return True
        except Exception:
            pass
    edge_bin = shutil.which("edge-tts")
    cmd = (
        [edge_bin, "--voice", voice, "--rate=+8%", "--text", text, "--write-media", out_mp3]
        if edge_bin
        else [sys.executable, "-m", "edge_tts", "--voice", voice, "--rate=+8%", "--text", text, "--write-media", out_mp3]
    )
    proc = subprocess.run(cmd, capture_output=True, timeout=18.0)
    return proc.returncode == 0 and os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 100


# =============================================================================
# Pure-Python Ogg Opus container packer/unpacker (zero C dependency!)
# =============================================================================

def _ogg_crc32(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
    return crc


def _build_ogg_page(
    packets: List[bytes],
    serial: int,
    seq: int,
    granule: int,
    header_type: int = 0,
) -> bytes:
    lacing = bytearray()
    body = bytearray()
    for pkt in packets:
        rem = len(pkt)
        while rem >= 255:
            lacing.append(255)
            rem -= 255
        lacing.append(rem)
        body.extend(pkt)

    hdr = struct.pack(
        "<4sBBqIIIB",
        b"OggS",
        0,
        header_type,
        granule,
        serial,
        seq,
        0,
        len(lacing),
    )
    page = bytearray(hdr)
    page.extend(lacing)
    page.extend(body)
    crc = _ogg_crc32(bytes(page))
    struct.pack_into("<I", page, 22, crc)
    return bytes(page)


def wrap_opus_frames_to_ogg(
    frames: List[bytes],
    sample_rate: int = 16000,
    frame_duration_ms: int = 60,
) -> bytes:
    serial = 0x4543484F  # "ECHO"
    opus_head = b"OpusHead" + struct.pack("<BBHIHB", 1, 1, 312, sample_rate, 0, 0)
    opus_tags = b"OpusTags" + struct.pack("<I", 7) + b"echoear" + struct.pack("<I", 0)

    out = bytearray()
    out.extend(_build_ogg_page([opus_head], serial, 0, 0, header_type=0x02))
    out.extend(_build_ogg_page([opus_tags], serial, 1, 0, header_type=0x00))

    granule_step = int(48000 * frame_duration_ms / 1000)  # 2880 for 60ms
    granule = 0
    seq = 2
    # Pack up to 16 frames per Ogg page
    chunk_size = 16
    for i in range(0, len(frames), chunk_size):
        chunk = frames[i : i + chunk_size]
        granule += granule_step * len(chunk)
        is_last = (i + chunk_size) >= len(frames)
        out.extend(_build_ogg_page(chunk, serial, seq, granule, header_type=0x04 if is_last else 0x00))
        seq += 1

    return bytes(out)


def extract_opus_packets_from_ogg(ogg_bytes: bytes) -> List[bytes]:
    packets: List[bytes] = []
    cur_pkt = bytearray()
    pos = 0
    n = len(ogg_bytes)
    while pos + 27 <= n:
        if ogg_bytes[pos : pos + 4] != b"OggS":
            nxt = ogg_bytes.find(b"OggS", pos + 1)
            if nxt < 0:
                break
            pos = nxt
            continue
        seg_count = ogg_bytes[pos + 26]
        seg_start = pos + 27
        seg_end = seg_start + seg_count
        if seg_end > n:
            break
        lacing = ogg_bytes[seg_start:seg_end]
        data_pos = seg_end
        for seg_len in lacing:
            cur_pkt.extend(ogg_bytes[data_pos : data_pos + seg_len])
            data_pos += seg_len
            if seg_len < 255:
                packets.append(bytes(cur_pkt))
                cur_pkt.clear()
        pos = data_pos

    # Skip OpusHead and OpusTags header packets
    audio_packets = [
        p for p in packets if p and not p.startswith(b"OpusHead") and not p.startswith(b"OpusTags")
    ]
    return audio_packets


def decode_opus_frames_to_wav(
    frames: List[bytes],
    sample_rate: int = 16000,
    frame_duration_ms: int = 60,
) -> Optional[bytes]:
    if not frames:
        return None
    ogg_data = wrap_opus_frames_to_ogg(frames, sample_rate, frame_duration_ms)
    with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as f_in:
        f_in.write(ogg_data)
        in_path = f_in.name
    out_path = in_path + ".wav"
    try:
        proc = subprocess.run(
            [
                FFMPEG_BIN,
                "-y",
                "-loglevel",
                "error",
                "-i",
                in_path,
                "-ar",
                "16000",
                "-ac",
                "1",
                "-f",
                "wav",
                out_path,
            ],
            capture_output=True,
            timeout=10.0,
        )
        if proc.returncode == 0 and os.path.exists(out_path):
            return Path(out_path).read_bytes()
        return None
    finally:
        for p in (in_path, out_path):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass


# =============================================================================
# Real-time zero-subprocess libopus decoder + adaptive RMS VAD (for auto/realtime mode!)
# =============================================================================

_OPUS_LIB = None
_OPUS_LIB_TRIED = False


def _load_libopus():
    global _OPUS_LIB, _OPUS_LIB_TRIED
    if _OPUS_LIB_TRIED:
        return _OPUS_LIB
    _OPUS_LIB_TRIED = True
    candidates = [
        ctypes.util.find_library("opus"),
        "libopus.so.0",
        "libopus.so",
        "/usr/lib/x86_64-linux-gnu/libopus.so.0",
        "/usr/lib/aarch64-linux-gnu/libopus.so.0",
        "/opt/homebrew/lib/libopus.dylib",
        "/opt/homebrew/lib/libopus.0.dylib",
        "/usr/local/lib/libopus.dylib",
    ]
    for path in candidates:
        if not path:
            continue
        try:
            lib = ctypes.CDLL(path)
            lib.opus_decoder_create.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
            lib.opus_decoder_create.restype = ctypes.c_void_p
            lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
            lib.opus_decoder_destroy.restype = None
            lib.opus_decode.argtypes = [
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_int16),
                ctypes.c_int,
                ctypes.c_int,
            ]
            lib.opus_decode.restype = ctypes.c_int
            _OPUS_LIB = lib
            return lib
        except Exception:
            continue
    return None


def pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


class OpusStreamVad:
    """
    Real-time streaming Opus decoder + adaptive silence/end-of-speech detector.
    Detects end-of-speech ~0.72s after user finishes talking (crucial for Xiaozhi auto/realtime mode!).
    """

    def __init__(self, sample_rate: int = 16000, frame_duration_ms: int = 60):
        self.sample_rate = sample_rate
        self.frame_duration_ms = frame_duration_ms
        self.max_frame_samples = max(960, int(sample_rate * 0.12))
        self._lib = _load_libopus()
        self._dec = None
        if self._lib is not None:
            err = ctypes.c_int(0)
            self._dec = self._lib.opus_decoder_create(sample_rate, 1, ctypes.byref(err))
            if err.value != 0:
                self._dec = None
        self._pcm_out = (ctypes.c_int16 * self.max_frame_samples)()
        self.reset()

    def close(self) -> None:
        if self._dec and self._lib:
            try:
                self._lib.opus_decoder_destroy(self._dec)
            except Exception:
                pass
            self._dec = None

    def reset(self) -> None:
        self.raw_frames: List[bytes] = []
        self.pre_roll_pcm: List[bytes] = []
        self.speech_pcm = bytearray()
        self.total_frames: int = 0
        self.speech_frames: int = 0
        self.silence_frames: int = 0
        self.in_speech: bool = False
        self.noise_floor: float = 240.0

    def push(self, opus_packet: bytes) -> None:
        self.raw_frames.append(opus_packet)
        self.total_frames += 1

        if self._dec and self._lib:
            nsamp = self._lib.opus_decode(
                self._dec,
                opus_packet,
                len(opus_packet),
                self._pcm_out,
                self.max_frame_samples,
                0,
            )
            if nsamp > 0:
                pcm_bytes = ctypes.string_at(self._pcm_out, nsamp * 2)
                samples = struct.unpack(f"<{nsamp}h", pcm_bytes)
                # Fast RMS calculation on every 2nd sample
                sq = 0
                cnt = 0
                for s in samples[::2]:
                    sq += s * s
                    cnt += 1
                rms = math.sqrt(sq / max(1, cnt))

                # Adaptive speech threshold above room noise floor
                thresh = max(420.0, min(2200.0, self.noise_floor * 2.5))
                if rms >= thresh:
                    if not self.in_speech:
                        self.in_speech = True
                        for pre in self.pre_roll_pcm:
                            self.speech_pcm.extend(pre)
                        self.pre_roll_pcm.clear()
                    self.speech_pcm.extend(pcm_bytes)
                    self.speech_frames += 1
                    self.silence_frames = 0
                else:
                    if not self.in_speech:
                        # Adapt noise floor gently during quiet lead-in
                        self.noise_floor = self.noise_floor * 0.85 + min(rms, 900.0) * 0.15
                        self.pre_roll_pcm.append(pcm_bytes)
                        if len(self.pre_roll_pcm) > 4:
                            self.pre_roll_pcm.pop(0)
                    else:
                        self.speech_pcm.extend(pcm_bytes)
                        self.silence_frames += 1
                return

        # Fallback heuristic if libopus C library is unavailable (uses VBR packet length)
        if len(opus_packet) >= 55:
            self.in_speech = True
            self.speech_frames += 1
            self.silence_frames = 0
        elif self.in_speech:
            self.silence_frames += 1

    def should_commit(self) -> bool:
        # Commit ~0.72s (12 * 60ms) after user finishes speaking (>= 0.30s real speech)
        if self.in_speech and self.speech_frames >= 5 and self.silence_frames >= 12:
            return True
        # Hard safety cap (~10.8s single utterance) so long monologues still process
        if self.in_speech and len(self.raw_frames) >= 180:
            return True
        return False

    def has_speech(self) -> bool:
        return self.speech_frames >= 3 or (not self._dec and len(self.raw_frames) >= 6)

    def pop_wav_and_reset(self) -> Optional[bytes]:
        wav_bytes: Optional[bytes] = None
        if self._dec and len(self.speech_pcm) >= 3200:
            wav_bytes = pcm16_to_wav_bytes(bytes(self.speech_pcm), self.sample_rate)
        elif len(self.raw_frames) >= 4:
            wav_bytes = decode_opus_frames_to_wav(
                list(self.raw_frames), self.sample_rate, self.frame_duration_ms
            )
        self.reset()
        return wav_bytes


def synthesize_tts_opus_frames(text: str, tts_cfg: Dict) -> List[bytes]:
    """
    Converts reply text to exact Xiaozhi-native 16 kHz mono 60 ms single-frame SILK Opus packets.
    """
    clean = re.sub(r"[*_`#>\[\]]+", "", text).strip()
    if not clean:
        return []
    # Keep spoken response concise so TTS latency stays low
    if len(clean) > 260:
        clean = clean[:258] + "。"

    with tempfile.TemporaryDirectory(prefix="echoear_tts_") as td:
        aiff_path = os.path.join(td, "speech.aiff")
        ogg_path = os.path.join(td, "speech.ogg")
        engine = tts_cfg.get("engine", "edge_tts" if sys.platform != "darwin" else "macos_say")
        if sys.platform != "darwin" and engine == "macos_say":
            engine = "edge_tts"
        src_audio = aiff_path

        if engine == "edge_tts":
            mp3_path = os.path.join(td, "speech.mp3")
            voice = tts_cfg.get("edge_voice", "zh-CN-XiaoxiaoNeural")
            if _render_edge_tts_to_file(clean, voice, mp3_path):
                src_audio = mp3_path
            elif sys.platform == "darwin":
                engine = "macos_say"
            else:
                return []

        if engine != "edge_tts":
            if not shutil.which("say"):
                return []
            voice = str(tts_cfg.get("voice") or "Tingting")
            rate = str(int(tts_cfg.get("rate") or 205))
            wav_path = os.path.join(td, "speech.wav")
            proc = subprocess.run(
                [
                    "say",
                    "-v",
                    voice,
                    "-r",
                    rate,
                    "--file-format=WAVE",
                    "--data-format=LEI16@16000",
                    "-o",
                    wav_path,
                    clean,
                ],
                capture_output=True,
                timeout=15.0,
            )
            if proc.returncode != 0 or not os.path.exists(wav_path):
                return []
            src_audio = wav_path

        proc2 = subprocess.run(
            [
                FFMPEG_BIN,
                "-y",
                "-loglevel",
                "error",
                "-i",
                src_audio,
                "-c:a",
                "libopus",
                "-b:a",
                "16k",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-frame_duration",
                "60",
                "-application",
                "voip",
                ogg_path,
            ],
            capture_output=True,
            timeout=15.0,
        )
        if proc2.returncode != 0 or not os.path.exists(ogg_path):
            return []
        return extract_opus_packets_from_ogg(Path(ogg_path).read_bytes())


def copy_to_mac_clipboard(text: str) -> None:
    if sys.platform != "darwin" or not shutil.which("pbcopy"):
        return
    try:
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), timeout=2.0)
    except Exception:
        pass


# =============================================================================
# ASR + LLM Unified Pipeline (Supports DeepSeek/OpenAI/Qwen/Doubao/Gemini)
# =============================================================================

async def transcribe_wav(wav_bytes: bytes, cfg: Dict) -> Tuple[str, Optional[str]]:
    """
    Returns (transcript_text, error_message).
    """
    asr_cfg = cfg.get("asr", {})
    llm_cfg = cfg.get("llm", {})
    mode = asr_cfg.get("mode", "auto")

    # 1. Explicit Whisper/SenseVoice cloud ASR if configured (SiliconFlow SenseVoiceSmall is FREE!)
    whisper_key = (asr_cfg.get("whisper_api_key") or os.environ.get("SILICONFLOW_API_KEY") or "").strip()
    whisper_url = (asr_cfg.get("whisper_base_url") or "https://api.siliconflow.cn/v1").strip().rstrip("/")
    whisper_model = (asr_cfg.get("whisper_model") or "FunAudioLLM/SenseVoiceSmall").strip()
    if mode == "whisper_api" or (mode == "auto" and whisper_key and whisper_url):
        if not whisper_key:
            return "", "请先在控制台填写语音识别（ASR）API Key（如硅基流动免费 Key）"
        url = whisper_url if whisper_url.endswith("/audio/transcriptions") else f"{whisper_url}/audio/transcriptions"
        form_data = {"model": whisper_model}
        if "whisper" in whisper_model.lower():
            form_data["language"] = "zh"
        last_exc: Optional[Exception] = None
        for attempt in range(3):
            try:
                client = _get_http_client()
                r = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {whisper_key}", "accept": "application/json"},
                    data=form_data,
                    files={"file": ("audio.wav", wav_bytes, "audio/wav")},
                )
                if r.status_code == 200:
                    txt = (r.json().get("text") or "").strip()
                    # Strip SenseVoice emotion/language tags if any appear (e.g. <|zh|><|NEUTRAL|>)
                    txt = re.sub(r"<\|[^|]+\|>", "", txt).strip()
                    if txt:
                        return txt, None
                    # Empty transcript on silence/noise -> return quietly without speaking error!
                    return "", None
                if r.status_code >= 500 and attempt < 2:
                    await _reset_http_client()
                    await asyncio.sleep(0.3)
                    continue
                print(f"[asr] HTTP {r.status_code}: {r.text[:200]}", flush=True)
                if mode == "whisper_api" or sys.platform != "darwin":
                    return "", f"语音识别服务返回 {r.status_code}，请稍后再试。"
                break
            except Exception as e:
                last_exc = e
                print(f"[asr] attempt {attempt + 1} failed: {repr(e)}", flush=True)
                await _reset_http_client()
                if attempt < 2:
                    await asyncio.sleep(0.3)
                    continue
        if last_exc is not None and (mode == "whisper_api" or sys.platform != "darwin"):
            return "", "网络波动，刚才没连上识别服务，请再喊我一次。"

    # 2. Gemini native audio transcription when user configured a Gemini API key
    if (
        (mode in ("auto", "gemini_audio"))
        and llm_cfg.get("protocol") == "gemini"
        and (llm_cfg.get("api_key") or "").strip()
    ):
        try:
            txt = await _gemini_transcribe(wav_bytes, llm_cfg)
            if txt:
                return txt, None
        except Exception as e:
            if mode == "gemini_audio":
                return "", f"Gemini 语音识别失败: {e}"

    # 3. Free native macOS Apple SFSpeechRecognizer CLI
    if sys.platform == "darwin" and os.path.exists(APPLE_ASR_BIN):
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            tf.write(wav_bytes)
            wav_path = tf.name
        try:
            proc = subprocess.run(
                [APPLE_ASR_BIN, wav_path, "zh-CN"],
                capture_output=True,
                text=True,
                timeout=18.0,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip(), None
            err = (proc.stderr or "").strip()
            return "", f"Apple 语音识别未就绪({err or '请授权语音识别'})"
        except Exception as e:
            return "", f"Apple 语音识别异常: {e}"
        finally:
            try:
                os.remove(wav_path)
            except Exception:
                pass

    return "", "未配置语音识别引擎（请在后台配置 Gemini/Whisper 或编译 apple_asr）"


async def _gemini_transcribe(wav_bytes: bytes, llm_cfg: Dict) -> str:
    base = (llm_cfg.get("base_url") or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
    model = llm_cfg.get("model") or "gemini-2.5-flash"
    api_key = llm_cfg["api_key"].strip()
    url = f"{base}/models/{model}:generateContent?key={api_key}"
    b64 = base64.b64encode(wav_bytes).decode("ascii")
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": "请准确将这段语音转写为中文/中英混合纯文本，只输出用户说的话本身，不要解释。"},
                    {"inline_data": {"mime_type": "audio/wav", "data": b64}},
                ]
            }
        ],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 256},
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.post(url, json=payload)
        r.raise_for_status()
        data = r.json()
        parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        return "".join(p.get("text", "") for p in parts).strip()


async def call_user_llm(
    user_text: str,
    history: List[Dict[str, str]],
    cfg: Dict,
    context_summary: str = "",
) -> Tuple[str, Optional[str]]:
    llm_cfg = cfg.get("llm", {})
    api_key = (llm_cfg.get("api_key") or "").strip()
    if not api_key:
        return (
            "还没有填写你的模型 API Key，请先在 Mac 浏览器打开工作副驾控制台配置。",
            "API Key 未配置",
        )

    sys_prompt = llm_cfg.get("system_prompt") or "你是简洁高效的中文工作助手，请用 1 到 3 句话直接回答。"
    if context_summary:
        sys_prompt = f"{sys_prompt}\n\n[当前桌面上下文]\n{context_summary}"

    protocol = llm_cfg.get("protocol", "openai")
    base_url = (llm_cfg.get("base_url") or "").strip().rstrip("/")
    model = (llm_cfg.get("model") or "").strip()

    try:
        if protocol == "gemini":
            base = base_url or "https://generativelanguage.googleapis.com/v1beta"
            url = f"{base}/models/{model or 'gemini-2.5-flash'}:generateContent?key={api_key}"
            contents = []
            for h in history[-6:]:
                role = "user" if h["role"] == "user" else "model"
                contents.append({"role": role, "parts": [{"text": h["content"]}]})
            contents.append({"role": "user", "parts": [{"text": user_text}]})
            payload = {
                "systemInstruction": {"parts": [{"text": sys_prompt}]},
                "contents": contents,
                "generationConfig": {"temperature": 0.4, "maxOutputTokens": 400},
            }
            async with httpx.AsyncClient(timeout=30.0) as client:
                r = await client.post(url, json=payload)
                r.raise_for_status()
                data = r.json()
                parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                reply = "".join(p.get("text", "") for p in parts).strip()
                return (reply or "好的。"), None
        else:
            url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
            messages = [{"role": "system", "content": sys_prompt}]
            messages.extend(history[-6:])
            messages.append({"role": "user", "content": user_text})
            r = None
            for attempt in range(2):
                try:
                    client = _get_http_client()
                    r = await client.post(
                        url,
                        headers={
                            "Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "model": model,
                            "messages": messages,
                            "temperature": 0.4,
                            "max_tokens": 400,
                        },
                    )
                    break
                except Exception:
                    await _reset_http_client()
                    if attempt == 1:
                        raise
                    await asyncio.sleep(0.25)
            r.raise_for_status()
            data = r.json()
            reply = data["choices"][0]["message"]["content"].strip()
            return (reply or "好的。"), None
    except httpx.HTTPStatusError as e:
        detail = e.response.text[:160]
        return f"模型接口返回错误 {e.response.status_code}，请检查 API Key 或模型名。", detail
    except Exception as e:
        return "暂时无法连接你的模型接口，请检查网络或配置。", str(e)


def synthesize_tts_mp3_bytes(text: str, edge_voice: str = "zh-CN-XiaoxiaoNeural") -> Optional[bytes]:
    """Renders crisp MP3 preview via Microsoft edge-tts for browser voice preview."""
    clean = re.sub(r"[*_`#>\[\]]+", "", text).strip()
    if not clean:
        return None
    with tempfile.TemporaryDirectory(prefix="echoear_preview_") as td:
        mp3_path = os.path.join(td, "preview.mp3")
        if _render_edge_tts_to_file(clean, edge_voice, mp3_path):
            return Path(mp3_path).read_bytes()
    return None


def try_handle_voice_switch_command(
    text: str, current_voice: str, voices: List[Dict[str, str]]
) -> Optional[Tuple[str, str]]:
    """
    Detects voice switching commands like '换个声音' / '换男声' / '换云健的声音' / '换东北话'.
    Returns (new_voice_id, spoken_confirmation) or None.
    """
    t = str(text or "").strip()
    if not t:
        return None
    has_switch = any(k in t for k in ("换个声", "换声", "换音色", "换个音色", "换男声", "换女声", "换个男", "换个女", "换播音", "换东北", "换陕西", "换台湾", "换粤语", "换成"))
    if not has_switch:
        return None
    if "换成" in t and not any(k in t for k in ("声", "音", "晓晓", "晓伊", "云希", "云健", "云扬", "云夏", "晓北", "晓妮", "晓臻", "云哲", "晓曼", "云龙", "东北", "陕西", "台湾", "粤语", "播音")):
        return None

    # 1. Exact keyword match
    for v in voices:
        kws = [k.strip() for k in v.get("keywords", "").split(",") if k.strip()]
        if any(k in t for k in kws if k not in ("男声", "女声", "默认")):
            return v["id"], f"好呀，已经换成{v['label'].split('（')[0]}的声音了，你听听怎么样？"

    # 2. Gender filter ('换男声' / '换女声')
    if any(k in t for k in ("男声", "男生", "男的", "换个男")):
        males = [v for v in voices if v.get("gender") == "male"]
        cur_idx = next((i for i, v in enumerate(males) if v["id"] == current_voice), -1)
        nxt = males[(cur_idx + 1) % len(males)]
        return nxt["id"], f"好呀，已经换成{nxt['label'].split('（')[0]}男声了，你听听满意吗？"

    if any(k in t for k in ("女声", "女生", "女的", "换个女")):
        females = [v for v in voices if v.get("gender") == "female"]
        cur_idx = next((i for i, v in enumerate(females) if v["id"] == current_voice), -1)
        nxt = females[(cur_idx + 1) % len(females)]
        return nxt["id"], f"好呀，已经换成{nxt['label'].split('（')[0]}女声了，你听听满意吗？"

    # 3. Generic cycle ('换个声音' / '换音色')
    cur_idx = next((i for i, v in enumerate(voices) if v["id"] == current_voice), -1)
    nxt = voices[(cur_idx + 1) % len(voices)]
    return nxt["id"], f"好呀，小冀已经切换成{nxt['label'].split('（')[0]}的声音了，你觉得怎么样？"


_CN_NUM = {
    "零": 0, "〇": 0, "一": 1, "两": 2, "二": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _parse_cn_int(s: str) -> Optional[int]:
    s = s.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    # Handle leading '零'/'〇' like '零五' -> 5
    s_stripped = s.lstrip("零〇")
    if not s_stripped:
        return 0
    if s_stripped.isdigit():
        return int(s_stripped)
    if s_stripped in _CN_NUM:
        return _CN_NUM[s_stripped]
    if "十" in s_stripped:
        parts = s_stripped.split("十", 1)
        tens = 1 if parts[0] == "" else _CN_NUM.get(parts[0], 0)
        ones = 0 if parts[1] == "" else _CN_NUM.get(parts[1], 0)
        return tens * 10 + ones
    return None


def _pick_alarm_song(text: str) -> Tuple[str, str]:
    if "茉莉" in text:
        return "alarm_jasmine.ogg", "《茉莉花》"
    if "欢乐颂" in text:
        return "alarm_ode.ogg", "《欢乐颂》"
    if "晨光" in text or "风铃" in text or "电子" in text:
        return "alarm_morning.ogg", "《晨光风铃》"
    return "alarm_canon.ogg", "《卡农》"


def try_parse_voice_meeting_command(text: str) -> Optional[Dict]:
    """
    Parses rich voice schedule & musical alarm commands:
      - '5分钟后提醒我给胡志文回电话' / '半小时后开安全例会' / '2小时后交材料'
      - '今天下午4点半开周例会' / '明天上午9点半去903室开会' / '定一个8点半的闹钟'
      - '后天上午10点安全检查，提前10分钟提醒，用茉莉花铃声'
    Returns dict {title, start_epoch, duration_min, alarm_song, song_label, remind_before_min} or None.
    """
    t = str(text or "").strip()
    if not any(k in t for k in ("会议", "开会", "日程", "提醒", "闹钟", "叫我", "喊我", "预约", "行程", "安排", "定时", "倒计时")):
        return None
    # Do not confuse schedule queries or deletions with adding
    if any(k in t for k in ("有什么日程", "有什么会议", "有哪些", "啥日程", "啥安排", "下一个日程", "查日程", "看日程", "取消", "删除", "清空")):
        return None

    now = datetime.now(CST)
    song_id, song_label = _pick_alarm_song(t)

    remind_before = 0
    m_lead = re.search(r"提前\s*([0-9一二两三四五六七八九十]+)\s*分钟?", t)
    if m_lead:
        val = _parse_cn_int(m_lead.group(1))
        if val is not None:
            remind_before = max(0, min(60, val))

    # Strip trailing song/lead directives from title extraction copy
    t_core = re.sub(r"[，,。]?\s*(提前\s*[0-9一二两三四五六七八九十]+\s*分钟?提醒?|用.*?(铃声|歌曲|音乐|提醒))", "", t)

    # Pattern 1: relative seconds / minutes / hours
    # Supports: '1分钟之后', '一分钟以后', '5分钟后', '过2分钟', '再过十分钟', '等3分钟',
    #           '30秒后', '半小时之后', '一个半小时后', '1小时30分钟后', '一刻钟之后'
    _REL_PREFIX = r"(?:再?过|等|隔)\s*(?:个\s*)?"
    _REL_SUFFIX = r"\s*(?:之后|以后|过后|后)"

    m_hm_rel = re.search(
        rf"(?:{_REL_PREFIX})?([0-9一二两三四五六七八九十]{{1,2}})\s*个?小时(?:零|又)?\s*([0-9一二两三四五六七八九十]{{1,3}})\s*分钟?(?:{_REL_SUFFIX})?",
        t_core,
    )
    if m_hm_rel and not any(k in m_hm_rel.group(0) for k in ("后", "过", "等", "隔")):
        m_hm_rel = None

    m_half = re.search(rf"(?:{_REL_PREFIX})?(半个?小时|一个半小时|一刻钟)(?:{_REL_SUFFIX})?", t_core)
    if m_half and not any(k in m_half.group(0) for k in ("后", "过", "等", "隔")):
        m_half = None

    m_hr = re.search(rf"(?:{_REL_PREFIX})?([0-9一二两三四五六七八九十]{{1,2}})\s*个?小时(?:{_REL_SUFFIX})?", t_core)
    if m_hr and not any(k in m_hr.group(0) for k in ("后", "过", "等", "隔")):
        m_hr = None

    m_min = re.search(rf"(?:{_REL_PREFIX})?([0-9一二两三四五六七八九十]{{1,3}})\s*分钟?(?:{_REL_SUFFIX})?", t_core)
    if m_min and not any(k in m_min.group(0) for k in ("后", "过", "等", "隔")):
        m_min = None

    m_sec = re.search(rf"(?:{_REL_PREFIX})?([0-9一二两三四五六七八九十]{{1,3}})\s*秒钟?(?:{_REL_SUFFIX})?", t_core)
    if m_sec and not any(k in m_sec.group(0) for k in ("后", "过", "等", "隔")):
        m_sec = None

    start_epoch: Optional[int] = None
    title = ""

    if m_hm_rel:
        hrs = _parse_cn_int(m_hm_rel.group(1)) or 0
        mins = _parse_cn_int(m_hm_rel.group(2)) or 0
        total_sec = hrs * 3600 + mins * 60
        if total_sec > 0:
            start_epoch = int(time.time()) + total_sec
            title = (t_core[:m_hm_rel.start()] + " " + t_core[m_hm_rel.end():]).strip()
    elif m_half:
        g1 = m_half.group(1)
        mins = 90 if "一个半" in g1 else (15 if "一刻钟" in g1 else 30)
        start_epoch = int(time.time()) + mins * 60
        title = (t_core[:m_half.start()] + " " + t_core[m_half.end():]).strip()
    elif m_hr:
        hrs = _parse_cn_int(m_hr.group(1))
        if hrs and hrs > 0:
            start_epoch = int(time.time()) + hrs * 3600
            title = (t_core[:m_hr.start()] + " " + t_core[m_hr.end():]).strip()
    elif m_min:
        mins = _parse_cn_int(m_min.group(1))
        if mins and mins > 0:
            start_epoch = int(time.time()) + mins * 60
            title = (t_core[:m_min.start()] + " " + t_core[m_min.end():]).strip()
    elif m_sec:
        secs = _parse_cn_int(m_sec.group(1))
        if secs and secs >= 5:
            start_epoch = int(time.time()) + secs
            title = (t_core[:m_sec.start()] + " " + t_core[m_sec.end():]).strip()
    else:
        # Pattern 2: clock time with optional day ('今天/明天/后天/X月Y日')
        day_offset = 0
        explicit_date = None
        if "明天" in t_core or "明早" in t_core or "明晚" in t_core:
            day_offset = 1
        elif "后天" in t_core:
            day_offset = 2
        m_md = re.search(r"([0-9一二三四五六七八九十]{1,2})\s*月\s*([0-9一二三四五六七八九十]{1,3})\s*[日号]", t_core)
        if m_md:
            mo = _parse_cn_int(m_md.group(1))
            dy = _parse_cn_int(m_md.group(2))
            if mo and dy and 1 <= mo <= 12 and 1 <= dy <= 31:
                try:
                    explicit_date = now.replace(month=mo, day=dy)
                    if explicit_date.date() < now.date():
                        explicit_date = explicit_date.replace(year=now.year + 1)
                except ValueError:
                    explicit_date = None

        m_hm = re.search(
            r"(上午|早上|清晨|中午|下午|傍晚|晚上|今晚|明早|明晚)?\s*([0-9一二两三四五六七八九十]{1,3})\s*(?:点|:|：)\s*(半|一刻|三刻|[0-9零〇一二两三四五六七八九十]{1,3})?\s*分?",
            t_core,
        )
        if m_hm:
            ampm = m_hm.group(1) or ""
            hh = _parse_cn_int(m_hm.group(2))
            min_raw = m_hm.group(3) or ""
            if min_raw == "半":
                mm = 30
            elif min_raw == "一刻":
                mm = 15
            elif min_raw == "三刻":
                mm = 45
            elif min_raw:
                mm = _parse_cn_int(min_raw) or 0
            else:
                mm = 0
            if hh is not None and 0 <= hh <= 23 and 0 <= mm <= 59:
                if ampm in ("下午", "傍晚", "晚上", "今晚", "明晚") and 1 <= hh <= 11:
                    hh += 12
                elif ampm == "中午" and 1 <= hh <= 5:
                    hh += 12
                base_dt = explicit_date if explicit_date else (now + timedelta(days=day_offset))
                target = base_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
                st = int(target.timestamp())
                # If no explicit am/pm and today's AM time already passed, prefer today's PM before tomorrow!
                if not explicit_date and day_offset == 0 and st <= int(time.time()) - 15:
                    if not ampm and 1 <= hh <= 11 and (hh + 12) <= 23:
                        pm_st = int(base_dt.replace(hour=hh + 12, minute=mm, second=0, microsecond=0).timestamp())
                        st = pm_st if pm_st > int(time.time()) - 15 else (st + 86400)
                    else:
                        st += 86400
                start_epoch = st
                after_txt = t_core[m_hm.end():].strip(" ，。！？：:")
                before_txt = t_core[:m_hm.start()].strip(" ，。！？：:")
                title = after_txt if len(after_txt) >= 2 else before_txt

    if start_epoch is None:
        return None

    title = re.sub(
        r"^(帮我|请|麻烦|今天|明天|后天|定一个|定个|设一个|设个|加个|添加|安排|闹钟|提醒我|叫我|通知我|我要|我想|去|的|，|,|\s)+",
        "",
        title.strip(" ，。！？：:"),
    )
    title = re.sub(r"(，|,|\s)*(的?闹钟|的?提醒我?|提醒我|的?日程|叫我)+$", "", title).strip(" ，。！？：:")
    if not title or len(title) < 2:
        title = "闹钟提醒" if "闹钟" in t else "日程提醒"

    return {
        "title": title[:28],
        "start_epoch": start_epoch,
        "duration_min": 30,
        "alarm_song": song_id,
        "song_label": song_label,
        "remind_before_min": remind_before,
    }


def try_handle_schedule_query_or_delete(text: str, config_store, calendar_sync) -> Optional[str]:
    """Handles voice queries ('今天有什么日程') and deletions ('取消周例会')."""
    t = str(text or "").strip()
    if not any(k in t for k in ("日程", "会议", "安排", "提醒", "闹钟", "行程")):
        return None

    # Delete / cancel
    if any(k in t for k in ("取消", "删除", "删掉", "去掉", "清空")):
        if any(k in t for k in ("全部", "所有", "清空")):
            n = config_store.delete_meetings_by_keyword(clear_all=True)
            return f"好的，已清空 {n} 条日程提醒。" if n else "当前没有待提醒的日程。"
        kw = re.sub(r"(帮我|请|取消|删除|删掉|去掉|今天的?|明天的?|所有|的|日程|会议|提醒|闹钟)", "", t).strip(" ，。！？")
        if kw:
            n = config_store.delete_meetings_by_keyword(kw)
            if n > 0:
                return f"好的，已取消包含「{kw}」的 {n} 条日程提醒。"
            return f"没有找到包含「{kw}」的日程提醒。"
        return None

    # Query upcoming schedules
    if any(k in t for k in ("有什么", "有哪些", "啥", "查", "看", "几点", "下一个", "还有")):
        meetings = calendar_sync.get_merged_meetings()
        if "明天" in t:
            meetings = [m for m in meetings if m.get("day_label") == "明天"]
            prefix = "明天"
        elif "今天" in t:
            meetings = [m for m in meetings if m.get("day_label") == "今天"]
            prefix = "今天"
        else:
            prefix = "接下来"
        if not meetings:
            return f"{prefix}暂无安排的日程提醒。"
        parts = [f"{m['day_label']}{m['start_str']}{m['title']}" for m in meetings[:4]]
        return f"{prefix}共有 {len(meetings)} 项日程：{'；'.join(parts)}。"

    return None


# =============================================================================
# Real-Time Live Weather Lookup (Free Open-Meteo API, default: 秦皇岛)
# =============================================================================

_CITY_COORDS: Dict[str, Tuple[float, float]] = {
    "秦皇岛": (39.9354, 119.6005),
    "海港": (39.9354, 119.6005),
    "北戴河": (39.8351, 119.4846),
    "山海关": (40.0012, 119.7756),
    "抚宁": (39.8870, 119.2405),
    "昌黎": (39.7089, 119.1656),
    "卢龙": (39.8920, 118.8819),
    "青龙": (40.4060, 118.9547),
    "北京": (39.9042, 116.4074),
    "天津": (39.3434, 117.3616),
    "石家庄": (38.0428, 114.5149),
    "唐山": (39.6309, 118.1802),
    "廊坊": (39.5380, 116.6838),
    "保定": (38.8738, 115.4646),
    "承德": (40.9515, 117.9634),
    "张家口": (40.7675, 114.8863),
    "沧州": (38.3044, 116.8388),
    "邯郸": (36.6256, 114.5391),
    "上海": (31.2304, 121.4737),
    "广州": (23.1291, 113.2644),
    "深圳": (22.5431, 114.0579),
    "杭州": (30.2741, 120.1551),
    "南京": (32.0603, 118.7969),
    "成都": (30.5728, 104.0668),
    "重庆": (29.5630, 106.5516),
    "武汉": (30.5928, 114.3055),
    "西安": (34.3416, 108.9398),
    "沈阳": (41.8057, 123.4315),
    "大连": (38.9140, 121.6147),
    "长春": (43.8171, 125.3235),
    "哈尔滨": (45.8038, 126.5349),
    "济南": (36.6512, 117.1201),
    "青岛": (36.0671, 120.3826),
    "郑州": (34.7466, 113.6254),
    "长沙": (28.2282, 112.9388),
    "三亚": (18.2528, 109.5120),
}

_WMO_CN = {
    0: "晴", 1: "大部晴朗", 2: "多云", 3: "阴",
    45: "有雾", 48: "雾凇",
    51: "毛毛雨", 53: "小雨", 55: "细雨",
    56: "冻毛毛雨", 57: "冻雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "小冻雨", 67: "大冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "阵雪",
    80: "阵雨", 81: "中阵雨", 82: "强阵雨",
    85: "小阵雪", 86: "大阵雪",
    95: "雷阵雨", 96: "雷雨夹冰雹", 99: "强雷雨夹冰雹",
}


def _fmt_temp_cn(val: float) -> str:
    n = int(round(val))
    return f"零下 {abs(n)} 度" if n < 0 else f"{n} 度"


def _wind_level_cn(kmh: float) -> int:
    thresholds = [1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118]
    for lvl, thr in enumerate(thresholds):
        if kmh < thr:
            return lvl
    return 12


def _wind_dir_cn(deg: float) -> str:
    dirs = ["北", "东北", "东", "东南", "南", "西南", "西", "西北"]
    idx = int(((deg % 360) + 22.5) // 45) % 8
    return dirs[idx] + "风"


_MET_SYM_CN = [
    ("thunder", "雷阵雨"),
    ("heavysnow", "大雪"),
    ("lightsnow", "小雪"),
    ("snow", "中雪"),
    ("sleet", "雨夹雪"),
    ("heavyrain", "大雨"),
    ("lightrain", "小雨"),
    ("rain", "中雨"),
    ("fog", "有雾"),
    ("partlycloudy", "多云"),
    ("cloudy", "阴"),
    ("fair", "晴间多云"),
    ("clearsky", "晴"),
]


def _met_symbol_to_cn(sym: str) -> str:
    s = str(sym or "").lower()
    for k, v in _MET_SYM_CN:
        if k in s:
            return v
    return "多云"


async def _fetch_weather_metno(lat: float, lon: float, day_idx: int, city: str, day_label: str) -> Optional[str]:
    """Primary weather source: MET Norway (free, zero key, never IP-blocks Render with custom User-Agent)."""
    url = f"https://api.met.no/weatherapi/locationforecast/2.0/compact?lat={lat:.4f}&lon={lon:.4f}"
    headers = {"User-Agent": "EchoEarWorkCompanion/1.0 (https://github.com/wangxufeng80238023/wangxufeng)"}
    try:
        client = _get_http_client()
        r = await client.get(url, headers=headers, timeout=8.0)
        if r.status_code != 200:
            print(f"[weather] met.no HTTP {r.status_code}", flush=True)
            return None
        ts = r.json().get("properties", {}).get("timeseries") or []
        if not ts:
            return None
    except Exception as e:
        print(f"[weather] met.no failed: {e}", flush=True)
        return None

    target_date = (datetime.now(CST) + timedelta(days=day_idx)).date()
    day_temps: List[float] = []
    day_winds_kmh: List[float] = []
    day_syms: List[str] = []
    day_precip = 0.0

    for item in ts:
        tstr = item.get("time", "")
        try:
            dt_utc = datetime.fromisoformat(tstr.replace("Z", "+00:00"))
            dt_cst = dt_utc.astimezone(CST)
        except Exception:
            continue
        if dt_cst.date() != target_date:
            continue
        det = item.get("data", {}).get("instant", {}).get("details", {})
        if "air_temperature" in det:
            day_temps.append(float(det["air_temperature"]))
        if "wind_speed" in det:
            day_winds_kmh.append(float(det["wind_speed"]) * 3.6)
        n6 = item.get("data", {}).get("next_6_hours") or item.get("data", {}).get("next_1_hours") or {}
        sym = n6.get("summary", {}).get("symbol_code")
        if sym:
            day_syms.append(sym)
        amt = n6.get("details", {}).get("precipitation_amount")
        if amt is not None:
            day_precip = max(day_precip, float(amt))

    if not day_temps:
        return None
    tmax = max(day_temps)
    tmin = min(day_temps)
    tmax_s = _fmt_temp_cn(tmax)
    tmin_s = _fmt_temp_cn(tmin)
    desc = _met_symbol_to_cn(day_syms[len(day_syms) // 2] if day_syms else "")

    if day_idx == 0:
        first_det = ts[0].get("data", {}).get("instant", {}).get("details", {})
        cur_t = _fmt_temp_cn(float(first_det.get("air_temperature", day_temps[0])))
        first_sym = (
            ts[0].get("data", {}).get("next_1_hours", {}).get("summary", {}).get("symbol_code")
            or ts[0].get("data", {}).get("next_6_hours", {}).get("summary", {}).get("symbol_code")
            or ""
        )
        cur_desc = _met_symbol_to_cn(first_sym) if first_sym else desc
        wdir = _wind_dir_cn(float(first_det.get("wind_from_direction", 0.0)))
        wlvl = _wind_level_cn(float(first_det.get("wind_speed", 0.0)) * 3.6)
        parts = [f"{city}今天{cur_desc}，现在 {cur_t}，最高 {tmax_s}，最低 {tmin_s}，{wdir} {wlvl} 级"]
        if day_precip >= 0.5:
            parts.append("今天有降水，出门记得带伞")
        elif tmax <= 5:
            parts.append("天气较冷，出门注意添衣保暖")
        elif tmax >= 30:
            parts.append("气温较高，注意防晒补水")
        return "，".join(parts) + "。"

    wlvl = _wind_level_cn(max(day_winds_kmh)) if day_winds_kmh else 2
    parts = [f"{city}{day_label}{desc}，最高 {tmax_s}，最低 {tmin_s}，风力约 {wlvl} 级"]
    if day_precip >= 0.5:
        parts.append("可能有降水，建议带伞")
    elif tmin <= 0:
        parts.append("早晚气温偏低，注意保暖")
    return "，".join(parts) + "。"


async def _fetch_weather_wttr(lat: float, lon: float, day_idx: int, city: str, day_label: str) -> Optional[str]:
    """Secondary fallback: wttr.in JSON API."""
    url = f"https://wttr.in/{lat:.4f},{lon:.4f}?format=j1&lang=zh"
    try:
        client = _get_http_client()
        r = await client.get(url, headers={"User-Agent": "curl/8.0"}, timeout=7.0)
        if r.status_code != 200:
            print(f"[weather] wttr HTTP {r.status_code}", flush=True)
            return None
        d = r.json()
        days = d.get("weather") or []
        if not days:
            return None
        idx = min(day_idx, len(days) - 1)
        wday = days[idx]
        tmax = float(wday.get("maxtempC", 0))
        tmin = float(wday.get("mintempC", 0))
        tmax_s = _fmt_temp_cn(tmax)
        tmin_s = _fmt_temp_cn(tmin)
        if day_idx == 0 and d.get("current_condition"):
            cc = d["current_condition"][0]
            cur_t = _fmt_temp_cn(float(cc.get("temp_C", tmax)))
            desc_raw = (cc.get("lang_zh") or [{}])[0].get("value") or (cc.get("weatherDesc") or [{}])[0].get("value") or "多云"
            desc_map = {"Sunny": "晴", "Clear": "晴", "Partly cloudy": "多云", "Cloudy": "阴", "Overcast": "阴"}
            desc = desc_map.get(desc_raw, desc_raw)
            wlvl = _wind_level_cn(float(cc.get("windspeedKmph", 10)))
            parts = [f"{city}今天{desc}，现在 {cur_t}，最高 {tmax_s}，最低 {tmin_s}，风力 {wlvl} 级"]
            if tmax <= 5:
                parts.append("天气较冷，出门注意保暖")
            return "，".join(parts) + "。"
        parts = [f"{city}{day_label}最高 {tmax_s}，最低 {tmin_s}"]
        if tmin <= 0:
            parts.append("早晚偏冷，注意保暖")
        return "，".join(parts) + "。"
    except Exception as e:
        print(f"[weather] wttr failed: {e}", flush=True)
        return None


async def try_handle_weather_query(text: str, default_city: str = "秦皇岛") -> Optional[str]:
    """
    Intercepts live weather questions ('天气如何', '今天冷不冷', '北京明天天气', '明天要带伞吗')
    with 3-tier free forecast failover (MET Norway -> Open-Meteo -> wttr.in -> Web Search fallback).
    """
    t = str(text or "").strip()
    if not t:
        return None
    if not any(
        k in t
        for k in (
            "天气", "气温", "温度", "下雨", "下雪", "带伞", "冷不冷", "热不热",
            "刮风", "风大不大", "空气质量", "穿什么", "多少度",
        )
    ):
        return None

    # Determine target day offset (0=today, 1=tomorrow, 2=day after tomorrow)
    day_idx = 0
    day_label = "今天"
    if "后天" in t:
        day_idx = 2
        day_label = "后天"
    elif "明天" in t or "明儿" in t:
        day_idx = 1
        day_label = "明天"

    # Extract city name (fast lookup in _CITY_COORDS first, else regex + Open-Meteo geocoding)
    city = default_city
    coords: Optional[Tuple[float, float]] = None
    for cname, cpos in _CITY_COORDS.items():
        if cname in t:
            city = cname
            coords = cpos
            break

    if coords is None:
        m_city = re.search(
            r"(?:帮我|请|查一下|查询|看看|问一下)?\s*([\u4e00-\u9fff]{2,5}?)(?:市|区|县)?(?:今天|明天|后天|现在|这几天|的)?(?:天气|气温|温度|下雨|下雪|冷不冷|多少度)",
            t,
        )
        cand = m_city.group(1) if m_city else ""
        skip_words = ("今天", "明天", "后天", "现在", "当前", "目前", "最近", "外面", "室外", "当地", "本地", "这里", "咱们", "咱这", "这边", "明天会", "今天会", "请问", "一下", "查查", "看看", "帮我")
        if cand and cand not in skip_words and not any(sw in cand for sw in ("今天", "明天", "后天", "现在", "一下", "帮我", "请问", "怎么样", "如何")):
            try:
                client = _get_http_client()
                gr = await client.get(
                    "https://geocoding-api.open-meteo.com/v1/search",
                    params={"name": cand, "count": 1, "language": "zh", "format": "json"},
                    timeout=5.0,
                )
                if gr.status_code == 200:
                    results = gr.json().get("results") or []
                    if results:
                        city = results[0].get("name") or cand
                        coords = (float(results[0]["latitude"]), float(results[0]["longitude"]))
            except Exception as e:
                print(f"[weather] geocode failed for {cand}: {e}", flush=True)

    if coords is None:
        city = default_city
        coords = _CITY_COORDS.get(default_city, (39.9354, 119.6005))

    lat, lon = coords

    # Tier 1: MET Norway (reliable from cloud datacenters with custom User-Agent)
    met_ans = await _fetch_weather_metno(lat, lon, day_idx, city, day_label)
    if met_ans:
        return met_ans

    # Tier 2: Open-Meteo
    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,wind_direction_10m,relative_humidity_2m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,wind_speed_10m_max",
        "timezone": "Asia/Shanghai",
        "forecast_days": 3,
    }
    data = None
    try:
        client = _get_http_client()
        r = await client.get(url, params=params, timeout=6.0)
        if r.status_code == 200:
            data = r.json()
        else:
            print(f"[weather] open-meteo HTTP {r.status_code}", flush=True)
    except Exception as e:
        print(f"[weather] open-meteo failed: {e}", flush=True)

    if data and "daily" in data:
        daily = data["daily"]
        codes = daily.get("weather_code") or []
        tmaxs = daily.get("temperature_2m_max") or []
        tmins = daily.get("temperature_2m_min") or []
        pprobs = daily.get("precipitation_probability_max") or []
        wmaxs = daily.get("wind_speed_10m_max") or []

        idx = min(day_idx, max(0, len(codes) - 1))
        desc = _WMO_CN.get(int(codes[idx]), "多云") if codes else "多云"
        tmax_s = _fmt_temp_cn(tmaxs[idx]) if idx < len(tmaxs) else ""
        tmin_s = _fmt_temp_cn(tmins[idx]) if idx < len(tmins) else ""
        pprob = int(pprobs[idx]) if idx < len(pprobs) and pprobs[idx] is not None else 0

        if day_idx == 0 and "current" in data:
            cur = data["current"]
            cur_t = _fmt_temp_cn(cur.get("temperature_2m", 0.0))
            cur_desc = _WMO_CN.get(int(cur.get("weather_code", 0)), desc)
            wdir = _wind_dir_cn(float(cur.get("wind_direction_10m", 0.0)))
            wlvl = _wind_level_cn(float(cur.get("wind_speed_10m", 0.0)))
            parts = [
                f"{city}今天{cur_desc}，现在 {cur_t}，最高 {tmax_s}，最低 {tmin_s}，{wdir} {wlvl} 级"
            ]
            if pprob >= 40:
                parts.append(f"降水概率百分之{pprob}，出门记得带伞")
            elif tmaxs and tmaxs[0] <= 5:
                parts.append("天气较冷，出门注意添衣保暖")
            elif tmaxs and tmaxs[0] >= 30:
                parts.append("气温较高，注意防晒补水")
            return "，".join(parts) + "。"

        wlvl = _wind_level_cn(float(wmaxs[idx])) if idx < len(wmaxs) else 2
        parts = [f"{city}{day_label}{desc}，最高 {tmax_s}，最低 {tmin_s}，风力约 {wlvl} 级"]
        if pprob >= 40:
            parts.append(f"降水概率百分之{pprob}，建议带伞")
        elif tmins and tmins[idx] <= 0:
            parts.append("早晚气温偏低，注意保暖")
        return "，".join(parts) + "。"

    # Tier 3: wttr.in fallback
    wttr_ans = await _fetch_weather_wttr(lat, lon, day_idx, city, day_label)
    if wttr_ans:
        return wttr_ans

    # Tier 4: Return None so server.py seamlessly falls through to Live Web Search + DeepSeek!
    return None


# =============================================================================
# Free Real-Time Web Search (Google News RSS + Bing Web RSS + optional Tavily)
# =============================================================================

_SEARCH_SKIP_KWS = (
    "帮我写", "写一份", "写一段", "起草", "润色", "改写", "翻译成", "翻译一下",
    "周报", "汇报材料", "会议纪要", "请示", "高情商回复", "回复话术",
)

_SEARCH_TRIGGER_KWS = (
    "搜一下", "搜索", "联网", "网上查", "查一下", "查查", "帮我查", "最新", "最近",
    "今天", "今日", "明天", "昨天", "现在", "目前", "今年", "明年", "近期", "实时",
    "新闻", "头条", "热点", "动态", "公告", "政策", "通知", "发布", "放假", "调休",
    "节假日", "限号", "限行", "油价", "金价", "黄金", "股价", "股市", "大盘", "上证",
    "汇率", "美元", "欧元", "日元", "比特币", "行情", "价格", "多少钱", "涨了", "跌了",
    "比分", "赛程", "比赛", "冠军", "票房", "上映", "电影", "高铁", "火车", "航班",
    "营业时间", "几点开门", "地址", "官网", "怎么去", "是谁", "是什么", "怎么样",
    "2025", "2026", "2027", "国家电网", "秦皇岛", "河北", "电价", "峰谷",
)


def needs_web_search(text: str) -> bool:
    t = str(text or "").strip()
    if not t or len(t) < 2:
        return False
    if any(k in t for k in ("搜一下", "搜索", "联网", "网上查")):
        return True
    if any(k in t for k in _SEARCH_SKIP_KWS):
        return False
    return any(k in t for k in _SEARCH_TRIGGER_KWS)


def _clean_search_query(text: str) -> str:
    q = re.sub(
        r"^(请|麻烦|帮我|给我|请问|上网|联网|在线)?(搜一下|搜索一下|搜索|查一下|查一查|查查|查询|看看|问一下|告诉我)?",
        "",
        str(text or "").strip(),
    )
    q = re.sub(r"(是多少|多少钱|什么价格|一克多少|怎么样|如何|有哪些|有什么|一下|啊|呢|吗|吧)", " ", q)
    q = re.sub(r"今天[的]?", "今日 ", q)
    q = re.sub(r"\s+", " ", q).strip(" ，。！？?!：:的")
    if "金价" in q or "黄金" in q:
        q = "今日金价 黄金价格 品牌金店"
    return q or str(text or "").strip()


def _strip_html(s: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", str(s or ""))
    txt = txt.replace("&nbsp;", " ").replace("&amp;", "&").replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">")
    return re.sub(r"\s+", " ", txt).strip()


async def _fetch_gnews_rss(query: str, max_items: int = 5) -> List[str]:
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
    try:
        client = _get_http_client()
        r = await client.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; EchoEarWorkHub/1.0)"},
            timeout=6.0,
        )
        if r.status_code != 200 or not r.text:
            return []
        root = ET.fromstring(r.text)
        out: List[str] = []
        for it in root.findall(".//item")[:max_items]:
            title = _strip_html(it.findtext("title") or "")
            pub = (it.findtext("pubDate") or "").strip()[:16]
            if title:
                out.append(f"[新闻 {pub}] {title}" if pub else f"[新闻] {title}")
        return out
    except Exception as e:
        print(f"[web_search] gnews failed: {e}", flush=True)
        return []


async def _fetch_bing_rss(query: str, max_items: int = 4) -> List[str]:
    url = f"https://www.bing.com/search?format=rss&mkt=zh-CN&setlang=zh-Hans&q={urllib.parse.quote(query)}"
    try:
        client = _get_http_client()
        r = await client.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; EchoEarWorkHub/1.0)"},
            timeout=6.0,
        )
        if r.status_code != 200 or not r.text:
            return []
        root = ET.fromstring(r.text)
        out: List[str] = []
        # Extract meaningful Chinese tokens from query to drop unrelated Bing spam
        q_tokens = [tok for tok in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9]{2,}", query)]
        for it in root.findall(".//item")[: max_items + 4]:
            title = _strip_html(it.findtext("title") or "")
            desc = _strip_html(it.findtext("description") or "")
            combined = f"{title} {desc}"
            if q_tokens and not any(tok[:2] in combined for tok in q_tokens):
                continue
            snippet = f"{title}：{desc[:140]}" if desc else title
            if snippet:
                out.append(f"[网页] {snippet}")
            if len(out) >= max_items:
                break
        return out
    except Exception as e:
        print(f"[web_search] bing failed: {e}", flush=True)
        return []


async def _fetch_tavily(query: str, api_key: str) -> List[str]:
    try:
        client = _get_http_client()
        r = await client.post(
            "https://api.tavily.com/search",
            json={
                "api_key": api_key,
                "query": query,
                "search_depth": "basic",
                "include_answer": True,
                "max_results": 4,
            },
            timeout=7.0,
        )
        if r.status_code != 200:
            return []
        data = r.json()
        out: List[str] = []
        if data.get("answer"):
            out.append(f"[直达摘要] {str(data['answer'])[:260]}")
        for item in (data.get("results") or [])[:4]:
            t = str(item.get("title") or "").strip()
            c = str(item.get("content") or "").strip()[:160]
            if t or c:
                out.append(f"[网页] {t}：{c}")
        return out
    except Exception as e:
        print(f"[web_search] tavily failed: {e}", flush=True)
        return []


async def web_search_context(user_text: str, cfg: Dict) -> str:
    """
    Runs fast parallel real-time web search and returns a compact Chinese context block
    for DeepSeek LLM to synthesize into a concise spoken answer.
    """
    llm_cfg = cfg.get("llm", {})
    if llm_cfg.get("enable_web_search", True) is False:
        return ""
    if not needs_web_search(user_text):
        return ""

    query = _clean_search_query(user_text)
    if not query:
        return ""

    tavily_key = (llm_cfg.get("tavily_api_key") or os.environ.get("TAVILY_API_KEY") or "").strip()
    if tavily_key:
        tav = await _fetch_tavily(query, tavily_key)
        if tav:
            return "\n".join(tav)

    gnews_res, bing_res = await asyncio.gather(
        _fetch_gnews_rss(query, max_items=5),
        _fetch_bing_rss(query, max_items=4),
        return_exceptions=True,
    )
    lines: List[str] = []
    if isinstance(gnews_res, list):
        lines.extend(gnews_res)
    if isinstance(bing_res, list):
        lines.extend(bing_res)

    if not lines:
        return ""
    return "\n".join(lines[:7])
