FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    LEDGER_DB=/data/ledger.db \
    LEDGER_SINK=/data/outbox_sink.jsonl
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements.txt \
    && install -d -o 10001 -g 10001 /data
COPY orchestrator.py decline_normalizer.py ops.py mcp_server.py ledger.py worker.py ./
COPY routing_tables.json routing_meta.json demo_transactions.json backtest_summary.json ./
COPY api/index.py ./api/index.py
USER 10001:10001
CMD ["uvicorn", "api.index:app", "--host", "0.0.0.0", "--port", "8000"]
