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
# 容器内监听 0.0.0.0 以便 Compose 转发；宿主机端口必须绑 127.0.0.1（见 docker-compose.yml）。
# 本镜像没有鉴权，不要把 8765 发布到公网或局域网 0.0.0.0。
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8765"]
