FROM node:22-slim AS viewer-assets
WORKDIR /assets
COPY apps/mcp-server/viewer-assets/package*.json ./
RUN npm ci --ignore-scripts --omit=dev

FROM python:3.13-slim

WORKDIR /app

COPY apps/mcp-server/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY apps/mcp-server/src /app/src
COPY --from=viewer-assets /assets/node_modules/cesium/Build/Cesium /app/viewer-assets/node_modules/cesium/Build/Cesium
COPY --from=viewer-assets /assets/node_modules/cesium/LICENSE.md /app/viewer-assets/CESIUM-LICENSE.md
COPY apps/mcp-server/data /app/data

ARG GIT_SHA=dev
ENV TATC_AI_SERVER_VERSION=${GIT_SHA}

EXPOSE 8000

CMD ["python", "-m", "src.server"]
