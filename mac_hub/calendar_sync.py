import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

from config_store import ConfigStore

CST = timezone(timedelta(hours=8))

APPLESCRIPT_TODAY_EVENTS = r'''
set nowDate to current date
set startWindow to nowDate - (2 * hours)
set endWindow to nowDate + (24 * hours)
set outLines to {}
tell application "Calendar"
    repeat with c in calendars
        try
            set evs to (every event of c whose start date >= startWindow and start date <= endWindow)
            repeat with e in evs
                try
                    set sDate to start date of e
                    set eDate to end date of e
                    set sTitle to summary of e
                    set sLoc to ""
                    try
                        set sLoc to location of e
                        if sLoc is missing value then set sLoc to ""
                    end try
                    set isAllDay to allday event of e
                    if isAllDay is false then
                        set sEpoch to (sDate - (date "Thursday, January 1, 1970 at 08:00:00")) as integer
                        set eEpoch to (eDate - (date "Thursday, January 1, 1970 at 08:00:00")) as integer
                        set end of outLines to (sEpoch as string) & tab & (eEpoch as string) & tab & sTitle & tab & sLoc
                    end if
                end try
            end repeat
        end try
    end repeat
end tell
set AppleScript's text item delimiters to linefeed
return outLines as string
'''


def _fetch_apple_calendar_via_swift(helper_bin: Optional[str]) -> Optional[List[Dict]]:
    if not helper_bin:
        return None
    try:
        out = subprocess.check_output([helper_bin], text=True, timeout=6.0)
        data = json.loads(out)
        if isinstance(data, list):
            return data
    except Exception:
        return None
    return None


class CalendarSyncService:
    """
    Syncs upcoming meetings from macOS Apple Calendar (when permitted) + manual/voice meetings.
    """

    def __init__(
        self,
        config_store: ConfigStore,
        on_change: Callable[[], None],
        eventkit_bin: Optional[str] = None,
    ):
        self.config_store = config_store
        self.on_change = on_change
        self.eventkit_bin = eventkit_bin
        self._lock = threading.RLock()
        self._apple_events: List[Dict] = []
        self._last_sync_ok: bool = False
        self._last_sync_msg: str = "尚未同步"
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def sync_now(self) -> Dict:
        if sys.platform != "darwin":
            with self._lock:
                self._apple_events = []
                self._last_sync_ok = True
                self._last_sync_msg = "云端模式（通过网页或 EchoEar 语音添加会议日程）"
            return self.status()

        cfg = self.config_store.get().get("calendar", {})
        if not cfg.get("sync_apple_calendar", True):
            with self._lock:
                self._apple_events = []
                self._last_sync_ok = True
                self._last_sync_msg = "已关闭系统日历同步（仅显示手动日程）"
            self.on_change()
            return self.status()

        events: Optional[List[Dict]] = None
        if self.eventkit_bin:
            events = _fetch_apple_calendar_via_swift(self.eventkit_bin)

        if events is None:
            # Lightweight fallback via JXA (JavaScript for Automation) which handles UTC epochs accurately
            jxa = r'''
const cal = Application("Calendar");
const now = new Date();
const minT = now.getTime() - 2 * 3600 * 1000;
const maxT = now.getTime() + 24 * 3600 * 1000;
const out = [];
try {
  const cals = cal.calendars();
  for (let i = 0; i < cals.length; i++) {
    try {
      const evs = cals[i].events.whose({
        _and: [
          { startDate: { _greaterThanEquals: new Date(minT) } },
          { startDate: { _lessThanEquals: new Date(maxT) } }
        ]
      })();
      for (let j = 0; j < evs.length; j++) {
        try {
          const e = evs[j];
          if (e.alldayEvent()) continue;
          const st = Math.floor(e.startDate().getTime() / 1000);
          const et = Math.floor(e.endDate().getTime() / 1000);
          const loc = e.location() || "";
          out.push({
            id: "cal-" + st + "-" + j,
            title: String(e.summary() || "会议"),
            start_epoch: st,
            end_epoch: et > st ? et : st + 1800,
            location: String(loc),
            source: "apple_calendar"
          });
        } catch (_) {}
      }
    } catch (_) {}
  }
} catch (err) {
  JSON.stringify({error: String(err)});
}
JSON.stringify(out);
'''
            try:
                proc = subprocess.run(
                    ["osascript", "-l", "JavaScript", "-e", jxa],
                    capture_output=True,
                    text=True,
                    timeout=8.0,
                )
                if proc.returncode == 0 and proc.stdout.strip().startswith("["):
                    events = json.loads(proc.stdout.strip())
                    with self._lock:
                        self._apple_events = events
                        self._last_sync_ok = True
                        self._last_sync_msg = f"已同步 Apple 日历 ({len(events)} 项)"
                else:
                    err = (proc.stderr or proc.stdout or "").strip()[:120]
                    with self._lock:
                        self._last_sync_ok = False
                        self._last_sync_msg = f"未获取日历权限或 Calendar 未运行: {err}"
            except Exception as e:
                with self._lock:
                    self._last_sync_ok = False
                    self._last_sync_msg = f"日历同步跳过: {e}"
        else:
            with self._lock:
                self._apple_events = events
                self._last_sync_ok = True
                self._last_sync_msg = f"EventKit 已同步 ({len(events)} 项)"

        self.on_change()
        return self.status()

    def get_merged_meetings(self) -> List[Dict]:
        now = int(time.time())
        cfg = self.config_store.get().get("calendar", {})
        manual = cfg.get("manual_meetings", [])
        with self._lock:
            combined = list(self._apple_events) + list(manual)

        now_dt = datetime.fromtimestamp(now, tz=CST)
        today_ord = now_dt.date().toordinal()
        active: List[Dict] = []
        for m in combined:
            st = int(m.get("start_epoch", 0))
            et = int(m.get("end_epoch", st + 1800))
            if et <= now:
                continue
            st_dt = datetime.fromtimestamp(st, tz=CST)
            et_dt = datetime.fromtimestamp(et, tz=CST)
            day_diff = st_dt.date().toordinal() - today_ord
            if day_diff == 0:
                day_label = "今天"
            elif day_diff == 1:
                day_label = "明天"
            elif day_diff == 2:
                day_label = "后天"
            else:
                day_label = st_dt.strftime("%m/%d")
            item = {
                "id": str(m.get("id", f"m-{st}")),
                "title": str(m.get("title", "日程"))[:48],
                "start_epoch": st,
                "end_epoch": et,
                "day_label": day_label,
                "start_str": st_dt.strftime("%H:%M"),
                "end_str": et_dt.strftime("%H:%M"),
                "location": str(m.get("location", ""))[:32],
                "alarm_song": str(m.get("alarm_song") or "alarm_canon.ogg"),
                "remind_before_min": int(m.get("remind_before_min", 0) or 0),
                "source": str(m.get("source", "manual")),
                "in_progress": st <= now < et,
            }
            active.append(item)

        active.sort(key=lambda x: (x["start_epoch"], x["end_epoch"]))
        return active[:12]

    def status(self) -> Dict:
        with self._lock:
            return {
                "ok": self._last_sync_ok,
                "message": self._last_sync_msg,
                "apple_count": len(self._apple_events),
            }

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="calendar-sync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.sync_now()
            except Exception:
                pass
            self._stop.wait(90.0)
