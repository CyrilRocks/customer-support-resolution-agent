"""CLI helper to ingest/re-embed policy documents."""

from app.db.session import SessionLocal, init_db
from app.policies.rag import ingest_policy_catalog

if __name__ == "__main__":
    init_db()
    with SessionLocal() as session:
        counts = ingest_policy_catalog(session)
        print("Ingested policies:", counts)
