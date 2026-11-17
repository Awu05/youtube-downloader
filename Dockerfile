FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY ytrec ./ytrec
# yt-dlp needs a JavaScript runtime (deno) + its EJS scripts to extract YouTube formats
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno
RUN pip install --no-cache-dir . && pip install --no-cache-dir -U "yt-dlp[default]"

ENV PYTHONUNBUFFERED=1
VOLUME ["/recordings", "/config"]
EXPOSE 8765

ENTRYPOINT ["ytrec", "--config", "/config/config.json", "-o", "/recordings"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8765"]
