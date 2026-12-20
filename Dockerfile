# ReadyGate container image.
#
#   docker build -t readygate .
#   docker run -d --name readygate --network host --restart always \
#       -v readygate-state:/var/lib/readygate readygate
#   docker exec readygate readygate online
#
# See "Running in a container" in README.md.

ARG PYTHON_IMAGE=python:3.12-slim

# Build the single-file executable (the same zipapp as "make build").
FROM ${PYTHON_IMAGE} AS build
ARG VERSION=dev
WORKDIR /build
COPY src/readygate app/readygate
RUN sed -i "s/^__version__ = .*/__version__ = \"${VERSION}\"/" app/readygate/__init__.py \
 && printf 'import sys\nfrom readygate.cli import main\nsys.exit(main())\n' > app/__main__.py \
 && python3 -m zipapp app -p '/usr/local/bin/python3 -I' -o readygate \
 && chmod 0755 readygate

FROM ${PYTHON_IMAGE}
ENV LANG=C LC_ALL=C PYTHONDONTWRITEBYTECODE=1
RUN useradd --system --home-dir /var/lib/readygate --shell /usr/sbin/nologin readygate \
 && install -d -o readygate -g readygate -m 0750 /var/lib/readygate /run/readygate
COPY --from=build /build/readygate /usr/local/bin/readygate
COPY packaging/readygate.conf /etc/readygate/readygate.conf
USER readygate
# The state file lives here. Keep it on a volume so that the last
# ONLINE/OFFLINE change survives container re-creation and host reboots.
VOLUME ["/var/lib/readygate"]
EXPOSE 10080
# Healthy while the daemon answers admin commands, whether ONLINE or OFFLINE
# (status exits 1 only when the daemon is unreachable).
HEALTHCHECK --interval=30s --timeout=10s CMD readygate status >/dev/null; [ $? -ne 1 ]
CMD ["readygate", "serve"]
