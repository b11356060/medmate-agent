"""Agent 核心：請 Gemini 把使用者的一句話，解析成「意圖＋藥物欄位」。"""
import json
import os
import re
import time
from datetime import date, datetime, timedelta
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
    days: int | None = Field(default=None, description="要吃幾天（例如「吃三天」「七天份」），沒說就留空")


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
    result = _generate(text, config, ParseResult)
    if result.intent not in INTENTS:
        result.intent = "other"
    return result


def _generate(contents, config: types.GenerateContentConfig, schema: type[BaseModel]):
    """呼叫 Gemini 並轉成指定格式。模型忙碌（429/5xx）時自動重試；模型不能用（403/404）就換下一個備用模型。"""
    last_error = None
    client = _client()
    for model in _models():
        for attempt in range(3):
            try:
                resp = client.models.generate_content(model=model, contents=contents, config=config)
                return resp.parsed if isinstance(resp.parsed, schema) else schema.model_validate_json(resp.text)
            except errors.APIError as e:
                last_error = e
                if e.code in (429, 500, 503):
                    print(f"[Gemini] {model} 第 {attempt + 1} 次失敗（{e.code}），稍後重試…")
                    time.sleep(2 ** attempt)  # 1、2、4 秒
                    continue
                if e.code in (403, 404):
                    print(f"[Gemini] {model} 無法使用（{e.code}），請從 .env 移除；改用下一個模型…")
                    break
                raise
    raise RuntimeError(f"Gemini 暫時無法使用：{last_error}")


# ---------- 藥袋照片辨識 ----------

class MedItem(BaseModel):
    name: str | None = Field(default=None, description="藥品名稱（優先用中文商品名或學名，不要包含劑量）")
    dose_amount: float | None = Field(default=None, description="每次劑量數字")
    dose_unit: str | None = Field(default=None, description="劑量單位：顆、錠、粒、包、毫升…")
    kind: str | None = Field(default=None, description="drug 藥物 或 supplement 保健品")
    times: list[str] = Field(default_factory=list, description="服用時間，24 小時制 HH:MM")
    usage_text: str | None = Field(default=None, description="藥袋上用法的原文，例如「一日三次 飯後」")
    days: int | None = Field(default=None, description="藥袋上的給藥天數（例如「21 天」「7 日份」），沒有就留空")


class ImageResult(BaseModel):
    is_medicine: bool = Field(description="照片是不是藥袋、藥盒或保健品標籤")
    items: list[MedItem] = Field(default_factory=list, description="照片中每一種藥各一筆")
    reason: str | None = Field(default=None, description="看不清楚或不是藥品時的原因")
    dispense_date: str | None = Field(default=None, description="調劑日期或領藥日期，轉成西元 YYYY-MM-DD（民國年加 1911）")
    has_personal_info: bool = Field(default=False, description="照片中是否看得到病人姓名、病歷號、身分證字號等個人資料")


IMAGE_PROMPT = """你是「用藥小管家」，要從使用者拍的藥袋、藥盒或保健品標籤照片，讀出用藥資訊。
只讀照片上「看得到」的內容，看不清楚的欄位留空（null），絕對不要猜藥名或劑量。
不要輸出病人姓名、身分證字號、病歷號等個人資料。

用法換算成服用時間（24 小時制）：
- 一天一次、每日一次、QD：08:00（寫「睡前」則 22:00，寫「早餐後」08:00，「晚餐後」18:00）
- 一天兩次、早晚、BID：08:00、20:00
- 一天三次、三餐飯後、TID：08:00、12:00、18:00
- 一天四次、QID：08:00、12:00、18:00、22:00
- 睡前、HS：22:00
- 需要時服用、必要時、PRN：沒有固定時間，times 留空
藥袋上的「天數」「日份」填進 days（例如 21 天 → 21）。
「調劑日期」「領藥日期」填進 dispense_date，民國年要加 1911（例如 115/09/25 → 2026-09-25）。
一個藥袋通常只有一種藥；照片中有好幾種，就每一種各輸出一筆。
照片中如果看得到病人姓名、病歷號或身分證字號，has_personal_info 填 true（但不要輸出這些內容）。"""


def parse_image(image: bytes, mime_type: str = "image/jpeg") -> ImageResult:
    """Generator：請 Gemini 看藥袋照片。照片只在這次呼叫中使用，不會存檔。"""
    config = types.GenerateContentConfig(
        system_instruction=IMAGE_PROMPT,
        response_mime_type="application/json",
        response_schema=ImageResult,
        temperature=0,
    )
    contents = [types.Part.from_bytes(data=image, mime_type=mime_type), "請讀出這張照片裡的用藥資訊。"]
    return _generate(contents, config, ImageResult)


def missing_fields(draft: dict) -> list[str]:
    return [f for f in REQUIRED if not draft.get(f)]


UNIT_ALIASES = {  # 藥袋上常見的英文單位 → 中文
    "TAB": "錠", "TABS": "錠", "TABLET": "錠", "TABLETS": "錠", "T": "錠",
    "CAP": "膠囊", "CAPS": "膠囊", "CAPSULE": "膠囊", "CAPSULES": "膠囊",
    "PC": "顆", "PCS": "顆", "PILL": "顆", "PILLS": "顆",
    "PKG": "包", "PACK": "包", "SACHET": "包", "BAG": "包",
    "ML": "毫升", "CC": "毫升",
}


def normalize_unit(unit: str | None) -> str | None:
    if not unit:
        return unit
    return UNIT_ALIASES.get(unit.strip().upper().rstrip("."), unit)


def fill_defaults(draft: dict) -> dict:
    today = datetime.now(TZ).date()
    draft.setdefault("repeat", None)
    draft.setdefault("start_date", None)
    draft["repeat"] = draft["repeat"] if draft["repeat"] in ("daily", "once") else "daily"
    draft["start_date"] = draft["start_date"] or today.isoformat()
    draft["dose_unit"] = normalize_unit(draft.get("dose_unit"))
    # 療程天數 → 結束日期（吃完就不再提醒）
    if draft["repeat"] == "daily" and draft.get("days") and int(draft["days"]) > 0:
        start = date.fromisoformat(draft["start_date"])
        draft["end_date"] = (start + timedelta(days=int(draft["days"]) - 1)).isoformat()
    elif draft["repeat"] == "once":
        draft.pop("end_date", None)
    return draft


# ---------- 服藥照片確認（L1） ----------

class PillPhoto(BaseModel):
    has_medicine: bool = Field(description="照片中是否清楚看得到藥物（藥丸、膠囊、藥錠、藥包、藥水）")
    count: int | None = Field(default=None, description="看得到幾顆／錠／包，數不清楚就留空")
    description: str | None = Field(default=None, description="藥物外觀，例如「白色圓形藥錠一顆」")
    in_hand_or_ready: bool = Field(default=False, description="藥物是否在手上、藥盒格子或杯子旁，看起來準備要吃")
    confidence: float = Field(description="0 到 1，對以上判斷有多確定")
    issue: str | None = Field(default=None, description="照片太暗、模糊、看不到藥等問題，沒有就留空")


PILL_PROMPT = """你是「用藥小管家」的服藥確認助手。使用者在服藥前拍了一張照片，請判斷：
1. 照片中是否清楚看得到藥物，以及數量和外觀。
2. 藥物是否在手上、藥盒格子或水杯旁，看起來準備要吃。
只根據照片上看得到的內容判斷，不確定就降低 confidence，不要猜。
不要描述照片中的人臉或其他個人資訊。"""


def check_pill_photo(image: bytes, expected: str, mime_type: str = "image/jpeg") -> PillPhoto:
    """Generator：請 Gemini 看服藥照片。照片只在這次呼叫中使用，不存檔。"""
    config = types.GenerateContentConfig(
        system_instruction=PILL_PROMPT,
        response_mime_type="application/json",
        response_schema=PillPhoto,
        temperature=0,
    )
    contents = [types.Part.from_bytes(data=image, mime_type=mime_type),
                f"這次應該吃的是：{expected}。請判斷照片。"]
    return _generate(contents, config, PillPhoto)
