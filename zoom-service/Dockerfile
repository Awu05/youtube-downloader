FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates chromium ffmpeg fonts-liberation \
       mesa-va-drivers openbox pulseaudio pulseaudio-utils xdotool xvfb \
    && if [ "$(dpkg --print-architecture)" = amd64 ]; then \
       apt-get install -y --no-install-recommends intel-media-va-driver i965-va-driver; fi \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir 'Flask>=3.0,<4' 'waitress>=3.0,<4' \
    && useradd --create-home --uid 10001 recorder \
    && install -d -o recorder -g recorder /data /recordings

WORKDIR /app
COPY ytrec/__init__.py ytrec/auth.py ytrec/zoom_capture.py ytrec/zoom_service.py ./ytrec/
COPY ytrec/zoom_browser.py ytrec/zoom_schedule.py ./ytrec/
COPY ytrec/templates/login.html ytrec/templates/zoom_service.html ytrec/templates/zoom_panel.html ./ytrec/templates/

ENV PYTHONUNBUFFERED=1
USER recorder
EXPOSE 8766
CMD ["python", "-m", "ytrec.zoom_service"]
