"""Agent 核心：請 Gemini 把使用者的一句話，解析成「意圖＋藥物欄位」。"""
import json
import os
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field

TZ = ZoneInfo("Asia/Taipei")

INTENTS = {"add_medication", "edit_medication", "delete_medication",
           "query_today", "mark_taken", "health_concern", "other"}
REQUIRED = ["name", "dose_amount", "dose_unit", "times"]


class ParseResult(BaseModel):
    intent: str = Field(description="add_medication / edit_medication / delete_medication / query_today / mark_taken / health_concern / other 其中之一")
    name: str | None = Field(default=None, description="藥物或保健品名稱")
    dose_amount: float | None = Field(default=None, description="每次劑量數字，例如 1、0.5")
    dose_unit: str | None = Field(default=None, description="劑量單位，例如 顆、錠、包、毫升")
    kind: str | None = Field(default=None, description="drug 藥物 或 supplement 保健品")
    times: list[str] = Field(default_factory=list, description="服用時間，24 小時制 HH:MM，可多個")
    repeat: str | None = Field(default=None, description="daily 每天 或 once 只有一次")
    start_date: str | None = Field(default=None, description="開始日期 YYYY-MM-DD")


SYSTEM_PROMPT = """你是「用藥小管家」，幫使用者在 LINE 上管理用藥與保健品的助理。
你的工作是把使用者的訊息解析成結構化資料，不做醫療診斷、不建議劑量。

現在時間：{now}（台灣時間）。「明天」「後天」「下週一」都要換算成正確日期。

意圖判斷：
- add_medication：要新增或設定吃藥／保健品提醒，或在補充、修改一筆「尚未完成」的藥物資料
- edit_medication：要修改「已經設定好」的藥（例如「葉黃素改成中午吃」「改成兩顆」「改到晚上九點」）。
  name 填要修改的藥名（沒說就留空），其他欄位只填要改的部分，沒提到的留空。
- delete_medication：不再吃某個藥、要刪除或停止提醒（例如「不吃B群了」「刪掉魚油」）。name 填藥名。
- query_today：問今天（或接下來）要吃什麼藥
- mark_taken：表示「已經」吃了藥（例如「吃了」「我剛吃過葉黃素」「早上的藥吃完了」）。
  句子裡有指定之後的時間（例如「今天 23:38 吃一顆維他命C」「晚上八點吃魚油」）是要設定提醒，屬於 add_medication，不是 mark_taken。
- health_concern：描述身體不適、副作用、過敏，或問劑量能不能調整
- other：其他閒聊或無法判斷

欄位規則：
- 時間一律轉成 24 小時制 HH:MM。「早上」沒說幾點用 08:00，「中午」12:00，「晚上」20:00，「睡前」22:00。
- 「早晚各一顆」代表兩個時間：08:00 和 20:00。
- 說了「每天」「每日」就是 daily；只說某一天（例如「明天早上八點」）就是 once；完全沒提日期則是 daily。
- start_date：沒提日期時用今天；如果今天的那個時間已經過了，且是 daily，仍然用今天。
- 維他命、魚油、益生菌、葉黃素等是 supplement，其餘是 drug。
- 使用者沒說的欄位就留空（null），不要自己猜藥名或劑量。
{draft_note}"""


_CLIENT: genai.Client | None = None


def _client() -> genai.Client:
    """整個程式共用同一個 Gemini 連線。
    （每次臨時建立的話，新版套件會在物件被丟掉時關閉連線，導致請求送不出去。）"""
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    return _CLIENT


def _models() -> list[str]:
    """主要模型 + 備用模型（GEMINI_FALLBACK_MODEL 可用逗號列出好幾個）。"""
    main = os.getenv("GEMINI_MODEL", "gemini-flash-lite-latest")
    backups = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-flash-latest").split(",")
    models = [main]
    for m in backups:
        m = m.strip()
        if m and m not in models:
            models.append(m)
    return models


# ---------- 不用 AI 的快速判斷 ----------

_CN_NUM = {"半": 0.5, "一": 1, "兩": 2, "二": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_DOSE_RE = re.compile(
    r"^(?:每次)?(?:吃)?\s*(半|[一兩二三四五六七八九十]|\d+(?:\.\d+)?)\s*"
    r"(顆|錠|粒|包|匙|膠囊|毫升|ml|ML|cc|c\.c\.)\s*(?:半)?$"
)


def quick_dose(text: str) -> tuple[float, str] | None:
    """「一顆」「2錠」「半顆」「1.5 包」這類簡短回答，直接用規則判斷劑量。"""
    text = text.strip().rstrip("。.！!")
    m = _DOSE_RE.match(text)
    if not m:
        return None
    num, unit = m.group(1), m.group(2)
    amount = _CN_NUM[num] if num in _CN_NUM else float(num)
    if text.endswith("半") and num != "半":  # 「一顆半」
        amount += 0.5
    return amount, unit


def parse_message(text: str, draft: dict | None = None, feedback: list[str] | None = None) -> ParseResult:
    """Generator：呼叫 Gemini 解析訊息。模型忙碌（429/5xx）時自動重試，並改用備用模型。
    feedback 是 Evaluator 退回時附上的問題，請 Gemini 依此修正後重新產生。"""
    now = datetime.now(TZ).strftime("%Y-%m-%d %A %H:%M")
    draft_note = ""
    if draft:
        draft_note = (
            "\n使用者目前有一筆尚未完成的藥物資料：" + json.dumps(draft, ensure_ascii=False)
            + "\n如果這句話是在補充或修改它，intent 用 add_medication，並輸出合併後的完整欄位。"
        )
    if feedback:
        draft_note += "\n\n你上一次的解析沒有通過檢查，問題如下，請修正後重新輸出：\n" + "\n".join(
            f"- {p}" for p in feedback)
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT.format(now=now, draft_note=draft_note),
        response_mime_type="application/json",
        response_schema=ParseResult,
        temperature=0,
    )
    last_error = None
    client = _client()
    for model in _models():
        for attempt in range(3):
            try:
                resp = client.models.generate_content(model=model, contents=text, config=config)
                result = resp.parsed if isinstance(resp.parsed, ParseResult) else ParseResult.model_validate_json(resp.text)
                if result.intent not in INTENTS:
                    result.intent = "other"
                return result
            except errors.APIError as e:
                last_error = e
                if e.code in (429, 500, 503):
                    print(f"[Gemini] {model} 第 {attempt + 1} 次失敗（{e.code}），稍後重試…")
                    time.sleep(2 ** attempt)  # 1、2、4 秒
                    continue
                if e.code in (403, 404):
                    # 這個模型不存在或不開放給你的帳號 → 不用重試，直接換下一個備用模型
                    print(f"[Gemini] {model} 無法使用（{e.code}），請從 .env 移除；改用下一個模型…")
                    break
                raise
    raise RuntimeError(f"Gemini 暫時無法使用：{last_error}")


def missing_fields(draft: dict) -> list[str]:
    return [f for f in REQUIRED if not draft.get(f)]


def fill_defaults(draft: dict) -> dict:
    today = datetime.now(TZ).date().isoformat()
    draft.setdefault("repeat", None)
    draft.setdefault("start_date", None)
    draft["repeat"] = draft["repeat"] if draft["repeat"] in ("daily", "once") else "daily"
    draft["start_date"] = draft["start_date"] or today
    return draft
