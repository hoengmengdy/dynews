"""Keyword-based automatic categorization.

Feeds that are already topical (e.g. a "World" feed) keep their category.
General feeds ("top stories") are classified by scoring the headline, the
feed-provided summary and any RSS ``<category>`` tags against keyword lists.
"""
import re

GENERAL_CATEGORIES = {"top", "news", "general", "latest", "home"}

KEYWORDS = {
    "politics": ["election", "elections", "senate", "senator", "congress", "congressional", "white house", "president",
                 "presidential", "democrat", "democrats", "republican", "republicans", "gop", "campaign", "governor",
                 "lawmakers", "legislation", "parliament", "prime minister", "vote", "voters", "ballot", "supreme court",
                 "impeachment", "cabinet", "politics", "political", "trump", "biden", "harris"],
    "world": ["ukraine", "russia", "china", "israel", "gaza", "iran", "india", "europe", "european", "africa",
              "asia", "middle east", "united nations", "nato", "kremlin", "beijing", "taiwan", "korea", "japan",
              "cambodia", "thailand", "vietnam", "philippines", "indonesia", "syria", "lebanon", "mexico", "brazil",
              "international", "foreign", "war", "ceasefire", "refugees", "border"],
    "business": ["stocks", "stock market", "wall street", "economy", "economic", "inflation", "interest rate",
                 "federal reserve", "fed ", "earnings", "revenue", "profit", "shares", "investors", "company",
                 "companies", "ceo", "merger", "acquisition", "tariff", "tariffs", "trade", "jobs report", "unemployment",
                 "bank", "banks", "prices", "retail", "oil prices", "dow", "nasdaq", "s&p", "business"],
    "technology": ["technology", "tech", "artificial intelligence", " ai ", "ai-", "openai", "google", "apple",
                   "microsoft", "amazon", "meta", "facebook", "tiktok", "twitter", "x.com", "iphone", "android",
                   "software", "app", "apps", "cyber", "hackers", "hack", "data breach", "chip", "chips",
                   "semiconductor", "smartphone", "internet", "social media", "robot", "startup", "crypto", "bitcoin"],
    "science": ["science", "scientists", "research", "researchers", "study finds", "nasa", "space", "planet",
                "asteroid", "telescope", "climate", "climate change", "species", "fossil", "physics", "astronomers",
                "spacex", "rocket", "moon", "mars", "environment", "wildlife", "ocean"],
    "health": ["health", "hospital", "doctors", "medical", "medicine", "covid", "virus", "vaccine", "vaccines",
               "disease", "cancer", "fda", "cdc", "outbreak", "patients", "mental health", "drug", "drugs",
               "obesity", "diet", "measles", "flu", "pandemic", "surgery"],
    "entertainment": ["movie", "movies", "film", "box office", "hollywood", "actor", "actress", "celebrity",
                      "music", "album", "singer", "grammy", "oscar", "oscars", "emmy", "netflix", "tv show",
                      "television", "concert", "taylor swift", "pop culture", "festival", "broadway"],
    "sports": ["nfl", "nba", "mlb", "nhl", "soccer", "football", "basketball", "baseball", "tennis", "golf",
               "olympics", "olympic", "world cup", "championship", "tournament", "coach", "quarterback", "league",
               "playoffs", "super bowl", "fifa", "athlete", "athletes", "premier league", "formula 1"],
}

_PATTERNS = {
    category: [re.compile(r"(?<![a-z0-9])" + re.escape(word.strip()) + r"(?![a-z0-9])") for word in words]
    for category, words in KEYWORDS.items()
}


def classify(title, summary="", tags=None):
    """Return ``(category_slug, score)`` for the best-matching category, or ``(None, 0)``."""
    title_text = f" {(title or '').lower()} "
    body_text = f" {(summary or '').lower()} "
    tag_text = " ".join(t.lower() for t in (tags or []))
    best, best_score = None, 0
    for category, patterns in _PATTERNS.items():
        score = 0
        for pattern in patterns:
            if pattern.search(title_text):
                score += 3
            if pattern.search(body_text):
                score += 1
            if tag_text and pattern.search(tag_text):
                score += 2
        if category in tag_text:
            score += 3
        if score > best_score:
            best, best_score = category, score
    return best, best_score


def categorize(default_category, title, summary="", tags=None, auto=True, allowed=None):
    """Pick the category for an imported entry."""
    default_category = (default_category or "top").lower()
    if not auto or default_category not in GENERAL_CATEGORIES:
        return default_category
    category, score = classify(title, summary, tags)
    if category and score >= 3 and (allowed is None or category in allowed):
        return category
    return default_category
