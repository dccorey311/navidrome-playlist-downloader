#!/bin/sh
# Bump the pinned yt-dlp version in requirements.txt to the latest release.
# Then commit and push; GitHub Actions builds the new image. Afterwards in Portainer:
# Stack > Pull and redeploy, with "Re-pull image" on.
set -eu
cd "$(dirname "$0")/.."
latest=$(python3 -c "import json,urllib.request;print(json.load(urllib.request.urlopen('https://pypi.org/pypi/yt-dlp/json', timeout=15))['info']['version'])")
sed -i.bak "s/^yt-dlp==.*/yt-dlp==${latest}/" requirements.txt && rm -f requirements.txt.bak
echo "yt-dlp pinned to ${latest}"
