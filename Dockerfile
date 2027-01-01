FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir .

# don't run a network-facing service as root
RUN useradd --system --no-create-home gateway
USER gateway

EXPOSE 8000

# slim images have no curl, so use Python for the health check
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=2)"]

# --no-access-log: the app already writes one structured log line per request
# --timeout-graceful-shutdown: /metrics/stream connections never end on their own,
#   so without a limit a shutdown would wait for them until Docker kills the process
CMD ["uvicorn", "rate_limiter.gateway:app", "--host", "0.0.0.0", "--port", "8000", \
     "--no-access-log", "--timeout-graceful-shutdown", "5"]
