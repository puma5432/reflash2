#!/usr/bin/env python3
"""Synchronize tools/rl/patches/1.3.1.2/Config_patched.as from ModAPI_patched.as."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
MODAPI_PATH = REPO_ROOT / "tools" / "rl" / "patches" / "ModAPI_patched.as"
CONFIG_1312_PATH = REPO_ROOT / "tools" / "rl" / "patches" / "1.3.1.2" / "Config_patched.as"

CONFIG_1312_HEADER = """   public class Config
   {
      public static const encrypt_files:Boolean = true;
      public static const mode_solo:Boolean = true;
      public static const mode_stadium:Boolean = true;
      public static const mode_hrc:Boolean = true;
      public static const mode_targettest:Boolean = true;
      public static const mode_multiman:Boolean = true;
      public static const mode_training:Boolean = true;
      public static const mode_events:Boolean = true;
      public static const mode_classic:Boolean = true;
      public static const mode_allstar:Boolean = true;
      public static const mode_special:Boolean = true;
      public static const mode_arena:Boolean = true;
      public static const mode_online:Boolean = true;
      public static const mode_crystal_smash:Boolean = true;
      public static const enable_items:Boolean = true;
      public static const enable_match_results:Boolean = true;
      public static const enable_hazards:Boolean = true;
      public static const enable_new_stock_counter:Boolean = true;
"""


def main() -> None:
    lines = MODAPI_PATH.read_text(encoding="utf-8").splitlines()
    end_core = next(i for i, line in enumerate(lines) if "public static function getSSF2API" in line) - 1
    start_rl = next(i for i, line in enumerate(lines) if "public static function setRLPort" in line) - 5
    merged = "\n".join(lines[:end_core] + [""] + lines[start_rl:]) + "\n"
    merged = merged.replace("package com.mcleodgaming.ssf2.modapi", "package com.mcleodgaming.ssf2", 1)
    merged = merged.replace("   import com.mcleodgaming.ssf2.*;\n", "", 1)
    merged = merged.replace("   public class ModAPI\n   {", CONFIG_1312_HEADER, 1)
    merged = merged.replace("      public function ModAPI()", "      public function Config()", 1)
    old_seed = (
        "            // Seed RNG from replay for determinism\n"
        "            _loc3_.LevelData.randSeed = _loc1_.MatchSettings.randSeed;"
    )
    new_seed = (
        "            if(Boolean(_loc3_.LevelData.unlocks) && _loc3_.LevelData.unlocks.alternate_tracks === true)\n"
        "            {\n"
        "               ResourceManager.FORCE_ENABLE_ALT_TRACKS = true;\n"
        "            }\n"
        + old_seed
    )
    if old_seed not in merged:
        raise RuntimeError("Could not find replay RNG seed anchor in ModAPI_patched.as")
    merged = merged.replace(old_seed, new_seed, 1)
    CONFIG_1312_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_1312_PATH.write_text(merged, encoding="utf-8")


if __name__ == "__main__":
    main()
