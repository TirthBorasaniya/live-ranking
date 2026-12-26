#!/bin/bash
# Deletes everything that Terraform created on AWS, including all stored data. This cannot be undone.
# Withdraw or move the feed first, so that its readers never see a broken one. See docs/deploy.md.
# shellcheck source=common.sh source-path=SCRIPTDIR
source "$(dirname "$0")/common.sh"

values=(-var-file="$settings" -var="image_tag=000000000000" -var="allow_teardown=true")

read -r -p "This deletes the stored data and the reading history for good. Type \"delete everything\" to go on: " answer
[[ "$answer" == "delete everything" ]] || { echo "Nothing was changed."; exit 1; }

tf apply -input=false -auto-approve -target=aws_s3_bucket.store -target=aws_ecr_repository.app "${values[@]}"
tf destroy "${values[@]}"

echo "Left on AWS with the tag of this project (AWS may list deleted resources for a few hours):"
aws resourcegroupstaggingapi get-resources --tag-filters "Key=project,Values=live-ranking" \
  --query "ResourceTagMappingList[].ResourceARN" --output text
