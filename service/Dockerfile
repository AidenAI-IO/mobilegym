ARG NODE_IMAGE=node:22-bookworm-slim
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
FROM ${NODE_IMAGE} AS web
WORKDIR /opt/mobilegym
ENV PUPPETEER_SKIP_DOWNLOAD=true
COPY package.json package-lock.json ./
RUN npm ci --include=optional --no-audit --no-fund
COPY index.* app.css tsconfig*.json vite.config.ts ./
COPY apps/ apps/
COPY system/ system/
COPY os/ os/
COPY assets/ assets/
COPY public/ public/
# Use the same asset mirror as the demo, or provide a private mirror at build time.
ARG VITE_CDN_BASE=https://cdn.mobilegym.dev
RUN npm run build
RUN mkdir -p node_modules/.vite-temp && chown node:node node_modules/.vite-temp
USER node
CMD ["node", "node_modules/vite/bin/vite.js", "preview", "--host", "127.0.0.1", "--port", "4173", "--strictPort"]

FROM ${PYTHON_IMAGE} AS api
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
WORKDIR /opt/mobilegym
COPY bench_env/requirements.txt bench_env/
COPY service/requirements.txt service/
RUN python -m pip install --no-cache-dir 'playwright==1.66.0' -r service/requirements.txt
ARG DEBIAN_MIRROR
RUN echo 'Acquire::Retries "5";' > /etc/apt/apt.conf.d/80-retries \
    && if [ -n "$DEBIAN_MIRROR" ]; then \
        sed -i "s#http://deb.debian.org#https://$DEBIAN_MIRROR#g" /etc/apt/sources.list.d/debian.sources; \
    fi && apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && python -m playwright install-deps chromium \
    && rm -rf /var/lib/apt/lists/*
RUN python -m playwright install --only-shell chromium && useradd --create-home pwuser
COPY bench_env/ bench_env/
COPY apps/ apps/
COPY system/ system/
COPY os/ os/
COPY service/*.py service/
# Last, so a new commit reuses every earlier layer.
ARG MOBILEGYM_COMMIT=unknown
ENV MOBILEGYM_COMMIT=${MOBILEGYM_COMMIT}
USER pwuser
CMD ["python", "-m", "uvicorn", "service.api:from_env", "--factory", "--host", "0.0.0.0", "--port", "9090", "--workers", "1"]
