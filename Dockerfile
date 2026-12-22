FROM python:3.11-slim

# Install ffmpeg for pydub audio processing
RUN apt-get update && apt-get install -y ffmpeg

# uv handles dependency installation from the lockfile
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

WORKDIR /app

# Install dependencies first for better build caching
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

ENV PATH="/app/.venv/bin:$PATH"

# Persistent data directory (mount a volume here in production)
ENV DATA_DIR=/app/data
VOLUME ["/app/data"]

# Copy all your files
COPY . .

# Expose port 8000 for Koyeb/Render
EXPOSE 8000

# Run the server on port 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
