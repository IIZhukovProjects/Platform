# Frontend

Пустой React + TypeScript + Vite каркас. `App` возвращает `null`; страниц,
маршрутизации, авторизации и запросов к API пока нет.

- `npm ci` — установить зафиксированные зависимости (Node22.12+).
- `npm run dev` — Vite, `/api` проксируется к127.0.0.1:8000.
- `npm run build` — TypeScript check и production bundle в `dist/`.
- Из корня: `docker compose -f compose.mock.yaml up --build` — mock API и nginx SPA.

Multi-stage Dockerfile собирает статику в Node24 и раздаёт её nginx.
`PLATFORM_API_UPSTREAM` задаёт внутренний upstream: `mesh:8000` в основной
платформе, `api:8000` в mock Compose. Nginx использует Docker DNS, поддерживает
WS/SSE, SPA fallback и сохраняет API status/body. Секреты не передаются в bundle.
