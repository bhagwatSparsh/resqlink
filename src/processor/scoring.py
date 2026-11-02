"""Priority scoring for SOS requests.

Pure Python, no AWS calls, so it is easy to unit test and easy to explain in
the presentation: every score comes with a list of human-readable reasons.
"""

import re

# Starting score by type of need.
BASE_SCORE = {
    "medical": 70,
    "rescue": 65,
    "water": 45,
    "food": 35,
    "shelter": 30,
    "other": 15,
}

# Words in the free-text description that signal danger to life.
KEYWORD_BONUS = {
    "unconscious": 20,
    "trapped": 20,
    "drowning": 20,
    "bleeding": 15,
    "collapsed": 15,
    "fire": 15,
    "pregnant": 15,
    "oxygen": 15,
    "heart attack": 15,
    "insulin": 12,
    "fracture": 10,
    "injured": 10,
    "landslide": 10,
    "snake": 8,
    "elderly": 5,
    "infant": 5,
    "baby": 5,
}
MAX_KEYWORD_BONUS = 30

VULNERABLE_BONUS = 10
MAX_PEOPLE_BONUS = 10

LEVELS = (  # (minimum score, label), checked top to bottom
    (85, "CRITICAL"),
    (65, "HIGH"),
    (40, "MEDIUM"),
    (0, "LOW"),
)


def level_for(score):
    for minimum, label in LEVELS:
        if score >= minimum:
            return label
    return "LOW"


def score_request(need_type, people_count=1, vulnerable=False, description=""):
    """Return {"score": int 0-100, "level": str, "reasons": [str, ...]}."""
    need_type = (need_type or "other").lower()
    base = BASE_SCORE.get(need_type, BASE_SCORE["other"])
    score = base
    reasons = [f"{need_type} request (+{base})"]

    text = (description or "").lower()
    keyword_total = 0
    for word, bonus in KEYWORD_BONUS.items():
        if re.search(rf"\b{re.escape(word)}\b", text):
            keyword_total += bonus
            reasons.append(f"mentions '{word}' (+{bonus})")
    if keyword_total > MAX_KEYWORD_BONUS:
        reasons.append(f"keyword bonus capped at +{MAX_KEYWORD_BONUS}")
        keyword_total = MAX_KEYWORD_BONUS
    score += keyword_total

    people_bonus = min(max(int(people_count) - 1, 0), MAX_PEOPLE_BONUS)
    if people_bonus:
        score += people_bonus
        reasons.append(f"{people_count} people affected (+{people_bonus})")

    if vulnerable:
        score += VULNERABLE_BONUS
        reasons.append(f"children/elderly/disabled present (+{VULNERABLE_BONUS})")

    score = min(score, 100)
    return {"score": score, "level": level_for(score), "reasons": reasons}
