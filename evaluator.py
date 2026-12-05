"""Evaluator：在寫進資料庫之前，檢查 Gemini（Generator）的解析結果合不合理。

架構：Planner（判斷意圖）→ Generator（產生欄位）→ Evaluator（本檔）→ 人工確認
・全部用程式規則檢查，不另外呼叫 AI，所以不花錢、結果穩定。
・沒通過時：先把問題回饋給 Gemini 重做一次；還是不對，就用規則修正或改問使用者。
"""
import re
from dataclasses import dataclass, field

from agent import ParseResult

# 時段用語 → 合理的小時範圍（含頭不含尾，可跨午夜）
PERIODS = {
    "早上": (4, 12), "上午": (4, 12), "早餐": (4, 11), "清晨": (4, 9),
    "中午": (11, 14), "午餐": (11, 14), "下午": (12, 18),
    "傍晚": (16, 20), "晚上": (17, 24), "晚餐": (17, 22), "睡前": (20, 26), "半夜": (0, 5),
}
PAST_WORDS = ("了", "過", "完")
NOT_TAKEN_WORDS = ("沒吃", "忘記", "忘了", "還沒", "好像", "不確定", "不知道有沒有")  # 沒吃或不確定有沒有吃
SMALL_UNITS_MAX = 10      # 顆、錠、包…一次最多幾個才算合理
LIQUID_UNITS = {"毫升", "ml", "ML", "cc", "c.c."}
LIQUID_MAX = 60


@dataclass
class Verdict:
    problems: list[str] = field(default_factory=list)  # 回饋給 Gemini 的問題描述
    notes: list[str] = field(default_factory=list)     # 規則自動修正時，要告訴使用者的說明
    question: str | None = None                        # 需要改問使用者時的問題

    @property
    def ok(self) -> bool:
        return not self.problems and self.question is None


def _in_period(hhmm: str, start: int, end: int) -> bool:
    h = int(hhmm.split(":")[0])
    return start <= h < end or start <= h + 24 < end


def _valid_time(t: str) -> bool:
    m = re.fullmatch(r"(\d{2}):(\d{2})", t or "")
    return bool(m) and int(m.group(1)) < 24 and int(m.group(2)) < 60


def check(text: str, r: ParseResult) -> Verdict:
    """檢查一次解析結果，回傳所有發現的問題。"""
    v = Verdict()

    # 1. 意圖一致性：有指定時間、又不是過去式，卻被判成「打卡」
    if r.intent == "mark_taken" and r.times and not any(w in text for w in PAST_WORDS):
        v.problems.append("句子指定了服藥時間而且不是過去式，這是要設定提醒，intent 應為 add_medication，不是 mark_taken。")

    # 1b. 使用者說沒吃或不確定，絕對不能記成已吃藥
    if r.intent == "mark_taken" and any(w in text for w in NOT_TAKEN_WORDS):
        v.problems.append("使用者表示沒吃或不確定有沒有吃，不能當成 mark_taken；應該是 query_today 或 other。")

    if r.intent in ("add_medication", "edit_medication") and r.times:
        # 2. 時間格式
        bad = [t for t in r.times if not _valid_time(t)]
        if bad:
            v.problems.append(f"時間格式錯誤：{bad}，必須是 24 小時制 HH:MM。")
        else:
            # 3. 時段一致性：說了「晚上」，至少要有一個時間落在晚上
            for word, (start, end) in PERIODS.items():
                if word in text and not any(_in_period(t, start, end) for t in r.times):
                    v.problems.append(f"使用者說「{word}」，但時間 {r.times} 沒有落在{word}（{start % 24:02d}:00–{end % 24:02d}:00）。")
            if ("早晚" in text or "早晚各" in text) and len(r.times) < 2:
                v.problems.append("使用者說「早晚」，應該有早上和晚上兩個時間。")

    # 4. 劑量合理性
    if r.intent in ("add_medication", "edit_medication") and r.dose_amount is not None:
        limit = LIQUID_MAX if (r.dose_unit or "") in LIQUID_UNITS else SMALL_UNITS_MAX
        if r.dose_amount <= 0:
            v.problems.append(f"劑量 {r.dose_amount} 不合理，必須大於 0。")
        elif r.dose_amount > limit:
            v.question = (f"一次要吃 {r.dose_amount:g} {r.dose_unit or ''}，這個數量比較多，想再確認一下。\n"
                          "請把正確的劑量再告訴我一次（例如：一顆）。劑量有疑問請詢問醫師或藥師。")
    return v


def auto_fix(text: str, r: ParseResult) -> list[str]:
    """Gemini 重做後還是不對時，用規則修正能確定的部分。回傳要告訴使用者的說明。"""
    notes = []
    if r.intent == "mark_taken" and any(w in text for w in NOT_TAKEN_WORDS):
        r.intent = "query_today"  # 改成列出今天的服藥狀況，讓使用者自己確認
    if r.intent == "mark_taken" and r.times and not any(w in text for w in PAST_WORDS):
        r.intent = "add_medication"
    if r.intent in ("add_medication", "edit_medication") and r.times and all(_valid_time(t) for t in r.times):
        evening_word = next((w for w in ("晚上", "晚餐", "睡前", "傍晚", "下午") if w in text), None)
        evening = evening_word is not None
        morning = any(w in text for w in ("早上", "上午", "早餐", "清晨"))
        if evening and not morning:
            fixed = []
            for t in r.times:
                h, m = map(int, t.split(":"))
                fixed.append(f"{h + 12:02d}:{m:02d}" if h < 12 and h != 0 else t)
            if fixed != r.times:
                notes.append(f"已依照「{evening_word}」把時間調整為 {'、'.join(fixed)}")
                r.times = fixed
    return notes


ONE_DAY_WORDS = {"今天": 0, "今晚": 0, "明天": 1, "明早": 1, "明晚": 1, "後天": 2}


def normalize(text: str, r: ParseResult):
    """規則能直接確定的部分先修正（不需要退回 Gemini）：
    說了「今天／明天／後天」又沒說「每天」→ 只提醒一次，日期照說的那天。"""
    if r.intent not in ("add_medication", "edit_medication") or "每" in text:
        return
    offset = next((d for w, d in ONE_DAY_WORDS.items() if w in text), None)
    if offset is not None and r.intent == "add_medication":
        from datetime import datetime, timedelta
        from agent import TZ
        r.repeat = "once"
        r.start_date = (datetime.now(TZ).date() + timedelta(days=offset)).isoformat()


def evaluate(text: str, r: ParseResult, regenerate) -> tuple[ParseResult, Verdict]:
    """完整的 Evaluator 迴圈。regenerate(feedback) 會請 Gemini 依回饋重做一次。
    回傳 (最後採用的結果, 最後的檢查結果)。"""
    normalize(text, r)
    v = check(text, r)
    if v.ok or not v.problems:
        return r, v
    print(f"[Evaluator] 第一次沒通過：{v.problems}")
    try:
        r2 = regenerate(v.problems)
        normalize(text, r2)
        v2 = check(text, r2)
        if v2.ok:
            print("[Evaluator] Gemini 重做後通過")
            return r2, v2
        r = r2
        print(f"[Evaluator] 重做後仍有問題：{v2.problems}")
    except Exception as e:
        print("[Evaluator] 重做失敗：", e)
    notes = auto_fix(text, r)
    v3 = check(text, r)
    v3.notes = notes
    if v3.problems and v3.question is None:
        # 規則也修不好 → 交給人：改問使用者
        v3.question = "我不太確定你的意思，可以說得更清楚一點嗎？例如：每天晚上八點吃一顆葉黃素"
    v3.problems = []
    return r, v3


def is_ambiguous_eat(text: str, r: ParseResult) -> bool:
    """說到「吃」，但看不出是要設定提醒還是已經吃了。"""
    return r.intent == "other" and "吃" in text and len(text) <= 30


def check_image_item(item) -> list[str]:
    """Evaluator（藥袋照片）：檢查讀出來的每一種藥，回傳要顯示在確認畫面的提醒。
    照片辨識比文字更容易出錯，所以不退回重做（每次重做都要再傳一次照片），
    改成用規則修正能確定的部分，其餘一律標出來請使用者對照藥袋確認。"""
    notes = ["📷 這是從照片讀出來的，請對照藥袋確認藥名、劑量和時間"]
    usage = item.usage_text or ""
    r = ParseResult(intent="add_medication", name=item.name, dose_amount=item.dose_amount,
                    dose_unit=item.dose_unit, times=list(item.times or []))
    notes += auto_fix(usage, r)
    v = check(usage, r)
    if v.problems:
        notes.append("⚠️ 時間和藥袋上的用法對不太起來，請特別核對")
    if v.question:
        notes.append(f"⚠️ 一次 {r.dose_amount:g} {r.dose_unit or ''} 比較多，請特別核對劑量")
    if any(w in usage for w in ("需要時", "必要時", "PRN", "prn")):
        notes.append("藥袋寫「需要時服用」，不需要定時提醒的話可以按「略過這一項」")
    item.times = r.times
    return notes


MORNING_WORDS = ("早上", "上午", "早餐", "清晨", "凌晨")


def check_time_passed(data: dict, now, text: str = "") -> list[str]:
    """Evaluator（時間檢查）：今天的時間已經過了怎麼辦？會直接修改 data，回傳要告訴使用者的說明。
    ・只提醒一次、時間已過，而且沒說「早上」：多半是 12 小時制的晚上 → 自動加 12 小時並說明
    ・調整後仍然已經過了：警告不會提醒
    ・每天的藥今天時間已過：說明從明天開始提醒"""
    from datetime import date as _date, datetime as _dt
    times = data.get("times") or []
    if not times or not data.get("start_date"):
        return []
    start = _date.fromisoformat(data["start_date"])
    if start != now.date():
        return []
    now_hm = now.strftime("%H:%M")
    passed = [t for t in times if t < now_hm]
    if not passed:
        return []
    notes = []
    if data.get("repeat") == "once":
        if not any(w in text for w in MORNING_WORDS):
            fixed = []
            for t in times:
                h, m = map(int, t.split(":"))
                pm = f"{h + 12:02d}:{m:02d}"
                fixed.append(pm if t < now_hm and 1 <= h <= 11 and pm > now_hm else t)
            if fixed != times:
                notes.append(f"現在已經過了 {'、'.join(passed)}，判斷你是指晚上的 {'、'.join(sorted(set(fixed) - set(times)))}")
                data["times"] = fixed
        still = [t for t in data["times"] if t < now_hm]
        if still:
            notes.append(f"⚠️ {'、'.join(still)} 已經過了，這個時間不會提醒，請修改時間")
    else:
        notes.append(f"今天的 {'、'.join(passed)} 已經過了，會從明天開始提醒")
    return notes


def check_course(data: dict, dispense_date: str | None, today) -> list[str]:
    """Evaluator（療程檢查）：藥袋有調劑日期和天數時，療程從調劑日開始算。
    ・療程已經結束 → 警告，可能是舊藥袋
    ・療程進行中 → 只提醒剩下的天數"""
    from datetime import date, timedelta
    days = data.get("days")
    if not dispense_date or not days:
        return []
    try:
        start = date.fromisoformat(dispense_date)
    except ValueError:
        return []
    end = start + timedelta(days=int(days) - 1)
    if start > today:
        return []
    if end < today:
        return [f"⚠️ 這包藥 {start} 領的，共 {days} 天，療程應該在 {end} 就結束了。"
                "可能是舊藥袋，確定還要設定提醒嗎？有疑問請問藥師"]
    remaining = (end - today).days + 1
    data["days"] = remaining
    return [f"這包藥 {start} 領的，共 {days} 天，還剩 {remaining} 天"]


PHOTO_MIN_CONFIDENCE = 0.7
COUNTABLE_UNITS = {"顆", "錠", "粒", "膠囊", "包"}


def judge_pill_photo(photo, dose_amount: float, dose_unit: str) -> tuple[bool, str]:
    """Evaluator（拍照確認）：決定照片能不能算「已服藥」。回傳 (通過?, 給使用者看的說明)。
    規則：看得到藥、信心夠高、數量對得上（可數的單位才比對），三個都成立才通過；
    其他情況一律不自動記錄，請使用者重拍或手動確認——寧可多問一次，也不要記錯。"""
    if not photo.has_medicine:
        why = f"（{photo.issue}）" if photo.issue else ""
        return False, f"照片裡看不到藥{why}，請把藥放在手心再拍一次。"
    if photo.confidence < PHOTO_MIN_CONFIDENCE:
        why = f"（{photo.issue}）" if photo.issue else ""
        return False, f"照片不太清楚{why}，請在亮一點的地方再拍一次。"
    if (dose_unit in COUNTABLE_UNITS and photo.count is not None and float(dose_amount).is_integer()
            and photo.count != int(dose_amount)):
        return False, (f"照片看到 {photo.count} {dose_unit}，但這次應該吃 {int(dose_amount)} {dose_unit}。\n"
                       "請確認數量，再拍一次或手動按「已服用」。")
    desc = f"（{photo.description}）" if photo.description else ""
    return True, f"看到藥了{desc}，已記錄服藥 ✅"
