from datetime import date, timedelta
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

CATEGORY = os.environ["CATEGORY"]
API_KEY = os.environ["GEMINI_API_KEY"].strip()

TARGETS = {
    "theater": "theater/shows_data.json",
    "dance": "dance/dance_data.json",
    "museums": "museums/exhibits_data.json",
    "annual": "annual/annual_data.json",
}

# Per-category reference CSVs. Add entries as you build the other pages.
DIRECTORIES = {
    "theater": "theaters_directory.csv",
    # "dance": "directories/dance_directory.csv",
    # "museums": "directories/museums_directory.csv",
    # "annual": "directories/annual_directory.csv",
}

MAX_OUTPUT_TOKENS = int(os.environ.get("GEMINI_MAX_OUTPUT_TOKENS", "65536"))
MIN_KEEP_RATIO = float(os.environ.get("MIN_SHOWS_KEEP_RATIO", "0.4"))
MAX_ATTEMPTS = 3

path = TARGETS[CATEGORY]
if not os.path.exists(path):
    print(f"Skipping {path} (file does not exist yet).")
    sys.exit(0)

with open(path, "r", encoding="utf-8") as f:
    current_data = json.load(f)

model = os.environ.get("GEMINI_MODEL", "gemini-helium").strip().strip("[]\"'")
url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
if not url.startswith("https://"):
    raise ValueError(f"Invalid Gemini API URL scheme: {url!r}")

today = date.today()
end_date = today + timedelta(days=120)

with open(f".github/prompts/{CATEGORY}.txt", "r", encoding="utf-8") as f:
    instructions = f.read()

instructions = (
    instructions
    .replace("{{START_DATE}}", today.isoformat())
    .replace("{{END_DATE}}", end_date.isoformat())
)

directory_text = ""
csv_path = DIRECTORIES.get(CATEGORY)
if csv_path and os.path.exists(csv_path):
    with open(csv_path, "r", encoding="utf-8") as f:
        directory_text = "\n\nMaster Venue/Company Directory (CSV):\n" + f.read()
elif csv_path:
    print(f"Warning: {csv_path} not found; running without a directory.", file=sys.stderr)

prompt = (
    f"{instructions}"
    f"{directory_text}\n\n"
    f"Current JSON (use as your schema and baseline—update runs, add newly confirmed shows, "
    f"prune runs that ended before {today.isoformat()}, and update meta.updated to {today.isoformat()}):\n"
    f"{json.dumps(current_data, separators=(',', ':'), ensure_ascii=False)}"
)

payload = {
    "contents": [{"parts": [{"text": prompt}]}],
    "tools": [{"google_search": {}}],
    "generationConfig": {
        "responseMimeType": "application/json",
        "maxOutputTokens": MAX_OUTPUT_TOKENS,
    },
}

def call_gemini():
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": API_KEY},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        return json.loads(resp.read().decode("utf-8"))

def extract_json(body):
    candidates = body.get("candidates") or []
    if not candidates:
        raise ValueError(f"No candidates returned. promptFeedback={body.get('promptFeedback')}")
    cand = candidates[0]
    finish = cand.get("finishReason")
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    if finish not in (None, "STOP"):
        print(f"Warning: finishReason={finish}", file=sys.stderr)
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as e:
        tail = cleaned[-300:]
        raise ValueError(
            f"Could not parse JSON (finishReason={finish}, chars={len(cleaned)}): {e}\n"
            f"...{tail}"
        ) from e

parsed = None
last_err = None
for attempt in range(1, MAX_ATTEMPTS + 1):
    try:
        body = call_gemini()
        parsed = extract_json(body)
        break
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        print(f"HTTP {e.code} error body:\n{err_body}", file=sys.stderr)
        last_err = e
        if e.code not in (429, 500, 502, 503, 504):
            raise
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        print(f"Attempt {attempt} failed: {e}", file=sys.stderr)
        last_err = e
    if attempt < MAX_ATTEMPTS:
        time.sleep(15 * attempt)

if parsed is None:
    raise RuntimeError(f"All {MAX_ATTEMPTS} attempts failed; {path} left unchanged.") from last_err

if not isinstance(parsed, dict) or "meta" not in parsed:
    raise ValueError("Refusing to overwrite: unexpected JSON structure (missing meta).")

new_shows = parsed.get("shows")
if not isinstance(new_shows, list):
    raise ValueError("Refusing to overwrite: 'shows' missing or not a list.")

# Drop shows that already ended before today (rule enforced in code, not only in the prompt)
def ended_before_today(show):
    end = show.get("end_date") if isinstance(show, dict) else None
    return bool(end) and end < today.isoformat()

before = len(new_shows)
parsed["shows"] = [s for s in new_shows if not ended_before_today(s)]
pruned = before - len(parsed["shows"])

old_count = len(current_data.get("shows", []) or [])
new_count = len(parsed["shows"])
if old_count >= 10 and new_count < old_count * MIN_KEEP_RATIO:
    raise ValueError(
        f"Refusing to overwrite: shows dropped from {old_count} to {new_count} "
        f"(below {MIN_KEEP_RATIO:.0%} threshold)."
    )

if isinstance(parsed.get("meta"), dict):
    parsed["meta"]["updated"] = today.isoformat()

with open(path, "w", encoding="utf-8") as f:
    json.dump(parsed, f, indent=2, ensure_ascii=False)
    f.write("\n")

print(
    f"Updated {path}: {old_count} -> {new_count} shows "
    f"(pruned {pruned} ended), "
    f"{len(parsed.get('watchlist', []) or [])} watchlist, "
    f"{len(parsed.get('suggested_additions', []) or [])} suggested additions."
)
