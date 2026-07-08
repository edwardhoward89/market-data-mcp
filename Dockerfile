FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Hosts (Render/Railway/Fly) may override PORT via env.
ENV PORT=8000
EXPOSE 8000

CMD ["python", "server.py"]
