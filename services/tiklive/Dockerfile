# ==============================================================================
# TokTracker - tiklive Webcast Bridge (Node.js 22+)
# ==============================================================================
FROM node:22-alpine AS builder

WORKDIR /app
COPY package.json package-lock.json* ./
RUN npm ci --no-audit --no-fund
COPY tsconfig.json ./
COPY src ./src
RUN npm run build

FROM node:22-alpine

RUN apk add --no-cache curl

WORKDIR /app
COPY package.json package-lock.json* ./
RUN npm ci --omit=dev --no-audit --no-fund
COPY --from=builder /app/dist ./dist

USER node

ENV TIKLIVE_HOST=0.0.0.0 \
    TIKLIVE_PORT=8090

EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://127.0.0.1:8090/health || exit 1

CMD ["node", "dist/server.js"]
