# PocketBase has no official image, so build one around the pinned release binary.
# Releases moved off GitHub in Oct 2026: https://ganigeorgiev.com/pocketbase/pocketbase
# To upgrade, change PB_VERSION and PB_SHA256 (from the release's checksums.txt) together.
FROM alpine:3.22
ARG PB_VERSION=0.43.1
ARG PB_SHA256=1e36956cd0bffa047fc62974cb42d190964eb33658952c9dbf9bd3aa3d5b3d2f
RUN apk add --no-cache ca-certificates unzip \
 && wget -q -O /tmp/pb.zip "https://ganigeorgiev.com/meta/pocketbase/pocketbase/download/v${PB_VERSION}/pocketbase_${PB_VERSION}_linux_amd64.zip" \
 && echo "${PB_SHA256}  /tmp/pb.zip" | sha256sum -c - \
 && unzip -q /tmp/pb.zip pocketbase -d /usr/local/bin \
 && rm /tmp/pb.zip
COPY pb_migrations /pb/pb_migrations
COPY pb_hooks /pb/pb_hooks
COPY start.sh /pb/start.sh
EXPOSE 8090
CMD ["sh", "/pb/start.sh"]
