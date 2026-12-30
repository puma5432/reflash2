package com.mcleodgaming.ssf2
{
   import com.adobe.images.*;
   import com.jotard.ane.*;
   import com.mcleodgaming.mgn.net.*;
   import com.mcleodgaming.ssf2.assists.*;
   import com.mcleodgaming.ssf2.audio.*;
   import com.mcleodgaming.ssf2.controllers.*;
   import com.mcleodgaming.ssf2.enemies.*;
   import com.mcleodgaming.ssf2.engine.*;
   import com.mcleodgaming.ssf2.enums.*;
   import com.mcleodgaming.ssf2.input.*;
   import com.mcleodgaming.ssf2.items.*;
   import com.mcleodgaming.ssf2.menus.*;
   import com.mcleodgaming.ssf2.modapi.ModAPI;
   import flash.media.SoundMixer;
   import flash.media.SoundTransform;
   import com.mcleodgaming.ssf2.modhost.*;
   import com.mcleodgaming.ssf2.net.*;
   import com.mcleodgaming.ssf2.platforms.*;
   import com.mcleodgaming.ssf2.util.*;
   import com.sbxmod.paletteMaker.*;
   import flash.display.*;
   import flash.events.*;
   import flash.events.NativeWindowDisplayStateEvent;
   import flash.external.*;
   import flash.geom.*;
   import flash.net.*;
   import flash.system.*;
   import flash.text.*;
   import flash.ui.*;
   import flash.utils.*;
   import mx.utils.*;
   
   public dynamic class Main extends MovieClip
   {
      
      private static var ROOT:Main;
      
      private static var m_randCharList:Vector.<CharacterData>;
      
      private static var m_randMusicIndex:int;
      
      public static var m_debugField:TextField;
      
      public static var preloader:MovieClip;
      
      public static var m_sdk:DiscordGameSDK;
      
      public static var m_sdkTimer:Timer;
      
      public static var m_onlineChar:String;
      
      public static var m_onlineName:String;
      
      private static var m_classRefs:Array = new Array(menu_preloader);
      
      private static var m_guidID:Number = 0;
      
      private static var m_width:Number = 640;
      
      private static var m_height:Number = 360;
      
      public static const MAXPLAYERS:int = 4;
      
      public static const SHOWMASK:Boolean = true;
      
      public static const ENCRYPTED:Boolean = Config.encrypt_files;
      
      private static const DEBUGCONST:Boolean = true;
      
      private static var m_lazyDebug:Boolean = true;
      
      public static var FORCEDEBUGOFF:Boolean = false;
      
      public static var DEBUGAUTHED:Boolean = true;
      
      public static var LOCALHOST:Boolean = true;
      
      public static var DOMAIN:String = "localhost";
      
      public static var AUTHORIZED:Boolean = false;
      
      public static var FRAMERATE:int = 60;
      
      public static const DEV_KEYS:Boolean = false;
      
      private static var s_devUnlocked:Boolean = false;
      
      public static var GAMEPLAY_HZ_PREF:int = 30;
      
      public static var TICK:int = 0;
      
      public static var ART_OVERRIDE:int = -1;
      
      public static var SIM_ART_PARITY:int = -1;
      
      public static const MENU_FRAMERATE:int = 30;
      
      private static var m_pendingDiscordJoin:Object = null;
      
      private static var m_rbSticky:Boolean = false;
      
      public static var RB_QUIET:Boolean = true;
      
      public function Main()
      {
         var myMenu:ContextMenu;
         super();
         SoundMixer.soundTransform = new SoundTransform(0);
         Utils.initializeUtilsClass();
         ROOT = this;
         RBCrashNote.boot();
         GameFileLog.init(this.loaderInfo);
         try
         {
            SaveData.initializeSaveData();
         }
         catch(e:*)
         {
            SaveData.corrupted = true;
            SaveData.eraseGame();
         }
         GamepadManager.init();
         preloader = MovieClip(ROOT.addChild(ResourceManager.getLibraryMC("menu_preloader")));
         preloader.x = Main.Width / 2;
         preloader.y = Main.Height / 2;
         m_debugField = new TextField();
         stage.scaleMode = StageScaleMode.SHOW_ALL;
         stage.showDefaultContextMenu = false;
         stage.stageFocusRect = false;
         myMenu = new ContextMenu();
         myMenu.hideBuiltInItems();
         this.contextMenu = myMenu;
         makeClassStringArr();
         ResourceManager.init();
         if(Boolean(ResourceManager.poolHash["menu_news"]))
         {
            ResourceManager.poolHash["menu_news"].Type = Resource.EXTRA;
         }
         if(Boolean(ResourceManager.poolHash["ssf2intro_beta"]))
         {
            ResourceManager.poolHash["ssf2intro_beta"].Type = Resource.EXTRA;
         }
         MouseTracker.initializeMouseClass();
         MouseTracker.setAutoHide(ROOT.stage,true);
         Key.initializeKeyClass();
         Key.beginCapture(ROOT.stage);
         SpecialMode.init();
         MultiplayerManager.init();
         stage.addEventListener(Event.RESIZE,this.resizeListener);
         stage.addEventListener(Event.ENTER_FRAME,function(param1:Event):void
         {
            RBPerf.frameEnter();
         },false,int.MAX_VALUE);
         stage.addEventListener(Event.EXIT_FRAME,function(param1:Event):void
         {
            RBPerf.frameExit();
            RBPerfHud.update();
         });
         stage.addEventListener(Event.ENTER_FRAME,function(param1:Event):void
         {
            ++Main.TICK;
            RBNet.pump();
         });
         Main.initResources();
         m_randCharList = new Vector.<CharacterData>();
         m_randMusicIndex = 0;
         if(SaveData.Quality.display_quality == "best")
         {
            SaveData.Quality.display_quality = "high";
         }
         this.stage.quality = SaveData.Quality.display_quality;
         Main.loadGameplayHz();
         Main.useMenuFrameRate();
         wideScreenScrollRect();
         setFullScreenMode(SaveData.Quality.fullscreen_quality);
         ROOT.stage.addEventListener(Event.FULLSCREEN,fixMenu);
         ROOT.loaderInfo.addEventListener(ProgressEvent.PROGRESS,ROOT.onRootLoadProgress);
         ROOT.loaderInfo.addEventListener(Event.COMPLETE,ROOT.onRootLoadComplete);
         ROOT.stage.addEventListener(KeyboardEvent.KEY_DOWN,handleGlobalKeypress);
         ROOT.stage.nativeWindow.addEventListener(NativeWindowDisplayStateEvent.DISPLAY_STATE_CHANGE,windowStateChanged);
         setTimeout(function():void
         {
            var _loc1_:* = undefined;
            var _loc2_:int = 0;
            var _loc3_:int = 0;
            var _loc4_:Vector.<Gamepad> = GamepadManager.getGamepads();
            for(_loc1_ in SaveData.PortInputs)
            {
               _loc2_ = 0;
               while(_loc2_ < _loc4_.length)
               {
                  if(SaveData.PortInputs[_loc1_] === _loc4_[_loc2_].Name + " " + _loc4_[_loc2_].Port && Boolean(SaveData.Gamepads[_loc4_[_loc2_].Name]))
                  {
                     _loc3_ = int(parseInt(_loc1_));
                     SaveData.Controllers[_loc3_ - 1].GamepadInstance = _loc4_[_loc2_];
                     _loc4_[_loc2_].importControls(SaveData.Gamepads[_loc4_[_loc2_].Name].ports["port" + _loc4_[_loc2_].Port]);
                  }
                  _loc2_++;
               }
            }
         },1000);
      }
      
      public static function get devKeysLive() : Boolean
      {
         return Boolean(Main.DEV_KEYS) || Boolean(Main.s_devUnlocked);
      }
      
      public static function get isThirtyHz() : Boolean
      {
         return Main.FRAMERATE == 30;
      }
      
      public static function setGameplayHz(param1:int) : void
      {
         var _loc2_:SharedObject = null;
         Main.GAMEPLAY_HZ_PREF = param1 == 30 ? 30 : 60;
         try
         {
            _loc2_ = SharedObject.getLocal("ssf2_rollback");
            _loc2_.data.gameplayHz = Main.GAMEPLAY_HZ_PREF;
            _loc2_.flush();
         }
         catch(eHz:*)
         {
         }
      }
      
      public static function get rateScale() : Number
      {
         return 30 / Main.FRAMERATE;
      }
      
      public static function commitGameplayHz() : void
      {
         Main.FRAMERATE = Main.GAMEPLAY_HZ_PREF == 30 ? 30 : 60;
         Utils.RESCALE_MODE_60 = Main.FRAMERATE != 30;
         Character.HEAVY_KNOCKBACK_HITLAG_THRESHOLD = 32 / 2 * (Main.FRAMERATE / 30);
         Character.DOUBLE_TAP_WINDOW = 6 * (Main.FRAMERATE / 30);
         Character.WALK_DASH_WINDOW = 2 * (Main.FRAMERATE / 30) - 1;
         Character.SKID_TURN_WINDOW = 2 * (Main.FRAMERATE / 30);
         Character.CROUCH_WALK_DELAY = 3 * (Main.FRAMERATE / 30);
         Character.CROUCH_DROP_LENGTH = 15 * (Main.FRAMERATE / 30);
      }
      
      public static function loadGameplayHz() : void
      {
         var _loc1_:SharedObject = null;
         try
         {
            _loc1_ = SharedObject.getLocal("ssf2_rollback");
            if(_loc1_.data.gameplayHz != null)
            {
               Main.GAMEPLAY_HZ_PREF = int(_loc1_.data.gameplayHz) == 30 ? 30 : 60;
            }
         }
         catch(eHz:*)
         {
         }
         Main.commitGameplayHz();
      }
      
      public static function isArtTick() : Boolean
      {
         if(Main.FRAMERATE == 30)
         {
            return true;
         }
         if(Main.ART_OVERRIDE >= 0)
         {
            return Main.ART_OVERRIDE == 1;
         }
         if(Rollback.NET_DRIVEN)
         {
            return Main.SIM_ART_PARITY < 0 ? true : Main.SIM_ART_PARITY == 1;
         }
         try
         {
            if(Main.Root.stage.frameRate <= Main.MENU_FRAMERATE)
            {
               return true;
            }
         }
         catch(eFR:*)
         {
         }
         return (Main.TICK & 1) == 0;
      }
      
      public static function useMenuFrameRate() : void
      {
         try
         {
            Main.Root.stage.frameRate = Main.MENU_FRAMERATE;
         }
         catch(eMenu:*)
         {
         }
      }
      
      public static function toggleRbDiagnostics() : void
      {
         Main.RB_QUIET = !Main.RB_QUIET;
         if(Main.RB_QUIET)
         {
            try
            {
               RBHud.hide();
            }
            catch(eH:*)
            {
            }
            try
            {
               Utils.DSY_ON = false;
               if(Utils.DSY_HUD != null && Utils.DSY_HUD.parent != null)
               {
                  Utils.DSY_HUD.parent.removeChild(Utils.DSY_HUD);
               }
            }
            catch(eD:*)
            {
            }
            if(m_rbSticky)
            {
               RBHud.showAlways("[F9] rollback diagnostics OFF.");
            }
            else
            {
               MultiplayerManager.notify("[F9] rollback diagnostics OFF.");
            }
         }
         else
         {
            Main.rbNotify("[F9] rollback diagnostics ON. Press F9 again to turn them off.");
         }
      }
      
      public static function rbNotify(param1:String) : void
      {
         if(param1 == null || param1.length == 0)
         {
            return;
         }
         if(RB_QUIET && Boolean(Rollback.ENABLED))
         {
            return;
         }
         rbShow(param1);
      }
      
      public static function rbNotifyForce(param1:String) : void
      {
         if(param1 == null || param1.length == 0)
         {
            return;
         }
         rbShow(param1);
      }
      
      private static function rbShow(param1:String) : void
      {
         if(RBStageBanMenu.isOpen)
         {
            return;
         }
         if(m_rbSticky)
         {
            RBHud.show(param1);
         }
         else
         {
            MultiplayerManager.notify(param1);
         }
      }
      
      public static function get isFullscreen() : Boolean
      {
         return ROOT.stage.displayState === StageDisplayState.FULL_SCREEN_INTERACTIVE;
      }
      
      public static function windowStateChanged(param1:NativeWindowDisplayStateEvent) : void
      {
         var e:NativeWindowDisplayStateEvent = param1;
         if(e.beforeDisplayState === NativeWindowDisplayState.NORMAL && e.afterDisplayState === NativeWindowDisplayState.MAXIMIZED)
         {
            ROOT.stage.nativeWindow.restore();
            setTimeout(function():void
            {
               toggleFullScreen(true);
            },1);
         }
      }
      
      private static function handleGlobalKeypress(param1:KeyboardEvent) : void
      {
         var keyCtx:Object = null;
         var kdev:int = 0;
         var isDev:Boolean = false;
         var kc:int = 0;
         var blocked:Boolean = false;
         var f1stage:String = null;
         var f1probe:Object = null;
         var f1res:String = null;
         var f1why:String = null;
         var f1mon:String = null;
         var f1err:String = null;
         var f1ep:String = null;
         var idWhy:String = null;
         var isWhy:String = null;
         var rbWhy:String = null;
         var up:Boolean = false;
         var genp:String = null;
         var noAuto:String = null;
         var pjTxt:String = null;
         var e:KeyboardEvent = param1;
         if(e.keyCode === 112 && e.ctrlKey && e.shiftKey)
         {
            Main.s_devUnlocked = !Main.s_devUnlocked;
            Main.rbNotifyForce(Main.s_devUnlocked ? "[Ctrl+Shift+F1] DEV KEYS ARMED for this session - F1 self-test, Shift+F1 registration, F2-F5, F8, F10-F12. Relaunch to lock them again." : "[Ctrl+Shift+F1] dev keys locked.");
            return;
         }
         try
         {
            keyCtx = {
               "event":e,
               "e":e,
               "cancel":false
            };
            if(Boolean(ModHost.runHook(ModHooks.KEY_EVENT,keyCtx)) || Boolean(keyCtx.cancel))
            {
               try
               {
                  e.preventDefault();
                  e.stopPropagation();
               }
               catch(stopErr:*)
               {
               }
               return;
            }
         }
         catch(keyHookErr:*)
         {
         }
         if(!Main.devKeysLive)
         {
            kdev = int(e.keyCode);
            isDev = kdev === 112 || kdev === 113 || kdev === 114 || kdev === 115 || kdev === 116 || kdev === 119 || kdev === 121 || (kdev === 122 || kdev === 123);
            if(kdev === 118 && e.ctrlKey)
            {
               isDev = true;
            }
            if(isDev)
            {
               return;
            }
         }
         if(e.ctrlKey && e.keyCode === 70)
         {
            toggleFullScreen(!Main.isFullscreen);
         }
         if(e.ctrlKey && e.shiftKey && e.keyCode === 82 && !Main.preloader)
         {
            RBRateProbe.toggle();
            return;
         }
         if(e.ctrlKey && e.shiftKey && e.keyCode === 78 && !Main.preloader)
         {
            RBNetSim.cycle();
            return;
         }
         if(e.ctrlKey && e.shiftKey && e.keyCode === Key.M && !Main.preloader)
         {
            SoundQueue.instance.MusicIsMuted = !SoundQueue.instance.MusicIsMuted;
            if(SoundQueue.instance.MusicIsMuted)
            {
               MenuController.muteMenu.SubMenu.gotoAndStop("muted");
            }
            else
            {
               MenuController.muteMenu.SubMenu.gotoAndStop("unmuted");
            }
            MenuController.muteMenu.removeSelf();
            MenuController.muteMenu.show();
         }
         if(e.ctrlKey && e.keyCode === 120 && !Main.preloader)
         {
            RollbackSpectatePrompt.toggle();
            return;
         }
         if(Rollback.NET_DRIVEN)
         {
            kc = int(e.keyCode);
            blocked = kc == 112 || kc == 114 || kc == 116 || kc == 118 || kc == 119 || kc == 122;
            if(blocked)
            {
               Main.rbNotify("Debug keys are disabled during an online rollback match - " + "they change state the other player cannot see. F2, F4 and " + "F10 still work (read-only).");
               return;
            }
         }
         if(e.keyCode === 112 && e.shiftKey)
         {
            Rollback.DEV_FORCE = !Rollback.DEV_FORCE;
            MultiplayerManager.notify("Rollback object registration: " + (Rollback.DEV_FORCE ? "ON" : "OFF") + " - takes effect on the NEXT match (objects register in their constructor)");
         }
         else if(e.keyCode === 112)
         {
            f1stage = "touch RBTest";
            try
            {
               f1probe = RBTest;
               f1stage = "call runF1";
               f1res = RBTest.runF1();
               f1stage = "toggle monitor";
               f1why = RBTest.whyNoAuto();
               if(f1why == null)
               {
                  RBTest.MONITOR = !RBTest.MONITOR;
                  RBTest.AUTO = Boolean(RBTest.MONITOR) || Boolean(m_rbSticky);
                  if(RBTest.MONITOR)
                  {
                     RBTest.autoReset();
                  }
                  else
                  {
                     RBHud.hide();
                  }
               }
               f1stage = "notify";
               f1mon = f1why != null ? "" : (RBTest.MONITOR ? "  ||  MONITOR ON - scanning continuously, you will be told the moment anything diverges. F1 again to stop." : "  ||  MONITOR OFF.");
               Main.rbNotify("[F1] " + f1res + f1mon);
            }
            catch(eRB:*)
            {
               f1err = "RB F1 harness threw at stage [" + f1stage + "]: " + eRB;
               try
               {
                  if(eRB is Error)
                  {
                     f1err = f1err + String.fromCharCode(10) + Error(eRB).getStackTrace();
                  }
               }
               catch(eST:*)
               {
               }
               f1ep = null;
               try
               {
                  f1ep = RBSyncReport.writeText("selftest_F1_THREW",f1err);
               }
               catch(eW:*)
               {
               }
               MultiplayerManager.notify(f1ep == null ? f1err : "RB F1 harness threw: " + eRB + "  - full stack written to " + f1ep);
            }
         }
         if(e.keyCode === 117 && e.shiftKey)
         {
            try
            {
               Main.rbNotify(RBSetHud.toggle());
            }
            catch(eSH:*)
            {
            }
            return;
         }
         if(e.keyCode === 117)
         {
            try
            {
               if(!RollbackMenu.isOpen)
               {
                  if(GameController.stageData != null)
                  {
                     Main.rbNotify("The rollback lobby opens from the MAIN MENU only - not during a match.");
                     return;
                  }
                  if(MenuController.CurrentCharacterSelectMenu != null && Boolean(MenuController.CurrentCharacterSelectMenu.isOnscreen()))
                  {
                     Main.rbNotify("The rollback lobby opens from the MAIN MENU only - not from character select.");
                     return;
                  }
                  if(!MenuController.mainMenuIsOnscreen())
                  {
                     Main.rbNotify("The rollback lobby opens from the MAIN MENU only.");
                     return;
                  }
               }
               RollbackMenu.toggle();
            }
            catch(eH:*)
            {
               Main.rbNotify("RB menu threw: " + eH);
            }
         }
         if(e.keyCode === 122 && e.ctrlKey && e.shiftKey)
         {
            RBIsaacRules.ENGINE_DEATH = !RBIsaacRules.ENGINE_DEATH;
            RBIsaacRules.reset();
            idWhy = RBTest.whyNoAuto();
            if(idWhy == null)
            {
               RBTest.autoReset();
               RBTest.MONITOR = true;
               RBTest.AUTO = true;
            }
            Main.rbNotify("[Ctrl+Shift+F11] " + RBIsaacRules.statusLine() + "   SIMULATION-CHANGING: both machines must match.");
            return;
         }
         if(e.keyCode === 122 && e.ctrlKey && !e.shiftKey)
         {
            RBIsaacRules.ENGINE_OWNED = !RBIsaacRules.ENGINE_OWNED;
            RBIsaacRules.reset();
            isWhy = RBTest.whyNoAuto();
            if(isWhy == null)
            {
               RBTest.autoReset();
               RBTest.MONITOR = true;
               RBTest.AUTO = true;
            }
            Main.rbNotify("[Ctrl+F11] " + RBIsaacRules.statusLine() + "   SIMULATION-CHANGING: both machines must match.");
            return;
         }
         if(e.keyCode === 122 && e.shiftKey && !e.ctrlKey)
         {
            Rollback.REBIND_CALLBACKS = !Rollback.REBIND_CALLBACKS;
            Rollback.rebinds = 0;
            Rollback.rebindUnnamed = 0;
            rbWhy = RBTest.whyNoAuto();
            if(rbWhy == null)
            {
               RBTest.autoReset();
               RBTest.MONITOR = true;
               RBTest.AUTO = true;
            }
            Main.rbNotify(Rollback.REBIND_CALLBACKS ? "[Shift+F11] RE-BIND ON" + (rbWhy == null ? " + monitor armed, findings cleared. Just play the move." : " - but the monitor could NOT arm: " + rbWhy) + "   SIMULATION-CHANGING: both machines must match." : "[Shift+F11] RE-BIND OFF" + (rbWhy == null ? " + monitor armed, findings cleared. This is the control run." : " - but the monitor could NOT arm: " + rbWhy));
            return;
         }
         if(e.keyCode === 122)
         {
            try
            {
               RBProjectileRules.ENGINE_OWNED = !RBProjectileRules.ENGINE_OWNED;
               Main.rbNotify("[F11] " + RBProjectileRules.statusLine() + (RBProjectileRules.ENGINE_OWNED ? "  -  this is the DEFAULT. Both machines must match." : "  -  *** NON-DEFAULT: you have turned the fix OFF. Both machines must match, or you WILL desync. ***"));
            }
            catch(ePR:*)
            {
               Main.rbNotify("RB projectile-rules toggle threw: " + ePR);
            }
         }
         if(e.keyCode === 123)
         {
            try
            {
               RBLinkRules.ENGINE_OWNED = !RBLinkRules.ENGINE_OWNED;
               Main.rbNotify("[F12] " + RBLinkRules.statusLine() + (RBLinkRules.ENGINE_OWNED ? "  -  this is the DEFAULT. Both machines must match." : "  -  *** NON-DEFAULT: Link\'s arrow/bomb are back on the asset path. Both machines must match, or you WILL desync. ***"));
            }
            catch(eLR:*)
            {
               Main.rbNotify("RB link-rules toggle threw: " + eLR);
            }
         }
         if(e.keyCode === 121 && e.shiftKey && !e.ctrlKey)
         {
            try
            {
               RBInhaleRules.ENGINE_OWNED = !RBInhaleRules.ENGINE_OWNED;
               RBInhaleRules.reset();
               Main.rbNotify("INHALE engine-owned state " + (RBInhaleRules.ENGINE_OWNED ? "ON  -  Dedede/Kirby inhale state rewinds. BOTH MACHINES MUST MATCH." : "OFF (the default)  -  back on the asset path."));
            }
            catch(eIR:*)
            {
               Main.rbNotify("RB inhale-rules toggle threw: " + eIR);
            }
            return;
         }
         if(e.keyCode === 187 || e.keyCode === 107 || (e.keyCode === 189 || e.keyCode === 109))
         {
            try
            {
               if(RBNet.active)
               {
                  up = e.keyCode === 187 || e.keyCode === 107;
                  RBNet.cycleNetHud(up ? 1 : -1);
               }
            }
            catch(eCH:*)
            {
            }
            return;
         }
         if(e.keyCode === 106)
         {
            try
            {
               if(RBNet.active)
               {
                  Main.rbNotify(RBSpectatorEye.toggle());
               }
            }
            catch(eSE:*)
            {
            }
            return;
         }
         if(e.keyCode === 121)
         {
            try
            {
               if(e.ctrlKey && e.shiftKey)
               {
                  Main.rbNotify(RBSyncReport.openFolder());
               }
               else if(e.shiftKey)
               {
                  Main.rbNotify(RBSync.forceReport());
               }
               else if(e.ctrlKey)
               {
                  Main.rbNotify(RBNet.toggleHud());
               }
               else
               {
                  Main.rbNotify(RBNet.statusLine());
               }
            }
            catch(eS:*)
            {
               Main.rbNotify("RB NET status threw: " + eS);
            }
         }
         if(e.keyCode === 119 && e.ctrlKey && e.shiftKey)
         {
            Rollback.TEMP_RESCUE = !Rollback.TEMP_RESCUE;
            Main.rbNotify((Rollback.TEMP_RESCUE ? "[Ctrl+Shift+F8] TEMP RESCUE ON (the default) - a teardown whose registration cannot be matched by Function identity now falls back to its origin tag, instead of dropping the row and leaving the handler registered." : "[Ctrl+Shift+F8] TEMP RESCUE OFF - pre-Build-129 behaviour, for an A/B only.") + "  BOTH MACHINES MUST MATCH.");
            return;
         }
         if(e.keyCode === 119 && e.ctrlKey && !e.shiftKey)
         {
            try
            {
               Main.rbNotify(RBTest.runGenerational());
            }
            catch(eGen:*)
            {
               genp = RBSyncReport.writeText("selftest_GEN_THREW",String(eGen));
               Main.rbNotify("[Ctrl+F8] generational restore THREW: " + eGen + (genp == null ? "" : "  -> " + genp));
            }
            return;
         }
         if(e.keyCode === 119 && e.shiftKey)
         {
            RBTest.PROJ_PROBE = !RBTest.PROJ_PROBE;
            Main.rbNotify(RBTest.PROJ_PROBE ? "[Shift+F8] Projectile playhead probe ON - PRE-TICK dumps now list every live projectile (outer/label/stance frame/death flags). COSTS FRAMES: turn it off when done." : "[Shift+F8] Projectile playhead probe OFF.");
            return;
         }
         if(e.keyCode === 119 && !e.ctrlKey)
         {
            noAuto = RBTest.whyNoAuto();
            if(noAuto != null && !m_rbSticky)
            {
               Main.rbNotify(noAuto);
               return;
            }
            m_rbSticky = !m_rbSticky;
            if(m_rbSticky)
            {
               RBTest.autoReset();
               RBTest.AUTO = true;
               RBHud.show("Rollback debug ON - messages stay put, and a background scan " + "now checks determinism every " + RBTest.SCAN_EVERY + " ticks while you play. " + "Play normally, use your moves, then press F1 to see what it found.");
            }
            else
            {
               RBTest.AUTO = false;
               RBHud.hide();
               MultiplayerManager.notify("Rollback debug: off");
            }
         }
         if(e.keyCode === 115)
         {
            MultiplayerManager.dismissNotifier();
         }
         if(e.keyCode === 120 && !e.ctrlKey && !e.shiftKey)
         {
            Main.toggleRbDiagnostics();
            return;
         }
         if(e.keyCode === 118 && e.ctrlKey)
         {
            Rollback.HANG_TRACE = !Rollback.HANG_TRACE;
            Rollback.HANG_SEQ = 0;
            Main.rbNotify(Rollback.HANG_TRACE ? "[Ctrl+F7] HANG TRACER ARMED - the game will run VERY slowly. Reproduce the freeze, then read hang_CRUMB.txt in the reports folder: it names the last tick step that started." : "[Ctrl+F7] hang tracer off");
            return;
         }
         if(e.keyCode === 118 && !e.ctrlKey)
         {
            if(Boolean(RBDoor.online) || Boolean(RBNet.active))
            {
               return;
            }
            Main.setGameplayHz(Main.GAMEPLAY_HZ_PREF == 60 ? 30 : 60);
            MultiplayerManager.notify("Gameplay framerate: " + Main.GAMEPLAY_HZ_PREF + " Hz" + (Main.GAMEPLAY_HZ_PREF == 30 ? " (Default)" : " (Experimental)") + " - takes effect on the NEXT match, and is remembered. Offline only.");
         }
         if(e.keyCode === 114 && e.ctrlKey && e.shiftKey)
         {
            try
            {
               if(GameController.stageData != null)
               {
                  Main.rbNotify(GameController.stageData.rb_debugNudge());
               }
            }
            catch(eN:*)
            {
               Main.rbNotify("nudge threw: " + eN);
            }
            return;
         }
         if(e.keyCode === 114)
         {
            try
            {
               if(e.altKey)
               {
                  Main.rbNotify("[Alt+F3 DRAW TRACE] " + RBTest.runF3(20,true));
               }
               else if(e.ctrlKey)
               {
                  Main.rbNotify("[Ctrl+F3] " + RBTest.runF3Sweep());
               }
               else
               {
                  Main.rbNotify((e.shiftKey ? "[Shift+F3] " : "[F3] ") + RBTest.runF3(e.shiftKey ? 1 : 20));
               }
            }
            catch(eF3:*)
            {
               Main.rbNotify("RB F3 harness threw: " + eF3);
            }
         }
         if(e.keyCode === 113 && e.ctrlKey)
         {
            try
            {
               Main.rbNotify(RBPerfHud.toggle());
            }
            catch(ePH:*)
            {
               Main.rbNotify("Frame overlay threw: " + ePH);
            }
            return;
         }
         if(e.keyCode === 113)
         {
            try
            {
               Main.rbNotify("[F2] " + RBPerf.report());
               if(e.shiftKey)
               {
                  RBPerf.reset();
                  Main.rbNotify("RB PERF counters reset");
               }
            }
            catch(ePerf:*)
            {
               Main.rbNotify("RB PERF threw: " + ePerf);
            }
         }
         if(e.keyCode === 113)
         {
            if(e.shiftKey)
            {
               Rollback.projTraceReset();
               Main.rbNotify("Projectile trace cleared.");
            }
            else
            {
               pjTxt = "SSF2 PROJECTILE TRACE\n  FRAMERATE " + Main.FRAMERATE + "   build " + RBBuild.NUMBER + "\n\n" + Rollback.projTraceDump();
               Main.rbNotify("Projectile trace: " + RBSyncReport.writeAux("projtrace",pjTxt));
            }
            return;
         }
         if(e.keyCode === 116)
         {
            if(PaletteMakerMenu.isSessionActive)
            {
               return;
            }
            m_lazyDebug = !m_lazyDebug;
            MultiplayerManager.notify("Lazy Debug toggled: " + m_lazyDebug);
            if(GameController.constantDebugger != null)
            {
               GameController.constantDebugger.updateVisibility();
            }
            if(GameController.stageData != null)
            {
               if(!m_lazyDebug)
               {
                  GameController.stageData.createFPSTimer();
               }
               GameController.stageData.setFPSTimerVisible(!m_lazyDebug);
            }
         }
      }
      
      public static function toggleFullScreen(param1:Boolean) : void
      {
         if(!Main.isFullscreen)
         {
            Main.Root.stage.displayState = StageDisplayState.FULL_SCREEN_INTERACTIVE;
         }
         else
         {
            Main.Root.stage.displayState = StageDisplayState.NORMAL;
         }
      }
      
      public static function setFullScreenMode(param1:int) : void
      {
         if(param1 == 0)
         {
            Main.Root.stage.fullScreenSourceRect = new Rectangle(0,0,Main.Width,Main.Height);
         }
         else if(param1 == 1)
         {
            Main.Root.stage.fullScreenSourceRect = null;
         }
      }
      
      public static function setFocus(param1:InteractiveObject) : void
      {
         Main.Root.stage.focus = param1;
      }
      
      public static function fixFocus() : void
      {
         Main.Root.stage.focus = Main.Root.stage;
      }
      
      public static function fixMenu(param1:Event) : void
      {
         ROOT.stage.showDefaultContextMenu = false;
      }
      
      public static function resetScrollRect() : void
      {
         Main.Root.scrollRect = null;
      }
      
      public static function wideScreenScrollRect() : void
      {
      }
      
      private static function makeClassStringArr() : void
      {
         var _loc1_:String = null;
         var _loc2_:String = null;
         var _loc3_:int = 0;
         while(_loc3_ < m_classRefs.length)
         {
            _loc1_ = getQualifiedClassName(m_classRefs[_loc3_]);
            _loc2_ = _loc1_.substr(_loc1_.indexOf("::") + 2);
            registerClassAlias(_loc2_,m_classRefs[_loc3_]);
            _loc3_++;
         }
      }
      
      private static function randomTest() : void
      {
         var _loc2_:int = 0;
         var _loc1_:Number = 0;
         while(_loc2_ < 1000000)
         {
            _loc1_ += Utils.random();
            _loc2_++;
         }
      }
      
      private static function initResources() : void
      {
         var _loc1_:LocalConnection = new LocalConnection();
         var _loc2_:String = _loc1_.domain;
         if(_loc2_ == "localhost" || _loc2_ == "127.0.0.1" || Boolean(_loc2_.match(/^app#com\.mcleodgaming\.ssf2(?:2|3|4)?$/)))
         {
            Main.AUTHORIZED = true;
         }
         else if(Boolean(_loc2_.match(/mcleodgaming\.com$/)) || Boolean(_loc2_.match(/ssf2\.com$/)) || Boolean(_loc2_.match(/supersmashflash\.com$/)))
         {
            Main.DOMAIN = _loc2_;
            Main.LOCALHOST = false;
            Main.AUTHORIZED = true;
         }
      }
      
      public static function prepRandomCharacters(param1:Number) : void
      {
         m_randCharList = new Vector.<CharacterData>();
         while(m_randCharList.length < param1)
         {
            m_randCharList.push(Stats.getRandomCharacter());
         }
      }
      
      public static function clearRandomCharacterPrep() : void
      {
         m_randCharList.splice(0,m_randCharList.length);
      }
      
      public static function prepRandomMusic(param1:Number) : void
      {
         if(Boolean(Main.DEBUG) || Boolean(SaveData.Unlocks.alternate_tracks) || Boolean(ResourceManager.FORCE_ENABLE_ALT_TRACKS))
         {
            ResourceManager.FORCE_ENABLE_ALT_TRACKS = false;
            m_randMusicIndex = param1;
         }
         else
         {
            m_randMusicIndex = 0;
         }
      }
      
      public static function getURL(param1:*, param2:String = "_self") : void
      {
         var _loc3_:String = null;
         var _loc4_:URLRequest = param1 is String ? new URLRequest(param1) : param1;
         if(!ExternalInterface.available)
         {
            navigateToURL(_loc4_,param2);
         }
         else
         {
            _loc3_ = String(ExternalInterface.call("function() {return navigator.userAgent;}")).toLowerCase();
            if(_loc3_.indexOf("firefox") != -1 || _loc3_.indexOf("msie") != -1 && uint(_loc3_.substr(_loc3_.indexOf("msie") + 5,3)) >= 7)
            {
               ExternalInterface.call("window.open",_loc4_.url,param2);
            }
            else
            {
               navigateToURL(_loc4_,param2);
            }
         }
      }
      
      private static function resourceLoadProgress(param1:Number) : void
      {
         Main.preloader.pCent.text = "" + Math.floor(100 * (1 / 20) + 19 / 20 * param1);
         Main.preloader.progressBar.scaleX = Math.floor(100 * (1 / 20) + 19 / 20 * param1);
      }
      
      private static function initGame() : void
      {
         var _local_2:* = undefined;
         var unixTimestamp:uint = 0;
         try
         {
            while(SaveDataMigrations.postLoadMigrations.length > 0)
            {
               _local_2 = SaveDataMigrations.postLoadMigrations;
               _local_2[0]();
               SaveDataMigrations.postLoadMigrations.splice(0,1);
            }
         }
         catch(e:*)
         {
            SaveData.corrupted = true;
         }
         Stats.init();
         ItemsListData.init();
         try
         {
            MenuController.init();
         }
         catch(eMenuInit:Error)
         {
            GameFileLog.write("RL_BOOT","MenuController.init threw: " + eMenuInit + "\n" + eMenuInit.getStackTrace());
         }
         UnlockController.init();
         ROOT.loaderInfo.removeEventListener(Event.COMPLETE,ROOT.onRootLoadComplete);
         if(Main.preloader.parent)
         {
            Main.preloader.parent.removeChild(Main.preloader);
            Main.preloader = null;
         }
         if(Main.AUTHORIZED)
         {
            Main.setGameplayHz(30);
            Main.commitGameplayHz();
            ModAPI.rlBootstrapBridge();
            try
            {
               MenuController.showInitialMenu();
            }
            catch(eShowMenu:Error)
            {
               GameFileLog.write("RL_BOOT","showInitialMenu threw: " + eShowMenu + "\n" + eShowMenu.getStackTrace());
            }
         }
         else
         {
            MenuController.blockedMenu.show();
         }
         if(SaveData.corrupted)
         {
            MultiplayerManager.makeNotifier();
            MultiplayerManager.notify("Warning, save data has been corrupted and could not be recovered. Initializing with clean save file.");
            SaveData.corrupted = false;
         }
         ResourceManager.appendExpansionCostumes();
         try
         {
            m_sdk = new DiscordGameSDK();
            if(m_sdk)
            {
               m_sdk.initialize("1377619298104901703",{});
               try
               {
                  m_sdk.addEventListener("ON_ACTIVITY_JOIN_REQUEST",Main.handleDiscordJoinRequest);
               }
               catch(e:Error)
               {
               }
               try
               {
                  m_sdk.addEventListener("ON_ACTIVITY_INVITE",Main.handleDiscordInvite);
               }
               catch(e:Error)
               {
               }
               try
               {
                  m_sdk.addEventListener("ON_ACTIVITY_JOIN",Main.handleDiscordJoin);
               }
               catch(e:Error)
               {
               }
               m_sdkTimer = new Timer(1000);
               m_sdkTimer.addEventListener(TimerEvent.TIMER,Main.updateDiscordSDK);
               m_sdkTimer.start();
               unixTimestamp = uint(new Date().time / 1000);
               m_sdk.updateActivity({
                  "details":"Starting up",
                  "partyCurrentSize":0,
                  "partyMaxSize":0,
                  "timestampStart":unixTimestamp.toString()
               });
            }
         }
         catch(e:Error)
         {
         }
      }
      
      public static function get Root() : Main
      {
         return ROOT;
      }
      
      public static function getClassByName(param1:String) : Class
      {
         var _loc2_:Class = null;
         try
         {
            return getClassByAlias(param1);
         }
         catch(e:*)
         {
         }
         return _loc2_;
      }
      
      public static function getClassName(param1:*) : String
      {
         return getQualifiedClassName(param1);
      }
      
      public static function get DebugField() : TextField
      {
         return m_debugField;
      }
      
      public static function get Width() : Number
      {
         return m_width;
      }
      
      public static function get Height() : Number
      {
         return m_height;
      }
      
      public static function get DEBUG() : Boolean
      {
         return (Boolean(DEBUGCONST) || Boolean(m_lazyDebug)) && !FORCEDEBUGOFF;
      }
      
      public static function get LAZYDEBUG() : Boolean
      {
         if(PaletteMakerMenu.isSessionActive)
         {
            return true;
         }
         return m_lazyDebug;
      }
      
      public static function get RandCharList() : Vector.<CharacterData>
      {
         return m_randCharList;
      }
      
      public static function get RandMusicIndex() : int
      {
         return m_randMusicIndex;
      }
      
      public static function turnOffDebug() : void
      {
         FORCEDEBUGOFF = true;
      }
      
      private static function updateDiscordSDK(param1:TimerEvent) : void
      {
         var _loc2_:int = 0;
         if(GameController.stageData != null)
         {
            return;
         }
         if(m_sdk)
         {
            _loc2_ = int(getTimer());
            m_sdk.runCallbacks();
            HitchProbe.note("discord runCallbacks",getTimer() - _loc2_);
         }
      }
      
      public static function handleDiscordJoin(param1:DiscordEvent) : void
      {
         var joinData:Object = null;
         var e:DiscordEvent = param1;
         var joinSecret:String = e.data as String;
         if(!joinSecret || joinSecret.length == 0)
         {
            MultiplayerManager.notify("Invalid Discord invite data");
            return;
         }
         try
         {
            joinData = JSON.parse(joinSecret);
            m_pendingDiscordJoin = {
               "room_key":joinData.k,
               "room_code":joinData.c,
               "room_password":joinData.p || "",
               "room_capacity":joinData.m || 4,
               "timestamp":new Date().time
            };
            MultiplayerManager.notify("Discord invite received! Preparing to join room...");
            if(RBNet.OWNS_ONLINE)
            {
               m_pendingDiscordJoin = null;
               return;
            }
            if(!MultiplayerManager.Connected)
            {
               if(!MenuController.onlineMenu.isOnscreen())
               {
                  MenuController.disposeAllMenus();
                  MenuController.onlineMenu.show();
               }
            }
            else
            {
               processDiscordJoin();
            }
         }
         catch(error:Error)
         {
            MultiplayerManager.notify("Invalid Discord invite format: " + error.message);
         }
      }
      
      public static function handleDiscordJoinRequest(param1:DiscordEvent) : void
      {
         var data:Object = null;
         var uhm:OnlinePromptMenu = null;
         var evt:DiscordEvent = param1;
         try
         {
            data = JSON.parse(evt.data as String);
            uhm = MenuController.onlinePromptMenu;
            uhm.message = StringUtil.substitute("{0} from Discord wants to join your online lobby.\nAccept?",data.username);
            uhm.onAccept = Main.acceptDiscordJoinRequest;
            uhm.onDismiss = Main.rejectDiscordJoinRequest;
            uhm.data = Utils.cloneObject(data);
            if(!uhm.isOnscreen())
            {
               uhm.show();
            }
         }
         catch(error:Error)
         {
         }
      }
      
      public static function handleDiscordInvite(param1:DiscordEvent) : void
      {
         MultiplayerManager.notify("Discord invite sent!");
      }
      
      private static function acceptDiscordJoinRequest() : void
      {
         var _loc1_:OnlinePromptMenu = MenuController.onlinePromptMenu;
         if(Boolean(m_sdk) && Boolean(_loc1_.data) && Boolean(_loc1_.data.id))
         {
            m_sdk.sendRequestReply(_loc1_.data.id,1);
         }
         _loc1_.removeSelf();
      }
      
      private static function rejectDiscordJoinRequest() : void
      {
         var _loc1_:OnlinePromptMenu = MenuController.onlinePromptMenu;
         if(Boolean(m_sdk) && Boolean(_loc1_.data) && Boolean(_loc1_.data.id))
         {
            m_sdk.sendRequestReply(_loc1_.data.id,0);
         }
         _loc1_.removeSelf();
      }
      
      public static function processDiscordJoin() : void
      {
         var _loc1_:String = null;
         var _loc2_:String = null;
         var _loc3_:Object = null;
         if(Boolean(m_pendingDiscordJoin) && Boolean(MultiplayerManager.Connected))
         {
            _loc1_ = m_pendingDiscordJoin.room_key;
            _loc2_ = m_pendingDiscordJoin.room_password || "";
            _loc3_ = m_pendingDiscordJoin;
            m_pendingDiscordJoin = null;
            if(MenuController.pleaseWaitMenu)
            {
               MenuController.pleaseWaitMenu.show();
            }
            MultiplayerManager.notify("Requesting to join room from Discord invite...");
            MultiplayerManager.requestToJoinRoom(_loc1_,_loc2_);
         }
      }
      
      public static function get hasPendingDiscordJoin() : Boolean
      {
         return m_pendingDiscordJoin != null;
      }
      
      public static function clearPendingDiscordJoin() : void
      {
         m_pendingDiscordJoin = null;
      }
      
      private function onRootLoadProgress(param1:ProgressEvent) : void
      {
         var _loc2_:int = param1.bytesTotal == 0 ? 706780 : int(param1.bytesTotal);
         var _loc3_:Number = param1.bytesLoaded / _loc2_ * 100;
         if(_loc3_ > 100 || Boolean(isNaN(_loc3_)))
         {
            _loc3_ = 0;
         }
         Main.preloader.percentage = _loc3_;
         Main.preloader.pCent.text = Math.floor(_loc3_ * (1 / 20));
         Main.preloader.progressBar.scaleX = _loc3_ / 100 * (1 / 20);
      }
      
      protected function onRootLoadComplete(param1:Event) : void
      {
         ROOT.loaderInfo.removeEventListener(ProgressEvent.PROGRESS,ROOT.onRootLoadProgress);
         ROOT.loaderInfo.removeEventListener(Event.COMPLETE,ROOT.onRootLoadComplete);
         ResourceManager.queueRequiredResources();
         ResourceManager.load({
            "onprogress":resourceLoadProgress,
            "oncomplete":initGame
         });
      }
      
      private function resizeListener(param1:Event) : void
      {
      }
   }
}

