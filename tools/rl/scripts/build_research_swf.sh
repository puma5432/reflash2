#!/usr/bin/env bash
# Builds the RL-instrumented SSF2.swf via FFDec:
#   Default (1.4.0.1): patches ModAPI, Main, AI, StageData, and Config into
#                      .macos/payload/SSF2.swf.
#   --1312 [RESOURCES]: patches 1.3.1.2 Config, StageData, Main, AI, and
#                       SSF2GameObject from a 1.3.1.2 macOS Resources directory
#                       into .macos/payloads/1.3.1.2/.
#   --hayven [DIR]:     patches Project Hayven Beta 1.6 ModAPI, StageData, and
#                       Main into .macos/payloads/hayven-1.6/.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
FFDEC="$REPO_ROOT/FFDec.app/Contents/Resources/ffdec.jar"

if [[ "${1:-}" == "--hayven" ]]; then
  DEFAULT_HAYVEN="$HOME/Library/Containers/com.franke.Whisky/Bottles/ECB4262C-5B80-4362-AE0B-5B0642C2AFCE/drive_c/users/crossover/Documents/Project Hayven"
  SRC="${2:-${SSF2_HAYVEN_HOME:-$DEFAULT_HAYVEN}}"
  if [[ ! -f "$SRC/SSF2.swf" || ! -f "$SRC/META-INF/AIR/application.xml" ]]; then
    echo "Project Hayven directory not found or incomplete: $SRC" >&2
    exit 1
  fi
  WORK="$REPO_ROOT/.macos/swf_work_hayven"
  PAYLOAD="$REPO_ROOT/.macos/payloads/hayven-1.6"
  PATCHES="$REPO_ROOT/tools/rl/patches/hayven-1.6"
  python3 "$REPO_ROOT/tools/rl/scripts/sync_1312_bridge.py"
  mkdir -p "$WORK"
  cp "$SRC/SSF2.swf" "$WORK/SSF2_patched.swf"

  echo "Patching Project Hayven ModAPI + StageData + Main + ResourceManager via FFDec ..."
  java -Xmx4g -jar "$FFDEC" -air -replace \
    "$WORK/SSF2_patched.swf" "$WORK/SSF2_patched.swf" \
    com.mcleodgaming.ssf2.modapi.ModAPI "$PATCHES/ModAPI_patched.as" \
    com.mcleodgaming.ssf2.engine.StageData "$PATCHES/StageData_patched.as" \
    com.mcleodgaming.ssf2.Main "$PATCHES/Main_patched.as" \
    com.mcleodgaming.ssf2.util.ResourceManager "$PATCHES/ResourceManager_patched.as"

  rm -rf "$PAYLOAD"
  mkdir -p "$PAYLOAD"
  cp -R "$SRC/META-INF" "$PAYLOAD/META-INF"
  # Stub Windows-only ANEs for native macOS ADL execution.
  for ext_path in "$PAYLOAD/META-INF/AIR/extensions"/*/; do
    [[ -d "$ext_path" ]] || continue
    python3 - "$ext_path/META-INF/ANE/extension.xml" <<'PYEOF'
import re, sys
p = sys.argv[1]
xml = open(p, encoding="utf-8").read()
default_platforms = (
    "\t<platforms>\n"
    "\t\t<platform name=\"default\">\n"
    "\t\t\t<applicationDeployment/>\n"
    "\t\t</platform>\n"
    "\t</platforms>"
)
xml, n = re.subn(r"<platforms>.*?</platforms>", default_platforms, xml, count=1, flags=re.S)
assert n == 1, f"no <platforms> block in {p}"
open(p, "w", encoding="utf-8").write(xml)
PYEOF
    mkdir -p "$ext_path/META-INF/ANE/default"
    cp "$ext_path/library.swf" "$ext_path/META-INF/ANE/default/library.swf"
    rm -rf "$ext_path/META-INF/ANE/Windows-x86" "$ext_path/META-INF/ANE/Windows-x86-64"
  done
  printf "hayven-1.6\n" > "$PAYLOAD/payload_version.txt"
  cp "$WORK/SSF2_patched.swf" "$PAYLOAD/SSF2.swf"
  cp "$REPO_ROOT/tools/rl/config/autostart.json" "$PAYLOAD/autostart.json"
  for item in data expansions icons mimetype .hayven; do
    if [[ -e "$SRC/$item" ]]; then
      rsync -a "$SRC/$item" "$PAYLOAD/"
    fi
  done
  echo "DEPLOYED hayven-1.6 to $PAYLOAD"
  exit 0
fi

if [[ "${1:-}" == "--1312" ]]; then
  SRC="${2:-${SSF2_1312_HOME:-/Users/cachemiss/Downloads/SSF2BetaMac_v1.3.1.2-standalone/SSF2.app/Contents/Resources}}"
  if [[ ! -f "$SRC/SSF2.swf" || ! -f "$SRC/META-INF/AIR/application.xml" ]]; then
    echo "1.3.1.2 Resources directory not found or incomplete: $SRC" >&2
    exit 1
  fi
  WORK="$REPO_ROOT/.macos/swf_work_1312"
  PAYLOAD="$REPO_ROOT/.macos/payloads/1.3.1.2"
  PATCHES="$REPO_ROOT/tools/rl/patches/1.3.1.2"
  python3 "$REPO_ROOT/tools/rl/scripts/sync_1312_bridge.py"
  mkdir -p "$WORK"
  cp "$SRC/SSF2.swf" "$WORK/SSF2_patched.swf"

  echo "Patching 1.3.1.2 Config + StageData + Main + AI + SSF2GameObject via FFDec ..."
  java -Xmx4g -jar "$FFDEC" -air -replace \
    "$WORK/SSF2_patched.swf" "$WORK/SSF2_patched.swf" \
    com.mcleodgaming.ssf2.Config "$PATCHES/Config_patched.as" \
    com.mcleodgaming.ssf2.engine.StageData "$PATCHES/StageData_patched.as" \
    com.mcleodgaming.ssf2.Main "$PATCHES/Main_patched.as" \
    com.mcleodgaming.ssf2.engine.AI "$PATCHES/AI_patched.as" \
    com.mcleodgaming.ssf2.api.SSF2GameObject "$PATCHES/SSF2GameObject_patched.as"

  rm -rf "$PAYLOAD"
  mkdir -p "$PAYLOAD"
  cp -R "$SRC/META-INF" "$PAYLOAD/META-INF"
  cp "$WORK/SSF2_patched.swf" "$PAYLOAD/SSF2.swf"
  cp "$REPO_ROOT/tools/rl/config/autostart.json" "$PAYLOAD/autostart.json"
  for item in data icons Icon.icns mimetype; do
    if [[ -e "$SRC/$item" ]]; then
      ln -s "$SRC/$item" "$PAYLOAD/$item"
    fi
  done
  echo "DEPLOYED 1.3.1.2 to $PAYLOAD"
  exit 0
fi

WORK="$REPO_ROOT/.macos/swf_work"
PAYLOAD="$REPO_ROOT/.macos/payload"

mkdir -p "$WORK"
cp "$REPO_ROOT/build/SSF2.swf" "$WORK/SSF2_patched.swf"

echo "Patching ModAPI + Main + AI + StageData via FFDec ..."
java -Xmx4g -jar "$FFDEC" -air -replace \
  "$WORK/SSF2_patched.swf" "$WORK/SSF2_patched.swf" \
  com.mcleodgaming.ssf2.modapi.ModAPI "$REPO_ROOT/tools/rl/patches/ModAPI_patched.as" \
  com.mcleodgaming.ssf2.Main "$REPO_ROOT/tools/rl/patches/Main_patched.as" \
  com.mcleodgaming.ssf2.engine.AI "$REPO_ROOT/tools/rl/patches/AI_patched.as" \
  com.mcleodgaming.ssf2.engine.StageData "$REPO_ROOT/tools/rl/patches/StageData_patched.as" \
  com.mcleodgaming.ssf2.Config "$REPO_ROOT/tools/rl/patches/Config_patched.as"


cp "$WORK/SSF2_patched.swf" "$PAYLOAD/SSF2.swf"
cp "$REPO_ROOT/tools/rl/config/autostart.json" "$PAYLOAD/autostart.json"
echo "DEPLOYED to $PAYLOAD"
