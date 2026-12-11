"""Product selector — Phase 3.

Selects five relevant books from the WooCommerce catalogue for
product-focused articles. Uses an LLM to identify a suitable theme
and maintains selection history in SQLite to avoid repetition.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import requests

from .config import Settings
from .database import db_session, get_featured_product_ids, record_product_selection

logger = logging.getLogger(__name__)


class ProductSelector:
    """Selects exactly five relevant books for a product-focused article."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.api_key = settings.groq_api_key
        if not self.api_key:
            raise ValueError("GROQ_API_KEY is required for product selection")
        self.api_url = "https://api.groq.com/openai/v1/chat/completions"
        self.model = settings.groq_model or "llama-3.1-8b-instant"

    def select_products(
        self, products: list[dict], theme: str | None = None
    ) -> dict[str, Any] | None:
        """Select exactly five products for a product-focused article.

        Returns a dict with ``theme`` and ``products`` keys, or ``None`` if
        fewer than five suitable (non-repeating) products are available.
        """
        if len(products) < 5:
            logger.warning(
                "Only %d WooCommerce products available — skipping product-focused article",
                len(products),
            )
            return None

        # Exclude products already featured in previous articles
        featured_ids = self._get_featured_product_ids()
        available = [p for p in products if p["id"] not in featured_ids]

        # Exclude educational books BEFORE theme identification so the LLM
        # cannot choose an educational theme from educational products.
        available = [p for p in available if not self._is_educational(p)]

        if len(available) < 5:
            logger.warning(
                "Only %d non-repeating, non-educational products available — skipping product-focused article",
                len(available),
            )
            return None

        # Identify a theme if none was provided (now only from non-educational books)
        if not theme:
            theme = self._identify_theme(available)
            if not theme:
                logger.warning(
                    "Could not identify a product theme — skipping product-focused article"
                )
                return None

        # Select five products matching the theme
        selected = self._select_by_theme(available, theme)
        if len(selected) < 5:
            logger.warning(
                "Only %d products match theme '%s' — skipping product-focused article",
                len(selected),
                theme,
            )
            return None

        selected = selected[:5]

        # Record selection in history
        self._record_selection(selected, theme)

        logger.info(
            "Selected %d products for theme '%s'",
            len(selected),
            theme,
        )

        return {
            "theme": theme,
            "products": selected,
        }

    # ------------------------------------------------------------------ theme

    def _identify_theme(self, products: list[dict]) -> str | None:
        """Use an LLM to identify a theme that groups at least 5 products."""
        product_summaries = "\n".join(
            f"- {p['name']} (categories: {', '.join(p.get('categories', []))})"
            for p in products[:60]
        )

        prompt = f"""Given this catalogue of books, identify a theme that groups at least 5 books together for a blog article.

Focus strictly on NON-EDUCATIONAL books — fiction, memoirs, hobby, self-help, leisure reading, and general interest titles. Exclude educational, academic, curriculum, textbook, exam-prep, and school/college course books entirely.

Products:
{product_summaries}

Return ONLY a JSON object with:
- "theme": a short theme name (e.g. "5 Must-Read Classic Novels")
- "reasoning": one sentence explaining why this theme works

No markdown, no extra text."""

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": "You are a book blog editor. Return only valid JSON.",
                },
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
            "max_tokens": 500,
        }

        try:
            response = requests.post(
                self.api_url, headers=headers, json=payload, timeout=90
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.error("Theme identification failed: %s", exc)
            return None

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
            theme = parsed.get("theme")
            if theme:
                return str(theme)
        except json.JSONDecodeError:
            logger.error("Failed to parse theme response: %s", content_text[:200])

        return None

    # ------------------------------------------------------- theme-based pick

    def _select_by_theme(
        self, products: list[dict], theme: str
    ) -> list[dict]:
        """Score products by theme keyword match and return the top matches.

        Only products with at least one theme keyword in their name,
        categories, or description are returned — unrelated books are
        rejected rather than falling back to random selection.
        """
        theme_words = set(theme.lower().split())
        scored = []
        for p in products:
            text = (
                f"{p.get('name', '')} {' '.join(p.get('categories', []))} "
                f"{p.get('description', '')}"
            ).lower()
            score = sum(1 for w in theme_words if w in text)
            scored.append((score, p))

        scored.sort(key=lambda x: x[0], reverse=True)
        top = [p for score, p in scored if score > 0][:5]
        return top

    @staticmethod
    def _is_educational(product: dict) -> bool:
        """Return True if a product looks like an educational / academic /
        curriculum book that should be excluded from non-educational articles."""
        text = (
            f"{product.get('name', '')} {' '.join(product.get('categories', []))} "
            f"{product.get('description', '')}"
        ).lower()
        edu_keywords = (
            "textbook", "curriculum", "academic", "educational", "exam", "revision",
            "study guide", "course", "syllabus", "workbook", "reading tree", "oxford reading",
            "igcse", "cambridge", "gcse", "a-level", "alevel", "thesis", "dissertation",
            "scholar", "pedagogy", "classroom", "lesson plan", "student book", "teacher",
            "baccalaureate", "ib diploma", "international baccalaureate",
            "cbse", "myp", "ib hl", "social studies",
        )
        return any(kw in text for kw in edu_keywords)

    # -------------------------------------------------------- database helpers

    def _get_featured_product_ids(self) -> set[int]:
        """Return IDs of products already featured in previous articles."""
        with db_session(self.settings) as conn:
            return get_featured_product_ids(conn)

    def _record_selection(
        self, products: list[dict], theme: str
    ) -> None:
        """Record selected products in the selection history."""
        with db_session(self.settings) as conn:
            record_product_selection(
                conn,
                products,
                article_type="product_focused",
            )
