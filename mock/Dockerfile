FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY agent /app/agent
COPY backend /app/backend
RUN pip install --no-cache-dir ./agent ./backend ./backend/workers/vps
COPY mock /app/mock
CMD ["uvicorn", "mock.app:app", "--host", "0.0.0.0", "--port", "8000"]
