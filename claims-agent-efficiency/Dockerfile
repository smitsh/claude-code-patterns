FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml ./
COPY gateway gateway
COPY replay replay
COPY eval eval
COPY data data
COPY sim sim
COPY configs configs
RUN pip install --no-cache-dir -e . && useradd --create-home app && mkdir -p /blobs && chown app /blobs
USER app
EXPOSE 8000
CMD ["uvicorn", "--factory", "gateway.app:from_env", "--host", "0.0.0.0", "--port", "8000"]
