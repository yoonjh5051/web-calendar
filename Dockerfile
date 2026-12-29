FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    APP_TZ=Asia/Seoul \
    TZ=Asia/Seoul

WORKDIR /app
COPY app/requirements.txt .
# pip 은 설치할 때만 쓴다 — 도는 이미지에는 남기지 않는다.
RUN pip install --no-cache-dir -r requirements.txt && pip uninstall -y pip

COPY app/ .
COPY seed/ ./seed/
RUN useradd -r -u 1000 cal && mkdir -p /data && chown cal /data
USER cal

VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/me')" || exit 1

# X-Forwarded-* is handled in the app (TRUSTED_PROXIES), never trusted from just anyone
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
