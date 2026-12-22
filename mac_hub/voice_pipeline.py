import base64
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import httpx

CST = timezone(timedelta(hours=8))
FFMPEG_BIN = "/opt/homebrew/bin/ffmpeg" if os.path.exists("/opt/homebrew/bin/ffmpeg") else (shutil.which("ffmpeg") or "ffmpeg")
APPLE_ASR_BIN = str(Path(__file__).resolve().parent / "apple_asr")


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
            edge_bin = shutil.which("edge-tts")
            cmd = (
                [edge_bin, "--voice", voice, "--rate=+8%", "--text", clean, "--write-media", mp3_path]
                if edge_bin
                else [sys.executable, "-m", "edge_tts", "--voice", voice, "--rate=+8%", "--text", clean, "--write-media", mp3_path]
            )
            proc = subprocess.run(cmd, capture_output=True, timeout=18.0)
            if proc.returncode == 0 and os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 100:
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
        try:
            url = whisper_url if whisper_url.endswith("/audio/transcriptions") else f"{whisper_url}/audio/transcriptions"
            form_data = {"model": whisper_model}
            if "whisper" in whisper_model.lower():
                form_data["language"] = "zh"
            async with httpx.AsyncClient(timeout=20.0) as client:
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
                return "", "未识别到清晰语音，请再说一次"
            if mode == "whisper_api" or sys.platform != "darwin":
                return "", f"云端语音识别错误 {r.status_code}: {r.text[:80]}"
        except Exception as e:
            if mode == "whisper_api" or sys.platform != "darwin":
                return "", f"云端语音识别异常: {e}"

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
            async with httpx.AsyncClient(timeout=30.0) as client:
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
                r.raise_for_status()
                data = r.json()
                reply = data["choices"][0]["message"]["content"].strip()
                return (reply or "好的。"), None
    except httpx.HTTPStatusError as e:
        detail = e.response.text[:160]
        return f"模型接口返回错误 {e.response.status_code}，请检查 API Key 或模型名。", detail
    except Exception as e:
        return "暂时无法连接你的模型接口，请检查网络或配置。", str(e)


def try_parse_voice_meeting_command(text: str) -> Optional[Tuple[str, int, int]]:
    """
    Quickly detects voice commands like '添加一个15点半的产品评审' or '提醒我10分钟后开会'.
    Returns (title, start_epoch, duration_min) or None.
    """
    if not any(k in text for k in ("会议", "开会", "日程", "提醒我", "加个日程", "添加日程")):
        return None
    now = datetime.now(CST)
    # Pattern 1: relative minutes ("10分钟后...")
    m_rel = re.search(r"(\d+)\s*分钟后", text)
    if m_rel:
        mins = max(1, int(m_rel.group(1)))
        title = re.sub(r".*?分钟后[的]?", "", text).strip(" ，。！？") or "提醒日程"
        return title[:24], int(time.time()) + mins * 60, 30

    # Pattern 2: clock time ("15点30", "下午3点半", "14:20")
    m_hm = re.search(r"(上午|下午|晚上)?\s*(\d{1,2})\s*(?:点|:|：)\s*(半|\d{1,2})?", text)
    if m_hm:
        ampm, h_str, min_str = m_hm.group(1), m_hm.group(2), m_hm.group(3)
        hh = int(h_str)
        mm = 30 if min_str == "半" else (int(min_str) if min_str and min_str.isdigit() else 0)
        if ampm in ("下午", "晚上") and 1 <= hh <= 11:
            hh += 12
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if target.timestamp() <= time.time():
                target = target.replace(day=target.day)  # keep same day or add 24h
                st = int(target.timestamp()) + 86400
            else:
                st = int(target.timestamp())
            title = re.sub(r"(帮我|请)?(添加|加|建|定|安排|提醒我).{0,12}?(分|半|点|后)[的]?", "", text).strip(" ，。！？")
            if not title or len(title) < 2:
                title = "会议日程"
            return title[:24], st, 30
    return None
