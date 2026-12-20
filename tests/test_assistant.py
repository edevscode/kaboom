"""Unit tests for DeeDee 2.0 Two-Way Conversational Program Assistant & Desktop Actions.

100% offline and non-destructive: uses temporary folders, mocked Win32 focus/clipboard/
SendInput hooks, and mocked Groq LLM connections. Never launches real apps, touches the
real clipboard, or sends real keystrokes.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
import ssl
import sys
import tempfile
from typing import Any, Optional
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaboom import winapi  # noqa: E402
from kaboom.remote import (  # noqa: E402
    assistant as asst_mod,
    config as cfg_mod,
    controller as ctrl_mod,
    desktop_actions as desk_mod,
    tts as tts_mod,
)


FAKE_BOT_TOKEN = "123456789:AAFakeTestTokenForDeeDeeAssistant1234"
FAKE_GROQ_KEY = "gsk_FakeGroqApiKeyForDeeDeeAssistant123456789"
OWNER_UID = 900001
OWNER_CID = 900001


class _DummyTg:
    def send_message(self, *args: object, **kwargs: object) -> int:
        return 101

    def edit_message_text(self, *args: object, **kwargs: object) -> bool:
        return True


class TestDesktopActions(unittest.TestCase):
    def test_app_key_normalization_and_project_folder_ranking(self) -> None:
        self.assertEqual(desk_mod.normalize_app_key("Antigravity IDE"), "antigravity")
        self.assertEqual(desk_mod.normalize_app_key("anti gravity"), "antigravity")
        self.assertEqual(desk_mod.normalize_app_key("VS Code"), "vscode")
        self.assertEqual(desk_mod.normalize_app_key("Google Chrome"), "chrome")
        self.assertIsNone(desk_mod.normalize_app_key("random_untrusted_tool"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "TrackQA-cleanup-recovery-20261031").mkdir()
            (root / "trackqa").mkdir()
            (root / "KABOOM").mkdir()
            (root / ".git").mkdir()
            nested = root / "workspace" / "my-api"
            nested.mkdir(parents=True)

            # Exact match beats longer prefix match
            found = desk_mod.find_project_folder("trackqa", search_dirs=[root])
            self.assertEqual(found, root / "trackqa")

            # Spoken spaces normalize cleanly
            found_spaced = desk_mod.find_project_folder("track qa", search_dirs=[root])
            self.assertEqual(found_spaced, root / "trackqa")

            # Nested depth-2 project discovery works
            found_nested = desk_mod.find_project_folder("my api", search_dirs=[root])
            self.assertEqual(found_nested, nested)

            # Hidden folders are never matched
            self.assertIsNone(desk_mod.find_project_folder(".git", search_dirs=[root]))

    def test_open_app_open_project_and_send_ai_prompt_with_mocked_win32(self) -> None:
        launched: list[tuple[list[str], Optional[str]]] = []

        def fake_launch(cmd: list[str], cwd: Optional[str]) -> None:
            launched.append((cmd, cwd))

        fake_ag = Path(r"C:\Fake\Antigravity IDE.exe")
        with mock.patch.object(desk_mod, "resolve_app_executable", return_value=fake_ag):
            res_app = desk_mod.open_application("antigravity", new_window=True, launch_fn=fake_launch)
            self.assertTrue(res_app.ok)
            self.assertEqual(launched[-1][0], [str(fake_ag), "--new-window"])

            with tempfile.TemporaryDirectory() as tmp:
                proj = Path(tmp) / "trackqa"
                proj.mkdir()
                res_proj = desk_mod.open_project_folder(
                    "trackqa",
                    app_name="antigravity",
                    new_window=False,
                    search_dirs=[Path(tmp)],
                    launch_fn=fake_launch,
                )
                self.assertTrue(res_proj.ok)
                self.assertEqual(res_proj.resolved_path, str(proj))
                self.assertEqual(launched[-1][0], [str(fake_ag), "--reuse-window", str(proj)])

        # send_prompt_to_ai_chat strictly requires foreground Antigravity, locates AI chat box,
        # focuses it even when cursor is elsewhere, copies Unicode text, pastes, and submits
        fake_ag_win = winapi.WindowInfo(
            hwnd=12345, pid=999, title="KABOOM - Antigravity IDE - paths.py", class_name="Chrome_WidgetWin_1",
            is_visible=True, is_enabled=True, owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        fake_chrome_win = winapi.WindowInfo(
            hwnd=67890, pid=888, title="GitHub - Google Chrome", class_name="Chrome_WidgetWin_1",
            is_visible=True, is_enabled=True, owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        fake_box = desk_mod.AIChatBoxInfo(
            hwnd=12345, name="Message input", rect=(980, 550, 1260, 595), has_focus=False, control_type=50003,
        )

        # Case 1: Cursor is inside paths.py, panel ALREADY visible -> locates & focuses chat box directly without Ctrl+L
        combos: list[list[int]] = []
        pasted: list[str] = []
        box_focused: list[tuple[int, str, str]] = []
        res_direct = desk_mod.send_prompt_to_ai_chat(
            "Explain the login flow",
            app_name="antigravity",
            shortcut="ctrl+l",
            submit=True,
            foreground_fn=lambda: fake_ag_win,
            proc_name_fn=lambda _pid: "antigravity ide.exe",
            chat_locator_fn=lambda _hwnd, _key: fake_box,
            chat_focus_fn=lambda hwnd, box, key: (box_focused.append((hwnd, box.name, key)) or True),
            clipboard_fn=lambda txt: (pasted.append(txt) or True),
            key_combo_fn=lambda vks: (combos.append(vks) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(res_direct.ok)
        self.assertEqual(box_focused, [(12345, "Message input", "antigravity")])
        self.assertEqual(pasted, ["Explain the login flow"])
        self.assertEqual(combos, [[desk_mod.VK_CONTROL, ord("V")], [desk_mod.VK_RETURN]])

        # Case 2: Chat panel currently closed inside Antigravity -> opens via Ctrl+1 -> Ctrl+0 -> Ctrl+L, then focuses & pastes
        loc_calls = {"n": 0}
        def locator_after_open(_hwnd: int, _key: str) -> Optional[desk_mod.AIChatBoxInfo]:
            loc_calls["n"] += 1
            return None if loc_calls["n"] == 1 else fake_box

        combos_open: list[list[int]] = []
        pasted_open: list[str] = []
        res_open_and_send = desk_mod.send_prompt_to_ai_chat(
            "Run diagnostics",
            app_name="antigravity",
            shortcut="ctrl+l",
            submit=True,
            foreground_fn=lambda: fake_ag_win,
            proc_name_fn=lambda _pid: "antigravity ide.exe",
            chat_locator_fn=locator_after_open,
            chat_focus_fn=lambda _hwnd, _box, _key: True,
            panel_toggle_state_fn=lambda _hwnd: None,
            clipboard_fn=lambda txt: (pasted_open.append(txt) or True),
            key_combo_fn=lambda vks: (combos_open.append(vks) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(res_open_and_send.ok)
        self.assertEqual(pasted_open, ["Run diagnostics"])
        self.assertEqual(
            combos_open,
            [
                [desk_mod.VK_CONTROL, ord("1")],
                [desk_mod.VK_CONTROL, ord("0")],
                [desk_mod.VK_CONTROL, ord("L")],
                [desk_mod.VK_CONTROL, ord("V")],
                [desk_mod.VK_RETURN],
            ],
        )

        # Case 3: Antigravity Agent panel toggle is OFF (0) -> uses Ctrl+Alt+B directly and polls until box mounts!
        toggle_calls = {"n": 0}
        def locator_after_toggle_agent(_hwnd: int, _key: str) -> Optional[desk_mod.AIChatBoxInfo]:
            toggle_calls["n"] += 1
            return None if toggle_calls["n"] < 3 else fake_box

        toggle_combos: list[list[int]] = []
        toggle_pasted: list[str] = []
        res_toggle_open = desk_mod.send_prompt_to_ai_chat(
            "Check live tests",
            app_name="antigravity",
            submit=True,
            foreground_fn=lambda: fake_ag_win,
            proc_name_fn=lambda _pid: "antigravity ide.exe",
            chat_locator_fn=locator_after_toggle_agent,
            chat_focus_fn=lambda _hwnd, _box, _key: True,
            panel_toggle_state_fn=lambda _hwnd: 0,
            clipboard_fn=lambda txt: (toggle_pasted.append(txt) or True),
            key_combo_fn=lambda vks: (toggle_combos.append(vks) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(res_toggle_open.ok)
        self.assertEqual(toggle_pasted, ["Check live tests"])
        self.assertEqual(
            toggle_combos,
            [
                [desk_mod.VK_CONTROL, desk_mod.VK_MENU, ord("B")],
                [desk_mod.VK_CONTROL, ord("V")],
                [desk_mod.VK_RETURN],
            ],
        )

        # Standalone open_ai_chat_panel also respects strict foreground + locates & focuses chat panel cleanly
        chat_combos: list[list[int]] = []
        open_calls = {"n": 0}
        def locator_for_open_cmd(_hwnd: int, _key: str) -> Optional[desk_mod.AIChatBoxInfo]:
            open_calls["n"] += 1
            return None if open_calls["n"] == 1 else fake_box

        res_chat = desk_mod.open_ai_chat_panel(
            app_name="antigravity",
            shortcut="ctrl+l",
            foreground_fn=lambda: fake_ag_win,
            proc_name_fn=lambda _pid: "antigravity ide.exe",
            chat_locator_fn=locator_for_open_cmd,
            chat_focus_fn=lambda _hwnd, _box, _key: True,
            panel_toggle_state_fn=lambda _hwnd: 1,
            key_combo_fn=lambda vks: (chat_combos.append(vks) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(res_chat.ok)
        self.assertEqual(
            chat_combos,
            [[desk_mod.VK_CONTROL, ord("1")], [desk_mod.VK_CONTROL, ord("0")], [desk_mod.VK_CONTROL, ord("L")]],
        )

        # STRICT REJECTION: Foreground is Google Chrome (not Antigravity) -> rejects BOTH prompt & open_chat without clipboard/keys!
        aborted_paste: list[str] = []
        aborted_combos: list[list[int]] = []
        res_chrome_reject = desk_mod.send_prompt_to_ai_chat(
            "Do not paste in Chrome!",
            foreground_fn=lambda: fake_chrome_win,
            proc_name_fn=lambda _pid: "chrome.exe",
            chat_locator_fn=lambda _hwnd, _key: fake_box,
            chat_focus_fn=lambda _hwnd, _box, _key: True,
            clipboard_fn=lambda txt: (aborted_paste.append(txt) or True),
            key_combo_fn=lambda vks: (aborted_combos.append(vks) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(res_chrome_reject.ok)
        self.assertIn("Google Chrome", res_chrome_reject.summary)
        self.assertEqual(aborted_paste, [])
        self.assertEqual(aborted_combos, [])

        res_chrome_open = desk_mod.open_ai_chat_panel(
            foreground_fn=lambda: fake_chrome_win,
            proc_name_fn=lambda _pid: "chrome.exe",
            chat_locator_fn=lambda _hwnd, _key: fake_box,
            chat_focus_fn=lambda _hwnd, _box, _key: True,
            key_combo_fn=lambda vks: (aborted_combos.append(vks) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(res_chrome_open.ok)
        self.assertIn("Google Chrome", res_chrome_open.summary)
        self.assertEqual(aborted_combos, [])

        # Missing foreground window (e.g. desktop / lock screen) cleanly rejects with zero clipboard/keys
        res_no_fg = desk_mod.send_prompt_to_ai_chat(
            "Hello",
            foreground_fn=lambda: None,
            clipboard_fn=lambda txt: (aborted_paste.append(txt) or True),
            key_combo_fn=lambda vks: (aborted_combos.append(vks) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(res_no_fg.ok)
        self.assertIn("No Antigravity window", res_no_fg.summary)
        self.assertEqual(aborted_paste, [])
        self.assertEqual(aborted_combos, [])

        # Safety guard: if UIA cannot locate chat box OR cannot focus chat box, NEVER copy or paste into open files!
        res_unlocated = desk_mod.send_prompt_to_ai_chat(
            "Do not touch my code file",
            foreground_fn=lambda: fake_ag_win,
            proc_name_fn=lambda _pid: "antigravity ide.exe",
            chat_locator_fn=lambda _hwnd, _key: None,
            panel_toggle_state_fn=lambda _hwnd: 1,
            clipboard_fn=lambda txt: (aborted_paste.append(txt) or True),
            key_combo_fn=lambda vks: (aborted_combos.append(vks) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(res_unlocated.ok)
        self.assertEqual(aborted_paste, [])

        aborted_combos.clear()
        res_box_focus_fail = desk_mod.send_prompt_to_ai_chat(
            "Do not touch my code file",
            foreground_fn=lambda: fake_ag_win,
            proc_name_fn=lambda _pid: "antigravity ide.exe",
            chat_locator_fn=lambda _hwnd, _key: fake_box,
            chat_focus_fn=lambda _hwnd, _box, _key: False,
            clipboard_fn=lambda txt: (aborted_paste.append(txt) or True),
            key_combo_fn=lambda vks: (aborted_combos.append(vks) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(res_box_focus_fail.ok)
        self.assertEqual(aborted_paste, [])
        self.assertEqual(aborted_combos, [])

        # Mid-flight switch to Chrome right before pasting aborts BEFORE sending Ctrl+V!
        fg_seq = [fake_ag_win, fake_ag_win, fake_ag_win, fake_chrome_win]
        mid_combos: list[list[int]] = []
        mid_paste: list[str] = []
        res_mid_switch = desk_mod.send_prompt_to_ai_chat(
            "Abort before paste",
            foreground_fn=lambda: fg_seq.pop(0) if fg_seq else fake_chrome_win,
            proc_name_fn=lambda pid: "antigravity ide.exe" if pid == 999 else "chrome.exe",
            chat_locator_fn=lambda _hwnd, _key: fake_box,
            chat_focus_fn=lambda _hwnd, _box, _key: True,
            clipboard_fn=lambda txt: (mid_paste.append(txt) or True),
            key_combo_fn=lambda vks: (mid_combos.append(vks) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(res_mid_switch.ok)
        self.assertEqual(mid_combos, [])

        # Non-IDE target app is strictly rejected even if requested directly
        res_non_ide = desk_mod.send_prompt_to_ai_chat(
            "Hello browser",
            app_name="chrome",
            foreground_fn=lambda: fake_chrome_win,
            proc_name_fn=lambda _pid: "chrome.exe",
            clipboard_fn=lambda txt: (aborted_paste.append(txt) or True),
            key_combo_fn=lambda vks: (aborted_combos.append(vks) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(res_non_ide.ok)
        self.assertEqual(aborted_paste, [])


class TestDeeDeeConversationalAssistant(unittest.TestCase):
    def test_full_multi_turn_program_assistant_dialogue(self) -> None:
        deedee = asst_mod.DeeDeeAssistant(
            assistant_name="DeeDee",
            owner_name="Tester",
            hostname="TEST-PC",
        )

        # Turn 1: Wake call -> warm personalized greeting
        t1 = deedee.respond("DeeDee")
        self.assertEqual(t1.action, "none")
        self.assertIn("Tester", t1.spoken_reply)
        self.assertIn("How may I help you", t1.spoken_reply)
        self.assertTrue(t1.continue_listening)

        # Turn 2: Open another Antigravity window
        t2 = deedee.respond("Can you open another Antigravity window?")
        self.assertEqual(t2.action, "open_app")
        self.assertEqual(t2.params["app"], "antigravity")
        self.assertTrue(t2.params["new_window"])
        self.assertIn("Antigravity", t2.spoken_reply)

        # Turn 3: Open project folder (even with Whisper missing word "open")
        t3 = deedee.respond("Now, can you the project folder named trackqa")
        self.assertEqual(t3.action, "open_project")
        self.assertEqual(t3.params["project"], "trackqa")
        self.assertEqual(t3.params["app"], "antigravity")
        self.assertIn("trackqa", t3.spoken_reply)

        # Turn 4: Open AI chat panel and type prompt
        t4 = deedee.respond('Can you open AI chat panel, and type this prompt "fix the unit tests"')
        self.assertEqual(t4.action, "send_ai_prompt")
        self.assertEqual(t4.params["prompt"], "fix the unit tests")
        self.assertEqual(t4.params["app"], "antigravity")

        # Even if user previously opened Chrome, AI chat actions target IDE ("antigravity") cleanly
        deedee.note_action_context(app="chrome")
        t4_after_chrome = deedee.respond('type this prompt "check tests"')
        self.assertEqual(t4_after_chrome.action, "send_ai_prompt")
        self.assertEqual(t4_after_chrome.params["app"], "antigravity")
        deedee.note_action_context(app="antigravity")

        # Turn 5: Farewell returns cleanly to Standby (awake=False)
        t6 = deedee.respond("Bye DeeDee")
        self.assertEqual(t6.action, "stop_conversation")
        self.assertFalse(t6.awake)
        self.assertTrue(t6.continue_listening)

        # Standby mode ignores background chatter without wake word, wakes on "DeeDee",
        # and still allows urgent shutdown cancellation without wake word
        ignored = deedee.respond("random TV chatter in background", require_wake_word=True)
        self.assertTrue(ignored.ignored)
        self.assertFalse(ignored.awake)
        self.assertEqual(ignored.spoken_reply, "")

        woke = deedee.respond("DeeDee", require_wake_word=True)
        self.assertFalse(woke.ignored)
        self.assertTrue(woke.awake)
        self.assertIn("How are you Tester", woke.spoken_reply)

        urgent_cancel = deedee.respond("cancel shutdown", busy_action="Rest Well", require_wake_word=True)
        self.assertFalse(urgent_cancel.ignored)
        self.assertEqual(urgent_cancel.action, "cancel")

        # TTS helper sanitizes emojis/markdown and validates RIFF WAV bytes
        self.assertEqual(tts_mod.sanitize_speech_text("⚡ **Hello** `world`! 🚀"), "Hello world!")
        import base64, subprocess
        fake_wav = b"RIFF" + b"\x00" * 44
        wav_out = tts_mod.synthesize_wav_bytes(
            "Hello Tester",
            runner=lambda _b64, _t: subprocess.CompletedProcess([], 0, stdout=base64.b64encode(fake_wav).decode(), stderr=""),
        )
        self.assertEqual(wav_out, fake_wav)

        # Phonetic Whisper variations ("Entigravity" & comma before folder name) still route cleanly
        deedee = asst_mod.DeeDeeAssistant(assistant_name="DeeDee", owner_name="Tester")
        r_enti = deedee.respond("open another Entigravity window")
        self.assertEqual(r_enti.action, "open_app")
        self.assertEqual(r_enti.params["app"], "antigravity")
        r_comma = deedee.respond("now open project folder, trackqa.")
        self.assertEqual(r_comma.action, "open_project")
        self.assertEqual(r_comma.params["project"], "trackqa")

    def test_llm_fallback_enforces_strict_action_allowlist_and_confirm_guard(self) -> None:
        scripted_llm_replies = [
            {"spoken_reply": "Python decorators wrap functions cleanly.", "action": "none", "params": {}},
            # Malicious/hallucinated shell action must be clamped safely to "none"
            {"spoken_reply": "Trying unsafe thing.", "action": "run_shell_cmd", "params": {"cmd": "del *"}},
            # LLM cannot force "confirm" when confirm_pending=False
            {"spoken_reply": "Shutting down.", "action": "confirm", "params": {}},
        ]

        class _FakeGroqConn:
            def __init__(self, host: str, port: int, timeout: float, ctx: ssl.SSLContext) -> None:
                pass

            def request(self, *args: object, **kwargs: object) -> None:
                self._item = scripted_llm_replies.pop(0)

            def getresponse(self) -> Any:
                resp = mock.Mock()
                resp.status = 200
                resp.read.return_value = json.dumps(
                    {"choices": [{"message": {"content": json.dumps(self._item)}}]}
                ).encode("utf-8")
                return resp

            def close(self) -> None:
                pass

        llm = asst_mod.GroqChatClient(api_key=FAKE_GROQ_KEY, connection_factory=_FakeGroqConn)
        deedee = asst_mod.DeeDeeAssistant(assistant_name="DeeDee", owner_name="Tester", llm_client=llm)

        r1 = deedee.respond("What is a Python decorator?")
        self.assertEqual(r1.action, "none")
        self.assertIn("decorators", r1.spoken_reply)

        r2 = deedee.respond("Do something weird")
        self.assertEqual(r2.action, "none")

        r3 = deedee.respond("Force confirm please", confirm_pending=False)
        self.assertEqual(r3.action, "none")

    def test_controller_hud_executes_chained_antigravity_workflow_with_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            logger = logging.getLogger(f"kaboom.test.asst.{id(self)}")
            logger.handlers.clear()
            logger.addHandler(logging.NullHandler())

            cfg = cfg_mod.RemoteConfig(
                bot_token=FAKE_BOT_TOKEN,
                authorized_user_id=OWNER_UID,
                authorized_chat_id=OWNER_CID,
                voice_assistant_name="DeeDee",
                owner_name="Tester",
            )
            open_app_mock = mock.Mock(
                return_value=desk_mod.DesktopActionResult(ok=True, summary="Opened Antigravity", app_canonical="antigravity")
            )
            open_proj_mock = mock.Mock(
                return_value=desk_mod.DesktopActionResult(
                    ok=True,
                    summary="Opened trackqa",
                    resolved_path=r"C:\Projects\trackqa",
                    app_canonical="antigravity",
                )
            )
            prompt_mock = mock.Mock(
                return_value=desk_mod.DesktopActionResult(ok=True, summary="Sent prompt", app_canonical="antigravity")
            )

            ctrl = ctrl_mod.KaboomRemoteController(
                config=cfg,
                client=_DummyTg(),  # type: ignore[arg-type]
                logger=logger,
                snapshot_path=tmp_dir / "snap.json",
                log_dir=tmp_dir,
                use_global_escape=False,
                hostname="TEST-PC",
                open_app_fn=open_app_mock,
                open_project_fn=open_proj_mock,
                send_ai_prompt_fn=prompt_mock,
            )

            r1 = ctrl.handle_hud_command("DeeDee", from_voice=True)
            self.assertIn("Tester", r1["spoken_reply"])
            self.assertTrue(r1["continue_listening"])

            r2 = ctrl.handle_hud_command("can you open another antigravity window", from_voice=True)
            open_app_mock.assert_called_once_with("antigravity", new_window=True)
            self.assertIn("Antigravity", r2["spoken_reply"])

            r3 = ctrl.handle_hud_command("now open the project folder named trackqa", from_voice=True)
            open_proj_mock.assert_called_once_with("trackqa", app_name="antigravity", new_window=False)
            self.assertEqual(r3["status"]["last_project"], "trackqa")

            r4 = ctrl.handle_hud_command('open AI chat panel and type this prompt "hello world"', from_voice=True)
            prompt_mock.assert_called_once()
            self.assertEqual(prompt_mock.call_args.args[0], "hello world")
            # Remembered project context from Turn 3 automatically passed to window matcher!
            self.assertEqual(prompt_mock.call_args.kwargs["project_hint"], "trackqa")
            self.assertIn("AI chat", r4["spoken_reply"])

    def test_one_task_at_a_time_remote_coding_workflow_with_speak_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            logger = logging.getLogger(f"kaboom.test.asst.step.{id(self)}")
            logger.handlers.clear()
            logger.addHandler(logging.NullHandler())

            cfg = cfg_mod.RemoteConfig(
                bot_token=FAKE_BOT_TOKEN,
                authorized_user_id=OWNER_UID,
                authorized_chat_id=OWNER_CID,
                voice_assistant_name="DeeDee",
                owner_name="Tester",
            )
            open_app_mock = mock.Mock(
                return_value=desk_mod.DesktopActionResult(ok=True, summary="Opened Antigravity", app_canonical="antigravity")
            )
            open_proj_mock = mock.Mock(
                return_value=desk_mod.DesktopActionResult(
                    ok=True,
                    summary="Opened trackqa",
                    resolved_path=r"C:\Projects\trackqa",
                    app_canonical="antigravity",
                )
            )
            open_chat_mock = mock.Mock(
                return_value=desk_mod.DesktopActionResult(
                    ok=True,
                    summary="Done! The chat panel is open in Antigravity. Ready for your prompt.",
                    app_canonical="antigravity",
                )
            )
            prompt_mock = mock.Mock(
                return_value=desk_mod.DesktopActionResult(
                    ok=True,
                    summary="Done! I sent your prompt to Antigravity's chat panel.",
                    app_canonical="antigravity",
                )
            )

            ctrl = ctrl_mod.KaboomRemoteController(
                config=cfg,
                client=_DummyTg(),  # type: ignore[arg-type]
                logger=logger,
                snapshot_path=tmp_dir / "snap.json",
                log_dir=tmp_dir,
                use_global_escape=False,
                hostname="TEST-PC",
                open_app_fn=open_app_mock,
                open_project_fn=open_proj_mock,
                open_chat_fn=open_chat_mock,
                send_ai_prompt_fn=prompt_mock,
            )

            # Task 1: "open antigravity" -> Speak FIRST, execute ONLY on execute_pending_hud_action!
            t1 = ctrl.handle_hud_command("open antigravity", from_voice=True, defer_execution=True)
            self.assertTrue(t1["pending_action_id"])
            self.assertIn("Antigravity", t1["spoken_reply"])
            open_app_mock.assert_not_called()
            t1_done = ctrl.execute_pending_hud_action(t1["pending_action_id"])
            self.assertTrue(t1_done["ok"])
            open_app_mock.assert_called_once_with("antigravity", new_window=True)
            self.assertIn("Done", t1_done["spoken_reply"])

            # Task 2: "open project folder track QA" -> Speak FIRST, then open project
            t2 = ctrl.handle_hud_command("open project folder track QA", from_voice=True, defer_execution=True)
            self.assertTrue(t2["pending_action_id"])
            open_proj_mock.assert_not_called()
            t2_done = ctrl.execute_pending_hud_action(t2["pending_action_id"])
            self.assertTrue(t2_done["ok"])
            open_proj_mock.assert_called_once_with("track QA", app_name="antigravity", new_window=False)
            self.assertEqual(t2_done["status"]["last_project"], "trackqa")

            # Task 3: "open chat panel" -> Standalone task, Speak FIRST, then open panel
            t3 = ctrl.handle_hud_command("open chat panel", from_voice=True, defer_execution=True)
            self.assertEqual(t3["action"], "open_chat_panel")
            self.assertTrue(t3["pending_action_id"])
            open_chat_mock.assert_not_called()
            t3_done = ctrl.execute_pending_hud_action(t3["pending_action_id"])
            self.assertTrue(t3_done["ok"])
            open_chat_mock.assert_called_once()
            self.assertEqual(open_chat_mock.call_args.kwargs["project_hint"], "trackqa")

            # Task 4a: "type this prompt" -> DeeDee asks "Okay Tester, what's your prompt?"
            t4a = ctrl.handle_hud_command("type this prompt", from_voice=True, defer_execution=True)
            self.assertEqual(t4a["action"], "await_prompt")
            self.assertEqual(t4a["pending_action_id"], "")
            self.assertTrue(t4a["expecting_long_speech"])
            self.assertIn("what's your prompt", t4a["spoken_reply"].lower())

            # Task 4b: Dictated coding prompt -> Speak FIRST, then ALWAYS focus chat panel (open_panel=True) cleanly!
            t4b = ctrl.handle_hud_command("Fix the login bug in auth.py", from_voice=True, defer_execution=True)
            self.assertEqual(t4b["action"], "send_ai_prompt")
            self.assertTrue(t4b["pending_action_id"])
            prompt_mock.assert_not_called()
            t4b_done = ctrl.execute_pending_hud_action(t4b["pending_action_id"])
            self.assertTrue(t4b_done["ok"])
            prompt_mock.assert_called_once()
            self.assertEqual(prompt_mock.call_args.args[0], "Fix the login bug in auth.py")
            self.assertTrue(prompt_mock.call_args.kwargs["open_panel"])
            self.assertIn("prompt has been sent", t4b_done["spoken_reply"].lower())

            # Cancel during awaiting_prompt clears prompt state cleanly
            t_ask = ctrl.handle_hud_command("kung naka open na, type this prompt", from_voice=True, defer_execution=True)
            self.assertEqual(t_ask["action"], "await_prompt")
            t_cancel = ctrl.handle_hud_command("cancel", from_voice=True, defer_execution=True)
            self.assertEqual(t_cancel["action"], "none")
            self.assertIn("cancelled", t_cancel["spoken_reply"].lower())
            self.assertEqual(prompt_mock.call_count, 1)

            # Direct short project open ("open trackqa") also routes to open_project
            t_short = ctrl.handle_hud_command("open trackqa", from_voice=True, defer_execution=True)
            self.assertEqual(t_short["action"], "open_project")

            # Status speaks real PC status aloud
            t_st = ctrl.handle_hud_command("status", from_voice=True, defer_execution=True)
            self.assertIn("online and ready", t_st["spoken_reply"].lower())

    def test_strict_standby_15s_prompt_collector_add_more_and_close_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            logger = logging.getLogger(f"kaboom.test.asst.strict.{id(self)}")
            logger.handlers.clear()
            logger.addHandler(logging.NullHandler())

            # Create dynamic folders in temp dir to verify dynamic discovery & fuzzy match
            (tmp_dir / "portfolio-site").mkdir()
            (tmp_dir / "trackqa").mkdir()
            self.assertEqual(
                desk_mod.find_project_folder("portfolio site", search_dirs=[tmp_dir]),
                tmp_dir / "portfolio-site",
            )
            # Fuzzy fallback handles single-letter Whisper slip ("truck QA" -> "trackqa")
            self.assertEqual(
                desk_mod.find_project_folder("truck QA", search_dirs=[tmp_dir]),
                tmp_dir / "trackqa",
            )
            names = desk_mod.list_available_project_folder_names(search_dirs=[tmp_dir])
            self.assertIn("portfolio-site", names)
            self.assertIn("trackqa", names)

            # Verify winapi.enumerate_windows exists (regression guard for AttributeError)
            self.assertTrue(hasattr(desk_mod.winapi, "enumerate_windows"))

            # Verify close_current_window protects shell/desktop and closes real user windows via WM_CLOSE
            shell_win = desk_mod.winapi.WindowInfo(
                hwnd=111, pid=999999, title="Program Manager", class_name="Progman",
                is_visible=True, is_enabled=True, owner_hwnd=0, is_cloaked=False, ex_style=0,
            )
            post_mock = mock.Mock(return_value=True)
            res_shell = desk_mod.close_current_window(
                foreground_fn=lambda: shell_win,
                proc_name_fn=lambda _p: "explorer.exe",
                post_close_fn=post_mock,
            )
            self.assertFalse(res_shell.ok)
            post_mock.assert_not_called()

            app_win = desk_mod.winapi.WindowInfo(
                hwnd=222, pid=999998, title="portfolio-site - Antigravity IDE", class_name="Chrome_WidgetWin_1",
                is_visible=True, is_enabled=True, owner_hwnd=0, is_cloaked=False, ex_style=0,
            )
            res_close = desk_mod.close_current_window(
                foreground_fn=lambda: app_win,
                proc_name_fn=lambda _p: "antigravity ide.exe",
                post_close_fn=post_mock,
            )
            self.assertTrue(res_close.ok)
            post_mock.assert_called_once_with(222)

            cfg = cfg_mod.RemoteConfig(
                bot_token=FAKE_BOT_TOKEN,
                authorized_user_id=OWNER_UID,
                authorized_chat_id=OWNER_CID,
                voice_assistant_name="DeeDee",
                owner_name="Tester",
            )
            close_mock = mock.Mock(
                return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! Closed Antigravity.")
            )
            prompt_mock = mock.Mock(
                return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! Sent prompt.", app_canonical="antigravity")
            )
            ctrl = ctrl_mod.KaboomRemoteController(
                config=cfg,
                client=_DummyTg(),  # type: ignore[arg-type]
                logger=logger,
                snapshot_path=tmp_dir / "snap.json",
                log_dir=tmp_dir,
                use_global_escape=False,
                hostname="TEST-PC",
                close_window_fn=close_mock,
                send_ai_prompt_fn=prompt_mock,
            )

            # Strict keyword-only Standby ignores random background speech completely!
            for chatter in [
                "I have no other work to do.",
                "We're going to do the first part.",
                "Yeah, you should be there.",
                "open the door please",
            ]:
                r_chatter = ctrl.handle_hud_command(
                    chatter,
                    from_voice=True,
                    require_wake_word=True,
                    defer_execution=True,
                    strict_keywords=True,
                    multi_chunk_prompt=True,
                )
                self.assertTrue(r_chatter["ignored"], f"Must ignore background chatter: {chatter!r}")
                self.assertEqual(r_chatter["spoken_reply"], "")

            # Exact command "close current window" triggers Speak-First -> execute!
            r_cw = ctrl.handle_hud_command(
                "close current window",
                from_voice=True,
                require_wake_word=True,
                defer_execution=True,
                strict_keywords=True,
                multi_chunk_prompt=True,
            )
            self.assertFalse(r_cw["ignored"])
            self.assertEqual(r_cw["action"], "close_window")
            self.assertTrue(r_cw["pending_action_id"])
            close_mock.assert_not_called()
            r_cw_done = ctrl.execute_pending_hud_action(r_cw["pending_action_id"])
            self.assertTrue(r_cw_done["ok"])
            close_mock.assert_called_once()

            # Multi-chunk 15s prompt collector flow:
            # 1. "type this prompt" -> asks "Okay Tester, what's your prompt?"
            p1 = ctrl.handle_hud_command(
                "type this prompt",
                from_voice=True,
                require_wake_word=True,
                defer_execution=True,
                strict_keywords=True,
                multi_chunk_prompt=True,
            )
            self.assertEqual(p1["action"], "await_prompt")
            self.assertEqual(p1["prompt_mode"], "collecting")
            self.assertFalse(p1["prompt_has_text"])

            # 2. User says "Hello" -> appended silently (no interruption yet!)
            p2 = ctrl.handle_hud_command(
                "Hello",
                from_voice=True,
                require_wake_word=False,
                defer_execution=True,
                strict_keywords=True,
                multi_chunk_prompt=True,
            )
            self.assertEqual(p2["action"], "prompt_append")
            self.assertEqual(p2["spoken_reply"], "")
            self.assertEqual(p2["prompt_mode"], "collecting")
            self.assertTrue(p2["prompt_has_text"])
            prompt_mock.assert_not_called()

            # 3. After 15s idle -> DeeDee asks "Do you have anything else to add to your prompt?"
            p_idle = ctrl.handle_hud_prompt_idle()
            self.assertEqual(p_idle["action"], "prompt_confirm")
            self.assertEqual(p_idle["prompt_mode"], "confirming")
            self.assertIn("anything else to add", p_idle["spoken_reply"].lower())

            # 4. User says "Yes" -> resumes collecting, adds chunk 2, 15s idle asks again
            p_yes = ctrl.handle_hud_command(
                "Yes",
                from_voice=True,
                require_wake_word=False,
                defer_execution=True,
                strict_keywords=True,
                multi_chunk_prompt=True,
            )
            self.assertEqual(p_yes["prompt_mode"], "collecting")
            p_chunk2 = ctrl.handle_hud_command(
                "fix the login bug",
                from_voice=True,
                require_wake_word=False,
                defer_execution=True,
                strict_keywords=True,
                multi_chunk_prompt=True,
            )
            self.assertEqual(p_chunk2["action"], "prompt_append")
            p_idle2 = ctrl.handle_hud_prompt_idle()
            self.assertEqual(p_idle2["prompt_mode"], "confirming")

            # 5. User says "No" -> Speak-First ("Okay Tester, I will now type and send your prompt.") -> executes FULL combined prompt!
            p_send = ctrl.handle_hud_command(
                "No",
                from_voice=True,
                require_wake_word=False,
                defer_execution=True,
                strict_keywords=True,
                multi_chunk_prompt=True,
            )
            self.assertEqual(p_send["action"], "send_ai_prompt")
            self.assertTrue(p_send["pending_action_id"])
            self.assertIn("type and send your prompt", p_send["spoken_reply"].lower())
            prompt_mock.assert_not_called()

            p_exec = ctrl.execute_pending_hud_action(p_send["pending_action_id"])
            self.assertTrue(p_exec["ok"])
            prompt_mock.assert_called_once()
            self.assertEqual(prompt_mock.call_args.args[0], "Hello fix the login bug")
            self.assertTrue(prompt_mock.call_args.kwargs["open_panel"])

            # 6. Auto-confirm standalone "that's all" / "that's it" skips 15s wait & "anything else?"!
            prompt_mock.reset_mock()
            ctrl.handle_hud_command(
                "type this prompt", from_voice=True, require_wake_word=True,
                defer_execution=True, strict_keywords=True, multi_chunk_prompt=True,
            )
            ctrl.handle_hud_command(
                "Refactor the auth middleware", from_voice=True, require_wake_word=False,
                defer_execution=True, strict_keywords=True, multi_chunk_prompt=True,
            )
            ac1 = ctrl.handle_hud_command(
                "that's all", from_voice=True, require_wake_word=False,
                defer_execution=True, strict_keywords=True, multi_chunk_prompt=True,
            )
            self.assertEqual(ac1["action"], "send_ai_prompt")
            self.assertEqual(ac1["prompt_mode"], "idle")
            self.assertTrue(ac1["pending_action_id"])
            ctrl.execute_pending_hud_action(ac1["pending_action_id"])
            prompt_mock.assert_called_once()
            self.assertEqual(prompt_mock.call_args.args[0], "Refactor the auth middleware")

            # 7. Trailing "that's it" at end of sentence strips the marker and auto-confirms immediately!
            prompt_mock.reset_mock()
            ctrl.handle_hud_command(
                "type this prompt", from_voice=True, require_wake_word=True,
                defer_execution=True, strict_keywords=True, multi_chunk_prompt=True,
            )
            ac2 = ctrl.handle_hud_command(
                "Add unit tests for login, that's it.", from_voice=True, require_wake_word=False,
                defer_execution=True, strict_keywords=True, multi_chunk_prompt=True,
            )
            self.assertEqual(ac2["action"], "send_ai_prompt")
            self.assertEqual(ac2["prompt_mode"], "idle")
            self.assertTrue(ac2["pending_action_id"])
            ctrl.execute_pending_hud_action(ac2["pending_action_id"])
            prompt_mock.assert_called_once()
            self.assertEqual(prompt_mock.call_args.args[0], "Add unit tests for login")

            # 8. Inline "type this prompt hello, that's all" strips "that's all" and auto-confirms immediately!
            prompt_mock.reset_mock()
            ac3 = ctrl.handle_hud_command(
                "type this prompt hello, that's all", from_voice=True, require_wake_word=True,
                defer_execution=True, strict_keywords=True, multi_chunk_prompt=True,
            )
            self.assertEqual(ac3["action"], "send_ai_prompt")
            self.assertTrue(ac3["pending_action_id"])
            ctrl.execute_pending_hud_action(ac3["pending_action_id"])
            prompt_mock.assert_called_once()
            self.assertEqual(prompt_mock.call_args.args[0], "hello")

    def test_switch_window_switch_tab_and_close_tab_workflows(self) -> None:
        # 1. Desktop actions: switch_window (named, multi-window app cycle, next/previous)
        w_kaboom = desk_mod.winapi.WindowInfo(
            hwnd=1001, pid=5001, title="KABOOM - Antigravity IDE - paths.py", class_name="Chrome_WidgetWin_1",
            is_visible=True, is_enabled=True, owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        w_armarium = desk_mod.winapi.WindowInfo(
            hwnd=1002, pid=5001, title="Armarium - Antigravity IDE - main.tsx", class_name="Chrome_WidgetWin_1",
            is_visible=True, is_enabled=True, owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        w_chrome = desk_mod.winapi.WindowInfo(
            hwnd=1003, pid=5002, title="GitHub - Google Chrome", class_name="Chrome_WidgetWin_1",
            is_visible=True, is_enabled=True, owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        all_wins = [w_kaboom, w_armarium, w_chrome]
        proc_map = {5001: "antigravity ide.exe", 5002: "chrome.exe"}
        focused: list[int] = []

        # Switch by project name ("Armarium")
        r_arm = desk_mod.switch_window(
            target="Armarium",
            enum_windows_fn=lambda: all_wins,
            foreground_fn=lambda: w_kaboom,
            proc_name_fn=lambda p: proc_map[p],
            focus_fn=lambda h: (focused.append(h), True)[1],
        )
        self.assertTrue(r_arm.ok)
        self.assertEqual(focused[-1], 1002)
        self.assertEqual(r_arm.app_canonical, "antigravity")
        self.assertEqual(r_arm.resolved_path, "Armarium")

        # Switch to "antigravity" when KABOOM (Antigravity) is already foreground -> switches to OTHER Antigravity window!
        r_ag = desk_mod.switch_window(
            target="antigravity",
            enum_windows_fn=lambda: all_wins,
            foreground_fn=lambda: w_kaboom,
            proc_name_fn=lambda p: proc_map[p],
            focus_fn=lambda h: (focused.append(h), True)[1],
        )
        self.assertTrue(r_ag.ok)
        self.assertEqual(focused[-1], 1002)

        # Cycle next window (from index 0 -> index 1) and previous window (index 0 -> index 2)
        r_next = desk_mod.switch_window(
            direction="next",
            enum_windows_fn=lambda: all_wins,
            foreground_fn=lambda: w_kaboom,
            proc_name_fn=lambda p: proc_map[p],
            focus_fn=lambda h: (focused.append(h), True)[1],
        )
        self.assertTrue(r_next.ok)
        self.assertEqual(focused[-1], 1002)

        r_prev = desk_mod.switch_window(
            direction="previous",
            enum_windows_fn=lambda: all_wins,
            foreground_fn=lambda: w_kaboom,
            proc_name_fn=lambda p: proc_map[p],
            focus_fn=lambda h: (focused.append(h), True)[1],
        )
        self.assertTrue(r_prev.ok)
        self.assertEqual(focused[-1], 1003)

        # 2. Desktop actions: switch_tab (Ctrl+PgDn, Ctrl+PgUp, Alt+N in IDE, Ctrl+N in Chrome) & close_current_tab (Ctrl+W)
        combos: list[list[int]] = []
        r_tnext = desk_mod.switch_tab(
            direction="next",
            foreground_fn=lambda: w_kaboom,
            proc_name_fn=lambda p: proc_map[p],
            key_combo_fn=lambda vks: (combos.append(vks), True)[1],
        )
        self.assertTrue(r_tnext.ok)
        self.assertEqual(combos[-1], [desk_mod.VK_CONTROL, desk_mod.VK_NEXT])

        r_tprev = desk_mod.switch_tab(
            direction="previous",
            foreground_fn=lambda: w_kaboom,
            proc_name_fn=lambda p: proc_map[p],
            key_combo_fn=lambda vks: (combos.append(vks), True)[1],
        )
        self.assertTrue(r_tprev.ok)
        self.assertEqual(combos[-1], [desk_mod.VK_CONTROL, desk_mod.VK_PRIOR])

        # Tab number in Antigravity IDE uses Alt+2; in Chrome uses Ctrl+2
        desk_mod.switch_tab(
            tab_number=2,
            foreground_fn=lambda: w_kaboom,
            proc_name_fn=lambda p: proc_map[p],
            key_combo_fn=lambda vks: (combos.append(vks), True)[1],
        )
        self.assertEqual(combos[-1], [desk_mod.VK_MENU, ord("2")])

        desk_mod.switch_tab(
            tab_number=2,
            foreground_fn=lambda: w_chrome,
            proc_name_fn=lambda p: proc_map[p],
            key_combo_fn=lambda vks: (combos.append(vks), True)[1],
        )
        self.assertEqual(combos[-1], [desk_mod.VK_CONTROL, ord("2")])

        r_ctab = desk_mod.close_current_tab(
            foreground_fn=lambda: w_chrome,
            proc_name_fn=lambda p: proc_map[p],
            key_combo_fn=lambda vks: (combos.append(vks), True)[1],
        )
        self.assertTrue(r_ctab.ok)
        self.assertEqual(combos[-1], [desk_mod.VK_CONTROL, ord("W")])

        # 3. Controller Speak-First voice routing + active project context sync
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            logger = logging.getLogger(f"kaboom.test.asst.switch.{id(self)}")
            logger.handlers.clear()
            logger.addHandler(logging.NullHandler())
            cfg = cfg_mod.RemoteConfig(
                bot_token=FAKE_BOT_TOKEN,
                authorized_user_id=OWNER_UID,
                authorized_chat_id=OWNER_CID,
                voice_assistant_name="DeeDee",
                owner_name="Tester",
            )
            sw_mock = mock.Mock(
                return_value=desk_mod.DesktopActionResult(
                    ok=True, summary="Done! Switched to Armarium in Antigravity.",
                    resolved_path="Armarium", app_canonical="antigravity",
                )
            )
            tab_mock = mock.Mock(
                return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! Switched to tab 2.")
            )
            ctab_mock = mock.Mock(
                return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! Closed the current tab.")
            )
            ctrl = ctrl_mod.KaboomRemoteController(
                config=cfg,
                client=_DummyTg(),  # type: ignore[arg-type]
                logger=logger,
                snapshot_path=tmp_dir / "snap.json",
                log_dir=tmp_dir,
                use_global_escape=False,
                hostname="TEST-PC",
                switch_window_fn=sw_mock,
                switch_tab_fn=tab_mock,
                close_tab_fn=ctab_mock,
            )

            # "switch to Armarium" -> Speak-First -> executes -> updates last_project to Armarium!
            t_sw = ctrl.handle_hud_command(
                "switch to Armarium", from_voice=True, require_wake_word=True,
                defer_execution=True, strict_keywords=True,
            )
            self.assertEqual(t_sw["action"], "switch_window")
            self.assertTrue(t_sw["pending_action_id"])
            sw_mock.assert_not_called()
            t_sw_done = ctrl.execute_pending_hud_action(t_sw["pending_action_id"])
            self.assertTrue(t_sw_done["ok"])
            sw_mock.assert_called_once_with(target="Armarium", direction="next")
            self.assertEqual(t_sw_done["status"]["last_project"], "Armarium")

            # "switch to tab 2" and comma-paused Whisper variants ("Switch, TAB, 2.") route cleanly
            t_t2 = ctrl.handle_hud_command(
                "switch to tab 2", from_voice=True, require_wake_word=True,
                defer_execution=True, strict_keywords=True,
            )
            self.assertEqual(t_t2["action"], "switch_tab")
            ctrl.execute_pending_hud_action(t_t2["pending_action_id"])
            self.assertEqual(tab_mock.call_args.kwargs["tab_number"], 2)

            t_t2_comma = ctrl.handle_hud_command(
                "Switch, TAB, 2.", from_voice=True, require_wake_word=True,
                defer_execution=True, strict_keywords=True,
            )
            self.assertEqual(t_t2_comma["action"], "switch_tab")
            ctrl.execute_pending_hud_action(t_t2_comma["pending_action_id"])
            self.assertEqual(tab_mock.call_args.kwargs["tab_number"], 2)

            # Whisper comma pauses / repeated ask-prompt ("Type, This Prompt." / "Type this prompt, type this prompt.")
            deedee_comma = asst_mod.DeeDeeAssistant(assistant_name="DeeDee", owner_name="Tester")
            r_ask1 = deedee_comma.respond("Type, This Prompt.", strict_keywords=True, multi_chunk_prompt=True)
            self.assertEqual(r_ask1.action, "await_prompt")
            deedee_comma.respond("cancel", strict_keywords=True, multi_chunk_prompt=True)
            r_ask2 = deedee_comma.respond(
                "Type this prompt, type this prompt.", strict_keywords=True, multi_chunk_prompt=True
            )
            self.assertEqual(r_ask2.action, "await_prompt")

            # "previous tab", "next tab", and comma-paused "Switch, Tab."
            t_tp = ctrl.handle_hud_command(
                "previous tab", from_voice=True, require_wake_word=True,
                defer_execution=True, strict_keywords=True,
            )
            self.assertEqual(t_tp["action"], "switch_tab")
            ctrl.execute_pending_hud_action(t_tp["pending_action_id"])
            self.assertEqual(tab_mock.call_args.kwargs["direction"], "previous")

            t_tc = ctrl.handle_hud_command(
                "Switch, Tab.", from_voice=True, require_wake_word=True,
                defer_execution=True, strict_keywords=True,
            )
            self.assertEqual(t_tc["action"], "switch_tab")
            ctrl.execute_pending_hud_action(t_tc["pending_action_id"])
            self.assertEqual(tab_mock.call_args.kwargs["direction"], "next")

            # Pronunciation-tolerant & fuzzy command recognition for real Whisper accent slips
            d_fuzzy = asst_mod.DeeDeeAssistant(assistant_name="DeeDee", owner_name="Tester")
            self.assertEqual(
                d_fuzzy.respond("Sweet, you window.", strict_keywords=True).action,
                "switch_window",
            )
            self.assertEqual(
                d_fuzzy.respond("Switch Time.", strict_keywords=True).action,
                "switch_tab",
            )
            self.assertEqual(
                d_fuzzy.respond("Switchtam, Switchtam.", strict_keywords=True).action,
                "switch_tab",
            )
            r_tab2 = d_fuzzy.respond("Switch the tab to.", strict_keywords=True)
            self.assertEqual(r_tab2.action, "switch_tab")
            self.assertEqual(r_tab2.params.get("tab_number"), 2)

            r_tab5 = d_fuzzy.respond("Switched to dev vibe.", strict_keywords=True)
            self.assertEqual(r_tab5.action, "switch_tab")
            self.assertEqual(r_tab5.params.get("tab_number"), 5)

            r_sw_ag = d_fuzzy.respond("Switched Antigravity.", strict_keywords=True)
            self.assertEqual(r_sw_ag.action, "switch_window")
            self.assertEqual(r_sw_ag.params.get("target"), "antigravity")

            r_fuzzy_prompt = d_fuzzy.respond("Tight this prompt", strict_keywords=True)
            self.assertEqual(r_fuzzy_prompt.action, "await_prompt")
            d_fuzzy.respond("cancel", strict_keywords=True)

            r_fuzzy_chat = d_fuzzy.respond("Open chat funnel", strict_keywords=True)
            self.assertEqual(r_fuzzy_chat.action, "open_chat_panel")

            # Chrome phonetic fallback in switch_window ("ProM" and "Pro" -> Chrome)
            self.assertEqual(desk_mod.normalize_app_key("ProM"), "chrome")
            r_pro = desk_mod.switch_window(
                target="Pro",
                enum_windows_fn=lambda: [w_kaboom, w_chrome],
                foreground_fn=lambda: w_kaboom,
                proc_name_fn=lambda p: proc_map[p],
                focus_fn=lambda _h: True,
            )
            self.assertTrue(r_pro.ok)
            self.assertEqual(r_pro.app_canonical, "chrome")

            # Background chatter & destructive near-homophones MUST remain safely ignored
            self.assertTrue(
                d_fuzzy.respond(
                    "International Banking, and was fluent in German and French.",
                    strict_keywords=True,
                ).ignored
            )
            self.assertTrue(d_fuzzy.respond("Best well.", strict_keywords=True).ignored)

            # "close current tab"
            t_ct = ctrl.handle_hud_command(
                "close current tab", from_voice=True, require_wake_word=True,
                defer_execution=True, strict_keywords=True,
            )
            self.assertEqual(t_ct["action"], "close_tab")
            ctrl.execute_pending_hud_action(t_ct["pending_action_id"])
            ctab_mock.assert_called_once()

    def test_unlimited_website_resolution_and_chrome_launch(self) -> None:
        # 1. Fast-path known shortcuts (including Spotify -> Chrome Web!)
        self.assertEqual(
            desk_mod.resolve_website_url("spotify", dns_check_fn=lambda _h: False),
            ("https://open.spotify.com", "Spotify", "shortcut"),
        )
        self.assertEqual(
            desk_mod.resolve_website_url("youtube", dns_check_fn=lambda _h: False),
            ("https://www.youtube.com", "YouTube", "shortcut"),
        )
        self.assertEqual(
            desk_mod.resolve_website_url("onlinejobs.ph", dns_check_fn=lambda _h: False),
            ("https://www.onlinejobs.ph", "OnlineJobs.ph", "shortcut"),
        )
        self.assertEqual(
            desk_mod.resolve_website_url("online jobs dot ph", dns_check_fn=lambda _h: False),
            ("https://www.onlinejobs.ph", "OnlineJobs.ph", "shortcut"),
        )

        # 2. Explicit non-shortcut dotted domains (direct DNS verified)
        self.assertEqual(
            desk_mod.resolve_website_url("customsite.ph", dns_check_fn=lambda h: h == "customsite.ph"),
            ("https://customsite.ph", "customsite.ph", "direct"),
        )
        self.assertEqual(
            desk_mod.resolve_website_url("my brand dot io", dns_check_fn=lambda h: h == "mybrand.io"),
            ("https://mybrand.io", "mybrand.io", "direct"),
        )

        # 3. Unlimited multi-TLD DNS probe for any uncatalogued existing site
        self.assertEqual(
            desk_mod.resolve_website_url("animepahe", dns_check_fn=lambda h: h == "animepahe.org"),
            ("https://animepahe.org", "animepahe.org", "dns_resolved"),
        )

        # 4. Safe Google Search fallback for unresolvable or multi-word queries + force_search
        url_fb, lbl_fb, mode_fb = desk_mod.resolve_website_url(
            "lofi girl study beats", dns_check_fn=lambda _h: False
        )
        self.assertEqual(mode_fb, "google_search")
        self.assertEqual(url_fb, "https://www.google.com/search?q=lofi+girl+study+beats")
        self.assertEqual(lbl_fb, "lofi girl study beats")

        url_fs, _lbl_fs, mode_fs = desk_mod.resolve_website_url(
            "youtube", dns_check_fn=lambda _h: True, force_search=True
        )
        self.assertEqual(mode_fs, "google_search")
        self.assertIn("google.com/search?q=youtube", url_fs)

        # 5. Dangerous schemes, localhost, and raw IP literals NEVER pass through directly
        for unsafe in ("javascript:alert(1)", "file:///C:/Windows/System32", "localhost", "127.0.0.1"):
            u_safe, _l, m_safe = desk_mod.resolve_website_url(unsafe, dns_check_fn=lambda _h: True)
            self.assertEqual(m_safe, "google_search", f"Unsafe input must fallback to search: {unsafe!r}")
            self.assertTrue(u_safe.startswith("https://www.google.com/search?q="))

        # 6. open_website launches Chrome WITHOUT --new-window so it opens cleanly as a new tab
        launched: list[tuple[list[str], str | None]] = []
        fake_chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        res_spot = desk_mod.open_website(
            "spotify",
            browser_resolver=lambda k: fake_chrome if k == "chrome" else None,
            launch_fn=lambda argv, cwd: launched.append((argv, cwd)),
            dns_check_fn=lambda _h: False,
        )
        self.assertTrue(res_spot.ok)
        self.assertEqual(res_spot.app_canonical, "chrome")
        self.assertEqual(res_spot.resolved_path, "https://open.spotify.com")
        self.assertEqual(launched[0][0], [str(fake_chrome), "https://open.spotify.com"])
        self.assertNotIn("--new-window", launched[0][0])

        # 7. open_application("spotify") also falls back to Spotify Web in Chrome when desktop app is absent
        with mock.patch.object(desk_mod, "resolve_app_executable", side_effect=lambda k: fake_chrome if k == "chrome" else None):
            res_app_spot = desk_mod.open_application(
                "spotify",
                launch_fn=lambda argv, cwd: launched.append((argv, cwd)),
            )
            self.assertTrue(res_app_spot.ok)
            self.assertEqual(res_app_spot.resolved_path, "https://open.spotify.com")

    def test_universal_media_play_pause_three_layer_engine(self) -> None:
        # Accessible button classification (ignores autoplay, playlist, Play Store, etc.)
        self.assertEqual(desk_mod._classify_media_button_name("Play"), "play")
        self.assertEqual(desk_mod._classify_media_button_name("Play (k)"), "play")
        self.assertEqual(desk_mod._classify_media_button_name("Play video"), "play")
        self.assertEqual(desk_mod._classify_media_button_name("Resume"), "play")
        self.assertEqual(desk_mod._classify_media_button_name("Pause"), "pause")
        self.assertEqual(desk_mod._classify_media_button_name("Pause (k)"), "pause")
        self.assertEqual(desk_mod._classify_media_button_name("Next (SHIFT+n)"), "next")
        self.assertEqual(desk_mod._classify_media_button_name("Previous track"), "previous")
        for ignored_btn in (
            "Autoplay is on",
            "Add to playlist",
            "Google Play Store",
            "Display settings",
            "Replay",
            "Play next in queue",
        ):
            self.assertIsNone(desk_mod._classify_media_button_name(ignored_btn), f"Must ignore {ignored_btn!r}")

        w_chrome_yt = desk_mod.winapi.WindowInfo(
            hwnd=501, pid=4001, title="Lofi Beats - YouTube - Google Chrome",
            class_name="Chrome_WidgetWin_1", is_visible=True, is_enabled=True,
            owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        w_chrome_tt = desk_mod.winapi.WindowInfo(
            hwnd=502, pid=4001, title="TikTok - Make Your Day - Google Chrome",
            class_name="Chrome_WidgetWin_1", is_visible=True, is_enabled=True,
            owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        w_ag = desk_mod.winapi.WindowInfo(
            hwnd=503, pid=4002, title="KABOOM - Antigravity",
            class_name="Chrome_WidgetWin_1", is_visible=True, is_enabled=True,
            owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        pmap = {4001: "chrome.exe", 4002: "antigravity.exe"}

        # Layer 1: UIA Play button found on foreground browser -> invokes directly without SMTC or keys
        smtc_mock = mock.Mock(return_value=(False, "none", ""))
        key_mock = mock.Mock(return_value=True)
        res_l1 = desk_mod.control_media(
            action="play",
            foreground_fn=lambda: w_chrome_tt,
            proc_name_fn=lambda p: pmap[p],
            uia_media_fn=lambda _h, _a: (True, "uia_play:Play video"),
            smtc_fn=smtc_mock,
            key_combo_fn=key_mock,
        )
        self.assertTrue(res_l1.ok)
        self.assertIn("playing", res_l1.summary.lower())
        smtc_mock.assert_not_called()
        key_mock.assert_not_called()

        # Layer 1 state-aware: already_playing does NOT toggle to pause
        res_ap = desk_mod.control_media(
            action="play",
            foreground_fn=lambda: w_chrome_tt,
            proc_name_fn=lambda p: pmap[p],
            uia_media_fn=lambda _h, _a: (True, "already_playing"),
            smtc_fn=smtc_mock,
            key_combo_fn=key_mock,
        )
        self.assertTrue(res_ap.ok)
        self.assertIn("already playing", res_ap.summary.lower())

        # Layer 2: Coding in Antigravity IDE -> skips UIA scan and controls background Spotify via SMTC!
        uia_mock = mock.Mock(return_value=(False, "not_found"))
        res_l2 = desk_mod.control_media(
            action="play",
            target_hint="spotify",
            foreground_fn=lambda: w_ag,
            proc_name_fn=lambda p: pmap[p],
            uia_media_fn=uia_mock,
            smtc_fn=lambda act: (True, "playing", "kahel na langit") if act == "play" else (False, "fail", ""),
            key_combo_fn=key_mock,
        )
        self.assertTrue(res_l2.ok)
        self.assertIn("kahel na langit", res_l2.summary.lower())
        uia_mock.assert_not_called()
        key_mock.assert_not_called()

        # Layer 2 state-aware already_paused
        res_l2_p = desk_mod.control_media(
            action="pause",
            foreground_fn=lambda: w_ag,
            proc_name_fn=lambda p: pmap[p],
            uia_media_fn=uia_mock,
            smtc_fn=lambda _act: (True, "already_paused", "kahel na langit"),
            key_combo_fn=key_mock,
        )
        self.assertTrue(res_l2_p.ok)
        self.assertIn("already paused", res_l2_p.summary.lower())

        # Layer 3a: Foreground YouTube tab with no UIA button & no SMTC session -> sends 'K' shortcut
        keys_sent: list[list[int]] = []
        res_l3_yt = desk_mod.control_media(
            action="play",
            foreground_fn=lambda: w_chrome_yt,
            proc_name_fn=lambda p: pmap[p],
            uia_media_fn=lambda _h, _a: (False, "not_found"),
            smtc_fn=lambda _a: (False, "none", ""),
            key_combo_fn=lambda seq: (keys_sent.append(seq) or True),
        )
        self.assertTrue(res_l3_yt.ok)
        self.assertEqual(keys_sent[-1], [ord("K")])

        # Layer 3b: Non-YouTube fallback -> sends hardware VK_MEDIA_PLAY_PAUSE / NEXT / PREV
        res_l3_vk = desk_mod.control_media(
            action="next",
            foreground_fn=lambda: w_chrome_tt,
            proc_name_fn=lambda p: pmap[p],
            uia_media_fn=lambda _h, _a: (False, "not_found"),
            smtc_fn=lambda _a: (False, "none", ""),
            key_combo_fn=lambda seq: (keys_sent.append(seq) or True),
        )
        self.assertTrue(res_l3_vk.ok)
        self.assertEqual(keys_sent[-1], [desk_mod.VK_MEDIA_NEXT_TRACK])

    def test_assistant_and_controller_website_and_media_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            logger = logging.getLogger(f"kaboom.test.asst.webmedia.{id(self)}")
            logger.handlers.clear()
            logger.addHandler(logging.NullHandler())

            cfg = cfg_mod.RemoteConfig(
                bot_token=FAKE_BOT_TOKEN,
                authorized_user_id=OWNER_UID,
                authorized_chat_id=OWNER_CID,
                voice_assistant_name="DeeDee",
                owner_name="Tester",
            )
            web_mock = mock.Mock(
                side_effect=lambda q, force_search=False: desk_mod.DesktopActionResult(
                    ok=True,
                    summary=f"Done! Opened {q} in Chrome.",
                    app_canonical="chrome",
                )
            )
            media_mock = mock.Mock(
                side_effect=lambda action="play", target_hint="": desk_mod.DesktopActionResult(
                    ok=True,
                    summary=f"Done! {action.title()} media.",
                    app_canonical="chrome",
                )
            )
            app_mock = mock.Mock(
                return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! App open.")
            )
            ctrl = ctrl_mod.KaboomRemoteController(
                config=cfg,
                client=_DummyTg(),  # type: ignore[arg-type]
                logger=logger,
                snapshot_path=tmp_dir / "snap.json",
                log_dir=tmp_dir,
                use_global_escape=False,
                hostname="TEST-PC",
                open_app_fn=app_mock,
                open_website_fn=web_mock,
                control_media_fn=media_mock,
            )

            # Speak-First -> Execute for unlimited websites (including Spotify -> Chrome!)
            for phrase, expected_q, expected_fs in [
                ("open youtube", "youtube", False),
                ("open spotify", "spotify", False),
                ("open onlinejobs.ph", "onlinejobs.ph", False),
                ("open online jobs dot ph", "online jobs dot ph", False),
                ("open github", "github", False),
                ("open animepahe", "animepahe", False),
                ("open website vercel.app", "vercel.app", False),
                ("go to myblog.dev", "myblog.dev", False),
                ("google python asyncio", "python asyncio", True),
            ]:
                web_mock.reset_mock()
                t = ctrl.handle_hud_command(
                    phrase,
                    from_voice=True,
                    require_wake_word=True,
                    defer_execution=True,
                    strict_keywords=True,
                )
                self.assertFalse(t["ignored"], f"Should match website command: {phrase!r}")
                self.assertEqual(t["action"], "open_website", f"Wrong action for {phrase!r}")
                self.assertTrue(t["pending_action_id"])
                web_mock.assert_not_called()
                app_mock.assert_not_called()
                done = ctrl.execute_pending_hud_action(t["pending_action_id"])
                self.assertTrue(done["ok"])
                web_mock.assert_called_once_with(expected_q, force_search=expected_fs)

            # "go to Armarium" (no dot, not a known site) still switches window cleanly!
            d = asst_mod.DeeDeeAssistant(assistant_name="DeeDee", owner_name="Tester")
            self.assertEqual(d.respond("go to Armarium", strict_keywords=True).action, "switch_window")

            # Universal media control phrases (play / pause / next / previous)
            for phrase, expected_act in [
                ("play", "play"),
                ("play spotify", "play"),
                ("play the tiktok vid", "play"),
                ("can you play youtube", "play"),
                ("click play", "play"),
                ("resume music", "play"),
                ("pause", "pause"),
                ("pause video", "pause"),
                ("stop music", "pause"),
                ("next song", "next"),
                ("skip video", "next"),
                ("previous song", "previous"),
                ("last track", "previous"),
            ]:
                media_mock.reset_mock()
                t = ctrl.handle_hud_command(
                    phrase,
                    from_voice=True,
                    require_wake_word=True,
                    defer_execution=True,
                    strict_keywords=True,
                )
                self.assertFalse(t["ignored"], f"Should match media command: {phrase!r}")
                self.assertEqual(t["action"], "media_control", f"Wrong action for {phrase!r}")
                done = ctrl.execute_pending_hud_action(t["pending_action_id"])
                self.assertTrue(done["ok"])
                self.assertEqual(media_mock.call_args.kwargs["action"], expected_act)

            # Fuzzy pronunciation recovery for website & media commands
            self.assertEqual(d.respond("Open Youtub", strict_keywords=True).action, "open_website")
            self.assertEqual(d.respond("Paws video", strict_keywords=True).action, "media_control")

            # Standby safety: everyday TV/background speech MUST stay 100% ignored!
            for bg in [
                "You can open your door.",
                "open the door please",
                "open your eyes",
                "open up",
                "open the kitchen",
                "they play football every Sunday",
                "let's play a game",
            ]:
                r_bg = d.respond(bg, strict_keywords=True, folder_exists_fn=lambda _q: False)
                self.assertTrue(r_bg.ignored, f"Must ignore background speech in Standby: {bg!r}")

            # "pause listening" still routes to farewell/stop_conversation, NOT media pause!
            self.assertEqual(d.respond("pause listening", strict_keywords=True).action, "stop_conversation")

            # Whisper prompt hint includes new web/media keywords AND dynamic PC folders
            from kaboom.remote.intents import RuleBasedIntentParser

            hint = RuleBasedIntentParser("DeeDee").build_whisper_prompt_hint(["TrackQA"])
            for kw in ("YouTube", "Spotify", "TikTok", "play", "pause", "TrackQA"):
                self.assertIn(kw, hint)


if __name__ == "__main__":
    unittest.main()
