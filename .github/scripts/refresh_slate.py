
from datetime import date, timedelta
import json
import os
import re
import sys
import urllib.request

CATEGORY = os.environ["CATEGORY"]
API_KEY = os.environ["GEMINI_API_KEY"]

TARGETS = {
    "theater": "theater/shows_data.json",
    "dance": "dance/dance_data.json",
    "museums": "museums/exhibits_data.json",
    "annual": "annual/annual_data.json",
}

path = TARGETS[CATEGORY]
if not os.path.exists(path):
    print(f"Skipping {path} (file does not exist yet).")
    sys.exit(0)

with open(path, "r", encoding="utf-8") as f:
    current_data = json.load(f)

# Swap to your current AI Studio model ID; verify against your account/quota.
model = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash").strip().strip("[]\"'")
url = (
    f"https://generativelanguage.googleapis.com/v1beta/models/"
    f"{model}:generateContent?key={API_KEY.strip()}"
).strip()

if not url.startswith("https://"):
    raise ValueError(f"Invalid Gemini API URL scheme: {url!r}")
today = date.today()
end_date = today + timedelta(days=90)

prompt_path = f".github/prompts/{CATEGORY}.txt"
with open(prompt_path, "r", encoding="utf-8") as f:
    instructions = f.read()

instructions = (
    instructions
    .replace("{{START_DATE}}", today.isoformat())
    .replace("{{END_DATE}}", end_date.isoformat())
)

directory_text = ""
if CATEGORY == "theater" and os.path.exists("theaters_directory.csv"):
    with open("theaters_directory.csv", "r", encoding="utf-8") as f:
        directory_text = "\n\nMaster Venue/Company Directory (CSV):\n" + f.read()

prompt = (
    f"{instructions}"
    f"{directory_text}\n\n"
    f"Current JSON (use as your schema and baseline—update runs, add newly confirmed shows, "
    f"prune runs that ended before {today.isoformat()}, and update meta.updated to {today.isoformat()}):\n"
    f"{json.dumps(current_data)}"
)
payload = {
    "contents": [{"parts": [{"text": prompt}]}],
    "tools": [{"google_search": {}}],
    "generationConfig": {"responseMimeType": "application/json"},
}

req = urllib.request.Request(
    url,
    data=json.dumps(payload).encode("utf-8"),
    headers={"Content-Type": "application/json"},
    method="POST",
)

try:
    with urllib.request.urlopen(req, timeout=90) as resp:
        body = json.loads(resp.read().decode("utf-8"))
except urllib.error.HTTPError as e:
    print(
        f"HTTP {e.code} error body:\n{e.read().decode('utf-8', errors='replace')}",
        file=sys.stderr,
    )
    raise

candidates = body.get("candidates") or []
parts = (candidates[0].get("content") or {}).get("parts") if candidates else None
text = (parts[0].get("text") if parts else "") or ""
cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())

parsed = json.loads(cleaned)

if not isinstance(parsed, dict) or "meta" not in parsed:
    raise ValueError("Refusing to overwrite: unexpected JSON structure.")

with open(path, "w", encoding="utf-8") as f:
    json.dump(parsed, f, indent=2, ensure_ascii=False)
    f.write("\n")

print(f"Updated {path}")
