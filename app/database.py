"""SQLite database layer for the blog automation system."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from typing import Iterator

from .config import Settings
from .models import ArticleType, TopicStatus


def get_connection(settings: Settings) -> sqlite3.Connection:
    """Open a connection to the SQLite database."""
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def db_session(settings: Settings) -> Iterator[sqlite3.Connection]:
    """Provide a transactional scope around a series of operations."""
    conn = get_connection(settings)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(settings: Settings) -> None:
    """Create tables if they do not exist."""
    with db_session(settings) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS blog_topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic TEXT NOT NULL,
                category TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'SELECTED',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS blog_posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic_id INTEGER,
                title TEXT,
                content TEXT,
                seo_title TEXT,
                meta_description TEXT,
                featured_image_id INTEGER,
                wordpress_post_id INTEGER,
                status TEXT,
                error_message TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                published_at TIMESTAMP,
                FOREIGN KEY (topic_id) REFERENCES blog_topics(id)
            );

            CREATE TABLE IF NOT EXISTS product_selection_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                product_name TEXT NOT NULL,
                article_type TEXT NOT NULL DEFAULT 'product_focused',
                blog_post_id INTEGER,
                selected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS woocommerce_products (
                product_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                permalink TEXT NOT NULL,
                image_url TEXT,
                description TEXT,
                categories TEXT,
                stock_status TEXT,
                date_modified TEXT,
                last_synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS sync_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )

    # Safe migration: add columns to existing blog_posts table if missing.
    with db_session(settings) as conn:
        for column_sql in (
            "ALTER TABLE blog_posts ADD COLUMN article_type TEXT",
            "ALTER TABLE blog_posts ADD COLUMN product_ids TEXT",
        ):
            try:
                conn.execute(column_sql)
            except sqlite3.OperationalError:
                pass  # column already exists


def get_featured_product_ids(conn: sqlite3.Connection) -> set[int]:
    """Return set of WooCommerce product IDs already featured in articles."""
    rows = conn.execute(
        "SELECT product_id FROM product_selection_history"
    ).fetchall()
    return {row["product_id"] for row in rows}


def record_product_selection(
    conn: sqlite3.Connection,
    products: list[dict],
    article_type: str = "product_focused",
    blog_post_id: int | None = None,
) -> None:
    """Record selected products in the selection history."""
    for p in products:
        conn.execute(
            """
            INSERT INTO product_selection_history
                (product_id, product_name, article_type, blog_post_id, selected_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (p["id"], p["name"], article_type, blog_post_id),
        )


# ------------------------------------------------------------------ WooCommerce cache


def cache_woocommerce_products(
    conn: sqlite3.Connection, products: list[dict]
) -> None:
    """Upsert products into the WooCommerce catalogue cache."""
    for p in products:
        categories_json = json.dumps(p.get("categories", []))
        conn.execute(
            """
            INSERT INTO woocommerce_products
                (product_id, name, permalink, image_url, description,
                 categories, stock_status, date_modified, last_synced_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(product_id) DO UPDATE SET
                name = excluded.name,
                permalink = excluded.permalink,
                image_url = excluded.image_url,
                description = excluded.description,
                categories = excluded.categories,
                stock_status = excluded.stock_status,
                date_modified = excluded.date_modified,
                last_synced_at = CURRENT_TIMESTAMP
            """,
            (
                p["id"],
                p.get("name", ""),
                p.get("permalink", ""),
                p.get("image_url"),
                p.get("description", ""),
                categories_json,
                p.get("stock_status", ""),
                p.get("date_modified", ""),
            ),
        )


def get_cached_products(conn: sqlite3.Connection) -> list[dict]:
    """Return all cached published, in-stock products as dicts."""
    rows = conn.execute(
        """
        SELECT product_id, name, permalink, image_url, description,
               categories, stock_status, date_modified
        FROM woocommerce_products
        WHERE stock_status = 'instock'
        """
    ).fetchall()
    products = []
    for row in rows:
        categories_raw = row["categories"] or "[]"
        try:
            categories = json.loads(categories_raw)
        except (json.JSONDecodeError, TypeError):
            categories = []
        products.append(
            {
                "id": row["product_id"],
                "name": row["name"],
                "permalink": row["permalink"],
                "image_url": row["image_url"],
                "description": row["description"] or "",
                "short_description": row["description"] or "",
                "categories": categories if isinstance(categories, list) else [],
                "stock_status": row["stock_status"],
                "date_modified": row["date_modified"],
            }
        )
    return products


def get_last_woocommerce_sync(conn: sqlite3.Connection) -> str | None:
    """Return the last WooCommerce sync timestamp, or None if never synced."""
    row = conn.execute(
        "SELECT value FROM sync_metadata WHERE key = 'last_woocommerce_sync'"
    ).fetchone()
    return row["value"] if row else None


def update_last_woocommerce_sync(
    conn: sqlite3.Connection, timestamp: str
) -> None:
    """Update the last WooCommerce sync timestamp."""
    conn.execute(
        """
        INSERT INTO sync_metadata (key, value) VALUES ('last_woocommerce_sync', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (timestamp,),
    )


def get_topic(conn: sqlite3.Connection, topic_id: int) -> dict | None:
    """Fetch a topic row by id."""
    row = conn.execute(
        "SELECT id, topic, category, status, created_at "
        "FROM blog_topics WHERE id = ?",
        (topic_id,),
    ).fetchone()
    return dict(row) if row else None


def update_topic_status(
    conn: sqlite3.Connection, topic_id: int, status: TopicStatus
) -> None:
    """Update a topic's status."""
    conn.execute(
        "UPDATE blog_topics SET status = ? WHERE id = ?",
        (status.value, topic_id),
    )


def get_pending_topic(conn: sqlite3.Connection) -> dict | None:
    """Return the first SELECTED topic, or None if none pending."""
    row = conn.execute(
        "SELECT id, topic, category, status, created_at "
        "FROM blog_topics WHERE status = 'SELECTED' ORDER BY id LIMIT 1",
    ).fetchone()
    return dict(row) if row else None


def get_post_record(conn: sqlite3.Connection, topic_id: int) -> dict | None:
    """Fetch the latest post record for a topic, if any."""
    row = conn.execute(
        "SELECT id, topic_id, title, wordpress_post_id, status, error_message, "
        "created_at, published_at, article_type, product_ids "
        "FROM blog_posts WHERE topic_id = ? ORDER BY id DESC LIMIT 1",
        (topic_id,),
    ).fetchone()
    return dict(row) if row else None


def create_post_record(
    conn: sqlite3.Connection,
    topic_id: int,
    title: str,
    content: str,
    seo_title: str | None = None,
    meta_description: str | None = None,
    featured_image_id: int | None = None,
    wordpress_post_id: int | None = None,
    status: TopicStatus | str | None = None,
    error_message: str | None = None,
    published_at: object | None = None,
    article_type: ArticleType | str | None = None,
    product_ids: str | None = None,
) -> None:
    """Insert a post record linked to a topic."""
    conn.execute(
        """
        INSERT INTO blog_posts
            (topic_id, title, content, seo_title, meta_description,
             featured_image_id, wordpress_post_id, status, error_message,
             published_at, article_type, product_ids)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            topic_id,
            title,
            content,
            seo_title,
            meta_description,
            featured_image_id,
            wordpress_post_id,
            status.value if isinstance(status, TopicStatus) else status,
            error_message,
            published_at,
            article_type.value if isinstance(article_type, ArticleType) else article_type,
            product_ids,
        ),
    )


def update_post_record(
    conn: sqlite3.Connection,
    topic_id: int,
    wordpress_post_id: int | None = None,
    status: TopicStatus | str | None = None,
    error_message: str | None = None,
) -> None:
    """Update an existing post record's fields."""
    fields = []
    params: list[object] = []
    if wordpress_post_id is not None:
        fields.append("wordpress_post_id = ?")
        params.append(wordpress_post_id)
    if status is not None:
        fields.append("status = ?")
        params.append(status.value if isinstance(status, TopicStatus) else status)
    if error_message is not None:
        fields.append("error_message = ?")
        params.append(error_message)
    if not fields:
        return
    params.append(topic_id)
    conn.execute(
        f"UPDATE blog_posts SET {', '.join(fields)} WHERE topic_id = ?",
        tuple(params),
    )
