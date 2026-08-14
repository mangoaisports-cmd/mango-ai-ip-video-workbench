FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MANGO_DATA_ROOT=/data \
    MANGO_CONFIG_ROOT=/data/config \
    MANGO_ENABLE_PUBLISH=false

WORKDIR /workspace

COPY requirements.lock ./
RUN python -m pip install --no-cache-dir --upgrade pip \
    && python -m pip install --no-cache-dir -r requirements.lock

COPY . ./
RUN mkdir -p /data/config

EXPOSE 8765
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8765"]
