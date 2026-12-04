FROM registry.acme.internal/node:24-alpine AS build
WORKDIR /app
COPY . .
RUN npm ci && npm run build:all

FROM registry.acme.internal/nginx:1.27
ARG BASE_ROUTE=/replay-console
ENV BASE_ROUTE=${BASE_ROUTE}
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 8080
CMD ["nginx", "-g", "daemon off;"]
