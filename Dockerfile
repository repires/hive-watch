FROM docker:27-cli AS docker-cli

FROM python:3.12-slim

COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker

WORKDIR /app
COPY app/ /app/app/
COPY static/ /app/static/

ENV PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8785

EXPOSE 8785

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8785/api/health', timeout=3)" || exit 1

CMD ["python3", "-m", "app.server"]
