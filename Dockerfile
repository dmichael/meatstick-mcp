FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md server.py ./
RUN pip install --no-cache-dir .
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 1000:1000
CMD ["meatstick-mcp"]
