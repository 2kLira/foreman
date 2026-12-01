FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[server,durable,anthropic]"

# offline scenarios work without a key; set ANTHROPIC_API_KEY for live runs
EXPOSE 8000
USER nobody
CMD ["foreman", "serve", "--host", "0.0.0.0", "--port", "8000"]
