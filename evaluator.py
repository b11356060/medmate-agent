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
        evening = any(w in text for w in ("晚上", "晚餐", "睡前", "傍晚", "下午"))
        morning = any(w in text for w in ("早上", "上午", "早餐", "清晨"))
        if evening and not morning:
            fixed = []
            for t in r.times:
                h, m = map(int, t.split(":"))
                fixed.append(f"{h + 12:02d}:{m:02d}" if h < 12 and h != 0 else t)
            if fixed != r.times:
                notes.append(f"已依照「晚上」把時間調整為 {'、'.join(fixed)}")
                r.times = fixed
    return notes


def evaluate(text: str, r: ParseResult, regenerate) -> tuple[ParseResult, Verdict]:
    """完整的 Evaluator 迴圈。regenerate(feedback) 會請 Gemini 依回饋重做一次。
    回傳 (最後採用的結果, 最後的檢查結果)。"""
    v = check(text, r)
    if v.ok or not v.problems:
        return r, v
    print(f"[Evaluator] 第一次沒通過：{v.problems}")
    try:
        r2 = regenerate(v.problems)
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
