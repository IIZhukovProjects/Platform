"""Repository-specific workflow; no checkout/execution of untrusted repository code."""

import json


def workflow_yaml(source, public_url):
    # JSON scalars are valid YAML and prevent config values becoming YAML syntax.
    path = json.dumps(source.path + "/**")
    url = json.dumps(
        public_url.rstrip("/")
        + "/api/v1/documentation/sources/"
        + source.id
        + "/ci-builds"
    )
    audience = json.dumps(public_url.rstrip("/") + "/api/v1/documentation")
    text = """name: Platform documentation
on:
  push:
    branches: [main]
    paths: [DOC_PATH, '.github/workflows/platform-docs.yml']
  workflow_dispatch:
permissions:
  id-token: write
concurrency:
  group: platform-documentation-SOURCE_ID
  cancel-in-progress: false
jobs:
  publish:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - name: Request platform build
        env:
          PLATFORM_URL: TARGET_URL
          PLATFORM_AUDIENCE: AUDIENCE_VALUE
        shell: bash
        run: |
          set -euo pipefail
          get_token() {
          curl --fail --silent --show-error --get \\
            -H "Authorization: bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" \\
            --data-urlencode "audience=$PLATFORM_AUDIENCE" \\
            "$ACTIONS_ID_TOKEN_REQUEST_URL" | jq -er .value
          }
          token=$(get_token)
          echo "::add-mask::$token"
          result=$(curl --fail-with-body --silent --show-error --retry 2 \\
            -X POST -H "Authorization: Bearer $token" "$PLATFORM_URL")
          build_id=$(jq -er .id <<< "$result")
          for i in $(seq 1 100); do
            token=$(get_token)
            echo "::add-mask::$token"
            result=$(curl --fail --silent --show-error -H "Authorization: Bearer $token" "$PLATFORM_URL/$build_id")
            status=$(jq -er .status <<< "$result")
            case "$status" in
              published|unchanged) echo "Documentation $status"; exit 0 ;;
              failed|superseded) echo "$result"; exit 1 ;;
            esac
            sleep 5
          done
          echo "Documentation build timed out"; exit 1
"""
    return (
        text.replace("DOC_PATH", path)
        .replace("SOURCE_ID", source.id)
        .replace("TARGET_URL", url)
        .replace("AUDIENCE_VALUE", audience)
    )
