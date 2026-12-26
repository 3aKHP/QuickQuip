ARG ALPINE_IMAGE=alpine:3.21
FROM ${ALPINE_IMAGE}

RUN apk add --no-cache squid \
    && mkdir -p /var/log/squid /var/cache/squid /run/squid \
    && chown -R squid:squid /var/log/squid /var/cache/squid /run/squid

COPY squid.conf.template /etc/squid/squid.conf.template
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0644 /etc/squid/squid.conf.template \
    && chmod 0755 /usr/local/bin/entrypoint.sh

USER squid

EXPOSE 3128

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD ["sh", "-c", "nc -z 127.0.0.1 3128"]

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
