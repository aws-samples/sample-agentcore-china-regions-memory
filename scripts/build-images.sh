#!/usr/bin/env bash
# Build and push the Memory service image and the sample agent image with CodeBuild in the China Region
# (no local Docker needed). Requires the <prefix>-build stack. Then deploy the other stacks with -c imageTag=<tag>.
#
# Usage: AWS_PROFILE=<cn-profile> AWS_REGION=cn-northwest-1 scripts/build-images.sh [tag]
#   Env: PREFIX (default agentcore-cn), ARCH (X86_64|ARM64, architecture of the Memory service image, default X86_64),
#        BASE_IMAGE_PYTHON (optional, a python base image copied into China-region ECR)
set -euo pipefail

TAG="${1:-$(git rev-parse --short HEAD)$(git diff --quiet || echo -dirty)}"
PREFIX="${PREFIX:-agentcore-cn}"
ARCH="${ARCH:-X86_64}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
out() { aws cloudformation describe-stacks --stack-name "${PREFIX}-build" \
          --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
BUCKET="$(out SourceBucket)"; X86="$(out X86Project)"; ARM="$(out ArmProject)"

echo "==> packaging source (git-tracked files, including uncommitted changes)"
ZIP="$(mktemp -d)/source.zip"
(cd "$ROOT" && git ls-files -z --cached --others --exclude-standard | xargs -0 zip -q "$ZIP")
aws s3 cp "$ZIP" "s3://${BUCKET}/source.zip" --only-show-errors

# repo|dockerfile|context, kept in sync with IMAGES in infra/lib/config.ts
PY="memory|components/memory/Dockerfile|components/memory"
AGENT="memory-cs-agent|examples/memory-cs-agent/Dockerfile|."

start() {  # project specs [base_image]
  local vars=("name=IMAGE_TAG,value=${TAG}" "name=IMAGE_SPECS,value=$2")
  [ -n "${3:-}" ] && vars+=("name=BASE_IMAGE,value=$3")
  aws codebuild start-build --project-name "$1" --query build.id --output text --environment-variables-override "${vars[@]}"
}
COMPONENT_PROJECT="$X86"; [ "$ARCH" = "ARM64" ] && COMPONENT_PROJECT="$ARM"

echo "==> building tag=${TAG}"
IDS=("$(start "$COMPONENT_PROJECT" "$PY" "${BASE_IMAGE_PYTHON:-}")"
     "$(start "$ARM" "$AGENT" "${BASE_IMAGE_PYTHON:-}")")   # AgentCore Runtime requires ARM64

for id in "${IDS[@]}"; do
  while :; do
    # A transient connection error must not end the wait while the build keeps running in CodeBuild.
    status="$(aws codebuild batch-get-builds --ids "$id" --query 'builds[0].buildStatus' --output text 2>/dev/null || echo IN_PROGRESS)"
    [ "$status" != "IN_PROGRESS" ] && break
    sleep 20
  done
  echo "$id: $status"
  if [ "$status" != "SUCCEEDED" ]; then
    group="$(aws codebuild batch-get-builds --ids "$id" --query 'builds[0].logs.groupName' --output text)"
    stream="$(aws codebuild batch-get-builds --ids "$id" --query 'builds[0].logs.streamName' --output text)"
    aws logs get-log-events --log-group-name "$group" --log-stream-name "$stream" --limit 40 \
      --query 'events[].message' --output text >&2
    exit 1
  fi
done
echo "done. deploy: cd infra && npx cdk deploy ${PREFIX}-foundation ${PREFIX}-memory -c imageTag=${TAG} ... (see docs/deploy-en.html)"
