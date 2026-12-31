
import json
import os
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

# Swap to your current AI Studio model ID; check deprecations/routing before pinning.
model = os.environ.get("GEMINI_MODEL", "gemini-4-neon")
url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={API_KEY}"

prompt = (
    f"You are maintaining the JSON dataset for Front Range '{CATEGORY}' events at {path}. "
    "Return ONLY valid JSON matching the existing top-level keys (meta, shows/items, watchlist if present). "
    "Preserve provenance fields (synopsis_source_tier, synopsis_source_url, provenance_note) and never invent "
    "unverified dates; mark uncertain runs as partial or tba. Update meta.updated to 2027-01-01 if refreshing.\n\n"
    f"Current JSON:\n{json.dumps(current_data)}"
)

payload = {
    "contents": [{"parts": [{"text": prompt}]}],
    "generationConfig": {"responseMimeType": "application/json"},
}

req = urllib.request.Request(
    url,
    data=json.dumps(payload).encode("utf-8"),
    headers={"Content-Type": "application/json"},
    method="POST",
)

with urllib.request.urlopen(req, timeout=90) as resp:
    body = json.loads(resp.read().decode("utf-8"))

text = body["candidates"][0]["content"]["parts"][0]["text"]
parsed = json.loads(text)  # Fails loudly if invalid JSON

if not isinstance(parsed, dict) or "meta" not in parsed:
    raise ValueError("Refusing to overwrite: unexpected JSON structure.")

with open(path, "w", encoding="utf-8") as f:
    json.dump(parsed, f, indent=2, ensure_ascii=False)
    f.write("\n")

print(f"Updated {path}")
