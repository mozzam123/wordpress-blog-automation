# WordPress Blog Automation — Phase 1: WordPress Integration

WordPress REST API client for the blog automation system. This phase covers:

- Application Password authentication
- Fetching categories and tags
- Uploading media (featured images)
- Creating and retrieving posts

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# edit .env with your WordPress site URL, username and Application Password
```

## Run the smoke test

```bash
python -m app.main
```

The test post is created as a **draft** by default. To publish it live, pass
`--publish` — only with explicit approval:

```bash
python -m app.main --publish
```

## What it does

1. Reads settings from ``.env`` (never committed).
2. Lists categories and tags.
3. Uploads a tiny placeholder PNG as media.
4. Creates a post (draft unless ``--publish``) with the media as featured image.
5. Fetches the created post back and logs its details.

Errors from the WordPress API raise ``WordPressError`` with the HTTP status
code, response body and request URL, and are logged. Transient failures
(429, 500, 502, 503, 504) are retried with backoff.

## Notes

- Category/tag listing fetches the first page only (``per_page=100``).
- Test posts default to draft status so nothing is published live by accident.
- No content is published to the live site without explicit approval.

## Product-Focused Articles (Phase 4+)

The system also supports a second article pipeline that creates product-focused
blog articles featuring books from your WooCommerce store. The two article types
alternate weekly: informational (Week 1), product-focused (Week 2), and so on.

### Setup

Add WooCommerce credentials to your `.env`:

```env
WP_WC_CONSUMER_KEY=your_consumer_key
WP_WC_CONSUMER_SECRET=your_consumer_secret
WP_WC_API_TIMEOUT=30
```

Use read-only WooCommerce REST API credentials (WooCommerce → Settings → Advanced → REST API).

### How it works

1. **Fetch products** — Retrieves all published, in-stock products from WooCommerce with pagination.
2. **Select five books** — An LLM identifies a theme (e.g. "5 Must-Read Classic Novels") from the catalogue, then selects five distinct products matching that theme. Previously featured products are excluded to avoid repetition.
3. **Generate the article** — Groq writes a reader-focused article with an introduction, one section per book (title, author, description, cover image, CTA link), FAQ, and conclusion.
4. **SEO validation** — The existing SEO validator checks title, focus keyword, meta description, headings, outbound links, and sources.
5. **Publish** — The article is published to WordPress with the featured image, product cover images, and direct product links. The article type and product IDs are tracked in SQLite.

### Scheduling

The GitHub Actions workflow runs every Sunday at 10:00 AM IST and alternates
between informational and product-focused articles automatically. The rotation
state is stored in the database, so a failed cycle never advances the schedule.
Manual `workflow_dispatch` runs create drafts; scheduled runs publish live.

### Required GitHub Secrets

In addition to the WordPress and Groq secrets, add:

| Secret | Description |
|--------|-------------|
| `WP_WC_CONSUMER_KEY` | WooCommerce REST API consumer key |
| `WP_WC_CONSUMER_SECRET` | WooCommerce REST API consumer secret |
