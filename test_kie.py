import os
import requests
from dotenv import load_dotenv

load_dotenv()

key = os.getenv("KIE_API_KEY", "").strip()

if not key:
    raise RuntimeError("В .env нет KIE_API_KEY")

url = "https://api.kie.ai/gemini-3-5-flash-openai/v1/chat/completions"

response = requests.post(
    url,
    headers={
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    },
    json={
        "model": "gemini-3-5-flash-thinking",
        "messages": [
            {
                "role": "user",
                "content": "Reply with exactly: KIE AI WORKS"
            }
        ],
        "stream": False,
    },
    timeout=120
)

print("HTTP status:", response.status_code)

if not response.ok:
    print(response.text)
    raise SystemExit(1)

data = response.json()

if data.get("choices"):
    print("Ответ ИИ:")
    print(data["choices"][0]["message"]["content"])
else:
    print(data)
