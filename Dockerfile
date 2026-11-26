FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV MUSICBOX_DB=/data/musicbox.db \
    PORT=8000 \
    SEED_DEMO=1 \
    PYTHONUNBUFFERED=1

RUN mkdir -p /data
EXPOSE 8000

# 单实例：一个进程内跑 Flask 与后台求解线程，任务状态持久化在 SQLite
CMD ["python", "app.py"]
