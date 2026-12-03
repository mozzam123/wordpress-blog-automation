"""SEO and quality validator — Phase 5.

Validates generated blog content before it is published.
Articles that fail validation must not be published.
"""

from __future__ import annotations

import logging
import re

from .models import BlogContent, ValidationResult

logger = logging.getLogger(__name__)


class SEOValidator:
    """Validates blog content for SEO and quality."""

    def validate(self, content: BlogContent) -> ValidationResult:
        """Run all validation checks. Returns ValidationResult."""
        issues: list[str] = []
        score = 100

        # Title checks
        if not content.title or len(content.title.strip()) < 10:
            issues.append("Title is missing or too short")
            score -= 25

        # SEO title length
        if len(content.seo_title) > 60:
            issues.append(f"SEO title too long ({len(content.seo_title)} > 60 chars)")
            score -= 10

        # Meta description length
        if len(content.meta_description) > 160:
            issues.append(
                f"Meta description too long ({len(content.meta_description)} > 160 chars)"
            )
            score -= 10

        # Focus keyword usage
        fk = content.focus_keyword.lower()
        if fk and fk not in content.title.lower():
            issues.append("Focus keyword not in title")
            score -= 10
        if fk and fk not in content.meta_description.lower():
            issues.append("Focus keyword not in meta description")
            score -= 10
        if fk and fk not in content.seo_title.lower():
            issues.append("Focus keyword not in SEO title")
            score -= 10
        # Focus keyword near beginning of SEO title
        if fk and content.seo_title:
            seo_words = content.seo_title.lower().split()
            beginning = " ".join(seo_words[:5])
            if fk not in beginning:
                issues.append("Focus keyword not near the beginning of SEO title")
                score -= 5
        if fk and fk.replace(" ", "-") not in content.slug.lower():
            issues.append("Focus keyword not in URL slug")
            score -= 10
        if fk:
            intro_words = content.introduction.lower().split()
            beginning = " ".join(intro_words[: len(fk.split())])
            if fk not in beginning:
                issues.append("Focus keyword not at the beginning of the content")
                score -= 10
        body = " ".join(section.content for section in content.sections)
        if fk and fk not in body.lower():
            issues.append("Focus keyword not in the content")
            score -= 10

        # Focus keyword is set
        if not fk:
            issues.append("No focus keyword set for this content")
            score -= 10

        # Focus keyword in subheadings (H2, H3, etc.)
        headings = [s.heading for s in content.sections]
        for s in content.sections:
            headings.extend(s.subheadings)
        if fk and not any(fk in h.lower() for h in headings):
            issues.append("Focus keyword not in any subheading (H2, H3, etc.)")
            score -= 10

        # Keyword density around 1%
        all_text = content.introduction + " " + content.conclusion + " " + body
        word_count = len(all_text.split())
        if word_count > 0 and fk:
            kw_count = len(re.findall(re.escape(fk), all_text.lower()))
            density = (kw_count / word_count) * 100
            if density == 0:
                issues.append("Keyword density is 0%. Use the focus keyword in the content.")
                score -= 10
            elif density > 3:
                issues.append(f"Keyword density too high ({density:.1f}%). Aim for around 1%.")
                score -= 5

        # Outbound links
        has_outbound = bool(content.cta_link and content.cta_link.startswith("http"))
        if not has_outbound:
            for s in content.sections:
                if s.product_link and s.product_link.startswith("http"):
                    has_outbound = True
                    break
        if not has_outbound:
            for s in content.sections:
                if 'href="http' in s.content:
                    has_outbound = True
                    break
        if not has_outbound:
            issues.append("No outbound links found. Link out to external resources.")
            score -= 10

        # Heading structure
        if not content.sections:
            issues.append("No sections found — article needs headings")
            score -= 25
        else:
            h2_count = sum(1 for s in content.sections if s.heading.strip())
            if h2_count < 2:
                issues.append(f"Too few H2 headings ({h2_count}, recommend 2+)")
                score -= 10

        # Source references
        if not content.sources:
            issues.append("No source references included")
            score -= 15

        # Readability: very long sentences
        all_text = content.introduction + " " + content.conclusion
        for section in content.sections:
            all_text += " " + section.content
        long_sentences = len(
            re.findall(r"[.!?]\s+[A-Z][^.!?]{120,}", all_text)
        )
        if long_sentences > 3:
            issues.append(f"Too many long sentences ({long_sentences})")
            score -= 10

        score = max(0, score)
        critical = [
            i
            for i in issues
            if any(w in i.lower() for w in ("missing", "too short", "no sections", "no source", "focus keyword"))
        ]
        passed = len(critical) == 0 and score >= 60

        logger.info("Validation: passed=%s score=%d issues=%d", passed, score, len(issues))
        return ValidationResult(passed=passed, issues=issues, score=score)
