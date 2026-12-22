# Cloud Run demo image. The Reader Lambda keeps collect/reader/Dockerfile.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app:/app/shared/python \
    PORT=8080

WORKDIR /app

COPY cloudrun/requirements.txt /app/cloudrun/requirements.txt
RUN pip install --no-cache-dir -r /app/cloudrun/requirements.txt

COPY shared/python /app/shared/python
COPY detect /app/detect
COPY alert-show /app/alert-show
COPY cloudrun /app/cloudrun

RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8080

CMD ["sh", "-c", "exec uvicorn cloudrun.app:app --host 0.0.0.0 --port ${PORT:-8080}"]
