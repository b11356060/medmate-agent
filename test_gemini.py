"""測試 Gemini 金鑰能不能用。
執行：python test_gemini.py
"""
import os

from dotenv import load_dotenv
from google import genai

load_dotenv()

client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
model = os.getenv("GEMINI_MODEL", "gemini-flash-latest")

response = client.models.generate_content(
    model=model,
    contents="請從這句話找出藥名、劑量、時間，用一行回答：明天早上八點吃一顆維他命C",
)
print(f"使用模型：{model}")
print(response.text)
