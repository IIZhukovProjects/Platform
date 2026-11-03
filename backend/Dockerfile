FROM python:3.12-slim AS api
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY agent /app/agent
COPY backend /app/backend
RUN pip install --no-cache-dir ./agent ./backend
EXPOSE 8000
CMD ["uvicorn", "platform_backend.app:app", "--host", "0.0.0.0", "--port", "8000"]

FROM api AS vps_worker
COPY backend/workers/vps /app/backend/workers/vps
RUN pip install --no-cache-dir ./backend/workers/vps
CMD ["python", "-m", "platform_vps_worker"]
