#!/usr/bin/env python3
"""Synchronize 1.3.1.2 Config_patched.as and hayven-1.6 ModAPI_patched.as from ModAPI_patched.as."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
MODAPI_PATH = REPO_ROOT / "tools" / "rl" / "patches" / "ModAPI_patched.as"
CONFIG_1312_PATH = REPO_ROOT / "tools" / "rl" / "patches" / "1.3.1.2" / "Config_patched.as"
HAYVEN_MODAPI_PATH = REPO_ROOT / "tools" / "rl" / "patches" / "hayven-1.6" / "ModAPI_patched.as"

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

    hayven = MODAPI_PATH.read_text(encoding="utf-8")
    hayven = hayven.replace(
        "   import com.mcleodgaming.ssf2.items.Item;\n",
        "   import com.mcleodgaming.ssf2.engine.ReplayFile;\n"
        "   import com.mcleodgaming.ssf2.items.Item;\n"
        "   import com.mcleodgaming.ssf2.net.RBReplayPlayer;\n"
        "   import com.mcleodgaming.ssf2.util.Rollback;\n",
        1,
    )
    hayven = hayven.replace(
        '"gameVersion":Version.getVersion()',
        '"gameVersion":"hayven-1.6"',
        1,
    )
    hayven = hayven.replace(
        "            if(Boolean(GameController.stageData))\n"
        "            {\n"
        "               GameController.stageData.endGame(true);\n"
        "            }",
        "            RBReplayPlayer.end();\n"
        "            Rollback.REPLAY_ARM = false;\n"
        "            Main.setGameplayHz(30);\n"
        "            Main.commitGameplayHz();\n"
        "            if(Boolean(GameController.stageData))\n"
        "            {\n"
        "               GameController.stageData.endGame(true);\n"
        "            }",
        1,
    )
    old_ver_check = (
        '            if(_loc1_.VersionNumber != Version.getVersion() && ReplayData.COMPATIBLE_VERSIONS.indexOf(_loc1_.VersionNumber) < 0)\n'
        '            {\n'
        '               rlSend({"type":"error","request":param2,"command":"load_replay","message":"incompatible replay version: " + _loc1_.VersionNumber});\n'
        '               return;\n'
        '            }'
    )
    new_ver_check = (
        '            if(_loc1_.VersionNumber != "hayven-1.6" && _loc1_.VersionNumber != Version.getVersion() && ReplayData.COMPATIBLE_VERSIONS.indexOf(_loc1_.VersionNumber) < 0)\n'
        '            {\n'
        '               rlSend({"type":"error","request":param2,"command":"load_replay","message":"incompatible replay version: " + _loc1_.VersionNumber});\n'
        '               return;\n'
        '            }\n'
        '            RBReplayPlayer.end();\n'
        '            Rollback.REPLAY_ARM = false;'
    )
    if old_ver_check not in hayven:
        raise RuntimeError("Could not find replay version check in ModAPI_patched.as")
    hayven = hayven.replace(old_ver_check, new_ver_check, 1)

    old_game_init = (
        "            var _loc2_:int = _loc1_.PlayerData.length;\n"
        "            var _loc3_:Game = new Game(_loc2_,Mode.VS);\n"
        "            _loc3_.ReplayDataObj = _loc1_;"
    )
    new_game_init = (
        "            var _loc2_:int = _loc1_.PlayerData.length;\n"
        "            if(int(param1.formatVersion) == 2)\n"
        "            {\n"
        "               var _locHz_:int = int(param1.gameplayHz) > 0 ? int(param1.gameplayHz) : 30;\n"
        "               Main.setGameplayHz(_locHz_);\n"
        "               Main.commitGameplayHz();\n"
        "               _loc1_.GameplayHz = _locHz_;\n"
        "               var _locSlots_:int = int(param1.playerCount) > 0 ? int(param1.playerCount) : Main.MAXPLAYERS;\n"
        "               var _locRf_:ReplayFile = new ReplayFile(_locSlots_);\n"
        "               var _locLoadedFromDisk_:Boolean = false;\n"
        "               if(param1.ssfrecPath is String && String(param1.ssfrecPath).length > 0)\n"
        "               {\n"
        "                  var _locDiskFile_:File = new File(String(param1.ssfrecPath));\n"
        "                  if(_locDiskFile_.exists)\n"
        "                  {\n"
        "                     var _locFs_:FileStream = new FileStream();\n"
        "                     var _locBa_:ByteArray = new ByteArray();\n"
        "                     _locFs_.open(_locDiskFile_,FileMode.READ);\n"
        "                     _locFs_.readBytes(_locBa_);\n"
        "                     _locFs_.close();\n"
        "                     _locBa_.uncompress();\n"
        "                     if(_locRf_.read(_locBa_) == null)\n"
        "                     {\n"
        "                        _locRf_.frameCount = _loc1_.FrameCount;\n"
        "                        _locLoadedFromDisk_ = true;\n"
        "                     }\n"
        "                  }\n"
        "               }\n"
        "               if(!_locLoadedFromDisk_)\n"
        "               {\n"
        "                  _locRf_.version = Version.getVersion();\n"
        "                  _locRf_.formatVersion = 2;\n"
        "                  _locRf_.gameplayHz = _locHz_;\n"
        "                  _locRf_.gameMode = _loc1_.GameMode;\n"
        "                  _locRf_.randSeed = Number(_loc1_.MatchSettings.randSeed);\n"
        "                  _locRf_.matchSettings = _loc1_.MatchSettings;\n"
        "                  _locRf_.itemSettings = _loc1_.ItemSettingsObj;\n"
        "                  _locRf_.playerData = _loc1_.PlayerData;\n"
        "                  _locRf_.name = _loc1_.Name;\n"
        "                  _locRf_.frameCount = _loc1_.FrameCount;\n"
        "                  var _locRawCd_:Array = param1.controlsData as Array;\n"
        "                  var _locSlotIdx_:int = 0;\n"
        "                  while(_locRawCd_ != null && _locSlotIdx_ < _locRawCd_.length)\n"
        "                  {\n"
        "                     var _locStream_:Array = _locRawCd_[_locSlotIdx_] as Array;\n"
        "                     _locRf_.noteInput(0,_locSlotIdx_ + 1,0);\n"
        "                     var _locCursor_:int = 1;\n"
        "                     var _locPairIdx_:int = 0;\n"
        "                     while(_locStream_ != null && _locPairIdx_ + 1 < _locStream_.length)\n"
        "                     {\n"
        "                        var _locMask_:int = int(_locStream_[_locPairIdx_]);\n"
        "                        var _locRun_:int = int(_locStream_[_locPairIdx_ + 1]);\n"
        "                     while(_locRun_ > 0)\n"
        "                     {\n"
        "                        _locRf_.noteInput(_locCursor_,_locSlotIdx_ + 1,_locMask_);\n"
        "                        _locCursor_++;\n"
        "                        _locRun_--;\n"
        "                     }\n"
        "                     _locPairIdx_ += 2;\n"
        "                  }\n"
        "                  _locSlotIdx_++;\n"
        "               }\n"
        "               _locRf_.frameCount = _loc1_.FrameCount;\n"
        "            }\n"
        "               RBReplayPlayer.pendingFile = _locRf_;\n"
        "            }\n"
        "            var _loc3_:Game = new Game(_loc2_,Mode.VS);\n"
        "            _loc3_.ReplayDataObj = _loc1_;"
    )
    if old_game_init not in hayven:
        raise RuntimeError("Could not find Game replay init in ModAPI_patched.as")
    hayven = hayven.replace(old_game_init, new_game_init, 1)
    hayven = hayven.replace(old_seed, new_seed, 1)
    hayven = hayven.replace(
        "               MenuController.disposeAllMenus();\n"
        "               GameController.startMatch(_loc3_);",
        "               MenuController.disposeAllMenus(true);\n"
        "               Rollback.REPLAY_ARM = RBReplayPlayer.pendingFile != null;\n"
        "               GameController.startMatch(_loc3_);",
        1,
    )
    HAYVEN_MODAPI_PATH.parent.mkdir(parents=True, exist_ok=True)
    HAYVEN_MODAPI_PATH.write_text(hayven, encoding="utf-8")


if __name__ == "__main__":
    main()
