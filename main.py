"""用藥與保健品智慧管家 - MVP：Gemini 解析 + 資料庫
・「每天早上八點吃一顆維他命C」→ 請使用者確認 → 存進 medmate.db
・「葉黃素改成中午吃」「不吃B群了」→ 修改或停止已設定的藥（一樣先確認）
・「今天要吃什麼」→ 列出今天的服藥時間與狀態（✅ 已吃 ⏳ 待服 ❌ 漏服）
・時間到自動推播提醒，按「已服用」或說「吃了」就打卡，並檢查有沒有重複吃

啟動方式：
    uvicorn main:app --reload --port 8000
"""
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from linebot.v3 import WebhookHandler
from linebot.v3.messaging import (
    ApiClient, ButtonsTemplate, Configuration, MessageAction, MessagingApi, MessagingApiBlob, PostbackAction,
    QuickReply, QuickReplyItem, ReplyMessageRequest, ShowLoadingAnimationRequest, TemplateMessage, TextMessage,
)
from linebot.v3.webhooks import ImageMessageContent, MessageEvent, PostbackEvent, TextMessageContent

load_dotenv()  # 讀取 .env 裡的金鑰

import agent  # noqa: E402  (要在 load_dotenv 之後載入)
import db  # noqa: E402
import evaluator  # noqa: E402
import liff  # noqa: E402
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
app.include_router(liff.router)  # LIFF 網頁：拍照確認服藥

# 等待使用者確認的動作（放在記憶體，伺服器重開就清空）：
# {line_user_id: {"mode": "add"/"edit"/"delete", "data": {...}, "med": {...},
#                 "awaiting_confirm": bool, "ts": 建立時間}}
DRAFTS: dict[str, dict] = {}
DRAFT_TTL = 30 * 60  # 草稿 30 分鐘沒動就自動清除

# 每位使用者最近一句「有提到時間」的話（判斷 11:40 是早上還是晚上用）
LAST_TEXT: dict[str, str] = {}

# 藥袋照片讀到好幾種藥時，還沒輪到確認的：{line_user_id: [草稿, ...]}
IMAGE_QUEUE: dict[str, list[dict]] = {}

# 每位使用者最後一次寫入的動作，5 分鐘內說「取消」可以撤銷
LAST_ACTIONS: dict[str, dict] = {}
UNDO_WINDOW = 5 * 60
UNDO_HINT = "\n（按錯了？5 分鐘內說「取消」可以撤銷）"

TAKEN_WORDS = {"吃了", "吃過了", "我吃了", "吃好了", "已服用", "吃藥了", "我吃藥了", "吃完了"}
YES = {"確認", "好", "對", "是", "沒錯", "ok", "OK", "Ok", "正確", "確定"}
NO = {"取消", "不要", "算了", "不用", "錯了"}
UNDO_WORDS = {"取消", "撤銷", "復原"}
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
    "・📷 直接傳藥袋照片，自動建檔\n"
    "・邀請家屬（漏吃藥時通知家人）\n"
    "・開啟拍照確認（吃藥前拍照，AI 幫你確認）\n"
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

def reply(event: MessageEvent, text: str, confirm_buttons: bool = False,
          choices: list[tuple[str, str]] | None = None):
    """回覆訊息。confirm_buttons 附上「確認／取消」；choices 附上自訂選項 [(按鈕文字, 送出的文字)]。"""
    if confirm_buttons:
        choices = [("確認", "確認"), ("取消", "取消")]
    quick = None
    if choices:
        quick = QuickReply(items=[
            QuickReplyItem(action=MessageAction(label=label, text=sent)) for label, sent in choices
        ])
    with ApiClient(configuration) as api_client:
        MessagingApi(api_client).reply_message(ReplyMessageRequest(
            reply_token=event.reply_token,
            messages=[TextMessage(text=text, quick_reply=quick)],
        ))


def reply_texts(event, texts: list[str]):
    """一次回覆好幾則訊息（最多 5 則）。"""
    with ApiClient(configuration) as api_client:
        MessagingApi(api_client).reply_message(ReplyMessageRequest(
            reply_token=event.reply_token, messages=[TextMessage(text=t) for t in texts[:5]]))


def push_text(user_id: str, text: str):
    try:
        reminders.push(configuration, user_id, [TextMessage(text=text)])
    except Exception as e:
        print("推播失敗：", e)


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


def add_summary(d: dict, notes: list[str] | None = None) -> str:
    when = "每天" if d["repeat"] == "daily" else d["start_date"]
    lines = [
        "請確認以下內容：",
        f"藥名：{d['name']}",
        f"劑量：每次 {fmt_amount(d['dose_amount'])} {d['dose_unit']}",
        f"時間：{when} {'、'.join(sorted(d['times']))}",
    ]
    if d["repeat"] == "daily" and d.get("end_date"):
        lines.append(f"共 {d['days']} 天：{d['start_date']} 到 {d['end_date']}，吃完就不再提醒")
    elif d["repeat"] == "daily":
        lines.append(f"從 {d['start_date']} 開始")
    for n in notes or []:
        lines.append(f"（{n}）")
    lines.append("\n正確請按「確認」，要修改可以直接告訴我（例如：改成九點）。")
    return "\n".join(lines)


def edit_summary(med: dict, changes: dict, notes: list[str] | None = None) -> str:
    lines = [f"要修改「{med['name']}」："]
    if changes.get("dose_amount") or changes.get("dose_unit"):
        new_amount = changes.get("dose_amount") or med["dose_amount"]
        new_unit = changes.get("dose_unit") or med["dose_unit"]
        lines.append(f"劑量：{fmt_amount(med['dose_amount'])} {med['dose_unit']} → {fmt_amount(new_amount)} {new_unit}")
    if changes.get("times"):
        when = "每天 " if med.get("repeat", "daily") == "daily" else "（只提醒一次）"
        lines.append(f"時間：{'、'.join(med['times'])} → {when}{'、'.join(sorted(changes['times']))}")
    for n in notes or []:
        lines.append(f"（{n}）")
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


REPEAT_ONCE, REPEAT_DAILY = "只提醒這一次", "改成每天"


def add_choices(data: dict) -> list[tuple[str, str]]:
    """新增藥物的確認按鈕：確認／切換每天或一次／取消。"""
    toggle = REPEAT_ONCE if data["repeat"] == "daily" else REPEAT_DAILY
    return [("確認", "確認"), (toggle, toggle), ("取消", "取消")]


def advance_draft(event: MessageEvent, user_id: str, data: dict, notes: list[str] | None = None,
                  prefix: str = ""):
    """新增草稿還缺欄位就追問；齊全了就列出來請使用者確認。prefix 會加在訊息最前面。"""
    missing = agent.missing_fields(data)
    if missing:
        set_pending(user_id, mode="add", data=data, awaiting_confirm=False)
        name = f"「{data['name']}」" if data.get("name") and missing[0] != "name" else ""
        extra = "".join(f"\n（{n}）" for n in (notes or []) if not n.startswith("📷"))
        # 從藥袋照片來的：多一個「略過這一項」按鈕
        choices = [("略過這一項", "取消")] if user_id in IMAGE_QUEUE else None
        reply(event, prefix + name + FIELD_QUESTIONS[missing[0]] + extra, choices=choices)
        return
    data = agent.fill_defaults(data)
    notes = list(notes or [])
    notes += evaluator.check_time_passed(data, now_local(), LAST_TEXT.get(user_id, ""))  # Evaluator：時間是否已過
    same = db.find_medication(user_id, data["name"])
    if same and same["name"] == data["name"]:  # Evaluator：已經有同名的藥
        notes.append(f"⚠️ 你已經有「{same['name']}」{'、'.join(same['times'])}，確認後會再新增一筆；"
                     f"想改原本那筆請說「{same['name']}改成…」")
    set_pending(user_id, mode="add", data=data, awaiting_confirm=True)
    reply(event, prefix + add_summary(data, notes), choices=add_choices(data))


def next_from_queue(event: MessageEvent, user_id: str, prefix: str) -> bool:
    """藥袋還有下一種藥要確認：接著顯示。回傳 True 代表已經回覆了。"""
    queue = IMAGE_QUEUE.get(user_id)
    if not queue:
        IMAGE_QUEUE.pop(user_id, None)
        return False
    item = queue.pop(0)
    advance_draft(event, user_id, item["data"], item["notes"], prefix=prefix + "\n\n" + item["title"] + "\n")
    return True


def remember(user_id: str, label: str, undo):
    """記住最後一次寫入的動作和撤銷方法。"""
    LAST_ACTIONS[user_id] = {"label": label, "undo": undo, "ts": time.time()}


def try_undo(event: MessageEvent, user_id: str):
    """使用者說「取消」，但沒有等待確認的動作：撤銷 5 分鐘內最後一次寫入。"""
    last = LAST_ACTIONS.pop(user_id, None)
    if last is None or time.time() - last["ts"] > UNDO_WINDOW:
        reply(event, "目前沒有可以取消的動作喔。")
        return
    last["undo"]()
    reply(event, f"↩️ 已撤銷：{last['label']}")


def do_confirm(event: MessageEvent, user_id: str, pending: dict):
    """使用者按下「確認」：依照動作類型寫入資料庫。"""
    DRAFTS.pop(user_id, None)
    if pending["mode"] == "add":
        med = db.save_medication(user_id, pending["data"])
        remember(user_id, f"新增「{med.name}」", lambda: db.undo_add(med.id))
        if next_from_queue(event, user_id, f"✅ 已記下「{med.name}」。"):
            return
        reply(event, f"✅ 已記下「{med.name}」，時間到我會提醒你！\n想查詢可以問我「今天要吃什麼」。" + UNDO_HINT)
    elif pending["mode"] == "edit":
        med_id = pending["med"]["id"]
        snap = db.update_medication(med_id, pending["data"], today())
        remember(user_id, f"修改「{pending['med']['name']}」", lambda: db.undo_update(med_id, snap))
        reply(event, f"✅ 已更新「{pending['med']['name']}」。" + UNDO_HINT)
    elif pending["mode"] == "take":
        now = now_local()
        names, ids = [], []
        for log_id in pending["data"]["ids"]:
            status, info = db.take_dose(log_id, user_id, now)
            if status == "ok":
                ids.append(log_id)
                names.append(f"{info['name']} {fmt_amount(info['dose_amount'])} {info['dose_unit']}")
        if names:
            remember(user_id, "服藥打卡", lambda: db.undo_take(ids))
            reply(event, f"✅ 已記錄 {now:%H:%M} 服用：\n" + "\n".join(names) + UNDO_HINT)
        else:
            reply(event, "這幾筆剛剛已經記錄過了，請不要重複服用。")
    elif pending["mode"] == "photo_on":
        db.set_permission(user_id, max(1, db.get_permission(user_id)), now_local())
        reply(event, "✅ 已開啟拍照確認！下次提醒時，按「📷 拍照確認」就可以拍照。\n"
                     "也可以隨時用這個連結：\n" + liff.liff_url(""))
    elif pending["mode"] == "unbind":
        removed = db.remove_caregivers(user_id)
        me = reminders.display_name(configuration, user_id)
        for cg in removed:
            push_text(cg, f"{me} 已解除家屬綁定，之後不會再收到 {me} 的服藥通知。")
        reply(event, "✅ 已解除所有家屬，他們不會再收到你的服藥通知。" if removed else "目前沒有綁定的家屬。")
    elif pending["mode"] == "leave":
        patients = db.leave_as_caregiver(user_id)
        me = reminders.display_name(configuration, user_id)
        for p in patients:
            push_text(p, f"{me} 已不再是你的家屬聯絡人。")
        reply(event, "✅ 已退出，你不會再收到對方的服藥通知。" if patients else "你目前沒有在關心任何人。")
    elif pending["mode"] == "delete":
        med_id = pending["med"]["id"]
        schedule_ids = db.deactivate_medication(med_id)
        remember(user_id, f"停止「{pending['med']['name']}」", lambda: db.undo_deactivate(med_id, schedule_ids))
        reply(event, f"✅ 已停止「{pending['med']['name']}」的提醒，過去的服藥紀錄會保留。" + UNDO_HINT)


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
        elif r["status"] == "unconfirmed":
            mark = "❓ 照片待確認"
        elif r["status"] == "pending" or r["time"] >= now_hm:
            mark = "⏳ 待服"
        else:
            mark = "－ 未記錄"
        lines.append(f"{r['time']}　{r['name']} {fmt_amount(r['dose_amount'])} {r['dose_unit']}　{mark}")
    return "今天的服藥狀況：\n" + "\n".join(lines)


def handle_taken(event: MessageEvent, user_id: str, name: str | None = None, confirm: bool = False,
                 text: str = ""):
    """使用者說「吃了」：找最近該吃的藥打卡；如果剛剛已經吃過，提醒不要重複服用。
    confirm=True（由 AI 判斷出來的打卡）時，先請使用者確認再記錄。"""
    now = now_local()
    candidates = db.takeable_doses(user_id, now, name)
    if candidates:
        latest = max(c["due_at"] for c in candidates)  # 只打卡最近的那一個時段
        targets = [c for c in candidates if c["due_at"] == latest]
        if confirm:
            lines = [f"{c['name']} {fmt_amount(c['dose_amount'])} {c['dose_unit']}" for c in targets]
            set_pending(user_id, mode="take", data={"ids": [c["id"] for c in targets]}, awaiting_confirm=True)
            reply(event, f"要記錄 {now:%H:%M} 服用以下的藥嗎？\n" + "\n".join(lines), confirm_buttons=True)
            return
        names, ids = [], []
        for c in targets:
            status, info = db.take_dose(c["id"], user_id, now)
            if status == "ok":
                ids.append(c["id"])
                names.append(f"{info['name']} {fmt_amount(info['dose_amount'])} {info['dose_unit']}")
        late = int((now - latest).total_seconds() // 60)
        note = f"\n（比預定的 {latest:%H:%M} 晚了 {late} 分鐘，下次要準時喔）" if late > 60 else ""
        remember(user_id, "服藥打卡", lambda: db.undo_take(ids))
        reply(event, f"✅ 已記錄 {now:%H:%M} 服用：\n" + "\n".join(names) + note + UNDO_HINT)
        return
    recent = db.recently_taken(user_id, now, name)
    if recent:
        lines = [f"・{r['taken_at']:%H:%M} {r['name']}" for r in recent]
        reply(event, "⚠️ 剛剛已經記錄吃過了：\n" + "\n".join(lines)
              + "\n請不要重複服用。如果不確定有沒有吃，可以先問藥師。")
        return
    target = f"「{name}」" if name else "要吃的藥"
    if text and not any(w in text for w in evaluator.PAST_WORDS):
        # 「吃感冒藥」：看不出已經吃了，比較像是想吃或想設定提醒 → 主動提議
        reply(event, f"目前沒有{target}的服藥時間。要幫你設定提醒嗎？",
              choices=[("設定提醒", f"提醒我{text}"), ("先不用", "先不用")])
        return
    reply(event, f"最近沒有找到{target}的服藥時間喔（前 3 小時到後 30 分鐘內）。\n"
                 "可以問我「今天要吃什麼」看看今天的安排。")


# ---------- 家屬綁定 ----------

PHOTO_ON_WORDS = {"開啟拍照確認", "開拍照確認", "啟用拍照確認"}
PHOTO_OFF_WORDS = {"關閉拍照確認", "關拍照確認", "停用拍照確認"}
PHOTO_CONSENT = (
    "📷 拍照確認服藥（權限 L1）\n"
    "開啟後，提醒訊息會多一個「拍照確認」按鈕。吃藥前把藥放在手心拍一張照片，AI 會確認照片裡有沒有藥、數量對不對。\n\n"
    "・照片只用來判斷，判斷完立刻刪除，不會存檔\n"
    "・照片會交給 Google Gemini 判斷，請不要拍到臉或證件\n"
    "・隨時說「關閉拍照確認」就能關掉\n\n"
    "同意的話請按「同意開啟」。"
)
INVITE_WORDS = {"邀請家屬", "綁定家屬", "新增家屬", "加家屬", "家屬綁定"}
LIST_WORDS = {"我的家屬", "家屬", "家屬名單"}
UNBIND_WORDS = {"解除家屬", "移除家屬", "刪除家屬"}
LEAVE_WORDS = {"解除綁定", "退出家屬", "不當家屬了", "取消關心"}
CODE_RE = re.compile(r"^(?:綁定|绑定)?\s*(\d{6})$")
LATE_MIN = int(db.LATE_LIMIT.total_seconds() // 60)


def handle_family(event: MessageEvent, user_id: str, text: str) -> bool:
    """家屬相關的指令，全部用規則處理（不問 Gemini）。有處理回傳 True。"""
    if text in PHOTO_ON_WORDS:
        if not liff.LIFF_ID:
            reply(event, "拍照確認還沒有設定好（缺少 LIFF_ID），請先完成 LINE 後台的 LIFF 設定。")
            return True
        set_pending(user_id, mode="photo_on", data={}, awaiting_confirm=True)
        reply(event, PHOTO_CONSENT, choices=[("同意開啟", "確認"), ("先不要", "取消")])
        return True
    if text in PHOTO_OFF_WORDS:
        db.set_permission(user_id, 0, now_local())
        reply(event, "已關閉拍照確認，提醒訊息不會再出現拍照按鈕。")
        return True

    if text in INVITE_WORDS:
        code = db.create_invite(user_id, now_local())
        reply_texts(event, [
            "👨‍👩‍👧 邀請家屬\n請家屬先加「用藥小管家」好友，再把下一則訊息原封不動傳給我（30 分鐘內有效）。\n\n"
            f"綁定後，你超過 {LATE_MIN} 分鐘沒有服藥紀錄時，家屬會收到 LINE 通知；"
            "你隨時可以說「解除家屬」取消。",
            f"綁定 {code}",
        ])
        return True

    m = CODE_RE.match(text)
    if m:
        status, info = db.claim_invite(m.group(1), user_id, now_local())
        if status == "ok":
            me = reminders.display_name(configuration, user_id, "一位家人")
            elder = reminders.display_name(configuration, info["patient_line_id"], "對方")
            try:
                reminders.push(configuration, info["patient_line_id"], [TemplateMessage(
                    alt_text=f"{me} 想成為你的家屬聯絡人",
                    template=ButtonsTemplate(
                        text=f"「{me}」想成為你的家屬聯絡人。\n同意後，你漏吃藥時對方會收到 LINE 通知。"[:160],
                        actions=[
                            PostbackAction(label="同意", data=f"care_accept:{info['id']}", display_text="同意"),
                            PostbackAction(label="拒絕", data=f"care_reject:{info['id']}", display_text="拒絕"),
                        ]),
                )])
            except Exception as e:
                print("推播失敗：", e)
            reply(event, f"已送出，等「{elder}」按下「同意」就完成綁定 👍")
        else:
            reply(event, {
                "invalid": "邀請碼不正確，請確認是 6 位數字。",
                "expired": "邀請碼已經過期了（30 分鐘），請對方重新說「邀請家屬」。",
                "self": "不能綁定自己喔 😄",
                "already": "你已經是對方的家屬聯絡人了。",
            }[status])
        return True

    if text in LIST_WORDS:
        mine = [reminders.display_name(configuration, c, "（名稱未知）") for c in db.active_caregivers(user_id)]
        caring = [reminders.display_name(configuration, p, "（名稱未知）") for p in db.patients_of(user_id)]
        lines = []
        lines.append(f"你的家屬：{'、'.join(mine)}" if mine else "你目前沒有綁定家屬。說「邀請家屬」可以開始設定。")
        if caring:
            lines.append(f"你正在關心：{'、'.join(caring)}")
        reply(event, "\n".join(lines))
        return True

    if text in UNBIND_WORDS:
        if not db.active_caregivers(user_id):
            reply(event, "你目前沒有綁定家屬。")
            return True
        set_pending(user_id, mode="unbind", data={}, awaiting_confirm=True)
        reply(event, "確定要解除所有家屬嗎？解除後他們不會再收到你的服藥通知。", confirm_buttons=True)
        return True

    if text in LEAVE_WORDS:
        if not db.patients_of(user_id):
            reply(event, "你目前沒有在關心任何人。")
            return True
        set_pending(user_id, mode="leave", data={}, awaiting_confirm=True)
        reply(event, "確定不再接收對方的服藥通知嗎？", confirm_buttons=True)
        return True
    return False


@handler.add(PostbackEvent)
def handle_postback(event: PostbackEvent):
    """提醒訊息上的按鈕：taken:<紀錄編號> 已服用、snooze:<紀錄編號> 晚點提醒。"""
    user_id = event.source.user_id
    action, _, log_id = event.postback.data.partition(":")
    if not log_id.isdigit():
        return
    now = now_local()
    if action in ("care_accept", "care_reject"):  # 長輩回答家屬綁定請求
        info = db.answer_caregiver(int(log_id), user_id, accept=action == "care_accept")
        if info is None:
            reply(event, "這個請求已經處理過或失效了。")
            return
        cg_name = reminders.display_name(configuration, info["caregiver_line_id"], "對方")
        me = reminders.display_name(configuration, user_id, "對方")
        if action == "care_accept":
            reply(event, f"✅ 已綁定「{cg_name}」。之後你超過 {LATE_MIN} 分鐘沒有服藥紀錄，對方會收到通知。\n"
                         "說「解除家屬」可以隨時取消。")
            push_text(info["caregiver_line_id"], f"✅ {me} 已同意！之後 {me} 漏吃藥時，你會收到 LINE 通知。")
        else:
            reply(event, "好的，已拒絕。")
            push_text(info["caregiver_line_id"], f"{me} 沒有同意綁定。")
        return
    if action == "taken":
        status, info = db.take_dose(int(log_id), user_id, now)
        if status == "ok":
            remember(user_id, f"「{info['name']}」服藥打卡", lambda: db.undo_take([int(log_id)]))
            reply(event, f"✅ 已記錄 {now:%H:%M} 服用「{info['name']}」，做得好！" + UNDO_HINT)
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


@handler.add(MessageEvent, message=ImageMessageContent)
def handle_image(event: MessageEvent):
    """使用者傳照片：當成藥袋，請 Gemini 讀出用藥資訊，Evaluator 檢查後逐一請使用者確認。
    照片只在記憶體中使用，處理完就丟掉，不存檔。"""
    user_id = event.source.user_id
    DRAFTS.pop(user_id, None)
    IMAGE_QUEUE.pop(user_id, None)
    show_loading(user_id)
    try:
        with ApiClient(configuration) as api_client:
            image = bytes(MessagingApiBlob(api_client).get_message_content(event.message.id))
        result = agent.parse_image(image)
    except Exception as e:
        print("藥袋辨識錯誤：", e)
        reply(event, "照片暫時讀不了，請過一分鐘再傳一次 🙏")
        return
    finally:
        image = None  # 不保留照片

    items = [i for i in result.items if i.name] if result.is_medicine else []
    if not items:
        reason = f"（{result.reason}）" if result.reason else ""
        reply(event, f"這張照片看不出藥名和用法{reason}。\n"
                     "請拍清楚藥袋上「藥名」和「用法」的部分就好，不需要拍到姓名等個人資料。")
        return

    drafts = []
    for n, item in enumerate(items, 1):
        notes = evaluator.check_image_item(item)
        data = {"name": item.name, "dose_amount": item.dose_amount, "dose_unit": agent.normalize_unit(item.dose_unit),
                "kind": item.kind or "drug", "times": item.times, "repeat": "daily", "days": item.days}
        data = {k: v for k, v in data.items() if v not in (None, [], "")}
        notes += evaluator.check_course(data, result.dispense_date, today())  # 療程是否已結束
        title = f"【藥袋第 {n}/{len(items)} 項】" if len(items) > 1 else ""
        drafts.append({"data": data, "notes": notes, "title": title})
    if result.has_personal_info:  # 保護個資：提醒下次只拍需要的部分
        drafts[0]["notes"].append("🔒 照片裡拍到了姓名或病歷號，下次只拍「藥品名稱到用法」那一段就好")
    first = drafts.pop(0)
    IMAGE_QUEUE[user_id] = drafts
    intro = f"從照片讀到 {len(items)} 種藥，我們一項一項確認。\n\n{first['title']}\n" if len(items) > 1 else ""
    advance_draft(event, user_id, first["data"], first["notes"], prefix=intro)


@handler.add(MessageEvent, message=TextMessageContent)
def handle_text(event: MessageEvent):
    user_id = event.source.user_id
    text = event.message.text.strip()
    pending = get_pending(user_id)
    if any(ch.isdigit() for ch in text) or any(w in text for w in evaluator.PERIODS):
        LAST_TEXT[user_id] = text

    # 0. 服藥打卡的常見說法，直接處理，不用問 Gemini
    if text in TAKEN_WORDS and not (pending and pending["awaiting_confirm"]):
        handle_taken(event, user_id)
        return
    # 0b. 家屬綁定相關指令
    if not (pending and pending["awaiting_confirm"]) and handle_family(event, user_id, text):
        return

    # 1. 正在等使用者確認：先處理「確認／取消」，不用問 Gemini
    if text in NO or text in UNDO_WORDS or text == "先不用":
        if pending:                 # 有還沒完成或等待確認的動作 → 取消它
            DRAFTS.pop(user_id, None)
            if pending["mode"] == "add" and next_from_queue(event, user_id, "好的，這一項略過。"):
                return
            IMAGE_QUEUE.pop(user_id, None)
            reply(event, "好的，已取消，沒有做任何變更。")
        elif text in UNDO_WORDS:    # 只有明確說「取消／撤銷」才撤銷剛存的資料，避免「不用」誤觸
            try_undo(event, user_id)
        else:
            reply(event, "好的，有需要再跟我說～")
        return
    if pending and pending["awaiting_confirm"]:
        if text in YES:
            do_confirm(event, user_id, pending)
            return
        if pending["mode"] == "add" and text in (REPEAT_ONCE, REPEAT_DAILY):  # 切換每天／一次，不用問 Gemini
            data = dict(pending["data"])
            data["repeat"] = "once" if text == REPEAT_ONCE else "daily"
            notes = evaluator.check_time_passed(data, now_local(), LAST_TEXT.get(user_id, ""))
            set_pending(user_id, mode="add", data=data, awaiting_confirm=True)
            reply(event, add_summary(data, notes), choices=add_choices(data))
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
        # Planner + Generator：Gemini 判斷意圖並產生欄位
        result = agent.parse_message(text, add_draft)
        # Evaluator：檢查結果，不合理就請 Gemini 依回饋重做，再不行用規則修正或改問使用者
        result, verdict = evaluator.evaluate(
            text, result, lambda feedback: agent.parse_message(text, add_draft, feedback))
    except Exception as e:
        print("Gemini 錯誤：", e)
        note = "你剛剛的資料我還記著，" if add_draft else ""
        reply(event, f"AI 暫時有點忙，{note}請過一分鐘再傳一次 🙏")
        return
    notes = verdict.notes
    fields = {k: v for k, v in result.model_dump().items() if k != "intent" and v not in (None, [], "")}
    if verdict.question:
        if result.intent == "add_medication":  # 劑量有疑慮：先保留其他欄位，等使用者重新回答劑量
            data = dict(add_draft) if add_draft else {}
            data.update({k: v for k, v in fields.items() if k not in ("dose_amount", "dose_unit")})
            data.pop("dose_amount", None)
            data.pop("dose_unit", None)
            set_pending(user_id, mode="add", data=data, awaiting_confirm=False)
        reply(event, verdict.question)
        return

    # 看不出是要設定提醒還是已經吃了 → 讓使用者選
    if evaluator.is_ambiguous_eat(text, result):
        reply(event, "你是要：", choices=[("設定提醒", f"提醒我{text}"), ("我已經吃了", "吃了")])
        return

    if result.intent == "add_medication":
        data = dict(add_draft) if add_draft else {}
        data.update(fields)
        advance_draft(event, user_id, data, notes)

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
        reply(event, edit_summary(med, changes, notes), confirm_buttons=True)

    elif result.intent == "query_today":
        reply(event, today_text(user_id))

    elif result.intent == "mark_taken":
        handle_taken(event, user_id, result.name, confirm=True, text=text)  # AI 判斷的打卡，先確認

    elif result.intent == "health_concern":
        reply(event, HEALTH_REPLY)

    else:
        reply(event, HELP_REPLY)
