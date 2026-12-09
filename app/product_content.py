"""Product article generator — Phase 4.

Generates product-focused blog articles from five selected WooCommerce products.
Reuses the existing Groq configuration and SEO conventions.
"""

from __future__ import annotations

import json
import logging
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
- sections: array of 5 objects, one per book, each with:
  - heading: H2 like "1. Title by Author"
  - hook: 2-3 sentence hook with no spoilers
  - perfect_for: "Perfect for readers who like..." phrasing
  - genre: genre name
  - content: main body text for this section
  - product_id: the WooCommerce product ID this section is about (integer)
  - author: book author
- faq: array of 3-5 objects, each with "question" and "answer"
- conclusion: short recap paragraph encouraging readers to explore the books
- categories: array of category names (include "Books")
- tags: array of relevant tags
- excerpt: short excerpt under 55 words
- sources: array of relevant reference URLs (not product page URLs)

Write genuine reading recommendations, not just advertisements. Do not invent reviews,
ratings, awards, or plot details. Use available product data as the source of truth.
Do not generate product page URLs, CTA links, or cover image URLs — those will be
matched to the actual WooCommerce products by product ID. Do not claim a book is
discounted or at a particular price unless the product data
confirms it."""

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

        return BlogContent(**parsed)
