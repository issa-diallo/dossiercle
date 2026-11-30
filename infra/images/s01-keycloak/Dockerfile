ARG RUNTIME_IMAGE
FROM ${RUNTIME_IMAGE}

RUN --network=none --mount=type=bind,source=apk,target=/tmp/s01-apk,readonly \
    --mount=type=tmpfs,target=/var/log \
    apk --no-network --repositories-file /dev/null verify /tmp/s01-apk/*.apk && \
    apk --no-network --repositories-file /dev/null add --no-cache --no-scripts /tmp/s01-apk/*.apk

COPY --chown=0:0 jre/ /opt/java/
COPY --chown=1000:0 distribution/ /opt/keycloak/
# Archive extraction leaves JRE directory modes subject to the runner's umask.
RUN --network=none find /opt/java -type d -exec chmod 0750 {} + && \
    mkdir -p /opt/keycloak/data/import && \
    chown 1000:0 /opt/keycloak/data /opt/keycloak/data/import && \
    chmod -R g=u /opt/keycloak

ENV JAVA_HOME=/opt/java \
    PATH=/opt/java/bin:$PATH \
    KC_RUN_IN_CONTAINER=true \
    LANG=C.UTF-8
EXPOSE 8080 8443 9000
USER 1000:0
ENTRYPOINT ["/opt/keycloak/bin/kc.sh"]
