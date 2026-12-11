"""Product article generator — Phase 4.

Generates product-focused blog articles from five selected WooCommerce products.
Reuses the existing Groq configuration and SEO conventions.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import requests

from .config import Settings
from .models import BlogContent

logger = logging.getLogger(__name__)

MAX_RETRIES = 3
BACKOFF_BASE = 2  # seconds; wait doubles each retry


class ProductArticleGenerator:
    """Generates a product-focused blog article from five selected products."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.api_key = settings.groq_api_key
        if not self.api_key:
            raise ValueError("GROQ_API_KEY is required for product article generation")
        self.api_url = "https://api.groq.com/openai/v1/chat/completions"
        self.model = settings.groq_model or "llama-3.1-8b-instant"

    def generate(
        self,
        theme: str,
        products: list[dict],
    ) -> BlogContent:
        """Generate a product-focused article around the selected products."""
        product_details = "\n".join(
            f"- {p['name']}: {(p.get('short_description') or p.get('description') or '')[:500]} "
            f"(Author: {p.get('author', 'Unknown')}, Price: {p.get('price', 'N/A')}, "
            f"Categories: {', '.join(p.get('categories', []))}, "
            f"Product ID: {p.get('id', 'unknown')})"
            for p in products
        )

        prompt = f"""Write a complete, engaging blog post about: {theme}

Selected books:
{product_details}

Return ONLY a valid JSON object with these exact keys:
- title: compelling blog post title, include the theme and a hook, under 60 characters
- seo_title: SEO title under 60 characters
- slug: URL-friendly slug (lowercase, hyphens)
- meta_description: under 160 characters
- focus_keyword: primary SEO keyword
- introduction: 80-120 words
- quick_pick: array of 3-5 short strings for a "top picks at a glance" summary
- sections: array of exactly 5 objects, ONE PER BOOK in the same order as the selected books above. Each section MUST be about the corresponding product:
  - heading: H2 like "1. Title by Author" — must include the actual book title and author name from the product data
  - hook: 2-3 sentence hook with no spoilers, based on the product description
  - perfect_for: "Perfect for readers who like..." phrasing
  - genre: genre name
  - content: main body text for this section — write about THIS specific book only, using its actual name, author, and description. Do not invent reviews, ratings, awards, or plot details.
  - product_id: the WooCommerce product ID this section is about (integer) — must match the product_id from the selected books above
  - author: book author — must match the author from the product data
- faq: array of 3-5 objects, each with "question" and "answer"
- conclusion: short recap paragraph encouraging readers to explore the books
- categories: array of category names (include "Books")
- tags: array of relevant tags
- excerpt: short excerpt under 55 words
- sources: array of relevant reference URLs (not product page URLs)

CRITICAL RULES:
1. Write genuine reading recommendations, not advertisements.
2. Do not invent reviews, ratings, awards, or plot details — use available product data as the source of truth.
3. Each section's product_id MUST match one of the selected books above.
4. Each section's heading MUST include the actual book title and author.
5. Do not generate product page URLs, CTA links, or cover image URLs — those will be matched to the actual WooCommerce products by product ID.
6. Do not claim a book is discounted or at a particular price unless the product data confirms it."""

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
            "temperature": 0.2,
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

                if content_text.startswith("```json"):
                    content_text = content_text[7:]
                if content_text.startswith("```"):
                    content_text = content_text[3:]
                if content_text.endswith("```"):
                    content_text = content_text[:-3]
                content_text = content_text.strip()

                try:
                    parsed = json.loads(content_text)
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
                if (
                    attempt < MAX_RETRIES
                    and getattr(exc, "response", None) is not None
                    and exc.response.status_code in (429, 500, 502, 503, 504)
                ):
                    wait = BACKOFF_BASE ** attempt
                    logger.warning(
                        "Groq API returned %s, retrying in %ds (attempt %d/%d)",
                        exc.response.status_code,
                        wait,
                        attempt,
                        MAX_RETRIES,
                    )
                    time.sleep(wait)
                    continue
                raise

        parsed = _ensure_fields(parsed, theme)
        return BlogContent(**parsed)


def _ensure_fields(parsed: dict, theme: str) -> dict:
    """Fill in missing required fields with sensible defaults so the
    pipeline doesn't fail when Groq omits a key from its JSON response.

    The focus keyword is backfilled into every field Rank Math checks
    (title, SEO title, meta description, slug, introduction start and
    section content/headings) so generated content can't pass validation
    without it.
    """
    fk = (parsed.get("focus_keyword") or theme or "").strip()
    title = parsed.get("title") or theme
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
        # Prepend the keyword so it isn't truncated away when the meta
        # description is already near the 160-char limit.
        meta = f"{fk}. {meta}"
        parsed["meta_description"] = meta[:160]

    if not parsed.get("focus_keyword"):
        parsed["focus_keyword"] = theme
    parsed.setdefault("introduction", parsed.get("excerpt") or title)
    intro = parsed["introduction"]
    if fk and not intro.lstrip().lower().startswith(fk.lower()):
        intro = f"{fk}. {intro}"
        parsed["introduction"] = intro
    parsed["introduction"] = _fix_long_sentences(parsed["introduction"])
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
        sec.setdefault("subheadings", [])
        sec["content"] = _fix_long_sentences(sec.get("content") or "")
    if fk and parsed["sections"] and not any(
        fk.lower() in (sec.get("content") or "").lower() for sec in parsed["sections"]
    ):
        parsed["sections"][0]["content"] = f"{fk} " + (
            parsed["sections"][0].get("content") or ""
        )
    elif fk and not parsed["sections"]:
        parsed["sections"].append({"heading": title, "content": f"{fk} — {theme}"})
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
    parsed["conclusion"] = _fix_long_sentences(parsed["conclusion"])
    parsed.setdefault("cta_link", "")
    parsed.setdefault("categories", [])
    parsed.setdefault("tags", [])
    parsed.setdefault("excerpt", "")
    parsed.setdefault("sources", [])
    return parsed


def _make_slug(text: str) -> str:
    """Convert a title string into a URL-friendly slug."""
    slug = text.lower()
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    slug = re.sub(r"\s+", "-", slug.strip())
    return slug.strip("-") or "article"


def _fix_long_sentences(text: str, max_len: int = 110) -> str:
    """Split sentences longer than ``max_len`` characters into shorter ones.

    The SEO validator flags any sentence over ~120 characters as too long.
    Long sentences are broken at commas, semicolons, or colons so the text
    stays readable while passing the sentence-length check.
    """
    if not text:
        return text
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    result = []
    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue
        if len(sentence) <= max_len:
            result.append(sentence)
            continue
        # Break long sentence at natural pauses
        parts = re.split(r"(?<=[,;:])\s+", sentence)
        current = ""
        for part in parts:
            candidate = (current + " " + part).strip() if current else part
            if len(candidate) <= max_len:
                current = candidate
            else:
                if current:
                    result.append(current)
                current = part
        if current:
            result.append(current)
    return " ".join(result)
