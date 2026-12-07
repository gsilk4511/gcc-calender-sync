FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --uid 10001 --create-home appuser && mkdir /data && chown appuser:appuser /data && chmod 700 /data
COPY app.py .
COPY calendar_sync ./calendar_sync
USER appuser
EXPOSE 8765
CMD ["gunicorn", "--workers", "1", "--threads", "4", "--bind", "0.0.0.0:8765", "--timeout", "75", "app:app"]
