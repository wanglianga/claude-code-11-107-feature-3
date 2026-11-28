# 构建阶段
FROM node:22-alpine AS build
WORKDIR /app
ENV npm_config_registry=https://registry.npmmirror.com
COPY package.json ./
RUN npm install --no-audit --no-fund
COPY . .
RUN npm run build

# 运行阶段：nginx 托管静态资源并反代 /api
FROM nginx:1.27-alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 80
CMD ["nginx", "-g", "daemon off;"]
