# Build context is the repo root so that common/ can be copied in.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY services/transcription_worker/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY common/ ./common/
COPY services/transcription_worker/ ./transcription_worker/

RUN useradd --create-home --uid 1000 appuser
USER appuser

CMD ["python", "-m", "transcription_worker.main"]
