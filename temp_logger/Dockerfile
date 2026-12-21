FROM ghcr.io/home-assistant/base:latest
RUN apk add --no-cache python3
COPY app /app
# Run the app directly (not through the base image's init system) so it
# receives the Home Assistant API token in its environment.
ENTRYPOINT ["python3", "-u", "/app/server.py"]
CMD []
