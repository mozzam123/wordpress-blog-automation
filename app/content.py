"""Content generator — Phase 4.

Uses Groq to generate structured blog content from research results.
"""

from __future__ import annotations

import json
import logging
import re
import time

import requests

from .config import Settings
from .models import BlogContent, ResearchResult

logger = logging.getLogger(__name__)

MAX_RETRIES = 3
BACKOFF_BASE = 2  # seconds; wait doubles each retry


class ContentGenerator:
    """Generates structured blog content using Groq."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.api_key = settings.groq_api_key
        if not self.api_key:
            raise ValueError("GROQ_API_KEY is required for content generation")
        self.api_url = "https://api.groq.com/openai/v1/chat/completions"
        self.model = settings.groq_model or "openai/gpt-oss-20b"

    def generate(
        self, topic: str, category: str, research: ResearchResult
    ) -> BlogContent:
        """Generate a complete blog post from research."""
        sources_text = "\n".join(
            f"- {s.title}: {s.url}" for s in research.sources[:10]
        )
        facts_text = "\n".join(f"- {f}" for f in research.key_facts[:10])

        prompt = f"""Write a complete, engaging blog post about: {topic}
Category: {category}

Research facts:
{facts_text if facts_text else "No specific facts provided."}

Source URLs:
{sources_text if sources_text else "No sources provided."}

Return ONLY a valid JSON object with these exact keys:
- title: compelling blog post title, include the main keyword and a hook, under 60 characters
- seo_title: SEO title under 60 characters, include the focus keyword
- slug: URL-friendly slug (lowercase, hyphens), include the focus keyword
- meta_description: under 160 characters, include the focus keyword
- focus_keyword: primary SEO keyword
- introduction: 80-120 words, start with the focus keyword at the beginning, say what the reader will get, hint at the payoff, do not open with fluff like "Books are wonderful."
- quick_pick: array of 3-5 short strings for a "top picks at a glance" summary near the top
- sections: array of objects, one per book or section, each with:
  - heading: H2 like "1. Title by Author"
  - hook: 2-3 sentence hook with no spoilers
  - perfect_for: "Perfect for readers who like..." phrasing (catches long-tail searches)
  - genre: genre name
  - page_count: number of pages as a string
  - product_link: URL to the product page on your store
  - cover_image: URL to a book cover image (empty string if none)
  - subheadings: array of H3 sub-section headings (only when needed)
  - content: main body text for this section, use the focus keyword naturally
- faq: array of 3-5 objects, each with "question" and "answer" (40-60 words each)
- conclusion: short recap paragraph
- cta_link: URL to the relevant collection page
- categories: array of category names (include "{category}")
- tags: array of relevant tags
- excerpt: short excerpt under 55 words
- sources: array of source URLs from the research above

SEO requirements:
- Use the focus keyword in at least one subheading (H2, H3, etc.).
- Aim for around 1% keyword density in the body content.
- Include outbound links to external resources.
- Include an image with the focus keyword as alt text.

Write for book lovers in British English. Use the focus keyword naturally. Make it informative and engaging."""

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": "You are an expert book blogger and SEO writer. Return only valid JSON, no markdown.",
                },
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.7,
            "max_tokens": 4000,
        }

        parsed = None
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                response = requests.post(
                    self.api_url, headers=headers, json=payload, timeout=90
                )
                response.raise_for_status()

                data = response.json()
                content_text = data["choices"][0]["message"]["content"].strip()

                # Strip markdown code fences if present
                if content_text.startswith("```json"):
                    content_text = content_text[7:]
                if content_text.startswith("```"):
                    content_text = content_text[3:]
                if content_text.endswith("```"):
                    content_text = content_text[:-3]
                content_text = content_text.strip()

                # Try to parse JSON; retry the whole call if it fails
                try:
                    parsed = json.loads(content_text)
                except json.JSONDecodeError:
                    repaired = _repair_json(content_text)
                    try:
                        parsed = json.loads(repaired)
                    except json.JSONDecodeError:
                        if attempt < MAX_RETRIES:
                            logger.warning(
                                "Groq JSON parse failed on attempt %d/%d, retrying",
                                attempt,
                                MAX_RETRIES,
                            )
                            time.sleep(BACKOFF_BASE ** attempt)
                            continue
                        logger.error(
                            "Failed to parse Groq JSON response after %d attempts",
                            MAX_RETRIES,
                        )
                        logger.debug("Raw response: %s", content_text[:2000])
                        raise

                break  # Success — parsed JSON successfully

            except requests.RequestException as exc:
                response = getattr(exc, "response", None)
                if response is not None:
                    body = (response.text or "")[:500]
                    logger.error(
                        "Groq API returned HTTP %s: %s",
                        response.status_code,
                        body,
                    )
                if (
                    attempt < MAX_RETRIES
                    and response is not None
                    and response.status_code in (429, 500, 502, 503, 504)
                ):
                    wait = BACKOFF_BASE ** attempt
                    logger.warning(
                        "Retrying in %ds (attempt %d/%d)",
                        wait,
                        attempt,
                        MAX_RETRIES,
                    )
                    time.sleep(wait)
                    continue
                raise

        parsed = _ensure_fields(parsed, topic, category)
        return BlogContent(**parsed)


def _make_slug(title: str) -> str:
    """Convert a title to a URL-friendly slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return slug or "untitled"


def _ensure_fields(parsed: dict, topic: str, category: str) -> dict:
    """Fill in missing required fields with sensible defaults so the
    pipeline doesn't fail when Groq omits a key from its JSON response.

    The focus keyword is backfilled into every field Rank Math checks
    (title, SEO title, meta description, slug, introduction start and
    body) so generated content can't pass validation without it.
    """
    fk = (parsed.get("focus_keyword") or category or "").strip()
    title = parsed.get("title") or topic
    if fk and fk.lower() not in title.lower():
        title = f"{title} — {fk}"
    parsed["title"] = title

    parsed.setdefault("seo_title", title[:60])
    seo_title = parsed["seo_title"]
    if fk and not seo_title.lstrip().lower().startswith(fk.lower()):
        seo_title = f"{fk} {seo_title}"[:60]
        parsed["seo_title"] = seo_title

    parsed.setdefault("slug", _make_slug(title))
    slug = parsed["slug"]
    fk_slug = fk.lower().replace(" ", "-")
    if fk and fk_slug not in slug.lower():
        slug = f"{fk_slug}-{slug}"
    parsed["slug"] = slug

    parsed.setdefault("meta_description", parsed.get("excerpt") or title[:160])
    meta = parsed["meta_description"]
    if fk and fk.lower() not in meta.lower():
        meta = (meta + f" {fk}")[:160]
        parsed["meta_description"] = meta

    parsed.setdefault("focus_keyword", (parsed.get("categories") or [category])[0] or category)
    parsed.setdefault("introduction", parsed.get("excerpt") or title)
    intro = parsed["introduction"]
    if fk and not intro.lstrip().lower().startswith(fk.lower()):
        intro = f"{fk}. {intro}"
        parsed["introduction"] = intro
    parsed.setdefault("quick_pick", [])
    parsed.setdefault("sections", [])
    for sec in parsed["sections"]:
        sec.setdefault("author", None)
        sec.setdefault("genre", None)
        sec.setdefault("page_count", None)
        sec.setdefault("product_link", None)
        sec.setdefault("cover_image", None)
        sec.setdefault("hook", None)
        sec.setdefault("perfect_for", None)
    if fk and parsed["sections"] and not any(
        fk.lower() in (sec.get("content") or "").lower() for sec in parsed["sections"]
    ):
        parsed["sections"][0]["content"] = f"{fk} " + (parsed["sections"][0].get("content") or "")
    elif fk and not parsed["sections"]:
        parsed["sections"].append({"heading": title, "content": f"{fk} — {topic}"})
    if fk and parsed["sections"] and not any(
        fk.lower() in (sec.get("heading") or "").lower()
        or any(fk.lower() in (sub or "").lower() for sub in (sec.get("subheadings") or []))
        for sec in parsed["sections"]
    ):
        parsed["sections"][0]["heading"] = f"{fk}: {(parsed['sections'][0].get('heading') or title)}"
    parsed.setdefault("faq", [])
    for item in parsed["faq"]:
        item.setdefault("question", "")
        item.setdefault("answer", "")
    parsed.setdefault("conclusion", parsed.get("excerpt") or title)
    parsed["cta_link"] = parsed.get("cta_link") or "https://bookplanet.in/shop-by-category/"
    return parsed


def _repair_json(text: str) -> str:
    """Attempt to repair common LLM JSON formatting issues."""
    # Extract the outermost JSON object if extra text surrounds it
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]

    # Quote unquoted property names after {, , }, or ]
    text = re.sub(r'([{,}]\s*)([a-zA-Z_][a-zA-Z0-9_]*)(\s*:)', r'\1"\2"\3', text)
    text = re.sub(r'(\]\s*)([a-zA-Z_][a-zA-Z0-9_]*)(\s*:)', r'\1"\2"\3', text)

    # Remove trailing commas before closing braces/brackets
    text = re.sub(r",\s*}", "}", text)
    text = re.sub(r",\s*\]", "]", text)

    # Replace single quotes with double quotes
    text = text.replace("'", '"')

    # Insert missing commas between adjacent properties across newlines
    text = re.sub(r'"\s*\n\s*"', '",\n "', text)
    text = re.sub(r'"\s*\n\s*}', '"\n}', text)
    text = re.sub(r'"\s*\n\s*]', '"\n]', text)
    text = re.sub(r'}\s*\n\s*"', '},\n "', text)
    text = re.sub(r']\s*\n\s*"', '],\n "', text)

    # Close unterminated strings (odd number of quote characters)
    if text.count('"') % 2 != 0:
        text = text.rstrip() + '"'

    return text
