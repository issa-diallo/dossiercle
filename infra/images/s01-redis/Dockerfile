ARG PARENT_IMAGE
FROM ${PARENT_IMAGE}
RUN --network=none --mount=type=bind,source=packages,target=/tmp/s01-packages,readonly \
    --mount=type=tmpfs,target=/var/log \
    apk --no-network --repositories-file /dev/null verify \
      /tmp/s01-packages/libcrypto3.apk /tmp/s01-packages/libssl3.apk && \
    apk --no-network --repositories-file /dev/null add --no-cache --no-scripts \
      /tmp/s01-packages/libcrypto3.apk /tmp/s01-packages/libssl3.apk
