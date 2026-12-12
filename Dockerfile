# Production Dockerfile for VeriFace AI on Render.com
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PORT=8000
ENV USE_SQLITE=True
ENV FACE_MODEL_NAME=buffalo_l
ENV FACE_DET_SIZE=640
ENV FACE_DETECTION_THRESHOLD=0.50
ENV FACE_MIN_SIZE=40
ENV FACE_MIN_BLUR_VARIANCE=25.0
ENV FACE_MATCH_THRESHOLD=0.42
ENV FACE_MATCH_MARGIN=0.08

WORKDIR /app

# Install minimal system dependencies required for OpenCV and InsightFace Cython build if needed
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir --upgrade pip wheel setuptools

# Copy and install application requirements (includes insightface + onnxruntime)
COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Verify InsightFace & ONNX Runtime import cleanly
RUN python -c "import insightface, onnxruntime; print('InsightFace Engine Ready! Providers:', onnxruntime.get_available_providers())"

# Copy application source code
COPY backend/ .
COPY frontend/ ./frontend/

# Run collectstatic for static assets
RUN python manage.py collectstatic --noinput || true

# Render dynamically assigns the PORT environment variable
EXPOSE 8000

# Run migrations, seed cloud database with faculty and student accounts, and launch Daphne ASGI server
CMD ["sh", "-c", "python manage.py migrate --noinput && python seed_cloud_db.py && daphne -b 0.0.0.0 -p ${PORT:-8000} smart_attendance.asgi:application"]
