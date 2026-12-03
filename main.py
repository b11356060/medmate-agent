"""用藥與保健品智慧管家 - 第一步：LINE echo bot
你傳什麼，機器人就回什麼。確認 LINE 和你的電腦連得上。

啟動方式：
    uvicorn main:app --reload --port 8000
"""
import os

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    MessagingApi,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import MessageEvent, TextMessageContent

load_dotenv()  # 讀取 .env 裡的金鑰

CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET")
CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
if not CHANNEL_SECRET or not CHANNEL_ACCESS_TOKEN:
    raise RuntimeError("請先在 .env 填好 LINE_CHANNEL_SECRET 和 LINE_CHANNEL_ACCESS_TOKEN")

app = FastAPI()
handler = WebhookHandler(CHANNEL_SECRET)
configuration = Configuration(access_token=CHANNEL_ACCESS_TOKEN)


@app.get("/")
def health():
    """用瀏覽器打開 http://localhost:8000 看到這行，代表伺服器有在跑。"""
    return {"status": "ok"}


@app.post("/callback")
async def callback(request: Request):
    """LINE 會把使用者傳的訊息送到這個網址。"""
    signature = request.headers.get("X-Line-Signature", "")
    body = (await request.body()).decode("utf-8")
    try:
        handler.handle(body, signature)  # 驗證訊息真的來自 LINE，再交給下面的函式
    except InvalidSignatureError:
        raise HTTPException(status_code=400, detail="簽章錯誤，請檢查 Channel secret")
    return "OK"


@handler.add(MessageEvent, message=TextMessageContent)
def handle_text(event: MessageEvent):
    """收到文字訊息：先原封不動回傳（之後這裡會換成 Agent 解析）。"""
    user_text = event.message.text
    with ApiClient(configuration) as api_client:
        MessagingApi(api_client).reply_message(
            ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text=f"你說：{user_text}")],
            )
        )
