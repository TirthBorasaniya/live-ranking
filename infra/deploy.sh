#!/bin/bash
# Builds the image of the current commit, uploads it, and brings AWS in line with the Terraform files.
# Running it again changes nothing. To go back to an earlier version, check out its commit and run this.
# shellcheck source=common.sh source-path=SCRIPTDIR
source "$(dirname "$0")/common.sh"

if [[ -n "$(git status --porcelain)" ]]; then
  echo "Commit your changes first. The image is named after the commit that it was built from." >&2
  exit 1
fi
tag=$(git rev-parse HEAD | cut -c1-12)
values=(-var-file="$settings" -var="image_tag=$tag")

# The functions need an image to start from, so its repository comes first.
tf apply -input=false -auto-approve -target=aws_ecr_repository.app "${values[@]}"
repository=$(tf output -raw image_repository)

if aws ecr describe-images --repository-name "${repository#*/}" --image-ids "imageTag=$tag" > /dev/null 2>&1; then
  echo "The image of commit $tag is already uploaded."
else
  aws ecr get-login-password | docker login --username AWS --password-stdin "${repository%%/*}"
  # Lambda accepts only plain images, without the extra documents that Docker attaches by default.
  docker build --platform linux/arm64 --provenance=false --sbom=false --tag "$repository:$tag" .
  docker push "$repository:$tag"
fi

tf apply "${values[@]}"
