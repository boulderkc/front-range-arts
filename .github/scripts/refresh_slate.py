"""Refresh a slate JSON file with Gemini, one small batch of directory rows at a time.

Gemini does the research. This script does the bookkeeping: splitting the CSV,
retrying, merging, removing duplicates, excluding youth, kids, and dance shows, and
stamping date_added.
"""
from datetime import date, timedelta
import csv
import difflib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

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

DEFAULT_META = {
    "theater": {
        "title": "Denver-Area & Front Range Theater Meetup Slate",
        "region": "Denver metro, Boulder, Fort Collins, and Colorado Springs",
    },
}

WINDOW_DAYS = 120
MAX_ATTEMPTS = 3
RETRYABLE_HTTP = (429, 500, 502, 503, 504)
PAUSE_BETWEEN_BATCHES = 5
# A show whose dates moved by no more than this still counts as the same show.
RESCHEDULE_DAYS = 31


class BatchFailed(Exception):
    """One batch failed after all retries; the other batches can continue."""


# ---------- Comparing shows ----------

def words(text, drop_parens=True):
    text = str(text or "").lower()
    if drop_parens:
        text = re.sub(r"\([^)]*\)", " ", text)
    text = re.sub(r"['\u2018\u2019]", "", text).replace("&", " and ")
    text = re.sub(r"\btheater\b", "theatre", text)
    return [w for w in re.findall(r"\w+", text) if w not in ("the", "a", "an", "and", "at", "of", "for")]


def same_title(a, b):
    # Parentheses matter in titles: "Little Women" is not "Little Women (Youth Cast)".
    wa, wb = words(a, drop_parens=False), words(b, drop_parens=False)
    if not wa or not wb:
        return str(a).strip().lower() == str(b).strip().lower()
    if wa == wb:
        return True
    if [w for w in wa if w.isdigit()] != [w for w in wb if w.isdigit()]:
        return False  # "Part 1" vs "Part 2"
    for short, full in ((wa, b), (wb, a)):
        if ":" in str(full) and words(str(full).split(":")[0], drop_parens=False) == short:
            return True  # "Title" vs "Title: Subtitle"
    # Reordered: "Magic Tree House: A Big Day" vs "A Big Day: A Magic Tree House Adventure".
    sa, sb = set(wa), set(wb)
    if min(len(sa), len(sb)) >= 4 and (sa <= sb or sb <= sa) and len(sa ^ sb) <= 1:
        return True
    return difflib.SequenceMatcher(None, " ".join(wa), " ".join(wb)).ratio() >= 0.92


def same_place(a, b):
    """True when one name contains the other: 'Dairy Arts Center' / 'Dairy Arts Center - Carsen Theater'."""
    wa, wb = set(words(a)), set(words(b))
    return bool(wa and wb) and (wa <= wb or wb <= wa)


def days_apart(a, b):
    """Gap in days between two runs; 0 if they overlap or either has no dates."""
    def span(show):
        start, end = show.get("start_date"), show.get("end_date")
        if not (start or end):
            return None
        return date.fromisoformat(start or end), date.fromisoformat(end or start)

    sa, sb = span(a), span(b)
    if sa is None or sb is None:
        return 0
    return max(0, (sb[0] - sa[1]).days, (sa[0] - sb[1]).days)


def is_duplicate(a, b):
    if not same_title(a["title"], b["title"]) or days_apart(a, b) > 0:
        return False
    if same_place(a["venue"], b["venue"]):
        return True
    # Same company, city, and exact dates: one venue listed under two names.
    return (
        bool(a.get("start_date") and a.get("city"))
        and all(a.get(k) == b.get(k) for k in ("start_date", "end_date", "city"))
        and same_place(a.get("presenting_company"), b.get("presenting_company"))
    )


def find_previous(show, previous):
    """Return the earlier record of this show, allowing small date or room changes."""
    best = None
    for old in previous:
        gap = days_apart(show, old)
        if gap > RESCHEDULE_DAYS or not same_title(show["title"], old["title"]):
            continue
        venue_match = same_place(show["venue"], old["venue"])
        company_match = (
            same_place(show.get("presenting_company"), old.get("presenting_company"))
            and show.get("city") == old.get("city")
        )
        if venue_match or company_match:
            rank = (not venue_match, gap)
            if best is None or rank < best[0]:
                best = (rank, old)
    return best[1] if best else None


def completeness(show):
    return (
        show.get("date_status") == "confirmed",
        show.get("synopsis_source_tier") == "host_page",
        sum(1 for v in show.values() if v),
        len(str(show.get("venue") or "")),
    )


def dedupe(shows):
    kept = []
    for show in shows:
        for i, other in enumerate(kept):
            if is_duplicate(show, other):
                if completeness(show) > completeness(other):
                    kept[i] = show
                break
        else:
            kept.append(show)
    return kept


# ---------- Cleaning ----------

def clean_date(value):
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        return None


def clean_shows(shows):
    cleaned = []
    for show in shows or []:
        if not isinstance(show, dict) or not show.get("title") or not show.get("venue"):
            continue
        show = dict(show)
        show["start_date"] = clean_date(show.get("start_date"))
        show["end_date"] = clean_date(show.get("end_date"))
        cleaned.append(show)
    return cleaned


def is_youth_show(show):
    """True for shows performed by minors."""
    if show.get("youth_cast") is True:
        return True
    company = str(show.get("presenting_company") or "")
    title = str(show.get("title") or "")
    # "High School Musical" by a regular company is kept.
    return bool(
        re.search(r"\b(high|middle|elementary)\s+school\b", company, re.I)
        or re.search(r"\b(high|middle|elementary)\s+school\s+(presents|theat|drama)", title, re.I)
        or re.search(r"(?<!for )\byouth\b", company, re.I)
        or re.search(r"\byouth (cast|production|edition)\b|\b(teen|school) edition\b", title, re.I)
    )


def is_kids_show(show):
    """True for shows made mainly for children, whoever performs them."""
    if show.get("kids_show") is True:
        return True
    names = f"{show.get('presenting_company') or ''} {show.get('title') or ''}"
    return bool(re.search(
        r"\b(kids['\u2019]? (matinee|first)|student matinee|(theatre|theater) for young audiences"
        r"|children['\u2019]?s (theatre|theater))\b",
        names, re.I,
    ))


def is_dance_show(show):
    """True for ballet and other dance-led shows, which belong on the dance page."""
    if show.get("dance_show") is True:
        return True
    names = f"{show.get('presenting_company') or ''} {show.get('title') or ''}"
    return show.get("genre") == "Dance/Other" and bool(re.search(r"\bballet\b", names, re.I))


def is_excluded(show, category):
    return category == "theater" and (
        is_youth_show(show) or is_kids_show(show) or is_dance_show(show)
    )


def has_ended(show, today):
    return bool(show.get("end_date")) and show["end_date"] < today.isoformat()


# ---------- Theaters removed from the CSV ----------

def is_renamed(old, names):
    """True when a missing name was only reworded, e.g. 'One Night Stand' -> 'One Night Stand Theater'."""
    return any(
        same_place(old, name) and len(set(words(old)) ^ set(words(name))) <= 2
        for name in names
    )


def find_removed(saved, names):
    """Return every theater that was once in the CSV, has been taken out, and not been put back."""
    last_run = saved.get("directory_names") or []
    gone = [n for n in last_run if n not in names and not is_renamed(n, names)]
    if last_run and len(gone) * 2 > len(last_run):
        raise ValueError(
            f"Refusing to run: {len(gone)} of {len(last_run)} theaters are missing from the CSV. "
            "Check that the whole file was uploaded."
        )
    earlier = [
        n for n in saved.get("removed_theaters") or []
        if n not in names and not is_renamed(n, names)
    ]
    return sorted(set(earlier + gone))


GENERIC_WORDS = {"university", "college", "theatre", "center", "arts", "performing", "company"}


def names_match(theater, text):
    """True when one name contains the other as a phrase ('Dazzle' / 'Dazzle Denver')."""
    a, b = words(theater), words(text)
    if not a or not b:
        return False
    if a == b:
        return True
    if set(a) <= GENERIC_WORDS:
        return False  # "University Theatre" appears inside many unrelated names
    pa, pb = f" {' '.join(a)} ", f" {' '.join(b)} "
    return pa in pb or (len(b) >= 3 and pb in pa)


def is_from_removed(show, removed):
    """True when a removed theater is the venue or the presenting company."""
    return any(
        names_match(name, show.get("venue")) or names_match(name, show.get("presenting_company"))
        for name in removed
    )


# ---------- Batches ----------

def read_directory(csv_path):
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        rows = [r for r in reader if (r.get("Name") or "").strip()]
        return reader.fieldnames, rows


def rows_to_csv(fields, rows):
    def cell(value):
        value = str(value or "")
        return '"' + value.replace('"', '""') + '"' if re.search(r'[",\r\n]', value) else value

    lines = [",".join(fields)]
    lines += [",".join(cell(r.get(k)) for k in fields) for r in rows]
    return "\n".join(lines)


def find_owner(show, names):
    """Return the directory name this show belongs to, or None."""
    if show.get("directory_name") in names:
        return show["directory_name"]
    targets = [set(words(show.get("presenting_company"))), set(words(show.get("venue")))]
    matches = [n for n in names if words(n) and any(set(words(n)) <= t for t in targets)]
    return max(matches, key=lambda n: len(words(n)), default=None)


def make_batches(rows, baseline, size):
    """Split rows into batches and give each batch only its own existing shows."""
    chunks = [rows[i:i + size] for i in range(0, len(rows), size)] or [[]]
    batches = [{"rows": chunk, "baseline": []} for chunk in chunks]
    batch_of = {r["Name"]: i for i, chunk in enumerate(chunks) for r in chunk}
    unowned = 0
    for show in baseline:
        owner = find_owner(show, batch_of)
        if owner is None:
            index = unowned % len(batches)
            unowned += 1
        else:
            index = batch_of[owner]
        batches[index]["baseline"].append(show)
    return batches


def build_prompt(instructions, fields, batch, removed=()):
    parts = [instructions]
    if removed:
        parts.append(
            "Removed Theaters: the site owner no longer wants these. Do not return any show "
            "staged at or presented by them, and do not suggest them:\n"
            + "\n".join(f"- {name}" for name in removed)
        )
    if batch["rows"]:
        parts.append("Directory Batch (CSV):\n" + rows_to_csv(fields, batch["rows"]))
    # date_added is managed by this script, so the model never sees it.
    existing = [{k: v for k, v in s.items() if k != "date_added"} for s in batch["baseline"]]
    parts.append(
        "Existing Shows (JSON):\n"
        + json.dumps(existing, separators=(",", ":"), ensure_ascii=False)
    )
    return "\n\n".join(parts)


# ---------- Gemini ----------

def call_gemini(prompt):
    model = os.environ.get("GEMINI_MODEL", "gemini-helium").strip().strip("[]\"'")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "maxOutputTokens": int(os.environ.get("GEMINI_MAX_OUTPUT_TOKENS", "65536")),
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": os.environ["GEMINI_API_KEY"].strip(),
        },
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
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as e:
        raise ValueError(
            f"Could not parse JSON (finishReason={finish}, chars={len(cleaned)}): {e}\n"
            f"...{cleaned[-300:]}"
        ) from e
    if not isinstance(parsed, dict) or not isinstance(parsed.get("shows"), list):
        raise ValueError("Unexpected JSON structure: 'shows' missing or not a list.")
    return parsed


def run_batch(prompt):
    last_err = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return extract_json(call_gemini(prompt))
        except urllib.error.HTTPError as e:
            print(f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')}", file=sys.stderr)
            if e.code not in RETRYABLE_HTTP:
                raise  # bad key, bad model name, etc.: every batch would fail the same way
            last_err = e
        except (OSError, ValueError) as e:  # network errors, timeouts, bad JSON
            print(f"Attempt {attempt} failed: {e}", file=sys.stderr)
            last_err = e
        if attempt < MAX_ATTEMPTS:
            time.sleep(15 * attempt)
    raise BatchFailed(str(last_err))


# ---------- Merging ----------

def unique_by_name(items):
    seen = {}
    for item in items:
        if isinstance(item, dict) and item.get("name"):
            seen.setdefault(" ".join(words(item["name"])) or item["name"], item)
    return list(seen.values())


def stamp_dates(shows, previous, today):
    """Keep date_added for shows seen before; stamp today on new ones. Returns the new count."""
    added = 0
    for show in shows:
        old = find_previous(show, previous)
        show["date_added"] = clean_date((old or {}).get("date_added")) or today.isoformat()
        added += old is None
    return added


def dropped_records(previous, shows, today):
    """Remember shows that vanished this run, so they keep their date if they come back."""
    fields = ("title", "presenting_company", "venue", "city", "start_date", "end_date", "date_added")
    cutoff = (today - timedelta(days=365)).isoformat()
    records = []
    for old in previous:
        if not old.get("date_added") or has_ended(old, today) or old["date_added"] < cutoff:
            continue
        if find_previous(old, shows) is None:
            records.append({k: old.get(k) for k in fields})
    return records


def pretty(day):
    return f"{day:%b} {day.day}, {day.year}"


def main():
    category = os.environ["CATEGORY"]
    fresh = os.environ.get("FRESH", "").lower() == "true"
    test_batch = os.environ.get("TEST_BATCH", "").strip()
    batch_size = int(os.environ.get("BATCH_SIZE", "20"))
    min_keep_ratio = float(os.environ.get("MIN_SHOWS_KEEP_RATIO", "0.4"))
    path = TARGETS[category]
    prompt_path = f".github/prompts/{category}.txt"
    if not os.path.exists(prompt_path):
        print(f"Skipping {category} ({prompt_path} does not exist yet).")
        return

    saved = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            saved = json.load(f)
    current = {} if fresh else saved

    today = date.today()
    end_date = today + timedelta(days=WINDOW_DAYS)
    with open(prompt_path, "r", encoding="utf-8") as f:
        instructions = (
            f.read()
            .replace("{{START_DATE}}", today.isoformat())
            .replace("{{END_DATE}}", end_date.isoformat())
        )

    fields, rows = [], []
    csv_path = DIRECTORIES.get(category)
    if csv_path:
        fields, rows = read_directory(csv_path)

    names = [r["Name"] for r in rows]
    removed = find_removed(saved, names) if rows else []

    old_shows = clean_shows(current.get("shows"))
    baseline = [s for s in old_shows if not has_ended(s, today) and not is_excluded(s, category)]
    unwanted = [
        s for s in baseline if s.get("directory_name") in removed or is_from_removed(s, removed)
    ]
    baseline = [s for s in baseline if s not in unwanted]
    for show in unwanted:
        print(f"Theater removed from CSV, dropping: {show['title']} ({show['venue']})")
    previous = old_shows + clean_shows(current.get("dropped_shows"))
    batches = make_batches(rows, baseline, batch_size)

    if test_batch:
        number = int(test_batch)
        if not 1 <= number <= len(batches):
            raise ValueError(f"TEST_BATCH must be between 1 and {len(batches)}.")
        result = run_batch(build_prompt(instructions, fields, batches[number - 1], removed))
        print(json.dumps(result, indent=2, ensure_ascii=False))
        print(f"Test of batch {number}/{len(batches)}: {len(result['shows'])} shows. Nothing was saved.")
        return

    found, watchlist, suggestions, failed = [], [], [], []
    for number, batch in enumerate(batches, 1):
        if number > 1:
            time.sleep(PAUSE_BETWEEN_BATCHES)
        try:
            result = run_batch(build_prompt(instructions, fields, batch, removed))
        except BatchFailed as e:
            failed.append(number)
            batch_names = {r["Name"] for r in batch["rows"]}
            found += batch["baseline"]
            watchlist += [
                w for w in current.get("watchlist") or []
                if isinstance(w, dict) and w.get("name") in batch_names
            ]
            print(
                f"::warning::Batch {number}/{len(batches)} failed; "
                f"kept its {len(batch['baseline'])} existing shows. {str(e).splitlines()[0]}"
            )
            continue
        shows = clean_shows(result["shows"])
        found += shows
        watchlist += result.get("watchlist") or []
        suggestions += result.get("suggested_additions") or []
        print(f"Batch {number}/{len(batches)}: {len(batch['rows'])} directory rows, {len(shows)} shows", flush=True)

    if len(failed) * 2 > len(batches):
        raise RuntimeError(f"{len(failed)} of {len(batches)} batches failed; {path} left unchanged.")

    eligible = [
        s for s in found
        if not has_ended(s, today) and not is_excluded(s, category) and not is_from_removed(s, removed)
    ]
    shows = dedupe(eligible)
    if not shows:
        raise ValueError(f"No shows found; {path} left unchanged.")
    if len(baseline) >= 10 and len(shows) < len(baseline) * min_keep_ratio:
        raise ValueError(
            f"Refusing to overwrite: shows dropped from {len(baseline)} to {len(shows)} "
            f"(below {min_keep_ratio:.0%} threshold)."
        )

    for show in shows:
        show.pop("youth_cast", None)  # these are only needed for filtering
        show.pop("kids_show", None)
        show.pop("dance_show", None)
    added = stamp_dates(shows, previous, today)
    shows.sort(key=lambda s: (s["start_date"] or "9999", s["title"]))
    shows.sort(key=lambda s: s["date_added"], reverse=True)

    suggestions = [
        s for s in unique_by_name((current.get("suggested_additions") or []) + suggestions)
        if not any(same_place(s["name"], r["Name"]) for r in rows)
        and not any(names_match(name, s["name"]) for name in removed)
    ]
    output = {
        "meta": {
            **DEFAULT_META.get(category, {}),
            **(current.get("meta") or {}),
            "window": f"{pretty(today)} \u2013 {pretty(end_date)}",
            "updated": today.isoformat(),
        },
        "shows": shows,
        "watchlist": unique_by_name(watchlist),
        "suggested_additions": suggestions,
        "dropped_shows": dropped_records(previous, shows, today),
        # These two let the next run notice theaters taken out of the CSV.
        "directory_names": names,
        "removed_theaters": removed,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)
        f.write("\n")

    print(
        f"Updated {path}: {len(old_shows)} -> {len(shows)} shows ({added} new, "
        f"{len(eligible) - len(shows)} duplicates merged, "
        f"{len(found) - len(eligible)} ended or excluded shows removed), "
        f"{len(output['watchlist'])} watchlist, {len(suggestions)} suggested additions, "
        f"{len(failed)} failed batches."
    )


if __name__ == "__main__":
    main()
