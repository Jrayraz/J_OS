#!/bin/bash
sudo apt update && sudo apt install -y curl ca-certificates python3 && \
cd /tmp && \
python3 - <<'PY'
import json, urllib.request
url = "https://api.github.com/repos/obsidianmd/obsidian-releases/releases/latest"
req = urllib.request.Request(url, headers={"User-Agent": "Obsidian-Installer"})
with urllib.request.urlopen(req) as response:
    release = json.load(response)
assets = [a for a in release["assets"] if a["name"].endswith("_amd64.deb")]
if not assets:
    raise SystemExit("No AMD64 Debian package found.")
urllib.request.urlretrieve(assets[0]["browser_download_url"], "/tmp/obsidian.deb")
print("Downloaded:", assets[0]["name"])
PY
sudo apt install -y /tmp/obsidian.deb && \
obsidian
