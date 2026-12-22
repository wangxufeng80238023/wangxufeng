import csv
import io
import re
from typing import Any, Dict, List, Optional, Tuple

CN_DIGIT_MAP = {
    "零": "0", "〇": "0", "洞": "0",
    "一": "1", "幺": "1", "壹": "1",
    "二": "2", "两": "2", "贰": "2",
    "三": "3", "叁": "3",
    "四": "4", "肆": "4",
    "五": "5", "伍": "5",
    "六": "6", "陆": "6",
    "七": "7", "拐": "7", "柒": "7",
    "八": "8", "捌": "8",
    "九": "9", "勾": "9", "玖": "9",
}

_CN_DIGIT_CHARS = "".join(CN_DIGIT_MAP.keys())
_DIGIT_RUN_RE = re.compile(rf"[0-9{_CN_DIGIT_CHARS}][0-9{_CN_DIGIT_CHARS}\s\-—–·]*")


def normalize_phone_digits(raw: str) -> str:
    """Extracts ASCII digits and converts Chinese spoken digits into pure digits."""
    out = []
    for ch in str(raw or ""):
        if ch.isdigit():
            out.append(ch)
        elif ch in CN_DIGIT_MAP:
            out.append(CN_DIGIT_MAP[ch])
    return "".join(out)


def split_phone_numbers(raw: str) -> List[str]:
    """Splits a phone field that may contain multiple numbers like '2154、2119' or '2154 / 2119'."""
    s = str(raw or "").strip()
    if not s or s == "0":
        return []
    parts = re.split(r"[、/;,，|]+", s)
    nums: List[str] = []
    for p in parts:
        d = normalize_phone_digits(p)
        if len(d) >= 3 and d not in nums:
            nums.append(d)
    return nums


def normalize_phone_storage(raw: str) -> str:
    """Normalizes single or multiple phone numbers for clean storage ('2154 / 2119')."""
    nums = split_phone_numbers(raw)
    if nums:
        return " / ".join(nums)[:28]
    s = str(raw or "").strip()
    if s in ("", "0", "-", "无", "暂无"):
        return ""
    return "".join(ch for ch in s if ch.isdigit() or ch in "+-/ ")[:28].strip()


def extract_query_phone_digits(raw: str) -> str:
    """Extracts the longest contiguous digit run from a free-form voice/text query.
    Avoids stitching scattered helper words like '一下' + '二部' into fake phone digits.
    """
    cleaned = re.sub(r"(查一下|找一下|问一下|看一下|打一下|一下)", " ", str(raw or ""))
    best = ""
    for m in _DIGIT_RUN_RE.finditer(cleaned):
        d = normalize_phone_digits(m.group(0))
        if len(d) > len(best):
            best = d
    return best


def _format_single_phone(d: str) -> str:
    if len(d) == 11 and d.startswith("1"):
        return f"{d[:3]} {d[3:7]} {d[7:]}"
    if len(d) == 8:
        return f"{d[:4]} {d[4:]}"
    if len(d) == 10 and d.startswith("400"):
        return f"{d[:3]} {d[3:6]} {d[6:]}"
    return d


def format_phone_display(phone: str) -> str:
    """Formats single or multi-phone values cleanly for UI display."""
    nums = split_phone_numbers(phone)
    if not nums:
        s = str(phone or "").strip()
        return s if s and s != "0" else "暂未登记"
    return " / ".join(_format_single_phone(d) for d in nums)


def _format_single_spoken(d: str) -> str:
    if len(d) == 11 and d.startswith("1"):
        return f"{' '.join(d[:3])}，{' '.join(d[3:7])}，{' '.join(d[7:])}"
    return " ".join(d)


def format_phone_spoken(phone: str) -> str:
    """Formats phone digits with natural pauses so TTS reads each digit clearly."""
    nums = split_phone_numbers(phone)
    if not nums:
        return "暂未登记"
    return "，或者 ".join(_format_single_spoken(d) for d in nums)


def _clean_dept_names(header: str) -> Tuple[str, str]:
    """From '办公室(党委办公室)（共11人）' returns ('办公室', '办公室(党委办公室)')."""
    full = re.sub(r"[（(]\s*共\s*\d+\s*人\s*[）)]", "", header).strip()
    short = re.sub(r"[（(][^（）()]*[）)]", "", full).strip() or full
    return short, full


def _compose_note(dept_short: str, office: str, title: str, room: str) -> str:
    parts: List[str] = []
    if dept_short:
        parts.append(dept_short)
    if office and office != "部门领导":
        parts.append(office)
    if title:
        # Shorten overly verbose titles for the 360px circular screen while keeping searchable title field
        t_disp = title.replace("（经理）", "").replace("（副经理）", "")
        parts.append(t_disp)
    if room and room != "0":
        parts.append(f"{room}室" if room.isdigit() else room)
    return "·".join(parts)[:42]


def parse_org_csv_text(raw_text: str) -> List[Dict[str, str]]:
    """Parses organization CSV exports with sections like:
      办公室(党委办公室)（共11人）,,,,,,
      返回组织机构,,,,,,
      序号,处室,职务,姓名,电话,房间,Email
      1,部门领导,主任,胡志文,2031,903,hu.zhiw@...
    """
    results: List[Dict[str, str]] = []
    dept_short = ""
    dept_full = ""
    current_office = ""
    in_table = False

    reader = csv.reader(io.StringIO(str(raw_text or "")))
    for row in reader:
        cells = [c.strip() for c in row]
        if not any(cells):
            continue
        first = cells[0]
        if first == "返回组织机构":
            continue
        if first == "序号" and len(cells) >= 5 and "姓名" in cells:
            in_table = True
            continue
        # Department header row: e.g. '办公室(党委办公室)（共11人）,,,,,,'
        if ("共" in first and "人" in first) or (
            not first.isdigit() and len([c for c in cells if c]) == 1 and len(first) >= 2
        ):
            dept_short, dept_full = _clean_dept_names(first)
            current_office = ""
            in_table = False
            continue

        if not in_table or not first.isdigit() or len(cells) < 5:
            continue

        office_raw = cells[1] if len(cells) > 1 else ""
        title_raw = cells[2] if len(cells) > 2 else ""
        name_raw = cells[3] if len(cells) > 3 else ""
        phone_raw = cells[4] if len(cells) > 4 else ""
        room_raw = cells[5] if len(cells) > 5 else ""
        email_raw = cells[6].rstrip(";") if len(cells) > 6 else ""

        # Strip accidental internal whitespace from Chinese names ('徐 强' -> '徐强')
        name = re.sub(r"\s+", "", name_raw)[:24]
        if not name:
            continue

        if office_raw:
            current_office = "" if office_raw == "部门领导" else office_raw
        effective_office = office_raw if office_raw == "部门领导" else current_office

        phone = normalize_phone_storage(phone_raw)
        room = "" if room_raw in ("", "0") else room_raw[:12]
        note = _compose_note(dept_short, effective_office, title_raw, room)

        results.append(
            {
                "name": name,
                "phone": phone,
                "note": note,
                "dept": dept_full[:48],
                "office": effective_office[:24],
                "title": title_raw[:32],
                "room": room,
                "email": email_raw[:64],
            }
        )
    return results


def parse_batch_contacts_text(raw_text: str) -> List[Dict[str, str]]:
    """
    Auto-detects company org CSV format OR simple multi-line pasted contacts:
      王总, 13800138000, 市场部
      张经理 13912345678 大客户
      李明\t13700001234
    """
    text = str(raw_text or "")
    if "序号,处室,职务,姓名,电话" in text or "序号，处室，职务，姓名，电话" in text:
        org_rows = parse_org_csv_text(text.replace("，", ","))
        if org_rows:
            return org_rows

    results: List[Dict[str, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in re.split(r"[,，\t|]+|\s+", line) if p.strip()]
        if len(parts) < 2:
            continue
        phone_idx = -1
        for i, p in enumerate(parts):
            d = normalize_phone_digits(p)
            if len(d) >= 3 and len(d) >= len(p) * 0.5:
                phone_idx = i
                break
        if phone_idx < 0:
            continue
        phone = normalize_phone_storage(parts[phone_idx])
        others = [p for i, p in enumerate(parts) if i != phone_idx]
        name = re.sub(r"\s+", "", others[0])[:24] if others else "联系人"
        note = " ".join(others[1:])[:42] if len(others) > 1 else ""
        results.append({"name": name, "phone": phone, "note": note})
    return results


def _compact(s: str) -> str:
    return re.sub(r"[\s·•、,，()（）\-—_]+", "", str(s or "")).lower()


def _contact_search_blob(c: Dict[str, Any]) -> str:
    return _compact(
        "".join(
            [
                str(c.get("dept", "")),
                str(c.get("office", "")),
                str(c.get("title", "")),
                str(c.get("note", "")),
                str(c.get("room", "")),
            ]
        )
    )


def search_contacts(contacts: List[Dict[str, Any]], query: str) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Bidirectional smart search:
      - Room query (e.g. '903室是谁') -> matches room number first!
      - Digits >= 3 (ASCII or Chinese spoken digits) -> reverse lookup across all sub-phones (exact > tail > contains > room fallback)!
      - Otherwise -> forward lookup (exact name > dept+name combo > partial name > dept+title > dept/office/note)!
    Returns (mode: "reverse"|"forward", matched_contacts).
    """
    q_raw = str(query or "").strip()
    digits = extract_query_phone_digits(q_raw)

    if len(digits) >= 3:
        wants_room = any(k in q_raw for k in ("室", "房间", "屋"))
        room_hits = [c for c in contacts if str(c.get("room", "")).strip() == digits]
        if wants_room and room_hits:
            return "reverse", room_hits

        exact: List[Dict[str, Any]] = []
        tail: List[Dict[str, Any]] = []
        contains: List[Dict[str, Any]] = []
        for c in contacts:
            subs = split_phone_numbers(c.get("phone", ""))
            if not subs:
                continue
            if any(sd == digits for sd in subs):
                exact.append(c)
            elif any(sd.endswith(digits) for sd in subs):
                tail.append(c)
            elif any(digits in sd for sd in subs):
                contains.append(c)
        phone_hits = exact + tail + contains
        if phone_hits:
            return "reverse", phone_hits
        if room_hits:
            return "reverse", room_hits
        return "reverse", []

    # Forward search by name, dept+name, dept+title, or dept/office/note
    q_clean = re.sub(
        r"(帮我|请|麻烦|请问|一下|查一下|查询|查查|查|找一下|找|看看|问一下|告诉我|的|办公电话|电话号码|手机号|电话|号码|座机|分机号|分机|内线|是多少|是啥|是谁|机主是谁|机主|是谁的|尾号|在哪个部门|哪个部门|几号房间)",
        "",
        q_raw,
    ).strip(" ，。？！?!：:")
    if not q_clean:
        q_clean = q_raw

    q_cmp = _compact(q_clean)
    if not q_cmp:
        return "forward", []

    exact_name: List[Dict[str, Any]] = []
    dept_and_name: List[Dict[str, Any]] = []
    partial_name: List[Dict[str, Any]] = []
    exact_title_note: List[Dict[str, Any]] = []
    note_match: List[Dict[str, Any]] = []

    wants_chief_not_deputy = (
        ("主任" in q_cmp and "副主任" not in q_cmp and "助理" not in q_cmp)
        or ("经理" in q_cmp and "副经理" not in q_cmp)
    )

    for c in contacts:
        name = str(c.get("name", "")).strip()
        n_cmp = _compact(name)
        blob = _contact_search_blob(c)
        title_str = str(c.get("title", ""))

        if n_cmp and q_cmp == n_cmp:
            exact_name.append(c)
            continue

        # Dept/Note + Exact Name combo (e.g., '安全监察部王松', '北戴河王松')
        if len(n_cmp) >= 2 and n_cmp in q_cmp:
            rem = q_cmp.replace(n_cmp, "", 1)
            if rem and rem in blob:
                dept_and_name.append(c)
            else:
                partial_name.append(c)
            continue

        if n_cmp and q_cmp in n_cmp:
            partial_name.append(c)
            continue

        # Direct compact substring against dept+office+title+note (e.g., '办公室主任', '人力资源部', '规划研究室')
        if q_cmp in blob:
            if wants_chief_not_deputy:
                is_deputy = ("副主任" in title_str) or ("副经理" in title_str) or ("助理" in title_str)
                if not is_deputy:
                    exact_title_note.append(c)
                else:
                    note_match.append(c)
            else:
                note_match.append(c)
            continue

        # Split composite queries like '发展策划部主任' / '办公室副主任' / '信息通信分公司经理'
        m_role = re.match(r"^(.+?)(副主任|主任助理|主任|副经理|经理|书记|安全总监|四级职员|五级职员)$", q_cmp)
        if m_role:
            dept_part, role_part = m_role.group(1), m_role.group(2)
            if dept_part and dept_part in blob:
                t_cmp = _compact(title_str) or _compact(c.get("note", ""))
                if role_part in t_cmp:
                    if role_part in ("主任", "经理") and (f"副{role_part}" in t_cmp or "助理" in t_cmp):
                        note_match.append(c)
                    else:
                        exact_title_note.append(c)
                    continue

    # When user explicitly specified dept + name (e.g. '北戴河王松'), return that exact disambiguated match!
    if dept_and_name:
        return "forward", dept_and_name
    ordered = exact_name + partial_name + exact_title_note + note_match
    return "forward", ordered


def _spoken_person_brief(c: Dict[str, Any]) -> str:
    name = str(c.get("name", "联系人"))
    note = str(c.get("note", ""))
    phone = str(c.get("phone", ""))
    phone_sp = format_phone_spoken(phone) if phone else "暂未登记"
    note_part = f"（{note}）" if note else ""
    if phone:
        return f"{name}{note_part}，电话 {phone_sp}"
    return f"{name}{note_part}，暂未登记电话"


def try_handle_phone_voice_query(
    user_text: str, contacts: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """
    Detects voice phonebook intents:
      - Forward: '查一下胡志文的电话' / '办公室主任电话' / '安全监察部王松分机'
      - Reverse: '2031是谁' / '尾号八零零零是谁打的' / '3123是谁' / '903室是谁'
      - Direct person lookup: '胡志文是谁' / '胡志文在哪个部门' (only if exact name exists in phonebook!)
    Returns None if the utterance is NOT a phonebook query (so LLM handles it).
    """
    txt = str(user_text or "").strip()
    if not txt:
        return None

    digits = extract_query_phone_digits(txt)
    has_phone_kw = any(
        k in txt
        for k in (
            "电话", "手机", "号码", "尾号", "机主", "座机", "分机", "内线",
            "谁打的", "是谁的号", "通讯录", "电话本", "室是谁", "房间是谁",
        )
    )
    is_reverse_who = len(digits) >= 4 and any(k in txt for k in ("是谁", "机主", "哪位", "谁的", "谁打", "查", "哪"))
    is_person_info = any(k in txt for k in ("是谁", "哪个部门", "在几楼", "几号房间", "查一下", "找一下"))

    if not has_phone_kw and not is_reverse_who:
        if is_person_info:
            mode_chk, m_chk = search_contacts(contacts, txt)
            # Only intercept general 'XX是谁' when an exact person name in our phonebook matches!
            q_clean = re.sub(r"(帮我|请|一下|查一下|找一下|是谁|在哪个部门|哪个部门|的)", "", txt).strip(" ，。？！?!")
            if mode_chk == "forward" and m_chk and _compact(m_chk[0].get("name", "")) == _compact(q_clean):
                pass
            else:
                return None
        else:
            return None

    mode, matches = search_contacts(contacts, txt)
    if matches:
        top = matches[0]
        name = str(top.get("name", "联系人"))
        phone = str(top.get("phone", ""))
        note = str(top.get("note", ""))
        phone_fmt = format_phone_display(phone)
        phone_spoken = format_phone_spoken(phone)

        card_name = name
        card_note = note

        if mode == "reverse":
            wants_room = any(k in txt for k in ("室", "房间", "屋"))
            top_nums = split_phone_numbers(phone)
            is_exact_short = len(digits) <= 5 and digits in top_nums
            if len(matches) == 1:
                note_part = f"，{note}" if note else ""
                if wants_room and str(top.get("room", "")) == digits:
                    ph_part = f"，电话 {phone_spoken}" if phone else ""
                    reply = f"{digits}室是{name}{note_part}{ph_part}。"
                elif is_exact_short:
                    reply = f"分机 {' '.join(digits)} 是{name}{note_part}。"
                else:
                    reply = f"号码 {digits} 的机主是{name}{note_part}，完整号码 {phone_spoken}。"
            else:
                names_joined = "、".join(str(m.get("name", "")) for m in matches[:4])
                card_name = " / ".join(str(m.get("name", "")) for m in matches[:2])
                if len(matches) > 2:
                    card_name += f" 等{len(matches)}人"
                same_dept = len({str(m.get("dept", "")) for m in matches[:4]}) == 1
                dept_hint = f"（{matches[0].get('note', '')}）" if same_dept and matches[0].get("note") else ""
                if is_exact_short:
                    reply = f"分机 {' '.join(digits)} 是{names_joined}共用{dept_hint}。"
                else:
                    reply = f"找到 {len(matches)} 位匹配 {digits} 的联系人：{names_joined}。第一位是{name}，号码 {phone_spoken}。"
        else:
            # Forward lookup: handle homonyms or multi-person matches (e.g. two '王松' or '办公室副主任')
            same_name_cnt = sum(1 for m in matches if m.get("name") == name)
            if same_name_cnt >= 2 or (len(matches) > 1 and same_name_cnt == 0):
                # Multiple distinct people matched (homonyms or department/role query)
                top_briefs = "；".join(_spoken_person_brief(m) for m in matches[:3])
                more = f"，共 {len(matches)} 人" if len(matches) > 3 else ""
                reply = f"找到 {len(matches)} 位匹配：{top_briefs}{more}。"
                card_note = f"{note} (共{len(matches)}位)" if note else f"共{len(matches)}位匹配"
            elif not phone:
                note_part = f"（{note}）" if note else ""
                reply = f"{name}{note_part}暂未登记电话号码。"
            else:
                note_part = f"（{note}）" if note else ""
                reply = f"{name}{note_part}的电话是 {phone_spoken}，已显示在屏幕上并复制到剪贴板。"

        return {
            "found": True,
            "mode": mode,
            "query": txt,
            "name": card_name[:24],
            "phone": phone,
            "phone_fmt": phone_fmt,
            "note": card_note[:42],
            "match_count": len(matches),
            "reply": reply,
            "clipboard_text": phone if (mode == "forward" and phone) else f"{card_name} {phone}".strip(),
        }

    # Not found in local phonebook
    if mode == "reverse":
        reply = f"电话本里没有找到包含 {digits} 的记录，你可以在 Mac 控制台添加该联系人。"
    else:
        reply = f"电话本里没有找到相关联系人，你可以在 Mac 控制台（localhost:8765）录入。"
    return {
        "found": False,
        "mode": mode,
        "query": txt,
        "name": "未找到联系人",
        "phone": digits if mode == "reverse" else "",
        "phone_fmt": format_phone_display(digits) if mode == "reverse" else "请先在 Mac 录入",
        "note": txt[:28],
        "match_count": 0,
        "reply": reply,
        "clipboard_text": "",
    }
