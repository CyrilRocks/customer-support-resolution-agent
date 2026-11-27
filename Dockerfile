FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml ./
COPY app ./app
COPY mock_services ./mock_services
COPY migrations ./migrations
COPY scripts ./scripts
COPY evals ./evals
COPY alembic.ini ./

RUN pip install --no-cache-dir -e ".[postgres,openai]"

EXPOSE 8000

CMD ["sh", "-c", "alembic upgrade head && python -m scripts.seed_data && python -m scripts.ingest_policies && uvicorn app.main:app --host 0.0.0.0 --port 8000"]
