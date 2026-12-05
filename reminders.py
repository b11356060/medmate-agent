"""定時提醒：每 30 秒檢查一次，時間到就用 LINE 推播提醒，附上「已服用／晚點提醒」按鈕。

注意：主動推播會消耗 LINE 每月免費額度（輕用量 200 則）。
同一個人同一時間的多顆藥會合併成一次推播（最多 5 個訊息框），只算 1 則。
"""
import os
from collections import defaultdict
from datetime import datetime

from apscheduler.schedulers.background import BackgroundScheduler
from linebot.v3.messaging import (
    ApiClient, ButtonsTemplate, Configuration, MessagingApi, PostbackAction, PushMessageRequest,
    TemplateMessage, TextMessage, URIAction,
)

import db
from agent import TZ

REPEAT_MINUTES = int(os.getenv("REMINDER_REPEAT_MINUTES", "15"))  # 沒回應多久後再提醒一次
SNOOZE_MINUTES = int(os.getenv("REMINDER_SNOOZE_MINUTES", "10"))  # 按「晚點提醒」延後幾分鐘

_scheduler: BackgroundScheduler | None = None
_names: dict[str, str] = {}


def display_name(configuration: Configuration, user_id: str, fallback: str = "你的家人") -> str:
    """查 LINE 顯示名稱（有快取）。對方沒有加好友或查詢失敗時用預設稱呼。"""
    if user_id not in _names:
        try:
            with ApiClient(configuration) as api_client:
                _names[user_id] = MessagingApi(api_client).get_profile(user_id).display_name
        except Exception:
            return fallback
    return _names[user_id]


def notify_caregivers(configuration: Configuration, missed: list[dict]):
    """漏服時推播給綁定的家屬（同一位長輩、同一次檢查的漏服合併成一則）。"""
    by_patient = defaultdict(list)
    for info in missed:
        by_patient[info["line_user_id"]].append(info)
    for patient_id, items in by_patient.items():
        caregivers = db.active_caregivers(patient_id)
        if not caregivers:
            continue
        name = display_name(configuration, patient_id)
        lines = [f"・{i['due_at']:%H:%M} {i['name']} {fmt_amount(i['dose_amount'])} {i['dose_unit']}" for i in items]
        text = (f"⚠️ {name} 有藥超過 {int(db.LATE_LIMIT.total_seconds() // 60)} 分鐘還沒有服藥紀錄：\n"
                + "\n".join(lines) + "\n\n可以打個電話關心一下。（用藥小管家自動通知）")
        for cg in caregivers:
            try:
                push(configuration, cg, [TextMessage(text=text)])
                print(f"[家屬通知] 已通知 {cg[:8]}… 關於 {patient_id[:8]}… 的漏服")
            except Exception as e:
                print("[家屬通知] 推播失敗：", e)


def now_local() -> datetime:
    """台灣時間（不帶時區資訊，和資料庫裡的時間一致）。"""
    return datetime.now(TZ).replace(tzinfo=None)


def fmt_amount(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else str(x)


def reminder_actions(info: dict) -> list:
    actions = [
        PostbackAction(label="✅ 已服用", data=f"taken:{info['id']}", display_text=f"已服用{info['name']}"),
        PostbackAction(label=f"⏰ {SNOOZE_MINUTES} 分鐘後提醒", data=f"snooze:{info['id']}",
                       display_text="晚點提醒我"),
    ]
    liff_id = os.getenv("LIFF_ID", "")
    if liff_id and info.get("permission_level", 0) >= 1:  # 開啟 L1 才顯示拍照按鈕
        actions.insert(1, URIAction(label="📷 拍照確認", uri=f"https://liff.line.me/{liff_id}?log={info['id']}"))
    return actions


def reminder_message(info: dict) -> TemplateMessage:
    again = "（再提醒一次）" if info["remind_count"] > 1 else ""
    text = (f"⏰ {info['due_at'].strftime('%H:%M')} 該吃藥了{again}\n"
            f"{info['name']} {fmt_amount(info['dose_amount'])} {info['dose_unit']}")
    return TemplateMessage(
        alt_text=f"該吃{info['name']}了",
        template=ButtonsTemplate(text=text[:160], actions=reminder_actions(info)),
    )


def push(configuration: Configuration, user_id: str, messages: list):
    with ApiClient(configuration) as api_client:
        api = MessagingApi(api_client)
        for i in range(0, len(messages), 5):  # 一次最多 5 個訊息框
            api.push_message(PushMessageRequest(to=user_id, messages=messages[i:i + 5]))


def tick(configuration: Configuration):
    """排程器每次執行的工作。"""
    now = now_local()
    try:
        db.ensure_dose_logs(now)
        due = db.pop_due_reminders(now, REPEAT_MINUTES)
        by_user = defaultdict(list)
        for info in due:
            by_user[info["line_user_id"]].append(reminder_message(info))
        for user_id, messages in by_user.items():
            try:
                push(configuration, user_id, messages)
                print(f"[提醒] {now:%H:%M} 推播 {len(messages)} 則給 {user_id[:8]}…")
            except Exception as e:
                print("[提醒] 推播失敗：", e)
        missed = db.mark_missed(now)
        for info in missed:
            print(f"[提醒] 漏服：{info['name']} {info['due_at']:%H:%M}")
        if missed:
            notify_caregivers(configuration, missed)
    except Exception as e:
        print("[提醒] 排程錯誤：", e)


def start(configuration: Configuration):
    global _scheduler
    if _scheduler is None:
        _scheduler = BackgroundScheduler(timezone=str(TZ))
        _scheduler.add_job(tick, "interval", seconds=30, args=[configuration],
                           id="tick", max_instances=1, coalesce=True)
        _scheduler.start()
        print(f"[提醒] 排程器啟動：每 30 秒檢查一次，未回應 {REPEAT_MINUTES} 分鐘後再提醒")


def stop():
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
