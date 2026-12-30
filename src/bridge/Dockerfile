FROM node:22-alpine AS builder
WORKDIR /app
RUN apk add --no-cache python3 make g++ git
COPY package.json ./
RUN npm install --omit=dev --no-audit --no-fund

FROM node:22-alpine AS runtime
WORKDIR /app
ENV NODE_ENV=production
COPY --from=builder /app/node_modules ./node_modules
COPY package.json ./
COPY src ./src
CMD ["node", "src/index.js"]
