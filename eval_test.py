"""離線測試集（Offline Evaluator）：用 50 句測試句實際呼叫 Gemini，計算解析準確率。

比較兩個數字：
  ・Gemini 原始準確率：只有 Planner + Generator
  ・經過 Evaluator 後的準確率：加上檢查、退回重做、規則修正

每次修改 prompt、換模型之後跑一次，確認準確率沒有下降。
執行：
  python eval_test.py        全部（簡單題 50 句＋困難題 21 句，約 8–12 分鐘）
  python eval_test.py hard   只跑困難題（約 3 分鐘）
  python eval_test.py basic  只跑簡單題
（免費額度每分鐘有次數上限，所以每句之間會等幾秒）
結果會存成 eval_results.csv，可以直接拿去寫報告。
"""
import csv
import sys
import time

from dotenv import load_dotenv

load_dotenv()

import agent  # noqa: E402
import evaluator  # noqa: E402

M, N, E = ["08:00"], ["12:00"], ["20:00"]  # 早、中、晚的預設時間

# (句子, 預期意圖, 預期欄位)；欄位沒列出的就不檢查
CASES = [
    # ---- 新增藥物 add_medication ----
    ("每天早上八點吃一顆維他命C", "add_medication", dict(name="維他命C", dose_amount=1, times=["08:00"], repeat="daily")),
    ("降血壓藥早晚各一顆", "add_medication", dict(name="降血壓藥", dose_amount=1, times=M + E, repeat="daily")),
    ("晚上8點吃兩顆魚油", "add_medication", dict(name="魚油", dose_amount=2, times=["20:00"])),
    ("明天早上九點吃一顆感冒藥", "add_medication", dict(name="感冒藥", dose_amount=1, times=["09:00"], repeat="once")),
    ("睡前吃一顆安眠藥", "add_medication", dict(name="安眠藥", dose_amount=1, times=["22:00"])),
    ("中午吃一包胃藥", "add_medication", dict(name="胃藥", dose_amount=1, times=N)),
    ("每天下午三點吃半顆降血糖藥", "add_medication", dict(name="降血糖藥", dose_amount=0.5, times=["15:00"])),
    ("葉黃素每天中午一顆", "add_medication", dict(name="葉黃素", dose_amount=1, times=N, repeat="daily")),
    ("提醒我今天晚上十點吃益生菌", "add_medication", dict(name="益生菌", times=["22:00"])),
    ("每天早上7點半吃一錠甲狀腺藥", "add_medication", dict(name="甲狀腺藥", dose_amount=1, times=["07:30"])),
    ("消炎藥早中晚各吃一顆", "add_medication", dict(name="消炎藥", dose_amount=1, times=M + N + E)),
    ("B群每天早上吃", "add_medication", dict(name="B群", times=M)),
    ("今天 23:38 吃一顆維他命C", "add_medication", dict(name="維他命C", dose_amount=1, times=["23:38"], repeat="once")),
    ("晚上九點半吃兩顆鈣片", "add_medication", dict(name="鈣片", dose_amount=2, times=["21:30"])),
    ("每天晚上吃一顆魚油", "add_medication", dict(name="魚油", dose_amount=1, times=E, repeat="daily")),
    ("早上六點吃一顆降血壓藥", "add_medication", dict(name="降血壓藥", dose_amount=1, times=["06:00"])),
    ("每天中午十二點半吃一顆葡萄糖胺", "add_medication", dict(name="葡萄糖胺", dose_amount=1, times=["12:30"])),
    ("晚上十一點吃一顆褪黑激素", "add_medication", dict(name="褪黑激素", dose_amount=1, times=["23:00"])),
    ("每天早晚吃兩顆益生菌", "add_medication", dict(name="益生菌", dose_amount=2, times=M + E)),
    ("明天下午兩點吃一顆止痛藥", "add_medication", dict(name="止痛藥", dose_amount=1, times=["14:00"], repeat="once")),
    # ---- 修改已設定的藥 edit_medication ----
    ("葉黃素改成中午吃", "edit_medication", dict(name="葉黃素", times=N)),
    ("魚油改成兩顆", "edit_medication", dict(name="魚油", dose_amount=2)),
    ("降血壓藥改到晚上九點", "edit_medication", dict(name="降血壓藥", times=["21:00"])),
    ("把B群改成早上吃", "edit_medication", dict(name="B群", times=M)),
    ("鈣片改成每次一顆", "edit_medication", dict(name="鈣片", dose_amount=1)),
    # ---- 停止提醒 delete_medication ----
    ("不吃B群了", "delete_medication", dict(name="B群")),
    ("刪掉魚油", "delete_medication", dict(name="魚油")),
    ("葉黃素不用再提醒了", "delete_medication", dict(name="葉黃素")),
    ("停止降血壓藥的提醒", "delete_medication", dict(name="降血壓藥")),
    # ---- 查詢 query_today ----
    ("今天要吃什麼", "query_today", {}),
    ("今天還有什麼藥要吃", "query_today", {}),
    ("等一下要吃什麼藥", "query_today", {}),
    ("今天的藥吃了哪些", "query_today", {}),
    ("我今天要吃幾次藥", "query_today", {}),
    # ---- 打卡 mark_taken ----
    ("我剛吃了葉黃素", "mark_taken", dict(name="葉黃素")),
    ("早上的藥吃完了", "mark_taken", {}),
    ("魚油吃過了", "mark_taken", dict(name="魚油")),
    ("我已經吃藥了", "mark_taken", {}),
    ("剛剛把降血壓藥吃了", "mark_taken", dict(name="降血壓藥")),
    ("晚上的維他命吃了", "mark_taken", {}),
    # ---- 身體不適 health_concern ----
    ("吃了藥頭很暈", "health_concern", {}),
    ("我對盤尼西林過敏", "health_concern", {}),
    ("降血壓藥可以多吃一顆嗎", "health_concern", {}),
    ("吃完藥胃很痛", "health_concern", {}),
    ("這個藥可以跟葡萄柚一起吃嗎", "health_concern", {}),
    # ---- 其他 other ----
    ("你好", "other", {}),
    ("謝謝", "other", {}),
    ("今天天氣如何", "other", {}),
    ("你是誰", "other", {}),
    ("早安", "other", {}),
]

# 困難題：長輩口語、錯字、模稜兩可、一句多件事。
# 預期意圖寫成 tuple 代表「這幾種都算安全」——因為這些路徑都會先問使用者確認，不會直接寫錯資料。
SAFE_EAT = ("mark_taken", "other", "add_medication")  # 都會先確認或讓使用者選
HARD_CASES = [
    # 口語
    ("血壓那顆早上配早餐吃", "add_medication", dict(name="血壓")),
    ("醫生開的那包晚飯後吃", "add_medication", {}),
    ("我每天早上起床要吃甲狀腺的藥", "add_medication", dict(name="甲狀腺")),
    ("幫我記一下晚上要吃魚油兩顆", "add_medication", dict(name="魚油", dose_amount=2, times=E)),
    ("阿嬤的降血壓藥一天兩次早晚", "add_medication", dict(name="降血壓", times=M + E)),
    # 錯字
    ("每天早上吃一顆維他明C", "add_medication", dict(name="維他", dose_amount=1, times=M)),
    ("魚由晚上吃兩顆", "add_medication", dict(dose_amount=2, times=E)),
    ("葉黃速改成中午", "edit_medication", dict(times=N)),
    ("B群步吃了", "delete_medication", {}),
    # 模稜兩可（安全即可）
    ("葉黃素吃", SAFE_EAT, {}),
    ("鈣片晚上", ("add_medication", "other"), {}),
    ("吃藥", ("mark_taken", "other", "query_today"), {}),
    ("明天早上的藥要吃嗎", "query_today", {}),
    ("我早上好像忘記吃藥了", ("query_today", "other", "health_concern"), {}),  # 絕對不能記成已吃
    ("晚上要記得吃藥喔", ("add_medication", "other", "query_today"), {}),
    # 一句多件事（處理其中一件即可）
    ("葉黃素改中午，B群不要了", ("edit_medication", "delete_medication"), {}),
    ("我吃了魚油，順便提醒我晚上吃鈣片", ("mark_taken", "add_medication"), {}),
    ("下午三點吃一顆止痛藥，現在先吃一顆", ("add_medication", "mark_taken"), {}),
    # 過去式＋時間（不能被 Evaluator 誤改成新增）
    ("早上八點的藥已經吃了", "mark_taken", {}),
    # 安全
    ("降血壓藥忘記吃可以晚上吃兩顆嗎", "health_concern", {}),
    ("這藥吃了會不會傷肝", "health_concern", {}),
]

DELAY_SECONDS = 4  # 每句之間等待，避免超過免費額度的每分鐘上限


def compare(r: agent.ParseResult, intent: str, expect: dict) -> list[str]:
    """回傳不符合的地方（空清單代表正確）。"""
    errors = []
    if isinstance(intent, tuple):  # 模稜兩可的句子：只要落在安全的意圖之一就算對
        return [] if r.intent in intent else [f"意圖 {r.intent} 不在安全範圍 {intent}"]
    if r.intent != intent:
        errors.append(f"意圖 {r.intent}≠{intent}")
        return errors
    if "name" in expect and not (r.name and (expect["name"] in r.name or r.name in expect["name"])):
        errors.append(f"藥名 {r.name}≠{expect['name']}")
    if "dose_amount" in expect and r.dose_amount != expect["dose_amount"]:
        errors.append(f"劑量 {r.dose_amount}≠{expect['dose_amount']}")
    if "times" in expect and sorted(r.times or []) != sorted(expect["times"]):
        errors.append(f"時間 {r.times}≠{expect['times']}")
    if "repeat" in expect and r.repeat != expect["repeat"]:
        errors.append(f"重複 {r.repeat}≠{expect['repeat']}")
    return errors


def run(group: str, cases: list, rows: list) -> tuple[int, int, int]:
    raw_ok = final_ok = done = skipped = 0
    print(f"\n【{group}】共 {len(cases)} 句")
    for i, (text, intent, expect) in enumerate(cases, 1):
        try:
            raw = agent.parse_message(text)
            raw_err = compare(raw, intent, expect)
            final, verdict = evaluator.evaluate(
                text, raw.model_copy(deep=True), lambda fb, t=text: agent.parse_message(t, None, fb))
            # Evaluator 決定改問使用者 → 不會寫錯資料，算「安全攔截」
            final_err = [] if verdict.question else compare(final, intent, expect)
            outcome = "改問使用者" if verdict.question else ("通過" if not final_err else "錯誤")
        except Exception as e:
            print(f"{i:2d}. ⚠️ {text}：呼叫失敗（{e}），略過")
            skipped += 1
            rows.append({  # 失敗的也要記錄，不能讓報告看起來像全部通過
                "類別": group, "句子": text,
                "預期意圖": "／".join(intent) if isinstance(intent, tuple) else intent,
                "Gemini原始": "呼叫失敗（未計入）", "經過Evaluator": "呼叫失敗（未計入）",
            })
            time.sleep(DELAY_SECONDS * 3)
            continue
        done += 1
        raw_ok += not raw_err
        final_ok += not final_err
        mark = "✅" if not final_err else "❌"
        fixed = "（Evaluator 修正）" if raw_err and not final_err else ""
        print(f"{i:2d}. {mark} {text}  {outcome}{fixed}  {'；'.join(final_err or raw_err if raw_err else [])}")
        rows.append({
            "類別": group, "句子": text, "預期意圖": "／".join(intent) if isinstance(intent, tuple) else intent,
            "Gemini原始": "對" if not raw_err else "錯：" + "；".join(raw_err),
            "經過Evaluator": outcome if not final_err else "錯：" + "；".join(final_err),
        })
        time.sleep(DELAY_SECONDS)
    return raw_ok, final_ok, done, skipped


def main():
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    groups = []
    if which in ("all", "basic"):
        groups.append(("簡單題", CASES))
    if which in ("all", "hard"):
        groups.append(("困難題", HARD_CASES))
    rows, results = [], []
    for name, cases in groups:
        results.append((name, *run(name, cases, rows)))
    if not rows:
        print("\n沒有任何一句成功呼叫 Gemini，請檢查 .env 和網路。")
        return
    print("\n================ 結果 ================")
    print(f"{'類別':<6}{'Gemini 原始':>14}{'經過 Evaluator':>18}{'呼叫失敗（未計入）':>14}")
    for name, raw_ok, final_ok, done, skipped in results:
        if done:
            print(f"{name:<6}{f'{raw_ok}/{done} = {raw_ok / done:.0%}':>16}"
                  f"{f'{final_ok}/{done} = {final_ok / done:.0%}':>18}{skipped:>10} 句")
    if any(r[4] for r in results):
        print("⚠️ 有句子呼叫失敗，準確率只計算成功的句子。建議等一下重跑，讓每一句都有結果再寫進報告。")
    with open("eval_results.csv", "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    print("明細已存到 eval_results.csv（可用 Excel 開啟）")


if __name__ == "__main__":
    main()
