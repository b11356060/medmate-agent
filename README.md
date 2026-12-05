# 用藥與保健品智慧管家 MedMate Agent

> 透過 LINE 提醒長輩與忙碌上班族按時服藥，並以「分級權限」確認服藥真的發生的 AI Agent。

![status](https://img.shields.io/badge/status-開發中-orange) ![python](https://img.shields.io/badge/python-3.11+-blue) ![license](https://img.shields.io/badge/license-MIT-green)

## 為什麼做這個

長期服藥的人常遇到兩個問題：**忘記吃**，或是**忘記剛剛有沒有吃**而重複服藥。傳統鬧鐘只能提醒，無法確認使用者是否真的吃了藥。

本專案是一個在 LINE 上運作的 AI Agent：

- 用自然語言或語音登錄藥物（「明天早上八點吃一顆維他命C」），或**直接拍藥袋照片自動建檔**
- 到時間自動推播提醒（附「已服用／晚點提醒」按鈕），沒回應會再提醒一次
- 偵測一小時內的重複服藥並警告
- 依使用者同意開放的**權限等級**，用拍照、鏡頭或藥盒事件確認服藥
- 漏吃時逐級通知家屬
- 家屬可在網頁儀表板查看服藥紀錄與完成率

## 權限分級

| 等級 | 開放權限 | 確認方式 |
| --- | --- | --- |
| L0 基本 | LINE 文字／語音 | 使用者自行回報 |
| L1 拍照確認 | 手機相機（LINE LIFF） | 上傳照片，由 AI 辨識藥物 |
| L2 鏡頭監控 | 筆電鏡頭（僅服藥時段） | MediaPipe 辨識服藥動作 |
| L3 感測＋通報 | 藥盒事件（目前以軟體模擬）、家屬通知 | 多重訊號交叉比對 |

影像只在使用者裝置端處理，後端只儲存「已服藥／未服藥」與信心分數，不儲存任何影像。

## 系統架構

```
長者 LINE ─┐                         ┌─ Gemini API（解析文字、語音、照片）
LIFF 拍照頁 ┼─► FastAPI 後端 ─────────┤
筆電鏡頭程式 ┤    ├ Webhook 接收        └─ SQLite（排程、服藥紀錄）
模擬藥盒按鈕 ┘    ├ Agent 核心（LLM 判斷意圖、呼叫 Skill）
家屬 LINE＋網頁 ◄─ ├ Skills（建檔、確認、查詢、通報）
                  └ APScheduler（定時提醒、逾時升級）
```

## 技術

Python · FastAPI · LINE Messaging API（line-bot-sdk v3）· LINE LIFF· Google Gemini API · SQLite / SQLAlchemy · APScheduler · LINE LIFF · Chart.js · MediaPipe · ngrok

## 開發進度

- [x] 第 1 週：LINE echo bot、Gemini 金鑰測試
- [x] 第 2 週：Gemini 解析自然語言、確認後存入 SQLite、修改與停用藥物、查詢今日用藥
- [x] 第 3 週：定時推播提醒、服藥打卡、重複服藥警告、未回應再提醒、漏服判定
- [x] 第 4 週：Evaluator 檢查層、AI 打卡確認、離線測試集（簡單題＋困難題）、5 分鐘內撤銷
- [ ] 第 4 週：實測準確率、錄製 demo
- [x] 第 5 週：藥袋拍照建檔（多種藥逐一確認、療程天數自動結束、舊藥袋警告、照片不留存）
- [x] 第 5 週：家屬綁定（邀請碼＋長輩本人同意）與漏服通知、雙方都能隨時解除
- [x] 第 6 週：LIFF 拍照確認服藥（本人同意開啟、Evaluator 判斷數量與信心、照片不留存）
- [ ] 第 6 週：家屬網頁儀表板（含三級家屬權限：只收通知／提議修改／授權代管）
- [ ] 第 7–8 週：鏡頭動作辨識、模擬藥盒、交叉比對
- [ ] 第 9–10 週：指標實測與報告

## 在自己電腦上執行

1. 安裝 Python 3.11+ 與 [ngrok](https://ngrok.com/)
2. 安裝套件：
   ```bash
   pip install -r requirements.txt
   ```
3. 複製 `.env.example` 為 `.env`，填入 LINE Channel secret、Channel access token 與 Gemini API 金鑰
4. 測試 Gemini：
   ```bash
   python test_gemini.py
   ```
5. 啟動伺服器，並在另一個終端機開 ngrok：
   ```bash
   uvicorn main:app --reload --port 8000
   ngrok http 8000
   ```
6. 在 LINE Developers 將 Webhook URL 設為 `https://<你的 ngrok 網址>/callback`

## 設計重點

- **Planner → Generator → Evaluator 架構**（參考 Anthropic [Harness design](https://www.anthropic.com/engineering/harness-design-long-running-apps)）：Gemini 判斷意圖並產生欄位，寫入前由獨立的 Evaluator（`evaluator.py`）用規則檢查時段、意圖、劑量是否合理；不合理就附上問題請 Gemini 重做，仍不合理則以規則修正或改問使用者，最後再由使用者確認。
- **離線測試集**：`eval_test.py` 分成簡單題 50 句、困難題 21 句（口語、錯字、模稜兩可、一句多件事），比較 Gemini 原始準確率與經過 Evaluator 後的準確率。
- **5 分鐘內可撤銷**：新增、修改、停用、打卡之後說「取消」即可還原，避免長輩按錯。
- **規則優先、AI 備援**：「一顆」「吃了」這類簡單回答直接用規則判斷，複雜句子才交給 Gemini，省額度也不怕 AI 塞車。
- **模型備援**：Gemini 回 503／429 時自動重試並依序改用備用模型。
- **寫入前一律確認**：新增、修改、停用藥物都先列出內容請使用者確認，避免 AI 解析錯誤直接寫進資料庫。
- **節省推播額度**：同一時間的多顆藥合併成一次推播。

## 安全與限制

- 本專案是**服藥提醒工具，不提供醫療診斷或劑量建議**；身體不適時一律建議諮詢醫師或藥師。
- 測試資料皆為假資料。請勿將真實病歷或個人健康資料放入本專案或上傳至 GitHub。
- 鏡頭辨識可能被「假裝吃藥」騙過，因此設計上以多重訊號交叉比對，並在信心不足時交由人工確認。

## 授權

MIT License
