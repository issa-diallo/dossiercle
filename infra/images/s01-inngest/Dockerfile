ARG PARENT_IMAGE
FROM ${PARENT_IMAGE}
RUN --network=none --mount=type=bind,source=packages,target=/tmp/s01-packages,readonly \
    --mount=type=tmpfs,target=/var/log \
    apk --no-network --repositories-file /dev/null verify /tmp/s01-packages/*.apk && \
    apk --no-network --repositories-file /dev/null add --no-cache --no-scripts /tmp/s01-packages/*.apk
COPY --chmod=0755 inngest /bin/inngest
COPY LICENSE.md /usr/share/licenses/inngest/LICENSE.md
CMD ["inngest"]
