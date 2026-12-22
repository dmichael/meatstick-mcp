FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md server.py meatstick_archive.py ./
RUN pip install --no-cache-dir . && install -d -m 700 -o 1000 -g 1000 /data
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 1000:1000
CMD ["meatstick-mcp"]
