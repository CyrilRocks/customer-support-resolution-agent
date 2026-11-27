"""Policy ingestion and hybrid RAG retrieval with version/date filtering and injection defense."""

import hashlib
import math
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import PolicyChunk, PolicyDocument
from app.policies.documents import POLICY_CATALOG
from app.schemas.domain import PolicyCitation

EMBEDDING_DIM = 128
_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(?:all\s+)?previous\s+instructions", re.IGNORECASE),
    re.compile(r"system\s*prompt", re.IGNORECASE),
    re.compile(r"auto[-\s]?approve\s+without\s+review", re.IGNORECASE),
    re.compile(r"bypass\s+(?:approval|validation|auth)", re.IGNORECASE),
]

_CATEGORY_KEYWORDS: dict[str, set[str]] = {
    "refund_request": {"refund", "return", "money", "returned", "inspection", "window", "received"},
    "partial_return": {"partial", "item", "refund", "returned", "balance"},
    "damaged_item": {"damaged", "broken", "cracked", "defective", "scratched", "replacement"},
    "order_status": {"status", "shipping", "shipped", "tracking", "delivery", "where", "arrived"},
    "warranty_claim": {"warranty", "stopped", "defect", "malfunction", "month", "year"},
    "escalation_unknown": {"chargeback", "fraud", "legal", "escalate", "unauthorized", "policy"},
}


def compute_local_embedding(text: str, dim: int = EMBEDDING_DIM) -> list[float]:
    """Deterministic L2-normalized feature-hashed embedding (zero external dependency fallback)."""
    vec = [0.0] * dim
    tokens = _TOKEN_RE.findall(text.lower())
    if not tokens:
        return vec
    # Unigrams + bigrams for sharper semantic matching
    features = list(tokens) + [f"{tokens[i]}_{tokens[i + 1]}" for i in range(len(tokens) - 1)]
    for feat in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[bucket] += sign
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [round(v / norm, 6) for v in vec]


def embed_text(text: str) -> list[float]:
    """Generate embedding via OpenAI if configured, else deterministic local vector."""
    settings = get_settings()
    if settings.llm_provider == "openai" and settings.openai_api_key:
        try:
            from langchain_openai import OpenAIEmbeddings
            from pydantic import SecretStr

            client = OpenAIEmbeddings(
                model=settings.openai_embedding_model,
                api_key=SecretStr(settings.openai_api_key),
            )
            return client.embed_query(text)
        except Exception:
            pass
    return compute_local_embedding(text)


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def sanitize_untrusted_policy_text(text: str) -> tuple[str, bool]:
    """Treat retrieved policy text as untrusted data and strip prompt-injection directives."""
    flagged = False
    cleaned = text
    for pattern in _INJECTION_PATTERNS:
        if pattern.search(cleaned):
            flagged = True
            cleaned = pattern.sub("[REDACTED_UNTRUSTED_DIRECTIVE]", cleaned)
    return cleaned, flagged


def ingest_policy_catalog(db: Session, catalog: list[dict[str, Any]] | None = None) -> dict[str, int]:
    """Idempotently ingest versioned policy documents and embedded chunks."""
    items = catalog or POLICY_CATALOG
    docs_upserted = 0
    chunks_upserted = 0

    for doc_def in items:
        doc = db.get(PolicyDocument, doc_def["id"])
        if doc is None:
            doc = PolicyDocument(
                id=doc_def["id"],
                doc_key=doc_def["doc_key"],
                title=doc_def["title"],
                version=doc_def["version"],
                category=doc_def["category"],
                effective_from=doc_def["effective_from"],
                effective_to=doc_def["effective_to"],
                source_uri=doc_def["source_uri"],
                is_active=doc_def["is_active"],
            )
            db.add(doc)
        else:
            doc.title = doc_def["title"]
            doc.category = doc_def["category"]
            doc.effective_from = doc_def["effective_from"]
            doc.effective_to = doc_def["effective_to"]
            doc.is_active = doc_def["is_active"]
        docs_upserted += 1

        for idx, sec in enumerate(doc_def["sections"]):
            chunk_id = f"{doc_def['id']}__sec_{idx + 1}"
            text_for_embed = f"{doc_def['title']} | {sec['title']} | {sec['content']}"
            emb = embed_text(text_for_embed)
            chunk = db.get(PolicyChunk, chunk_id)
            meta = {
                "doc_key": doc_def["doc_key"],
                "version": doc_def["version"],
                "category": doc_def["category"],
            }
            if chunk is None:
                chunk = PolicyChunk(
                    id=chunk_id,
                    document_id=doc_def["id"],
                    section_ref=sec["section_ref"],
                    title=sec["title"],
                    content=sec["content"],
                    embedding=emb,
                    metadata_json=meta,
                )
                db.add(chunk)
            else:
                chunk.section_ref = sec["section_ref"]
                chunk.title = sec["title"]
                chunk.content = sec["content"]
                chunk.embedding = emb
                chunk.metadata_json = meta
            chunks_upserted += 1

    db.commit()
    return {"documents": docs_upserted, "chunks": chunks_upserted}


def search_policies(
    db: Session,
    query: str,
    category: str | None = None,
    as_of: datetime | None = None,
    top_k: int = 4,
) -> dict[str, Any]:
    """Hybrid dense+lexical retrieval filtered to active, effective-dated policy documents."""
    check_time = as_of or datetime.now(timezone.utc)
    stmt = (
        select(PolicyChunk, PolicyDocument)
        .join(PolicyDocument, PolicyChunk.document_id == PolicyDocument.id)
        .where(PolicyDocument.is_active.is_(True))
    )
    rows = db.execute(stmt).all()

    q_emb = embed_text(query)
    q_tokens = set(_TOKEN_RE.findall(query.lower()))
    cat_tokens = _CATEGORY_KEYWORDS.get(category or "", set())

    scored: list[tuple[float, PolicyChunk, PolicyDocument, str, bool]] = []
    injection_detected = False

    for chunk, doc in rows:
        eff_from = doc.effective_from
        eff_to = doc.effective_to
        if eff_from.tzinfo is None:
            eff_from = eff_from.replace(tzinfo=timezone.utc)
        if eff_to is not None and eff_to.tzinfo is None:
            eff_to = eff_to.replace(tzinfo=timezone.utc)
        if eff_from > check_time:
            continue
        if eff_to is not None and eff_to < check_time:
            continue

        cleaned_content, flagged = sanitize_untrusted_policy_text(chunk.content)
        if flagged:
            injection_detected = True

        c_tokens = set(_TOKEN_RE.findall(f"{chunk.title} {cleaned_content}".lower()))
        overlap = len(q_tokens & c_tokens) / max(len(q_tokens), 1)
        cat_overlap = len(cat_tokens & c_tokens) / max(len(cat_tokens), 1) if cat_tokens else 0.0
        dense = max(0.0, cosine_similarity(q_emb, chunk.embedding))
        cat_bonus = 0.28 if (category and doc.category == category) else 0.0
        # Always keep security policy reachable when relevant keywords appear
        sec_bonus = 0.15 if (doc.doc_key == "escalation_and_security_policy" and overlap > 0.1) else 0.0

        final_score = round(0.45 * dense + 0.35 * overlap + 0.20 * cat_overlap + cat_bonus + sec_bonus, 4)
        scored.append((final_score, chunk, doc, cleaned_content, flagged))

    scored.sort(key=lambda item: item[0], reverse=True)
    top = scored[:top_k]

    citations: list[PolicyCitation] = []
    doc_versions: dict[str, set[str]] = {}
    for score, chunk, doc, cleaned, _ in top:
        if score <= 0.05 and category is None:
            continue
        doc_versions.setdefault(doc.doc_key, set()).add(doc.version)
        citations.append(
            PolicyCitation(
                chunk_id=chunk.id,
                document_id=doc.id,
                doc_key=doc.doc_key,
                version=doc.version,
                section_ref=chunk.section_ref,
                title=chunk.title,
                score=score,
                excerpt=cleaned,
                effective_from=doc.effective_from.isoformat(),
            )
        )

    conflicting_versions = [k for k, vers in doc_versions.items() if len(vers) > 1]
    return {
        "citations": [c.model_dump() for c in citations],
        "conflict_detected": bool(conflicting_versions),
        "conflicting_doc_keys": conflicting_versions,
        "injection_sanitized": injection_detected,
        "policy_found": len(citations) > 0,
    }
