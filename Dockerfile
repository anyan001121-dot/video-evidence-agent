FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.lock pyproject.toml README.md ./
RUN pip install -r requirements.lock
COPY . .
RUN pip install --no-deps . && useradd --uid 10001 --create-home app \
    && mkdir -p /app/data && chown -R app:app /app/data
USER app
EXPOSE 8000
CMD ["uvicorn", "video_evidence.api:app", "--host", "0.0.0.0", "--port", "8000"]
