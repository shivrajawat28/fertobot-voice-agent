FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# ffmpeg enables browser WebM/MP4 -> 16kHz WAV conversion for Sarvam STT
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies, stripping local-only USB serial package (pyserial)
COPY requirements.txt .
RUN grep -ivE '^pyserial([=<>!~]|$)' requirements.txt > /tmp/requirements.docker.txt \
    && pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r /tmp/requirements.docker.txt \
    && rm -f /tmp/requirements.docker.txt

# Copy backend application and startup seed helper
COPY app ./app
COPY scripts ./scripts

EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
