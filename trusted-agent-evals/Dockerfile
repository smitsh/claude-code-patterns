FROM python:3.12-slim
WORKDIR /app
COPY . .
RUN pip install --no-cache-dir -e ".[s3]" && useradd --create-home app && mkdir /data && chown app /data
USER app
ENTRYPOINT ["agenteval"]
