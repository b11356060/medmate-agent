"""用藥與保健品智慧管家 - MVP：Gemini 解析 + 資料庫
・「每天早上八點吃一顆維他命C」→ 請使用者確認 → 存進 medmate.db
・「葉黃素改成中午吃」「不吃B群了」→ 修改或停止已設定的藥（一樣先確認）
・「今天要吃什麼」→ 列出今天的服藥時間與狀態（✅ 已吃 ⏳ 待服 ❌ 漏服）
・時間到自動推播提醒，按「已服用」或說「吃了」就打卡，並檢查有沒有重複吃

啟動方式：
    uvicorn main:app --reload --port 8000
"""
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from linebot.v3 import WebhookHandler
from linebot.v3.messaging import (
    ApiClient, Configuration, MessageAction, MessagingApi, QuickReply, QuickReplyItem,
    ReplyMessageRequest, ShowLoadingAnimationRequest, TextMessage,
)
from linebot.v3.webhooks import MessageEvent, PostbackEvent, TextMessageContent

load_dotenv()  # 讀取 .env 裡的金鑰

import agent  # noqa: E402  (要在 load_dotenv 之後載入)
import db  # noqa: E402
import reminders  # noqa: E402

CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET")
CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
if not CHANNEL_SECRET or not CHANNEL_ACCESS_TOKEN:
    raise RuntimeError("請先在 .env 填好 LINE_CHANNEL_SECRET 和 LINE_CHANNEL_ACCESS_TOKEN")

handler = WebhookHandler(CHANNEL_SECRET)
configuration = Configuration(access_token=CHANNEL_ACCESS_TOKEN)
db.init_db()


@asynccontextmanager
async def lifespan(app: FastAPI):
    reminders.start(configuration)  # 伺服器啟動時一起啟動提醒排程器
    yield
    reminders.stop()


app = FastAPI(lifespan=lifespan)

# 等待使用者確認的動作（放在記憶體，伺服器重開就清空）：
# {line_user_id: {"mode": "add"/"edit"/"delete", "data": {...}, "med": {...},
#                 "awaiting_confirm": bool, "ts": 建立時間}}
DRAFTS: dict[str, dict] = {}
DRAFT_TTL = 30 * 60  # 草稿 30 分鐘沒動就自動清除

TAKEN_WORDS = {"吃了", "吃過了", "我吃了", "吃好了", "已服用", "吃藥了", "我吃藥了", "吃完了"}
YES = {"確認", "好", "對", "是", "沒錯", "ok", "OK", "Ok", "正確", "確定"}
NO = {"取消", "不要", "算了", "不用", "錯了"}
FIELD_QUESTIONS = {
    "name": "要吃的是什麼藥或保健品？",
    "dose_amount": "每次吃多少？（例如：一顆、半錠）",
    "dose_unit": "每次吃多少？（例如：一顆、半錠）",
    "times": "什麼時間吃？（例如：每天早上八點、早晚各一次）",
}
HEALTH_REPLY = (
    "身體不舒服或想調整用藥，請直接詢問醫師或藥師，我沒辦法提供醫療建議。\n"
    "如果症狀嚴重或突然惡化，請盡快就醫或撥打 119。"
)
HELP_REPLY = (
    "我可以幫你記住吃藥時間喔！試試看這樣說：\n"
    "・每天早上八點吃一顆維他命C\n"
    "・降血壓藥早晚各一顆\n"
    "・葉黃素改成中午吃\n"
    "・不吃B群了\n"
    "・吃了（服藥打卡）\n"
    "・今天要吃什麼？"
)


@app.get("/")
def health():
    return {"status": "ok"}


@app.post("/callback")
async def callback(request: Request, background_tasks: BackgroundTasks):
    """先驗證訊息真的來自 LINE，立刻回 200，再到背景慢慢處理（呼叫 Gemini 可能要幾秒）。"""
    signature = request.headers.get("X-Line-Signature", "")
    body = (await request.body()).decode("utf-8")
    if not handler.parser.signature_validator.validate(body, signature):
        raise HTTPException(status_code=400, detail="簽章錯誤，請檢查 Channel secret")
    background_tasks.add_task(handler.handle, body, signature)
    return "OK"


# ---------- 回覆小工具 ----------

def reply(event: MessageEvent, text: str, confirm_buttons: bool = False):
    quick = None
    if confirm_buttons:
        quick = QuickReply(items=[
            QuickReplyItem(action=MessageAction(label="確認", text="確認")),
            QuickReplyItem(action=MessageAction(label="取消", text="取消")),
        ])
    with ApiClient(configuration) as api_client:
        MessagingApi(api_client).reply_message(ReplyMessageRequest(
            reply_token=event.reply_token,
            messages=[TextMessage(text=text, quick_reply=quick)],
        ))


def show_loading(user_id: str):
    """在聊天室顯示「輸入中」動畫，讓使用者知道機器人在處理。"""
    try:
        with ApiClient(configuration) as api_client:
            MessagingApi(api_client).show_loading_animation(
                ShowLoadingAnimationRequest(chat_id=user_id, loading_seconds=10))
    except Exception:
        pass  # 動畫失敗不影響主要功能


def today():
    return datetime.now(agent.TZ).date()


def now_local() -> datetime:
    return reminders.now_local()


def fmt_amount(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else str(x)


def add_summary(d: dict) -> str:
    when = "每天" if d["repeat"] == "daily" else d["start_date"]
    lines = [
        "請確認以下內容：",
        f"藥名：{d['name']}",
        f"劑量：每次 {fmt_amount(d['dose_amount'])} {d['dose_unit']}",
        f"時間：{when} {'、'.join(sorted(d['times']))}",
    ]
    if d["repeat"] == "daily":
        lines.append(f"從 {d['start_date']} 開始")
    lines.append("\n正確請按「確認」，要修改可以直接告訴我（例如：改成九點）。")
    return "\n".join(lines)


def edit_summary(med: dict, changes: dict) -> str:
    lines = [f"要修改「{med['name']}」："]
    if changes.get("dose_amount") or changes.get("dose_unit"):
        new_amount = changes.get("dose_amount") or med["dose_amount"]
        new_unit = changes.get("dose_unit") or med["dose_unit"]
        lines.append(f"劑量：{fmt_amount(med['dose_amount'])} {med['dose_unit']} → {fmt_amount(new_amount)} {new_unit}")
    if changes.get("times"):
        lines.append(f"時間：{'、'.join(med['times'])} → 每天 {'、'.join(sorted(changes['times']))}")
    lines.append("\n正確請按「確認」。")
    return "\n".join(lines)


# ---------- 主要邏輯 ----------

def get_pending(user_id: str) -> dict | None:
    pending = DRAFTS.get(user_id)
    if pending and time.time() - pending["ts"] > DRAFT_TTL:
        DRAFTS.pop(user_id, None)  # 太久沒回應的草稿直接丟掉，避免隔天突然被接下去
        return None
    return pending


def set_pending(user_id: str, **fields):
    DRAFTS[user_id] = {"ts": time.time(), **fields}


def advance_draft(event: MessageEvent, user_id: str, data: dict):
    """新增草稿還缺欄位就追問；齊全了就列出來請使用者確認。"""
    missing = agent.missing_fields(data)
    if missing:
        set_pending(user_id, mode="add", data=data, awaiting_confirm=False)
        reply(event, FIELD_QUESTIONS[missing[0]])
        return
    data = agent.fill_defaults(data)
    set_pending(user_id, mode="add", data=data, awaiting_confirm=True)
    reply(event, add_summary(data), confirm_buttons=True)


def do_confirm(event: MessageEvent, user_id: str, pending: dict):
    """使用者按下「確認」：依照動作類型寫入資料庫。"""
    DRAFTS.pop(user_id, None)
    if pending["mode"] == "add":
        med = db.save_medication(user_id, pending["data"])
        reply(event, f"✅ 已記下「{med.name}」，時間到我會提醒你！\n想查詢可以問我「今天要吃什麼」。")
    elif pending["mode"] == "edit":
        db.update_medication(pending["med"]["id"], pending["data"], today())
        reply(event, f"✅ 已更新「{pending['med']['name']}」。")
    elif pending["mode"] == "delete":
        db.deactivate_medication(pending["med"]["id"])
        reply(event, f"✅ 已停止「{pending['med']['name']}」的提醒，過去的服藥紀錄會保留。")


def today_text(user_id: str) -> str:
    items = db.day_status(user_id, today())
    if not items:
        return "今天沒有要吃的藥喔。要新增的話，直接告訴我藥名和時間就好。"
    now_hm = now_local().strftime("%H:%M")
    lines = []
    for r in items:
        if r["status"] == "taken":
            mark = f"✅ {r['taken_at']:%H:%M} 已吃"
        elif r["status"] == "missed":
            mark = "❌ 漏服"
        elif r["status"] == "pending" or r["time"] >= now_hm:
            mark = "⏳ 待服"
        else:
            mark = "－ 未記錄"
        lines.append(f"{r['time']}　{r['name']} {fmt_amount(r['dose_amount'])} {r['dose_unit']}　{mark}")
    return "今天的服藥狀況：\n" + "\n".join(lines)


def handle_taken(event: MessageEvent, user_id: str, name: str | None = None):
    """使用者說「吃了」：找最近該吃的藥打卡；如果剛剛已經吃過，提醒不要重複服用。"""
    now = now_local()
    candidates = db.takeable_doses(user_id, now, name)
    if candidates:
        latest = max(c["due_at"] for c in candidates)  # 只打卡最近的那一個時段
        targets = [c for c in candidates if c["due_at"] == latest]
        names = []
        for c in targets:
            status, info = db.take_dose(c["id"], user_id, now)
            if status == "ok":
                names.append(f"{info['name']} {fmt_amount(info['dose_amount'])} {info['dose_unit']}")
        late = int((now - latest).total_seconds() // 60)
        note = f"\n（比預定的 {latest:%H:%M} 晚了 {late} 分鐘，下次要準時喔）" if late > 60 else ""
        reply(event, f"✅ 已記錄 {now:%H:%M} 服用：\n" + "\n".join(names) + note)
        return
    recent = db.recently_taken(user_id, now, name)
    if recent:
        lines = [f"・{r['taken_at']:%H:%M} {r['name']}" for r in recent]
        reply(event, "⚠️ 剛剛已經記錄吃過了：\n" + "\n".join(lines)
              + "\n請不要重複服用。如果不確定有沒有吃，可以先問藥師。")
        return
    target = f"「{name}」" if name else "要吃的藥"
    reply(event, f"最近沒有找到{target}的服藥時間喔（前 3 小時到後 30 分鐘內）。\n"
                 "可以問我「今天要吃什麼」看看今天的安排。")


@handler.add(PostbackEvent)
def handle_postback(event: PostbackEvent):
    """提醒訊息上的按鈕：taken:<紀錄編號> 已服用、snooze:<紀錄編號> 晚點提醒。"""
    user_id = event.source.user_id
    action, _, log_id = event.postback.data.partition(":")
    if not log_id.isdigit():
        return
    now = now_local()
    if action == "taken":
        status, info = db.take_dose(int(log_id), user_id, now)
        if status == "ok":
            reply(event, f"✅ 已記錄 {now:%H:%M} 服用「{info['name']}」，做得好！")
        elif status == "already":
            reply(event, f"⚠️ 這次的「{info['name']}」你在 {info['taken_at']:%H:%M} 已經記錄過了，請不要重複服用。")
        else:
            reply(event, "找不到這筆提醒，可能已經過期了。")
    elif action == "snooze":
        info = db.snooze_dose(int(log_id), user_id, now, reminders.SNOOZE_MINUTES)
        if info:
            reply(event, f"好的，{reminders.SNOOZE_MINUTES} 分鐘後再提醒你吃「{info['name']}」。")
        else:
            reply(event, "這筆已經記錄過或過期了，不用再提醒囉。")


@handler.add(MessageEvent, message=TextMessageContent)
def handle_text(event: MessageEvent):
    user_id = event.source.user_id
    text = event.message.text.strip()
    pending = get_pending(user_id)

    # 0. 服藥打卡的常見說法，直接處理，不用問 Gemini
    if text in TAKEN_WORDS and not (pending and pending["awaiting_confirm"]):
        handle_taken(event, user_id)
        return

    # 1. 正在等使用者確認：先處理「確認／取消」，不用問 Gemini
    if pending and pending["awaiting_confirm"]:
        if text in YES:
            do_confirm(event, user_id, pending)
            return
        if text in NO:
            DRAFTS.pop(user_id, None)
            reply(event, "好的，已取消，沒有做任何變更。")
            return
        # 其他回覆：新增草稿視為「修改內容」交給 Gemini 合併；修改／刪除則當成新的指令

    # 2. 正在補劑量，而且回答很簡單（「一顆」「半錠」）：用規則判斷，不用等 AI
    if pending and pending["mode"] == "add" and not pending["awaiting_confirm"]:
        missing = agent.missing_fields(pending["data"])
        dose = agent.quick_dose(text)
        if dose and ("dose_amount" in missing or "dose_unit" in missing):
            data = dict(pending["data"])
            data["dose_amount"], data["dose_unit"] = dose
            advance_draft(event, user_id, data)
            return

    # 3. 交給 Gemini 解析
    add_draft = pending["data"] if pending and pending["mode"] == "add" else None
    show_loading(user_id)
    try:
        result = agent.parse_message(text, add_draft)
    except Exception as e:
        print("Gemini 錯誤：", e)
        note = "你剛剛的資料我還記著，" if add_draft else ""
        reply(event, f"AI 暫時有點忙，{note}請過一分鐘再傳一次 🙏")
        return
    fields = {k: v for k, v in result.model_dump().items() if k != "intent" and v not in (None, [], "")}

    if result.intent == "add_medication":
        data = dict(add_draft) if add_draft else {}
        data.update(fields)
        advance_draft(event, user_id, data)

    elif result.intent in ("edit_medication", "delete_medication"):
        med = db.find_medication(user_id, result.name)
        if med is None:
            target = f"「{result.name}」" if result.name else "要調整的藥"
            reply(event, f"找不到{target}。可以說完整一點嗎？例如：葉黃素改成中午吃")
            return
        if result.intent == "delete_medication":
            set_pending(user_id, mode="delete", med=med, data={}, awaiting_confirm=True)
            reply(event, f"確定之後不再提醒「{med['name']}」嗎？", confirm_buttons=True)
            return
        changes = {k: fields[k] for k in ("dose_amount", "dose_unit", "times") if k in fields}
        if not changes:
            reply(event, f"「{med['name']}」要改成什麼呢？例如：改成晚上九點、改成兩顆")
            return
        set_pending(user_id, mode="edit", med=med, data=changes, awaiting_confirm=True)
        reply(event, edit_summary(med, changes), confirm_buttons=True)

    elif result.intent == "query_today":
        reply(event, today_text(user_id))

    elif result.intent == "mark_taken":
        handle_taken(event, user_id, result.name)

    elif result.intent == "health_concern":
        reply(event, HEALTH_REPLY)

    else:
        reply(event, HELP_REPLY)
