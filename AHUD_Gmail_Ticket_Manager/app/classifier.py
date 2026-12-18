
import json
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "categories.json"


def load_categories():
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))["categories"]


def classify(subject: str, body: str, sender: str = ""):
    subject_text = (subject or "").lower()
    body_text = (body or "").lower()
    sender_text = (sender or "").lower()

    haystack = f"{subject_text}\n{body_text}"
    categories = load_categories()
    by_key = {c["key"]: c for c in categories}

    # FBDAM notification sender: always informational.
    if (
        "fbd_notification@" in sender_text
        or "fbdam" in sender_text
    ):
        return by_key["information"]

    # Birthday and celebration emails: informational.
    birthday_terms = (
        "birthday",
        "happy birthday",
        "birthday greetings",
        "birthday wishes",
    )

    if any(term in haystack for term in birthday_terms):
        return by_key["information"]

    # No-reply sender does not automatically mean Information.
    # Continue normal classification for these emails.
    scored = []

    for cat in categories:
        if not cat.get("enabled", True):
            continue

        if cat["key"] == "information":
            continue

        hits = [
            kw for kw in cat.get("keywords", [])
            if kw.lower() in haystack
        ]

        if hits:
            scored.append((
                len(hits),
                max(len(x) for x in hits),
                cat
            ))

    if not scored:
        return by_key["other"]

    return sorted(
        scored,
        key=lambda x: (x[0], x[1]),
        reverse=True
    )[0][2]


def resolution_match(category_key: str, body: str):
    cat = next(
        (c for c in load_categories() if c["key"] == category_key),
        None
    )

    if not cat or cat.get("resolution_mode") != "reply_auto":
        return False, ""

    text = (body or "").lower()

    for phrase in cat.get("resolution_phrases", []):
        if phrase.lower() in text:
            return True, f"Matched configured resolution phrase: '{phrase}'"

    return False, ""
