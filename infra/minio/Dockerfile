# Official MinIO source; the immutable revision is verified against minio/minio.
# This avoids depending on release images whose registry access has changed.
FROM golang:1.25-bookworm AS builder
WORKDIR /src
ARG MINIO_REVISION=07c3a429bfed433e49018cb0f78a52145d4bedeb
RUN curl --fail --location --retry 3 \
    "https://codeload.github.com/minio/minio/tar.gz/${MINIO_REVISION}" \
    --output /tmp/minio.tar.gz \
    && tar -xzf /tmp/minio.tar.gz --strip-components=1 -C /src
RUN GOMAXPROCS=2 CGO_ENABLED=0 go build -p 2 -mod=readonly -trimpath \
    -ldflags="-s -w" -o /tmp/minio .

FROM debian:bookworm-slim
COPY --from=builder /tmp/minio /usr/local/bin/minio
COPY --from=builder /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
RUN useradd --uid 10001 --create-home minio && mkdir /data && chown minio:minio /data
USER minio
ENTRYPOINT ["/usr/local/bin/minio"]
