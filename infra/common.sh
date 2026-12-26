# Settings shared by deploy.sh and teardown.sh. Not meant to be run.
#
# Both need the AWS CLI with a signed-in profile, Terraform, and these variables:
#   AWS_PROFILE               profile of the AWS CLI
#   LIVE_RANKING_DEPLOY       private folder outside of the repository. It holds settings.tfvars, and Terraform
#                             keeps its state file there.
#   TF_VAR_jetstream_api_key  key for the Jetstream archive
# shellcheck shell=bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

for name in AWS_PROFILE LIVE_RANKING_DEPLOY TF_VAR_jetstream_api_key; do
  [[ -n "${!name:-}" ]] || { echo "Set $name first. See docs/deploy.md." >&2; exit 1; }
done
settings="$LIVE_RANKING_DEPLOY/settings.tfvars"
[[ -f "$settings" ]] || { echo "$settings is missing. See docs/deploy.md." >&2; exit 1; }

region=$(sed -n 's/^region *= *"\(.*\)"/\1/p' "$settings")
export AWS_REGION="${region:-us-east-2}"
aws sts get-caller-identity --query Account --output text > /dev/null || { echo "Sign in to AWS first." >&2; exit 1; }

tf() { terraform -chdir=infra "$@"; }
tf init -input=false -backend-config="path=$LIVE_RANKING_DEPLOY/terraform.tfstate" > /dev/null
