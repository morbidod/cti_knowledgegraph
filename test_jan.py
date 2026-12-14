import requests

BASE_URL = "http://127.0.0.1:1337/v1"

API_KEY = "LA_TUA_API_KEY"

headers = {
    "Content-Type": "application/json",
    "Authorization": f"Bearer {API_KEY}"
}

payload = {
    "model": "Jan-v3_5-4B-Q4_K_M",
    "messages": [
        {
            "role": "system",
            "content": "Sei un assistente esperto di cybersecurity."
        },
        {
            "role": "user",
            "content": "Spiegami cosa significa CVE."
        }
    ],
    "temperature": 0.2,
    "max_tokens": 500
}

response = requests.post(
    f"{BASE_URL}/chat/completions",
    headers=headers,
    json=payload,
    timeout=120
)

response.raise_for_status()

result = response.json()

print(result["choices"][0]["message"]["content"])