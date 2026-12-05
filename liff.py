"""LIFF 網頁（在 LINE 裡打開的網頁）：拍照確認服藥（L1）。

流程：提醒訊息上的「📷 拍照確認」→ 打開 LIFF 網頁 → 用 LINE 身分登入 → 拍藥的照片
→ 後端驗證身分 → Gemini 看照片（Generator）→ Evaluator 判斷能不能算已服藥 → 照片立刻丟掉。
"""
import base64
import json
import os
import urllib.parse
import urllib.request
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

import agent
import db
import evaluator
import reminders

router = APIRouter()
LIFF_ID = os.getenv("LIFF_ID", "")
LOGIN_CHANNEL_ID = os.getenv("LINE_LOGIN_CHANNEL_ID", "")
MAX_PHOTO_BYTES = 3 * 1024 * 1024
PAGES = Path(__file__).parent / "pages"


def liff_url(path_query: str = "") -> str | None:
    """提醒訊息上要放的 LIFF 連結；沒有設定 LIFF_ID 就回傳 None（不顯示拍照按鈕）。"""
    return f"https://liff.line.me/{LIFF_ID}{path_query}" if LIFF_ID else None


def _get_json(url: str, token: str | None = None) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def verify_user(access_token: str) -> str:
    """用 LINE 驗證網頁送來的 access token，確認是誰，回傳 LINE userId。
    不能只相信網頁說「我是某某人」，一定要向 LINE 查證。"""
    try:
        info = _get_json("https://api.line.me/oauth2/v2.1/verify?access_token="
                         + urllib.parse.quote(access_token))
        if LOGIN_CHANNEL_ID and str(info.get("client_id")) != LOGIN_CHANNEL_ID:
            raise HTTPException(401, "這個登入不是來自用藥小管家")
        if int(info.get("expires_in", 0)) <= 0:
            raise HTTPException(401, "登入已過期，請重新打開")
        return _get_json("https://api.line.me/v2/profile", access_token)["userId"]
    except HTTPException:
        raise
    except Exception as e:
        print("LIFF 身分驗證失敗：", e)
        raise HTTPException(401, "無法確認你的身分，請從 LINE 重新打開")


def fmt(info: dict) -> str:
    return f"{info['name']} {reminders.fmt_amount(info['dose_amount'])} {info['dose_unit']}"


@router.get("/liff/photo", response_class=HTMLResponse)
def photo_page():
    html = (PAGES / "photo.html").read_text(encoding="utf-8")
    return html.replace("{{LIFF_ID}}", LIFF_ID)


class TokenBody(BaseModel):
    access_token: str


@router.post("/api/doses")
def api_doses(body: TokenBody):
    """這個人現在可以拍照確認的藥（前 3 小時到後 30 分鐘內、還沒打卡的）。"""
    user_id = verify_user(body.access_token)
    if db.get_permission(user_id) < 1:
        return {"enabled": False, "doses": []}
    doses = db.takeable_doses(user_id, reminders.now_local())
    return {"enabled": True, "doses": [
        {"id": d["id"], "time": d["due_at"].strftime("%H:%M"), "label": fmt(d), "status": d["status"]}
        for d in doses]}


class PhotoBody(BaseModel):
    access_token: str
    log_id: int
    image_base64: str


@router.post("/api/photo-confirm")
def api_photo_confirm(body: PhotoBody):
    user_id = verify_user(body.access_token)
    if db.get_permission(user_id) < 1:
        raise HTTPException(403, "你還沒有開啟拍照確認，請在 LINE 說「開啟拍照確認」")
    info = db.dose_for_photo(body.log_id, user_id)
    if info is None:
        raise HTTPException(404, "找不到這次的服藥提醒")
    if info["status"] == "taken":
        return {"ok": False, "message": f"這次的「{info['name']}」已經記錄過了，請不要重複服用。"}
    try:
        image = base64.b64decode(body.image_base64.split(",")[-1])
    except Exception:
        raise HTTPException(400, "照片格式不對，請再拍一次")
    if len(image) > MAX_PHOTO_BYTES:
        raise HTTPException(413, "照片太大了，請再拍一次")
    try:
        photo = agent.check_pill_photo(image, fmt(info))
    except Exception as e:
        print("服藥照片辨識錯誤：", e)
        return {"ok": False, "message": "AI 暫時有點忙，請過一分鐘再試，或回到 LINE 手動按「已服用」。"}
    finally:
        image = None  # 照片不保留
    passed, message = evaluator.judge_pill_photo(photo, info["dose_amount"], info["dose_unit"])
    db.record_photo_check(info["id"], user_id, reminders.now_local(), passed, photo.confidence)
    print(f"[拍照確認] {info['name']} 通過={passed} 信心={photo.confidence:.2f}")
    return {"ok": passed, "message": message}
