"""Post embeddings for related-post suggestions.

Vectors are produced by the local AI host (see settings.py) and stored
L2-normalized in SQLite, so cosine similarity reduces to a dot product.
"""

from __future__ import annotations

import json
import math
import urllib.request
from array import array
from datetime import datetime, timezone

from bs4 import BeautifulSoup

from models import get_connection

try:
    from settings import EMBEDDING_MODEL, LOCAL_AI_HOST
except ImportError:  # keep the app importable when settings.py is absent
    EMBEDDING_MODEL = None
    LOCAL_AI_HOST = None

_BATCH = 16
_MAX_CHARS = 12_000


def _strip_html(html: str) -> str:
    return BeautifulSoup(html or "", "html.parser").get_text(" ", strip=True)


def _post_text(row) -> str:
    parts = [row["title"] or "", row["summary"] or "", _strip_html(row["body_html"])]
    return " ".join(part for part in parts if part)[:_MAX_CHARS]


def embed_texts(texts: list[str]) -> list[list[float]]:
    """Embed texts via the local AI host; one vector per input, in order."""
    if not EMBEDDING_MODEL or not LOCAL_AI_HOST:
        raise RuntimeError(
            "Embeddings are not configured: set EMBEDDING_MODEL and LOCAL_AI_HOST in settings.py"
        )
    payload = json.dumps({"model": EMBEDDING_MODEL, "input": texts}).encode("utf-8")
    req = urllib.request.Request(
        f"{LOCAL_AI_HOST.rstrip('/')}/api/embed",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read())
    vecs = data.get("embeddings")
    if not isinstance(vecs, list) or len(vecs) != len(texts):
        raise RuntimeError(f"Unexpected embedding response: {str(data)[:200]}")
    return vecs


def _store_embedding(post_id: int, vec: list[float]) -> None:
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    packed = array("f", (x / norm for x in vec))
    now = datetime.now(timezone.utc).isoformat()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO post_embeddings (post_id, model, dim, vector, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(post_id) DO UPDATE SET
                model = excluded.model,
                dim = excluded.dim,
                vector = excluded.vector,
                created_at = excluded.created_at
            """,
            (post_id, EMBEDDING_MODEL, len(packed), bytes(packed), now),
        )


def embed_post(post_id: int) -> None:
    """(Re-)embed one post; removes its vector when it has no text."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, title, summary, body_html FROM posts WHERE id = ?",
            (post_id,),
        ).fetchone()
    if not row:
        return
    text = _post_text(row)
    if not text:
        delete_post_embedding(post_id)
        return
    _store_embedding(post_id, embed_texts([text])[0])


def delete_post_embedding(post_id: int) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM post_embeddings WHERE post_id = ?", (post_id,))


def reembed_post_best_effort(post_id: int) -> None:
    """Refresh a post's embedding after an edit; drop it if the AI host is unreachable."""
    try:
        embed_post(post_id)
    except Exception:
        try:
            delete_post_embedding(post_id)
        except Exception:
            pass


def build_embeddings(force: bool = False) -> int:
    """Embed every post missing a vector for the configured model. Returns the count."""
    if not EMBEDDING_MODEL:
        raise RuntimeError("EMBEDDING_MODEL is not set in settings.py")
    with get_connection() as conn:
        if force:
            rows = conn.execute("SELECT id, title, summary, body_html FROM posts").fetchall()
        else:
            rows = conn.execute(
                """
                SELECT p.id, p.title, p.summary, p.body_html
                FROM posts p
                LEFT JOIN post_embeddings e ON e.post_id = p.id
                WHERE e.post_id IS NULL OR e.model != ?
                """,
                (EMBEDDING_MODEL,),
            ).fetchall()
    n = 0
    for i in range(0, len(rows), _BATCH):
        chunk = rows[i:i + _BATCH]
        pairs = [(row, text) for row in chunk if (text := _post_text(row))]
        if not pairs:
            continue
        vecs = embed_texts([text for _row, text in pairs])
        for (row, _text), vec in zip(pairs, vecs):
            _store_embedding(row["id"], vec)
            n += 1
    return n


def similar_posts(post_id: int, limit: int = 3) -> list[dict]:
    """Top-`limit` posts by cosine similarity to `post_id` (self and hidden posts excluded)."""
    if not EMBEDDING_MODEL:
        return []
    with get_connection() as conn:
        mine = conn.execute(
            "SELECT vector FROM post_embeddings WHERE post_id = ? AND model = ?",
            (post_id, EMBEDDING_MODEL),
        ).fetchone()
        if not mine:
            return []
        query = array("f")
        query.frombytes(mine["vector"])
        rows = conn.execute(
            """
            SELECT p.slug, p.title, e.vector
            FROM post_embeddings e
            JOIN posts p ON p.id = e.post_id
            WHERE e.model = ? AND p.id != ? AND COALESCE(p.hidden_from_index, 0) = 0
            """,
            (EMBEDDING_MODEL, post_id),
        ).fetchall()
    scored = []
    for r in rows:
        vec = array("f")
        vec.frombytes(r["vector"])
        if len(vec) != len(query):
            continue
        scored.append((sum(a * b for a, b in zip(query, vec)), r["slug"], r["title"]))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [{"slug": slug, "title": title} for _score, slug, title in scored[:limit]]
