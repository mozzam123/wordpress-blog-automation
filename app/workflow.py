"""Workflow orchestrator — Phase 7.

Connects topic generation, research, content generation, validation,
image generation, and WordPress publishing into one sequential workflow.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from urllib.parse import urlparse

from .config import Settings
from .database import (
    create_post_record,
    db_session,
    init_db,
    get_pending_topic,
    get_post_record,
    get_topic,
    update_post_record,
    update_topic_status,
)
from .models import (
    ArticleType,
    BlogContent,
    ResearchResult,
    Source,
    TopicStatus,
)
from .product_content import ProductArticleGenerator
from .product_selector import ProductSelector
from .topic_generator import TopicGenerator
from .research import ResearchService
from .providers.search import DuckDuckGoSearchProvider
from .content import ContentGenerator
from .validator import SEOValidator
from .image import ImageService
from .wordpress import WordPressClient
from .woocommerce import sync_woocommerce_cache

logger = logging.getLogger(__name__)


class WorkflowOrchestrator:
    """Runs the full weekly publishing cycle."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # Create the SQLite database and any missing tables on a fresh runner.
        # This is required because GitHub Actions runners start from a clean checkout.
        init_db(settings)
        self.wp_client = WordPressClient(settings)
        self.topic_generator = TopicGenerator(settings)
        self.search_provider = DuckDuckGoSearchProvider()
        self.research_service = ResearchService(settings, self.search_provider)
        self.content_generator = ContentGenerator(settings)
        self.validator = SEOValidator()
        self.image_service = ImageService(settings, self.wp_client)

    def _determine_article_type(self, conn) -> str:
        """Determine the next article type by alternating rotation.

        Looks at the most recently published article's type and returns the
        opposite. If no article has been published yet, starts with
        informational. A failed cycle never advances the rotation because only
        published articles are considered.
        """
        row = conn.execute(
            "SELECT article_type FROM blog_posts "
            "WHERE article_type IS NOT NULL AND status = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (TopicStatus.PUBLISHED.value,),
        ).fetchone()
        if not row:
            return ArticleType.INFORMATIONAL.value
        last_type = row["article_type"]
        if last_type == ArticleType.INFORMATIONAL.value:
            return ArticleType.PRODUCT_FOCUSED.value
        return ArticleType.INFORMATIONAL.value

    def run_cycle(
        self, publish: bool = True, article_type: str | None = None
    ) -> dict:
        """Execute the full publishing cycle.

        When ``article_type`` is not given, the next type is determined by the
        alternating rotation stored in the database (informational → product
        focused → informational …). A failed cycle never advances the rotation.
        """
        result: dict = {"topic": None, "status": "failed", "post_id": None, "error": None}

        try:
            with db_session(self.settings) as conn:
                # Determine article type by rotation if not explicitly given
                if article_type is None:
                    article_type = self._determine_article_type(conn)
                result["article_type"] = article_type
                # Step 1: Get or select a topic
                topic_row = get_pending_topic(conn)
                if not topic_row:
                    logger.info("No pending topic — generating a new one")
                    new_topic = self.topic_generator.select_topic()
                    topic_row = {
                        "id": new_topic.id,
                        "topic": new_topic.topic,
                        "category": new_topic.category,
                        "status": new_topic.status.value,
                    }
                else:
                    topic_row = dict(topic_row)

                topic_id = None
                topic_row = None
                result["topic"] = None
                research = None
                content = None
                featured_media_id = None

                # ------------------------------------------------------------------
                # Branch 1: Product-focused article (WooCommerce catalogue)
                # ------------------------------------------------------------------
                if article_type == ArticleType.PRODUCT_FOCUSED.value:
                    logger.info("Running product-focused article pipeline")
                    products = sync_woocommerce_cache(self.settings)

                    selector = ProductSelector(self.settings)
                    selection = selector.select_products(products)
                    if not selection:
                        logger.warning(
                            "Not enough products for a product-focused article"
                        )
                        result["status"] = "failed"
                        result["error"] = (
                            "Not enough non-repeating WooCommerce products "
                            "available for a product-focused article"
                        )
                        return result

                    theme = selection["theme"]
                    selected_products = selection["products"]
                    result["topic"] = theme

                    # Use the theme as the topic identifier for tracking
                    topic_id = None
                    topic_row = {"topic": theme, "category": "Books"}

                    generator = ProductArticleGenerator(self.settings)
                    content = generator.generate(theme, selected_products)

                    # Match generated sections to actual WooCommerce products by
                    # product ID. Product links and cover images come from the
                    # trusted WooCommerce record, never from AI-generated content.
                    product_map = {p["id"]: p for p in selected_products}
                    for section in content.sections:
                        pid = section.product_id
                        if pid is None or pid not in product_map:
                            logger.error(
                                "Section %r could not be matched to a selected "
                                "WooCommerce product (product_id=%s)",
                                section.heading, pid,
                            )
                            result["status"] = "failed"
                            result["error"] = (
                                f"Section '{section.heading}' could not be matched "
                                f"to a selected WooCommerce product"
                            )
                            return result
                        product = product_map[pid]
                        section.product_link = product["permalink"]
                        section.cover_image = product["image_url"]
                        logger.info(
                            "Matched section %r to product id=%s permalink=%s",
                            section.heading, pid, product["permalink"],
                        )

                    # Validate that each section's content actually references
                    # its matched WooCommerce product — prevents the LLM from
                    # generating generic content that doesn't match the
                    # selected books.
                    for section in content.sections:
                        pid = section.product_id
                        product = product_map[pid]
                        product_name = (product.get("name") or "").lower()
                        product_author = (product.get("author") or "").lower()
                        content_text = (section.content or "").lower()
                        heading_text = (section.heading or "").lower()

                        content_refers = (
                            product_name in content_text
                            or (product_author and product_author in content_text)
                            or any(
                                w in content_text
                                for w in product_name.split()
                                if len(w) > 3
                            )
                        )
                        heading_refers = any(
                            w in heading_text for w in product_name.split() if len(w) > 3
                        )

                        if not content_refers and not heading_refers:
                            logger.error(
                                "Section %r does not reference product id=%s (%s) in heading or content",
                                section.heading, pid, product.get("name", ""),
                            )
                            result["status"] = "failed"
                            result["error"] = (
                                f"Section '{section.heading}' does not reference "
                                f"its matched product '{product.get('name', '')}'"
                            )
                            return result

                    # Validate all product URLs use the canonical domain before
                    # publishing. Reject unexpected domains and non-HTTPS links.
                    site_host = urlparse(self.settings.site_url).netloc
                    url_issues = []
                    for section in content.sections:
                        if section.product_link:
                            parsed = urlparse(section.product_link)
                            if parsed.scheme != "https":
                                url_issues.append(
                                    f"Product link is not HTTPS: {section.product_link}"
                                )
                            if parsed.netloc != site_host:
                                url_issues.append(
                                    f"Product link hostname mismatch: "
                                    f"{section.product_link}"
                                )
                    if content.cta_link:
                        parsed = urlparse(content.cta_link)
                        if parsed.scheme != "https":
                            url_issues.append(
                                f"CTA link is not HTTPS: {content.cta_link}"
                            )
                        if parsed.netloc != site_host:
                            url_issues.append(
                                f"CTA link hostname mismatch: {content.cta_link}"
                            )
                    if url_issues:
                        result["status"] = "failed"
                        result["error"] = "; ".join(url_issues)
                        return result

                    result["product_ids"] = ",".join(
                        str(p["id"]) for p in selected_products
                    )

                # ------------------------------------------------------------------
                # Branch 2: Informational article (existing pipeline)
                # ------------------------------------------------------------------
                else:
                    # Step 1: Get or select a topic
                    topic_row = get_pending_topic(conn)
                    if not topic_row:
                        logger.info("No pending topic — generating a new one")
                        new_topic = self.topic_generator.select_topic()
                        topic_row = {
                            "id": new_topic.id,
                            "topic": new_topic.topic,
                            "category": new_topic.category,
                            "status": new_topic.status.value,
                        }
                    else:
                        topic_row = dict(topic_row)

                    topic_id = topic_row["id"]
                    result["topic"] = topic_row["topic"]
                    logger.info(
                        "Working on topic id=%s: %s", topic_id, topic_row["topic"]
                    )

                    # Step 2: Research (if not yet researched)
                    if topic_row["status"] == TopicStatus.SELECTED.value:
                        research = self.research_service.research(topic_id)
                        logger.info(
                            "Research complete: %d sources", len(research.sources)
                        )
                    else:
                        research = ResearchResult(
                            topic=topic_row["topic"],
                            category=topic_row["category"],
                            sources=[],
                            key_facts=[],
                            books=[],
                        )

                    # Step 3: Generate content (if not yet generated)
                    if topic_row["status"] in (
                        TopicStatus.SELECTED.value,
                        TopicStatus.RESEARCHED.value,
                    ):
                        content = self.content_generator.generate(
                            topic_row["topic"], topic_row["category"], research
                        )
                        update_topic_status(conn, topic_id, TopicStatus.GENERATED)
                        logger.info("Content generated: %s", content.title)
                    else:
                        # Content already generated — re-generate for simplicity
                        content = self.content_generator.generate(
                            topic_row["topic"], topic_row["category"], research
                        )
                        update_topic_status(conn, topic_id, TopicStatus.GENERATED)
                        logger.info("Content regenerated: %s", content.title)

                # Step 4: Validate
                validation = self.validator.validate(content)
                if not validation.passed:
                    issues = "; ".join(validation.issues)
                    logger.error("Validation failed: %s", issues)
                    update_topic_status(conn, topic_id, TopicStatus.FAILED)
                    create_post_record(
                        conn,
                        topic_id=topic_id,
                        title=content.title,
                        content=content.introduction,
                        seo_title=content.seo_title,
                        meta_description=content.meta_description,
                        status=TopicStatus.FAILED,
                        error_message=issues,
                        article_type=article_type,
                    )
                    result["status"] = "failed"
                    result["error"] = issues
                    return result

                update_topic_status(conn, topic_id, TopicStatus.VALIDATED)
                logger.info("Validation passed (score=%d)", validation.score)

                # Step 5: Generate featured image
                image_prompt = (
                    f"Simple, clean, fresh book blog featured image for: {content.title}, "
                    f"an open book with fresh green leaves, bright natural daylight, "
                    f"minimal white background, bright and inviting, book lover aesthetic"
                )
                featured_media_id = self.image_service.generate_and_upload(image_prompt)

                # Step 6: Publish to WordPress
                # Resolve category names to WordPress category IDs so posts are
                # filed under the right category instead of defaulting to
                # "Uncategorized". Always include the "blog" category if it exists.
                wp_categories = self.wp_client.get_categories()
                name_to_id = {cat.name.lower(): cat.id for cat in wp_categories}
                category_ids = [
                    name_to_id[name.lower()]
                    for name in content.categories
                    if name.lower() in name_to_id
                ]
                blog_id = name_to_id.get("blog")
                if blog_id is not None and blog_id not in category_ids:
                    category_ids.append(blog_id)

                # Duplicate guard: if a previous run already created a WordPress
                # post for this topic (e.g. the cycle was retried), reuse the
                # existing post instead of publishing a duplicate.
                # Product-focused articles use product selection history instead.
                existing = (
                    get_post_record(conn, topic_id) if topic_id is not None else None
                )
                if (
                    existing
                    and existing.get("wordpress_post_id")
                    and existing.get("status") == TopicStatus.PUBLISHED.value
                ):
                    logger.info(
                        "Topic id=%s already published as post id=%s — skipping",
                        topic_id,
                        existing["wordpress_post_id"],
                    )
                    update_topic_status(conn, topic_id, TopicStatus.PUBLISHED)
                    result["status"] = "published"
                    result["post_id"] = existing["wordpress_post_id"]
                    return result

                status = "publish" if publish else self.settings.default_post_status
                wp_post = self.wp_client.create_post(
                    title=content.title,
                    content=self._format_html(content),
                    status=status,
                    excerpt=content.excerpt,
                    featured_media=featured_media_id,
                    categories=category_ids,
                    meta=(
                        {self.settings.focus_keyword_meta_key: content.focus_keyword}
                        if content.focus_keyword
                        else None
                    ),
                )

                db_status = TopicStatus.PUBLISHED if publish else TopicStatus.DRAFT
                update_topic_status(conn, topic_id, db_status)
                create_post_record(
                    conn,
                    topic_id=topic_id,
                    title=content.title,
                    content=content.introduction,
                    seo_title=content.seo_title,
                    meta_description=content.meta_description,
                    featured_image_id=featured_media_id,
                    wordpress_post_id=wp_post.id,
                    status=db_status,
                    published_at=datetime.now(timezone.utc) if publish else None,
                    article_type=article_type,
                    product_ids=result.get("product_ids"),
                )

                result["status"] = "published"
                result["post_id"] = wp_post.id
                result["wp_url"] = wp_post.link
                logger.info("Post published: id=%s url=%s", wp_post.id, wp_post.link)

        except Exception as exc:
            logger.exception("Workflow failed: %s", exc)
            result["error"] = str(exc)

        return result

    def _format_html(self, content: BlogContent) -> str:
        """Convert structured content to HTML for WordPress.

        Structure:
          H1 title
          intro paragraph
          optional quick-pick list
          per-book H2 sections (hook, "Perfect for...", genre/pages/store link,
          cover image, body, optional H3 sub-sections)
          FAQ block (Q&A pairs)
          conclusion + CTA link
        """
        parts = [f"<h1>{content.title}</h1>"]
        parts.append(f"<p>{content.introduction}</p>")

        if content.quick_pick:
            parts.append("<h2>Quick Pick</h2>")
            parts.append("<ul>")
            for item in content.quick_pick:
                parts.append(f"<li>{item}</li>")
            parts.append("</ul>")

        for section in content.sections:
            parts.append(f"<h2>{section.heading}</h2>")
            if section.hook:
                parts.append(f"<p>{section.hook}</p>")
            if section.perfect_for:
                parts.append(
                    f"<p><strong>Perfect for readers who like...</strong> "
                    f"{section.perfect_for}</p>"
                )
            meta_bits = []
            if section.genre:
                meta_bits.append(f"<strong>Genre:</strong> {section.genre}")
            if section.page_count:
                meta_bits.append(f"<strong>Pages:</strong> {section.page_count}")
            if meta_bits:
                parts.append(f"<p>{' | '.join(meta_bits)}</p>")
            if section.cover_image:
                alt_text = f"{content.focus_keyword} {section.heading} cover".strip()
                parts.append(
                    f'<img src="{section.cover_image}" '
                    f'alt="{alt_text}" '
                    f'style="max-width:100%;height:auto;display:block;margin:1em 0;">'
                )
            if section.content:
                parts.append(f"<p>{section.content}</p>")
            if section.product_link:
                parts.append(
                    f'<p><a href="{section.product_link}">'
                    f'View "{section.heading}" on BookPlanet</a></p>'
                )
            for sub in section.subheadings:
                parts.append(f"<h3>{sub}</h3>")

        if content.faq:
            parts.append("<h2>FAQ</h2>")
            for item in content.faq:
                parts.append(f"<h3>{item.question}</h3>")
                parts.append(f"<p>{item.answer}</p>")

        parts.append(f"<h2>Conclusion</h2>")
        parts.append(f"<p>{content.conclusion}</p>")
        shop_url = f"{self.settings.site_url.rstrip('/')}/shop-by-category/"
        parts.append(
            f'<p><a href="{shop_url}">Browse all books</a></p>'
        )

        return "\n".join(parts)
