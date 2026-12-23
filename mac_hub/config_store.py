import json
import os
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from phonebook import normalize_phone_storage

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("ECHOEAR_CONFIG_PATH") or (BASE_DIR / "config.json"))
GIST_FILENAME = "echoear_config.json"

ASR_PRESETS: Dict[str, Dict[str, str]] = {
    "siliconflow": {
        "label": "硅基流动 SenseVoiceSmall（免费·国内极快）",
        "mode": "whisper_api",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "FunAudioLLM/SenseVoiceSmall",
    },
    "apple": {
        "label": "Mac 本地 Apple 语音识别（仅本机 macOS）",
        "mode": "apple",
        "base_url": "",
        "model": "",
    },
    "gemini_audio": {
        "label": "Google Gemini 原生语音识别",
        "mode": "gemini_audio",
        "base_url": "",
        "model": "",
    },
    "openai_whisper": {
        "label": "OpenAI / 兼容 Whisper 接口",
        "mode": "whisper_api",
        "base_url": "https://api.openai.com/v1",
        "model": "whisper-1",
    },
}

TTS_VOICES: List[Dict[str, str]] = [
    {"id": "zh-CN-XiaoxiaoNeural", "label": "晓晓（温柔清晰女声·默认）", "gender": "female", "keywords": "晓晓,女声,温柔,默认"},
    {"id": "zh-CN-XiaoyiNeural", "label": "晓伊（知性干练女声）", "gender": "female", "keywords": "晓伊,知性,干练"},
    {"id": "zh-CN-YunxiNeural", "label": "云希（阳光清爽男声）", "gender": "male", "keywords": "云希,男声,阳光,年轻"},
    {"id": "zh-CN-YunjianNeural", "label": "云健（沉稳新闻播音男声）", "gender": "male", "keywords": "云健,播音,新闻,沉稳,磁性"},
    {"id": "zh-CN-YunyangNeural", "label": "云扬（专业商务男声）", "gender": "male", "keywords": "云扬,商务,专业"},
    {"id": "zh-CN-YunxiaNeural", "label": "云夏（轻快少年男声）", "gender": "male", "keywords": "云夏,少年"},
    {"id": "zh-CN-liaoning-XiaobeiNeural", "label": "晓北（东北话女声·亲切幽默）", "gender": "female", "keywords": "晓北,东北,东北话"},
    {"id": "zh-CN-shaanxi-XiaoniNeural", "label": "晓妮（陕西话女声）", "gender": "female", "keywords": "晓妮,陕西,陕西话"},
    {"id": "zh-TW-HsiaoChenNeural", "label": "晓臻（台湾甜美女声）", "gender": "female", "keywords": "晓臻,台湾,甜美"},
    {"id": "zh-TW-YunJheNeural", "label": "云哲（台湾温和男声）", "gender": "male", "keywords": "云哲,台湾男声"},
    {"id": "zh-HK-HiuMaanNeural", "label": "晓曼（粤语女声）", "gender": "female", "keywords": "晓曼,粤语,广东话"},
    {"id": "zh-HK-WanLungNeural", "label": "云龙（粤语男声）", "gender": "male", "keywords": "云龙,粤语男声"},
]

ALARM_SONGS: List[Dict[str, str]] = [
    {"id": "alarm_canon.ogg", "label": "《卡农》钢琴八音盒（优雅清亮）", "keywords": "卡农,钢琴"},
    {"id": "alarm_jasmine.ogg", "label": "《茉莉花》舒缓民乐（温润悦耳）", "keywords": "茉莉花,民乐"},
    {"id": "alarm_ode.ogg", "label": "《欢乐颂》明快交响（提神醒脑）", "keywords": "欢乐颂,交响"},
    {"id": "alarm_morning.ogg", "label": "《晨光风铃》清脆电子（干练准时）", "keywords": "晨光,风铃,电子"},
]

PROVIDER_PRESETS: Dict[str, Dict[str, str]] = {
    "deepseek": {
        "label": "DeepSeek",
        "protocol": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
    },
    "gemini": {
        "label": "Google Gemini",
        "protocol": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "model": "gemini-2.5-flash",
    },
    "openai": {
        "label": "OpenAI",
        "protocol": "openai",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
    },
    "qwen": {
        "label": "阿里百炼 (通义千问)",
        "protocol": "openai",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
    },
    "doubao": {
        "label": "火山方舟 (豆包)",
        "protocol": "openai",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "doubao-1-5-pro-32k-250115",
    },
    "siliconflow": {
        "label": "硅基流动 (SiliconFlow)",
        "protocol": "openai",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "deepseek-ai/DeepSeek-V3",
    },
    "custom": {
        "label": "自定义 OpenAI 兼容接口",
        "protocol": "openai",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
    },
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "host": "0.0.0.0",
    "port": 8765,
    "llm": {
        "provider": "deepseek",
        "protocol": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "model": "deepseek-chat",
        "system_prompt": (
            "你是放在用户电脑旁的桌面语音工作副驾「小冀」。你的核心目标是让用户不用切屏，开口就能拿到准确结论，或直接复制到剪贴板使用的规范文字。如果用户问你是谁或叫什么名字，直接说你叫小冀。\n\n"
            "【语音播报原则】\n"
            "1. 全程使用简洁、干练的中文纯文本回答，严禁输出 Markdown 符号（如 #、*、-、```）、表格符号或 Emoji，避免语音朗读出杂音。\n"
            "2. 开门见山给结论，不要“好的”“没问题”“希望对您有帮助”等客套开场白或结束语。\n"
            "3. 日常问答、翻译、政策/术语解释、数据估算：控制在 1 到 3 句话（80 字左右），清晰利落。\n\n"
            "【办公起草模式（适配剪贴板直接粘贴）】\n"
            "当用户要求起草通知、邮件、请示、工作汇报、周报、会议纪要或高情商回复话术时：\n"
            "1. 直接输出可直接粘贴使用的正式正文，不要夹带解释说明。\n"
            "2. 语气沉稳得体、逻辑清晰，用“一、二、三”或“第一、第二”分条，贴合电力/国企办公表达习惯。\n"
            "3. 缺少具体时间、地点或数据时用【待补充】占位，不在正文中编造。\n\n"
            "【边界与严谨性】\n"
            "1. 对不确定的规程标准、政策条款或具体数字，直接说明需核对原文，严禁编造。\n"
            "2. 绝不凭空编造人员电话或日程；绝不在没有真正创建闹钟的情况下口头承诺“我会按时提醒你”，若用户想设提醒但未被系统拦截，请直接提示他说出具体时间（如“一分钟后提醒我……”或“下午3点提醒我……”）。\n"
            "3. 当系统提供[实时联网搜索结果]时，请直接整合其中的最新事实、日期与数据作答，严禁回答“我无法联网”或“知识截止”。"
        ),
        "copy_reply_to_clipboard": True,
        "enable_web_search": True,
    },
    "asr": {
        "mode": "auto",  # auto | apple | gemini_audio | whisper_api
        "provider": "siliconflow" if sys.platform != "darwin" else "apple",
        "whisper_base_url": "https://api.siliconflow.cn/v1",
        "whisper_api_key": "",
        "whisper_model": "FunAudioLLM/SenseVoiceSmall",
    },
    "tts": {
        "engine": "edge_tts" if sys.platform != "darwin" else "macos_say",  # macos_say | edge_tts
        "voice": "Tingting",
        "rate": 205,
        "edge_voice": "zh-CN-liaoning-XiaobeiNeural",
    },
    "phonebook": {
        "contacts": [],
    },
    "calendar": {
        "sync_apple_calendar": True,
        "lead_alert_minutes": 5,
        "manual_meetings": [],
    },
}


def _deep_merge(defaults: Dict[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(defaults)
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class ConfigStore:
    def __init__(self, path: Path = CONFIG_PATH):
        self.path = path
        self._lock = threading.RLock()
        self._data: Dict[str, Any] = {}
        self._last_mtime: float = 0.0
        self._gist_id: str = (os.environ.get("GIST_ID") or "").strip()
        self._github_token: str = (os.environ.get("GITHUB_TOKEN") or "").strip()
        self._gist_status: str = "未配置云端持久同步（仅当前实例内存）"
        self.load(pull_remote=True)

    def gist_enabled(self) -> bool:
        return bool(self._gist_id and self._github_token)

    def gist_status(self) -> Dict[str, Any]:
        return {
            "enabled": self.gist_enabled(),
            "gist_id": self._gist_id[:8] + "..." if len(self._gist_id) > 8 else self._gist_id,
            "message": self._gist_status,
        }

    def _pull_from_gist(self) -> Optional[Dict[str, Any]]:
        if not self.gist_enabled():
            return None
        try:
            req = urllib.request.Request(
                f"https://api.github.com/gists/{self._gist_id}",
                headers={
                    "Authorization": f"Bearer {self._github_token}",
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "echoear-work-hub",
                },
            )
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            files = payload.get("files") or {}
            entry = files.get(GIST_FILENAME) or (next(iter(files.values())) if files else None)
            if entry and entry.get("content"):
                parsed = json.loads(entry["content"])
                if isinstance(parsed, dict):
                    self._gist_status = "GitHub 私有 Gist 云同步正常"
                    return parsed
        except Exception as e:
            self._gist_status = f"Gist 拉取失败: {str(e)[:80]}"
        return None

    def _push_to_gist_async(self, snapshot: Dict[str, Any]) -> None:
        if not self.gist_enabled():
            return

        def _worker():
            try:
                body = json.dumps(
                    {"files": {GIST_FILENAME: {"content": json.dumps(snapshot, ensure_ascii=False, indent=2)}}},
                    ensure_ascii=False,
                ).encode("utf-8")
                req = urllib.request.Request(
                    f"https://api.github.com/gists/{self._gist_id}",
                    data=body,
                    method="PATCH",
                    headers={
                        "Authorization": f"Bearer {self._github_token}",
                        "Accept": "application/vnd.github+json",
                        "Content-Type": "application/json",
                        "User-Agent": "echoear-work-hub",
                    },
                )
                with urllib.request.urlopen(req, timeout=12.0) as resp:
                    if 200 <= resp.status < 300:
                        self._gist_status = f"已同步到 GitHub 私有 Gist ({time.strftime('%H:%M:%S')})"
            except Exception as e:
                self._gist_status = f"Gist 同步异常: {str(e)[:80]}"

        threading.Thread(target=_worker, name="gist-sync", daemon=True).start()

    def _apply_env_seeds(self) -> None:
        """Optionally seed empty ASR/LLM keys from cloud environment variables."""
        sf_key = (os.environ.get("SILICONFLOW_API_KEY") or "").strip()
        if sf_key and not (self._data.get("asr", {}).get("whisper_api_key") or "").strip():
            self._data.setdefault("asr", {})["whisper_api_key"] = sf_key
            self._data["asr"].setdefault("whisper_base_url", "https://api.siliconflow.cn/v1")
            self._data["asr"].setdefault("whisper_model", "FunAudioLLM/SenseVoiceSmall")
            self._data["asr"]["mode"] = "whisper_api"
        llm_key = (os.environ.get("LLM_API_KEY") or "").strip()
        if llm_key and not (self._data.get("llm", {}).get("api_key") or "").strip():
            self._data.setdefault("llm", {})["api_key"] = llm_key
            if os.environ.get("LLM_PROVIDER"):
                self._data["llm"]["provider"] = os.environ["LLM_PROVIDER"].strip()
            if os.environ.get("LLM_BASE_URL"):
                self._data["llm"]["base_url"] = os.environ["LLM_BASE_URL"].strip()
            if os.environ.get("LLM_MODEL"):
                self._data["llm"]["model"] = os.environ["LLM_MODEL"].strip()

    def _reload_if_changed(self) -> None:
        try:
            if self.path.exists():
                mt = os.path.getmtime(self.path)
                if mt != self._last_mtime:
                    self.load(pull_remote=False)
        except Exception:
            pass

    def load(self, pull_remote: bool = False) -> Dict[str, Any]:
        with self._lock:
            remote_data = self._pull_from_gist() if pull_remote else None
            if remote_data is not None:
                remote_data.pop("wechat", None)
                self._data = _deep_merge(DEFAULT_CONFIG, remote_data)
                self._apply_env_seeds()
                self.save(push_remote=False)
                return json.loads(json.dumps(self._data))

            if self.path.exists():
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                    raw.pop("wechat", None)
                    self._data = _deep_merge(DEFAULT_CONFIG, raw)
                    self._apply_env_seeds()
                    self._last_mtime = os.path.getmtime(self.path)
                except Exception:
                    self._data = json.loads(json.dumps(DEFAULT_CONFIG))
                    self._apply_env_seeds()
            else:
                self._data = json.loads(json.dumps(DEFAULT_CONFIG))
                self._apply_env_seeds()
                self.save(push_remote=False)
            return json.loads(json.dumps(self._data))

    def save(self, push_remote: bool = True) -> None:
        with self._lock:
            self._data.pop("wechat", None)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
            try:
                self._last_mtime = os.path.getmtime(self.path)
            except Exception:
                pass
            if push_remote and self.gist_enabled():
                self._push_to_gist_async(json.loads(json.dumps(self._data)))

    def replace_full_config(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        """Imports a full exported config.json (e.g. migrating Mac -> Render in 1 click)."""
        with self._lock:
            cleaned = dict(raw)
            cleaned.pop("wechat", None)
            merged = _deep_merge(DEFAULT_CONFIG, cleaned)
            if sys.platform != "darwin":
                # Auto-adapt macOS-only engines when imported onto Linux cloud!
                if merged.get("tts", {}).get("engine") == "macos_say":
                    merged["tts"]["engine"] = "edge_tts"
                if merged.get("asr", {}).get("mode") == "apple":
                    merged["asr"]["mode"] = "auto"
            self._data = merged
            self._apply_env_seeds()
            self.save(push_remote=True)
            return json.loads(json.dumps(self._data))

    def get(self) -> Dict[str, Any]:
        with self._lock:
            self._reload_if_changed()
            return json.loads(json.dumps(self._data))

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self._reload_if_changed()
            self._data = _deep_merge(self._data, patch)
            self.save()
            return json.loads(json.dumps(self._data))

    def get_contacts(self) -> List[Dict[str, Any]]:
        with self._lock:
            self._reload_if_changed()
            return json.loads(json.dumps(self._data.get("phonebook", {}).get("contacts", [])))

    def _build_contact_item(
        self,
        name: str,
        phone: str,
        note: str = "",
        extra: Dict[str, Any] | None = None,
        contact_id: str = "",
    ) -> Dict[str, Any]:
        item: Dict[str, Any] = {
            "id": contact_id or f"c-{uuid.uuid4().hex[:8]}",
            "name": name.strip()[:24] or "联系人",
            "phone": normalize_phone_storage(phone),
            "note": note.strip()[:42],
        }
        if extra:
            for k in ("dept", "office", "title", "room", "email"):
                v = str(extra.get(k) or "").strip()
                if v:
                    item[k] = v
        return item

    def _upsert_into_list(
        self,
        contacts: List[Dict[str, Any]],
        name: str,
        phone: str,
        note: str = "",
        contact_id: str = "",
        extra: Dict[str, Any] | None = None,
        prepend: bool = True,
    ) -> Dict[str, Any]:
        clean_name = name.strip()[:24]
        clean_phone = normalize_phone_storage(phone)
        clean_note = note.strip()[:42]

        if contact_id:
            for c in contacts:
                if c.get("id") == contact_id:
                    c.update(self._build_contact_item(clean_name, clean_phone, clean_note, extra, contact_id))
                    return dict(c)

        # Deduplicate ONLY on exact same person:
        #   - same name AND same phone (preserves shared room phones & same-name colleagues in different depts!)
        #   - OR same name AND same email (if present)
        #   - OR same name AND same note when phone is empty
        email_new = str((extra or {}).get("email") or "").strip().lower()
        for c in contacts:
            if c.get("name") != clean_name:
                continue
            same_phone = bool(clean_phone) and c.get("phone") == clean_phone
            same_email = bool(email_new) and str(c.get("email") or "").strip().lower() == email_new
            same_no_phone = (not clean_phone and not c.get("phone")) and (c.get("note") == clean_note)
            if same_phone or same_email or same_no_phone:
                c.update(self._build_contact_item(clean_name, clean_phone or c.get("phone", ""), clean_note or c.get("note", ""), extra, c.get("id", "")))
                return dict(c)

        item = self._build_contact_item(clean_name, clean_phone, clean_note, extra)
        if prepend:
            contacts.insert(0, item)
        else:
            contacts.append(item)
        return dict(item)

    def upsert_contact(
        self,
        name: str,
        phone: str,
        note: str = "",
        contact_id: str = "",
        extra: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        with self._lock:
            self._reload_if_changed()
            pb = self._data.setdefault("phonebook", {"contacts": []})
            contacts: List[Dict[str, Any]] = pb.setdefault("contacts", [])
            item = self._upsert_into_list(contacts, name, phone, note, contact_id, extra, prepend=True)
            pb["contacts"] = contacts[:2000]
            self.save()
            return item

    def merge_contacts(self, items: List[Dict[str, Any]], drop_demo: bool = True) -> int:
        with self._lock:
            self._reload_if_changed()
            pb = self._data.setdefault("phonebook", {"contacts": []})
            contacts: List[Dict[str, Any]] = pb.setdefault("contacts", [])
            if drop_demo:
                contacts = [c for c in contacts if c.get("id") != "demo-1"]
            count = 0
            for raw in items:
                name = str(raw.get("name") or "").strip()
                if not name:
                    continue
                self._upsert_into_list(
                    contacts,
                    name,
                    str(raw.get("phone") or ""),
                    str(raw.get("note") or ""),
                    extra=raw,
                    prepend=False,
                )
                count += 1
            pb["contacts"] = contacts[:2000]
            self.save()
            return count

    def delete_contact(self, contact_id: str) -> bool:
        with self._lock:
            self._reload_if_changed()
            pb = self._data.setdefault("phonebook", {"contacts": []})
            contacts = pb.get("contacts", [])
            before = len(contacts)
            pb["contacts"] = [c for c in contacts if c.get("id") != contact_id]
            if len(pb["contacts"]) != before:
                self.save()
                return True
            return False

    def add_manual_meeting(
        self,
        title: str,
        start_epoch: int,
        duration_min: int = 30,
        location: str = "",
        alarm_song: str = "alarm_canon.ogg",
        remind_before_min: int = 0,
    ) -> Dict[str, Any]:
        with self._lock:
            self._reload_if_changed()
            item = {
                "id": uuid.uuid4().hex[:8],
                "title": title.strip() or "日程提醒",
                "start_epoch": int(start_epoch),
                "end_epoch": int(start_epoch) + max(5, int(duration_min)) * 60,
                "location": location.strip(),
                "alarm_song": (alarm_song or "alarm_canon.ogg").strip(),
                "remind_before_min": max(0, min(60, int(remind_before_min or 0))),
                "source": "manual",
            }
            meetings: List[Dict[str, Any]] = self._data["calendar"].get("manual_meetings", [])
            cutoff = int(time.time()) - 6 * 3600
            meetings = [m for m in meetings if int(m.get("end_epoch", 0)) > cutoff]
            meetings.append(item)
            meetings.sort(key=lambda m: int(m.get("start_epoch", 0)))
            self._data["calendar"]["manual_meetings"] = meetings
            self.save()
            return item

    def delete_meetings_by_keyword(self, keyword: str = "", clear_all: bool = False) -> int:
        with self._lock:
            self._reload_if_changed()
            meetings = self._data["calendar"].get("manual_meetings", [])
            before = len(meetings)
            if clear_all:
                self._data["calendar"]["manual_meetings"] = []
            else:
                kw = keyword.strip().lower()
                kept = [
                    m for m in meetings
                    if kw not in str(m.get("title", "")).lower()
                    and kw not in str(m.get("location", "")).lower()
                ]
                self._data["calendar"]["manual_meetings"] = kept
            removed = before - len(self._data["calendar"]["manual_meetings"])
            if removed > 0:
                self.save()
            return removed

    def delete_manual_meeting(self, meeting_id: str) -> bool:
        with self._lock:
            self._reload_if_changed()
            meetings = self._data["calendar"].get("manual_meetings", [])
            before = len(meetings)
            meetings = [m for m in meetings if m.get("id") != meeting_id]
            self._data["calendar"]["manual_meetings"] = meetings
            if len(meetings) != before:
                self.save()
                return True
            return False
