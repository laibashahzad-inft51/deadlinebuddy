# ---------- Stage 1: builder (installs dependencies) ----------
FROM python:3.12-slim AS builder
WORKDIR /build
COPY requirements.txt .
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

# ---------- Stage 2: runtime (small final image) ----------
FROM python:3.12-slim
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    DB_PATH=/data/tasks.db
RUN useradd -m appuser && mkdir /data && chown appuser:appuser /data
WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY bot.py .
USER appuser
VOLUME /data
CMD ["python", "bot.py"]
