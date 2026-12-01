#!/usr/bin/env bash
# Creates the self-signed certificate for the HTTPS endpoint of the local S3
# (service s3-tls in docker-compose.yml), and a CA bundle that trusts it.
#
# netcdf-c only talks https to S3, and it verifies the certificate. Readers such as
# adaguc-server therefore need certs/ca-bundle.crt in place of their system CA bundle.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
mkdir -p certs

# Names under which the endpoint is reached: from this machine, and as a container
# on another docker network (see docker-compose.adaguc.yml).
NAMES="DNS:localhost,DNS:nctozar-s3,IP:127.0.0.1"
SYSTEM_BUNDLE="${SYSTEM_CA_BUNDLE:-/etc/ssl/certs/ca-certificates.crt}"

if [[ -f certs/s3.crt && -f certs/s3.key ]]; then
  echo "certs/s3.crt already exists, keeping it"
else
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
    -keyout certs/s3.key -out certs/s3.crt \
    -subj "/CN=nctozar local S3" -addext "subjectAltName=${NAMES}" 2>/dev/null
  chmod 600 certs/s3.key
  echo "created certs/s3.crt for ${NAMES}"
fi

cat "${SYSTEM_BUNDLE}" certs/s3.crt > certs/ca-bundle.crt
echo "wrote certs/ca-bundle.crt (system CAs + the local certificate)"
