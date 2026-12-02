FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WALLET_DB_PATH=/data/wallet.db \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY wallet ./wallet
COPY main.py ./

RUN mkdir -p /data \
    && useradd --create-home --uid 10001 wallet \
    && chown -R wallet:wallet /data /app
USER wallet

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"

# Single worker on purpose: writes are serialised in-process so that bumps,
# confirmations and withdrawals apply strictly in arrival order.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
