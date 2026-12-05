FROM alpine:3.20

RUN apk add --no-cache privoxy curl python3

COPY gen-config.sh entrypoint.sh healthcheck.sh status.py /usr/local/bin/
RUN chmod 755 /usr/local/bin/gen-config.sh /usr/local/bin/entrypoint.sh /usr/local/bin/healthcheck.sh /usr/local/bin/status.py

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD /usr/local/bin/healthcheck.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
