FROM python:3.12-slim

RUN groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --no-create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /data \
    && chown 1000:1000 /data \
    && chmod 700 /data

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .

USER 1000:1000
EXPOSE 5000
# workers=1 keeps the in-memory login-rate-limit state consistent across requests;
# login traffic is trivial so a single worker is not a throughput concern.
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "4", "--worker-class", "gthread", "app:app"]
