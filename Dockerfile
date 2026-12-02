ARG NODE_IMAGE=node:22-alpine
ARG PYTHON_IMAGE=python:3.12-slim

FROM ${NODE_IMAGE} AS frontend-build

WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM ${PYTHON_IMAGE} AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN sed -i 's|http://deb.debian.org|http://mirrors.tencentyun.com|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 openpaper

WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --upgrade pip -i http://mirrors.tencentyun.com/pypi/simple --trusted-host mirrors.tencentyun.com \
    && python -m pip install -r requirements.txt -i http://mirrors.tencentyun.com/pypi/simple --trusted-host mirrors.tencentyun.com

COPY openpaper/ ./openpaper/
COPY config/ ./config/
COPY scripts/container-init.sh ./scripts/container-init.sh
COPY --from=frontend-build /build/frontend/dist ./frontend/dist/

RUN mkdir -p /app/data/papers /app/data/backups \
    && chown -R openpaper:openpaper /app

USER openpaper

EXPOSE 8000

CMD ["python", "-m", "openpaper", "serve", "--host", "0.0.0.0"]
