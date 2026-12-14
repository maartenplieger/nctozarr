#!/usr/bin/env bash
# Starts the open bucket of docker-compose.open-bucket.yml: /data/adaguc-data/adaguc-zarr as the
# anonymously readable bucket "adaguc-zarr" on http://localhost:7080.
#
# The first time, the gateway is started without --readonly just long enough to give the bucket a
# policy that allows anonymous reads and listing. The policy is stored in ./open-bucket-meta, not in
# the data, which is mounted read-only throughout. After that the gateway runs read-only.
set -euo pipefail
cd "$(dirname "$0")/.."

COMPOSE=(docker compose -f docker-compose.open-bucket.yml)
ENDPOINT=http://localhost:7080
BUCKET=adaguc-zarr
export AWS_ACCESS_KEY_ID=nctozar AWS_SECRET_ACCESS_KEY=nctozar-secret AWS_DEFAULT_REGION=us-east-1

mkdir -p open-bucket-meta

wait_until_up() {
  for _ in $(seq 1 50); do
    curl -sf "$ENDPOINT/health" > /dev/null && return 0
    sleep 0.2
  done
  echo "the gateway did not come up on $ENDPOINT" >&2
  "${COMPOSE[@]}" logs --tail 20 >&2
  return 1
}

is_public() {
  # An unsigned listing succeeds only when the policy allows it.
  curl -sf -o /dev/null "$ENDPOINT/$BUCKET/?list-type=2&max-keys=1"
}

"${COMPOSE[@]}" up -d
wait_until_up
if ! is_public; then
  echo "making bucket $BUCKET public (read and list only)"
  OPEN_BUCKET_READ_ONLY=false "${COMPOSE[@]}" up -d --force-recreate
  wait_until_up
  aws --endpoint-url "$ENDPOINT" s3api put-bucket-policy --bucket "$BUCKET" --policy "$(cat <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Principal": "*", "Action": ["s3:GetObject"], "Resource": "arn:aws:s3:::$BUCKET/*"},
    {"Effect": "Allow", "Principal": "*", "Action": ["s3:ListBucket"], "Resource": "arn:aws:s3:::$BUCKET"}
  ]
}
EOF
)"
  "${COMPOSE[@]}" up -d --force-recreate
  wait_until_up
fi
is_public && echo "bucket $BUCKET is open on $ENDPOINT/$BUCKET/"
