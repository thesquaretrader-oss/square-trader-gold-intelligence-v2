"""Impact analysis: Claude (optional, paid) with a conservative rules-based fallback."""
import json
import logging
import os
import re

import requests

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are Square Trader's Gold Intelligence analyst.
Analyze only the supplied story. Never invent facts, prices, event results, DXY moves,
Treasury yields, or source details. Distinguish confirmed facts from interpretation.
Explain the plausible transmission to USD/DXY and XAUUSD.
Geopolitical tension is not automatically bullish for gold, and hot inflation is not
automatically bearish. Consider USD demand, nominal/real yields, Fed expectations,
inflation, liquidity and risk sentiment. If evidence is insufficient, say unknown.
Do not give trade entries or promises.
Significance: critical = likely to move gold/USD sharply right now (FOMC decision, CPI/NFP
release, major military escalation); high = clear near-term relevance to gold/USD;
medium = background relevance; low = marginal.
Return valid JSON only with keys:
headline, summary, significance (low|medium|high|critical), verification
(confirmed_by_source|single_source|developing|unverified), factors (array of strings),
dxy_direction (bullish|bearish|neutral|unknown), dxy_reason,
gold_direction (bullish|bearish|neutral|unknown), gold_reason,
relationship (inverse|positive|diverging|unclear), horizon,
confidence (low|moderate|high), what_to_watch (array of strings).
"""

SIGNIFICANCE = ("low", "medium", "high", "critical")
DIRECTIONS = ("bullish", "bearish", "neutral", "unknown")

USD_UP = [r"hawkish", r"rate hikes?", r"rais\w* rates", r"(?:higher|rising) yields",
          r"yields? (?:rise|rises|jump\w*|climb\w*|surge\w*)", r"(?:strong|stronger) dollar",
          r"dollar (?:rise|rises|gain\w*|strengthen\w*|climb\w*|jump\w*)"]
USD_DOWN = [r"dovish", r"rate cuts?", r"cut\w* rates", r"(?:lower|falling) yields",
            r"yields? (?:fall|falls|drop\w*|slip\w*|ease\w*)", r"(?:weak|weaker) dollar",
            r"dollar (?:fall|falls|slip\w*|drop\w*|weaken\w*|slide\w*)"]
GOLD_UP = [r"gold (?:rise|rises|gain\w*|jump\w*|climb\w*|rall\w*|surge\w*|hits? (?:a )?record)",
           r"safe[- ]haven (?:demand|buying|flows?)", r"escalat\w*", r"invasion", r"missiles?",
           r"air ?strikes?", r"rate cuts?", r"dovish"]
# De-escalation and ceasefires usually REDUCE safe-haven demand (the old version had this backwards).
GOLD_DOWN = [r"gold (?:fall|falls|slip\w*|drop\w*|declin\w*|slide\w*|tumbl\w*)", r"ceasefire",
             r"de-?escalat\w*", r"peace (?:deal|talks|agreement)", r"rate hikes?", r"hawkish"]


def _any(text, patterns):
    return any(re.search(rf"\b{p}\b", text) for p in patterns)


def _direction(up, down):
    if up and down:
        return "unknown"  # conflicting cues: say so rather than guess
    return "bullish" if up else "bearish" if down else "unknown"


def _fallback(story):
    text = f"{story.get('title', '')} {story.get('summary', '')}".lower()
    text_up = re.sub(r"de-?escalat\w*", " ", text)  # so "de-escalation" doesn't count as escalation
    score = story.get("score", 0)
    dxy = _direction(_any(text, USD_UP), _any(text, USD_DOWN))
    gold = _direction(_any(text_up, GOLD_UP), _any(text, GOLD_DOWN))
    official = story.get("source_type") == "official"
    return {
        "headline": story.get("title", "Gold intelligence update"),
        "summary": story.get("summary") or "Headline only; open the source for details.",
        "significance": "high" if score >= 7 else "medium" if score >= 4 else "low",
        "verification": "confirmed_by_source" if official else "single_source",
        "factors": ["Rules-based keyword classification; no live market confirmation.",
                    "Matched: " + ", ".join(story.get("matched", [])[:8])],
        "dxy_direction": dxy, "dxy_reason": "Headline keyword cue only; check actual DXY and yields.",
        "gold_direction": gold, "gold_reason": "Headline keyword cue only; check actual XAUUSD and real yields.",
        "relationship": "unclear", "horizon": "unknown", "confidence": "low",
        "what_to_watch": ["Primary source / official release", "DXY reaction",
                          "US 2Y/10Y and real yields", "XAUUSD reaction"],
    }


def _sources(story):
    # Always use the collected source, never URLs written by the model.
    return [{"publisher": story.get("publisher"), "url": story.get("url"),
             "published_at": story.get("published_at")}]


def analyze_story(story, use_ai=True):
    """Returns (result, mode) where mode is 'ai' or 'rules'."""
    api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if not (use_ai and api_key):
        result = _fallback(story)
        result["sources"] = _sources(story)
        return result, "rules"
    model = os.getenv("CLAUDE_MODEL", "").strip() or "claude-haiku-5-5"
    payload = {
        "model": model, "max_tokens": 900, "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": json.dumps(
            {k: story.get(k) for k in ("title", "summary", "publisher", "source_type", "published_at", "url")},
            ensure_ascii=False)}],
    }
    try:
        r = requests.post("https://api.anthropic.com/v1/messages", json=payload, timeout=60,
                          headers={"x-api-key": api_key, "anthropic-version": "2023-06-01",
                                   "content-type": "application/json"})
        r.raise_for_status()
        text = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")
        result = json.loads(text[text.find("{"): text.rfind("}") + 1])
    except Exception as exc:
        log.warning("Claude analysis failed (%s); using rules fallback.", exc)
        result = _fallback(story)
        result["sources"] = _sources(story)
        return result, "rules"
    # Normalise fields so a sloppy reply can't break formatting or alert filtering.
    result["significance"] = str(result.get("significance", "")).lower()
    if result["significance"] not in SIGNIFICANCE:
        result["significance"] = "medium"
    for k in ("gold_direction", "dxy_direction"):
        result[k] = str(result.get(k, "unknown")).lower()
        if result[k] not in DIRECTIONS:
            result[k] = "unknown"
    for k in ("factors", "what_to_watch"):
        if not isinstance(result.get(k), list):
            result[k] = [str(result.get(k))] if result.get(k) else []
    result.setdefault("headline", story.get("title"))
    result["sources"] = _sources(story)
    return result, "ai"


def format_analysis(result):
    """Plain-text version (WhatsApp and logs)."""
    lines = [
        "SQUARE TRADER | GOLD INTELLIGENCE", "",
        str(result.get("headline", "Update")),
        f"Significance: {result.get('significance', 'unknown').upper()} | "
        f"Confidence: {result.get('confidence', 'low')} | {result.get('verification', 'unknown')}", "",
        "SUMMARY", str(result.get("summary", "")), "",
        f"GOLD (XAUUSD): {str(result.get('gold_direction', 'unknown')).upper()}",
        str(result.get("gold_reason", "")), "",
        f"DXY: {str(result.get('dxy_direction', 'unknown')).upper()}",
        str(result.get("dxy_reason", "")), "",
        "WHAT TO WATCH", *("- " + str(x) for x in result.get("what_to_watch", [])), "",
        "SOURCES", *(f"- {s.get('publisher', 'Source')}: {s.get('url', '')}"
                     for s in result.get("sources", []) if s.get("url")), "",
        "Research assessment, not a trading instruction.",
    ]
    return "\n".join(lines)
