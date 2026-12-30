#!/usr/bin/env bash
# Puts Ghost Bus on AWS, or updates it. Needs tofu, docker, and the aws command signed in to your account.
#   EMAIL=you@example.com deploy/aws/deploy.sh             # the recorder and the site
#   EMAIL=you@example.com deploy/aws/deploy.sh recorder    # the recorder; a site that is already there stays as it is
# The last step shows what will change and waits for a yes. To take everything down: tofu -chdir=deploy/aws destroy
set -euo pipefail
cd "$(dirname "$0")/../.."
A=deploy/aws
export TF_VAR_email="${EMAIL:?who should hear when something breaks?}" TF_VAR_region="${AWS_REGION:-us-west-2}"
tofu -chdir=$A init -input=false
if [ "${1:-all}" = all ]; then
  tofu -chdir=$A apply -target=aws_ecr_repository.site  # first a place for the image
  repo=$(tofu -chdir=$A output -raw image_repository)
  image="$repo:$(git rev-parse --short HEAD)-$(date +%s)"
  docker build --platform linux/arm64 -f deploy/Dockerfile -t ghost-bus .
  docker build --platform linux/arm64 -f $A/Dockerfile -t "$image" .
  aws ecr get-login-password --region "$TF_VAR_region" | docker login --username AWS --password-stdin "${repo%%/*}"
  docker push -q "$image"
else
  image=$(tofu -chdir=$A output -raw site_image 2> /dev/null || true)
fi
export TF_VAR_site_image="$image"
tofu -chdir=$A apply
tofu -chdir=$A output
