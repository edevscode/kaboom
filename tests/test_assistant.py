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

            # Two-turn interactive folder open ("open folder" -> DeeDee asks name -> "trackqa" -> open_project!)
            t_ask_f = ctrl.handle_hud_command("open folder", from_voice=True, defer_execution=True)
            self.assertEqual(t_ask_f["action"], "await_folder")
            self.assertIn("folder", t_ask_f["spoken_reply"].lower())
            t_short = ctrl.handle_hud_command("trackqa", from_voice=True, defer_execution=True)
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

        # In Chrome/browsers, switch_tab uses universal Ctrl+Tab / Ctrl+Shift+Tab
        r_cnext = desk_mod.switch_tab(
            direction="next",
            foreground_fn=lambda: w_chrome,
            proc_name_fn=lambda p: proc_map[p],
            key_combo_fn=lambda vks: (combos.append(vks), True)[1],
        )
        self.assertTrue(r_cnext.ok)
        self.assertEqual(combos[-1], [desk_mod.VK_CONTROL, desk_mod.VK_TAB])

        r_cprev = desk_mod.switch_tab(
            direction="previous",
            foreground_fn=lambda: w_chrome,
            proc_name_fn=lambda p: proc_map[p],
            key_combo_fn=lambda vks: (combos.append(vks), True)[1],
        )
        self.assertTrue(r_cprev.ok)
        self.assertEqual(combos[-1], [desk_mod.VK_CONTROL, desk_mod.VK_SHIFT, desk_mod.VK_TAB])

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
            # Real Whisper mishearings of bare "switch tab" from live remote.log + Taglish phrasings
            for tab_phrase in [
                "Switch tab",
                "Switched up.",
                "Switched down!",
                "Sleep, stuff.",
                "Switch top",
                "Switch tub",
                "Switched off.",
                "lipat tab",
                "palit ng tab",
                "kabilang tab",
            ]:
                res_tab = d_fuzzy.respond(tab_phrase, strict_keywords=True)
                self.assertEqual(res_tab.action, "switch_tab", f"Expected switch_tab for {tab_phrase!r}")
                self.assertEqual(res_tab.params.get("direction"), "next")
            # Conversational sentence mentioning "switched off" must stay ignored in strict standby
            self.assertTrue(
                d_fuzzy.respond("I switched off the lights in the room.", strict_keywords=True).ignored
            )
            # Whisper prompt hint includes "switch tab" directly
            from kaboom.remote.intents import RuleBasedIntentParser as _RBIP
            self.assertIn("switch tab", _RBIP("DeeDee").build_whisper_prompt_hint().lower())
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
                ("open website animepahe", "animepahe", False),
                ("open website vercel.app", "vercel.app", False),
                ("go to myblog.dev", "myblog.dev", False),
                ("search on google python asyncio", "python asyncio", True),
                ("google search python asyncio", "python asyncio", True),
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
                ("post", "pause"),
                ("boss", "pause"),
                ("paws", "pause"),
                ("pose", "pause"),
                ("paused", "pause"),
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
                "like a boss",
                "post a comment online",
            ]:
                r_bg = d.respond(bg, strict_keywords=True, folder_exists_fn=lambda _q: False)
                self.assertTrue(r_bg.ignored, f"Must ignore background speech in Standby: {bg!r}")

            # "pause listening" still routes to farewell/stop_conversation, NOT media pause!
            self.assertEqual(d.respond("pause listening", strict_keywords=True).action, "stop_conversation")

            # Whisper prompt hint includes new web/media keywords AND dynamic PC folders
            from kaboom.remote.intents import RuleBasedIntentParser

            hint = RuleBasedIntentParser("DeeDee").build_whisper_prompt_hint(["TrackQA"])
            for kw in ("YouTube", "Spotify", "close", "maximize", "minimize", "play", "pause", "TrackQA"):
                self.assertIn(kw, hint)

    def test_universal_close_window_state_tab_name_and_any_pc_app(self) -> None:
        # 1. Universal smart_close_active: browser -> Ctrl+W, desktop app -> WM_CLOSE, shell -> protected!
        w_chrome = desk_mod.winapi.WindowInfo(
            hwnd=601, pid=5001, title="YouTube - Google Chrome",
            class_name="Chrome_WidgetWin_1", is_visible=True, is_enabled=True,
            owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        w_word = desk_mod.winapi.WindowInfo(
            hwnd=602, pid=5002, title="Document1 - Word",
            class_name="OpusApp", is_visible=True, is_enabled=True,
            owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        w_ag = desk_mod.winapi.WindowInfo(
            hwnd=603, pid=5003, title="KABOOM - Antigravity",
            class_name="Chrome_WidgetWin_1", is_visible=True, is_enabled=True,
            owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        w_shell = desk_mod.winapi.WindowInfo(
            hwnd=604, pid=5004, title="Program Manager",
            class_name="Progman", is_visible=True, is_enabled=True,
            owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        pmap = {5001: "chrome.exe", 5002: "winword.exe", 5003: "antigravity.exe", 5004: "explorer.exe"}

        keys_sent: list[list[int]] = []
        closed_hwnds: list[int] = []
        r_close_tab = desk_mod.smart_close_active(
            foreground_fn=lambda: w_chrome,
            proc_name_fn=lambda p: pmap[p],
            key_combo_fn=lambda seq: (keys_sent.append(seq) or True),
            post_close_fn=lambda h: (closed_hwnds.append(h) or True),
        )
        self.assertTrue(r_close_tab.ok)
        self.assertEqual(keys_sent[-1], [desk_mod.VK_CONTROL, ord("W")])
        self.assertEqual(closed_hwnds, [])

        r_close_app = desk_mod.smart_close_active(
            foreground_fn=lambda: w_word,
            proc_name_fn=lambda p: pmap[p],
            key_combo_fn=lambda seq: (keys_sent.append(seq) or True),
            post_close_fn=lambda h: (closed_hwnds.append(h) or True),
        )
        self.assertTrue(r_close_app.ok)
        self.assertEqual(closed_hwnds, [602])

        r_close_shell = desk_mod.smart_close_active(
            foreground_fn=lambda: w_shell,
            proc_name_fn=lambda p: pmap[p],
            key_combo_fn=lambda seq: (keys_sent.append(seq) or True),
            post_close_fn=lambda h: (closed_hwnds.append(h) or True),
        )
        self.assertFalse(r_close_shell.ok)
        self.assertEqual(closed_hwnds, [602])

        # 2. Window maximize / minimize / restore (active & named target + shell guard)
        sw_calls: list[tuple[int, int]] = []
        r_max = desk_mod.control_window_state(
            state="maximize",
            foreground_fn=lambda: w_word,
            proc_name_fn=lambda p: pmap[p],
            show_window_fn=lambda h, cmd: (sw_calls.append((h, cmd)) or True),
            focus_fn=lambda _h: True,
        )
        self.assertTrue(r_max.ok)
        self.assertEqual(sw_calls[-1], (602, desk_mod.SW_MAXIMIZE))

        r_min_named = desk_mod.control_window_state(
            state="minimize",
            target="chrome",
            enum_windows_fn=lambda: [w_ag, w_chrome, w_word],
            foreground_fn=lambda: w_ag,
            proc_name_fn=lambda p: pmap[p],
            show_window_fn=lambda h, cmd: (sw_calls.append((h, cmd)) or True),
            focus_fn=lambda _h: True,
        )
        self.assertTrue(r_min_named.ok)
        self.assertEqual(sw_calls[-1], (601, desk_mod.SW_MINIMIZE))

        r_rest = desk_mod.control_window_state(
            state="restore",
            foreground_fn=lambda: w_ag,
            proc_name_fn=lambda p: pmap[p],
            show_window_fn=lambda h, cmd: (sw_calls.append((h, cmd)) or True),
            focus_fn=lambda _h: True,
        )
        self.assertTrue(r_rest.ok)
        self.assertEqual(sw_calls[-1], (603, desk_mod.SW_RESTORE))

        r_min_shell = desk_mod.control_window_state(
            state="minimize",
            foreground_fn=lambda: w_shell,
            proc_name_fn=lambda p: pmap[p],
            show_window_fn=lambda h, cmd: (sw_calls.append((h, cmd)) or True),
        )
        self.assertFalse(r_min_shell.ok)

        # 3. Smart browser tab switching by name (no tab counting! handles Spotify dynamic title & GitHub!)
        fake_tabs = [
            ("Facebook", (20, 0, 120, 40)),
            ("14 • Silent Sanctuary - Audio playing", (120, 0, 220, 40)),
            ("Your Repositories", (220, 0, 320, 40)),
            ("Online ai assistant at OnlineJobs.ph", (320, 0, 420, 40)),
            ("ChatGPT", (420, 0, 520, 40)),
            ("YouTube", (520, 0, 620, 40)),
        ]
        focused_wins: list[int] = []
        selected_tabs: list[tuple[int, str]] = []

        for target_q, expected_tab in [
            ("youtube", "YouTube"),
            ("spotify", "14 • Silent Sanctuary - Audio playing"),
            ("github", "Your Repositories"),
            ("onlinejobs", "Online ai assistant at OnlineJobs.ph"),
            ("chatgpt", "ChatGPT"),
        ]:
            selected_tabs.clear()
            res_tab = desk_mod.switch_browser_tab_by_name(
                target_q,
                enum_windows_fn=lambda: [w_ag, w_chrome],
                proc_name_fn=lambda p: pmap[p],
                focus_fn=lambda h: (focused_wins.append(h) or True),
                list_tabs_fn=lambda _h: fake_tabs,
                select_tab_fn=lambda h, nm: (selected_tabs.append((h, nm)) or True),
                sleep_fn=lambda _s: None,
            )
            self.assertIsNotNone(res_tab)
            assert res_tab is not None
            self.assertTrue(res_tab.ok)
            self.assertEqual(selected_tabs, [(601, expected_tab)])

        # switch_window integrates browser tab switching while still switching directly to Antigravity!
        focused_wins.clear()
        tab_cb = mock.Mock(
            return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! Switched to YouTube.", app_canonical="chrome")
        )
        r_sw_ag = desk_mod.switch_window(
            target="antigravity",
            enum_windows_fn=lambda: [w_chrome, w_ag],
            foreground_fn=lambda: w_chrome,
            proc_name_fn=lambda p: pmap[p],
            focus_fn=lambda h: (focused_wins.append(h) or True),
            browser_tab_fn=tab_cb,
        )
        self.assertTrue(r_sw_ag.ok)
        self.assertEqual(focused_wins[-1], 603)
        tab_cb.assert_not_called()

        r_sw_yt = desk_mod.switch_window(
            target="youtube",
            enum_windows_fn=lambda: [w_ag, w_chrome],
            foreground_fn=lambda: w_ag,
            proc_name_fn=lambda p: pmap[p],
            focus_fn=lambda h: (focused_wins.append(h) or True),
            browser_tab_fn=tab_cb,
        )
        self.assertTrue(r_sw_yt.ok)
        tab_cb.assert_called_once_with("youtube")

        # 4. Universal PC App / Panel Discovery & Launcher (never launches Uninstallers!)
        fake_catalog = [
            desk_mod._InstalledAppEntry("Uninstall Telegram", "lnk", r"C:\unins000.exe"),
            desk_mod._InstalledAppEntry("Telegram", "app_id", "Telegram.TelegramDesktop"),
            desk_mod._InstalledAppEntry("MySQL Workbench 8.0 CE", "lnk", r"C:\MySQL Workbench.lnk"),
            desk_mod._InstalledAppEntry("UiPath Diagnostic Tool", "lnk", r"C:\UiPathDiag.lnk"),
            desk_mod._InstalledAppEntry("UiPath Studio", "lnk", r"C:\UiPathStudio.lnk"),
            desk_mod._InstalledAppEntry("Word", "app_id", "Microsoft.Office.WINWORD.EXE.15"),
            desk_mod._InstalledAppEntry("Excel", "exe", r"C:\Program Files\Office\EXCEL.EXE"),
            desk_mod._InstalledAppEntry("Blender", "lnk", r"C:\Blender.lnk"),
        ]
        self.assertEqual(desk_mod.find_installed_pc_app("telegram", catalog=fake_catalog).name, "Telegram")  # type: ignore[union-attr]
        self.assertEqual(desk_mod.find_installed_pc_app("workbench", catalog=fake_catalog).name, "MySQL Workbench 8.0 CE")  # type: ignore[union-attr]
        self.assertEqual(desk_mod.find_installed_pc_app("uipath", catalog=fake_catalog).name, "UiPath Studio")  # type: ignore[union-attr]
        self.assertEqual(desk_mod.find_installed_pc_app("word", catalog=fake_catalog).name, "Word")  # type: ignore[union-attr]
        self.assertEqual(desk_mod.find_installed_pc_app("excel", catalog=fake_catalog).name, "Excel")  # type: ignore[union-attr]
        self.assertEqual(desk_mod.find_installed_pc_app("blender", catalog=fake_catalog).name, "Blender")  # type: ignore[union-attr]

        launched_cmds: list[list[str]] = []
        started_files: list[str] = []
        combo_calls: list[list[int]] = []

        r_search = desk_mod.open_application(
            "search panel",
            launch_fn=lambda argv, _cwd: launched_cmds.append(argv),
            startfile_fn=lambda p: started_files.append(p),
            key_combo_fn=lambda seq: (combo_calls.append(seq) or True),
            catalog=fake_catalog,
        )
        self.assertTrue(r_search.ok)
        self.assertEqual(combo_calls[-1], [desk_mod.VK_LWIN, ord("S")])

        r_settings = desk_mod.open_application(
            "settings",
            launch_fn=lambda argv, _cwd: launched_cmds.append(argv),
            startfile_fn=lambda p: started_files.append(p),
            key_combo_fn=lambda seq: (combo_calls.append(seq) or True),
            catalog=fake_catalog,
        )
        self.assertTrue(r_settings.ok)
        self.assertEqual(started_files[-1], "ms-settings:")

        r_tg = desk_mod.open_application(
            "telegram",
            launch_fn=lambda argv, _cwd: launched_cmds.append(argv),
            startfile_fn=lambda p: started_files.append(p),
            key_combo_fn=lambda seq: (combo_calls.append(seq) or True),
            catalog=fake_catalog,
        )
        self.assertTrue(r_tg.ok)
        self.assertEqual(launched_cmds[-1], ["explorer.exe", r"shell:AppsFolder\Telegram.TelegramDesktop"])

        r_wb = desk_mod.open_application(
            "workbench",
            launch_fn=lambda argv, _cwd: launched_cmds.append(argv),
            startfile_fn=lambda p: started_files.append(p),
            key_combo_fn=lambda seq: (combo_calls.append(seq) or True),
            catalog=fake_catalog,
        )
        self.assertTrue(r_wb.ok)
        self.assertEqual(started_files[-1], r"C:\MySQL Workbench.lnk")

        # 5. End-to-end Assistant + Controller Speak-First routing & Standby safety
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            logger = logging.getLogger(f"kaboom.test.asst.univ.{id(self)}")
            logger.handlers.clear()
            logger.addHandler(logging.NullHandler())
            cfg = cfg_mod.RemoteConfig(
                bot_token=FAKE_BOT_TOKEN,
                authorized_user_id=OWNER_UID,
                authorized_chat_id=OWNER_CID,
                voice_assistant_name="DeeDee",
                owner_name="Tester",
            )
            sc_mock = mock.Mock(return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! Closed it."))
            ws_mock = mock.Mock(return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! Maximized."))
            app_mock = mock.Mock(side_effect=lambda app, new_window=True: desk_mod.DesktopActionResult(ok=True, summary=f"Done! Opened {app}."))
            web_mock = mock.Mock(side_effect=lambda q, force_search=False: desk_mod.DesktopActionResult(ok=True, summary=f"Done! Opened {q}."))
            sw_mock = mock.Mock(side_effect=lambda target="", direction="next": desk_mod.DesktopActionResult(ok=True, summary=f"Done! Switched to {target}."))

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
                smart_close_fn=sc_mock,
                window_state_fn=ws_mock,
                switch_window_fn=sw_mock,
            )

            # Single-word universal "close"
            for phrase in ("close", "close it", "close this", "please close", "isara mo"):
                sc_mock.reset_mock()
                t = ctrl.handle_hud_command(phrase, from_voice=True, require_wake_word=True, defer_execution=True, strict_keywords=True)
                self.assertEqual(t["action"], "smart_close", f"Expected smart_close for {phrase!r}")
                ctrl.execute_pending_hud_action(t["pending_action_id"])
                sc_mock.assert_called_once()

            # Maximize / Minimize / Restore
            for phrase, exp_state, exp_tgt in [
                ("maximize", "maximize", ""),
                ("maximize window", "maximize", ""),
                ("full screen", "maximize", ""),
                ("minimize", "minimize", ""),
                ("minimize chrome", "minimize", "chrome"),
                ("restore window", "restore", ""),
            ]:
                ws_mock.reset_mock()
                t = ctrl.handle_hud_command(phrase, from_voice=True, require_wake_word=True, defer_execution=True, strict_keywords=True)
                self.assertEqual(t["action"], "window_state", f"Expected window_state for {phrase!r}")
                ctrl.execute_pending_hud_action(t["pending_action_id"])
                ws_mock.assert_called_once_with(state=exp_state, target=exp_tgt)

            # Switch by name (browser tab OR desktop app)
            for phrase, exp_tgt in [
                ("switch to youtube", "youtube"),
                ("switch to youtube tab", "youtube"),
                ("switch to spotify", "spotify"),
                ("switch to antigravity", "antigravity"),
            ]:
                sw_mock.reset_mock()
                t = ctrl.handle_hud_command(phrase, from_voice=True, require_wake_word=True, defer_execution=True, strict_keywords=True)
                self.assertEqual(t["action"], "switch_window", f"Expected switch_window for {phrase!r}")
                ctrl.execute_pending_hud_action(t["pending_action_id"])
                self.assertEqual(sw_mock.call_args.kwargs["target"], exp_tgt)

            # Universal open ANY PC app / panel (while Spotify stays Chrome web!)
            for phrase in (
                "open notepad", "open word", "open excel", "open file manager", "open file explorer",
                "open edge", "open chrome", "open workbench", "open uipath", "open telegram",
                "open discord", "open search panel", "open settings",
            ):
                app_mock.reset_mock()
                t = ctrl.handle_hud_command(phrase, from_voice=True, require_wake_word=True, defer_execution=True, strict_keywords=True)
                self.assertEqual(t["action"], "open_app", f"Expected open_app for {phrase!r}")
                ctrl.execute_pending_hud_action(t["pending_action_id"])
                app_mock.assert_called_once()

            # Dynamic uncatalogued PC app via installed_app_exists_fn (e.g. "open blender")
            d = asst_mod.DeeDeeAssistant(assistant_name="DeeDee", owner_name="Tester")
            r_bl = d.respond("open blender", strict_keywords=True, installed_app_exists_fn=lambda q: q.lower() == "blender")
            self.assertEqual(r_bl.action, "open_app")
            self.assertEqual(r_bl.params["app"], "blender")

            # Spotify still opens in Chrome web!
            self.assertEqual(d.respond("open spotify", strict_keywords=True).action, "open_website")

            # Strict Standby safety against everyday TV/background sentences
            for bg in (
                "stay close to me",
                "close enough",
                "close the door",
                "minimize the risk",
                "maximize your potential",
                "You can open your door.",
                "open the door please",
            ):
                r_bg = d.respond(bg, strict_keywords=True, folder_exists_fn=lambda _q: False, installed_app_exists_fn=lambda _q: False)
                self.assertTrue(r_bg.ignored, f"Must ignore background speech: {bg!r}")

    def test_custom_spotify_liked_songs_and_verified_song_by_artist(self) -> None:
        # 1. Strict Song + Artist verification (must verify BOTH song AND artist, reject covers/wrong artists!)
        s_exact = desk_mod._score_spotify_song_artist_button("Play XXL by LANY", "xxl", "lany")
        self.assertIsNotNone(s_exact)
        assert s_exact is not None
        self.assertEqual(s_exact[1:], ("play", "XXL", "LANY"))

        s_studio = desk_mod._score_spotify_song_artist_button("Play Cornelia Street by Taylor Swift", "cornelia street", "taylor swift")
        s_live = desk_mod._score_spotify_song_artist_button("Play Cornelia Street - Live From Paris by Taylor Swift", "cornelia street", "taylor swift")
        self.assertIsNotNone(s_studio)
        self.assertIsNotNone(s_live)
        assert s_studio is not None and s_live is not None
        self.assertLess(s_studio[0], s_live[0], "Studio original must outrank Live version")

        s_bonus = desk_mod._score_spotify_song_artist_button("Play Somewhere in Brooklyn - Bonus Track by Bruno Mars", "somewhere in brooklyn", "bruno mars")
        self.assertIsNotNone(s_bonus)

        s_feat = desk_mod._score_spotify_song_artist_button("Play Mean It by Lauv, LANY", "mean it", "lany")
        self.assertIsNotNone(s_feat)

        s_pause = desk_mod._score_spotify_song_artist_button("Pause XXL by LANY", "xxl", "lany")
        self.assertIsNotNone(s_pause)
        assert s_pause is not None
        self.assertEqual(s_pause[1], "pause")

        # Whisper artist + song phonetic / homophone / 3-letter forgiveness (real log regression guards!)
        self.assertIsNotNone(desk_mod._score_spotify_song_artist_button("Play XXL by LANY", "xxl", "lanie"))
        self.assertIsNotNone(desk_mod._score_spotify_song_artist_button("Play XXL by LANY", "xsl", "lany"))
        self.assertIsNotNone(desk_mod._score_spotify_song_artist_button("Play you! by LANY", "u", "laney"))
        self.assertIsNotNone(desk_mod._score_spotify_song_artist_button("Play Out Of My League by LANY", "out of my week", "layna"))
        self.assertIsNotNone(desk_mod._score_spotify_song_artist_button("Play Somewhere in Brooklyn by Bruno Mars", "somewhere in brooklyn", "bruno marz"))

        # Offline mocked catalog self-correction (fixes Whisper slips BEFORE searching Spotify!)
        def _mock_itunes(term: str, attr: str, _limit: int) -> list[tuple[str, str]]:
            if attr == "artistTerm" and "lany" in term.lower():
                return [("XXL", "LANY"), ("Stuck", "LANY"), ("Out Of My League", "LANY"), ("you!", "LANY")]
            return []

        self.assertEqual(
            desk_mod.resolve_spotify_song_artist_via_catalog("XSL", "LANY", itunes_fetch_fn=_mock_itunes),
            ("XXL", "LANY"),
        )
        self.assertEqual(
            desk_mod.resolve_spotify_song_artist_via_catalog("Out of My Week", "Layna", itunes_fetch_fn=_mock_itunes),
            ("Out Of My League", "LANY"),
        )
        self.assertEqual(
            desk_mod.resolve_spotify_song_artist_via_catalog("U", "Laney", itunes_fetch_fn=_mock_itunes),
            ("you!", "LANY"),
        )

            # Strict rejection of wrong artist (including 1-word artist vs multi-word different artist like 'Niki G'!),
            # wrong song, karaoke, cover, tribute, slowed
        for bad_btn, q_song, q_art in [
            ("Play XXL by Some Other Artist", "xxl", "lany"),
            ("Play burner by niki g", "backburner", "niki"),
            ("Play Stuck by LANY", "xxl", "lany"),
            ("Play Cornelia Street (Karaoke Version) by Taylor Swift", "cornelia street", "taylor swift"),
            ("Play Cornelia Street (Cover) by Indie Singers", "cornelia street", "taylor swift"),
            ("Play Somewhere in Brooklyn (Slowed) by Bruno Mars", "somewhere in brooklyn", "bruno mars"),
            ("Play Liked Songs", "liked songs", "lany"),
        ]:
            self.assertIsNone(
                desk_mod._score_spotify_song_artist_button(bad_btn, q_song, q_art),
                f"Must reject non-matching/cover button: {bad_btn!r}",
            )

        w_chrome = desk_mod.winapi.WindowInfo(
            hwnd=701, pid=6001, title="Spotify - Google Chrome",
            class_name="Chrome_WidgetWin_1", is_visible=True, is_enabled=True,
            owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        pmap = {6001: "chrome.exe"}

        # 2. spotify_play_liked_songs: instant path + shuffle + already playing + fresh open
        invoked: list[str] = []
        nav_urls: list[str] = []
        opened_urls: list[str] = []

        r_liked = desk_mod.spotify_play_liked_songs(
            shuffle=True,
            foreground_fn=lambda: w_chrome,
            enum_windows_fn=lambda: [w_chrome],
            proc_name_fn=lambda p: pmap[p],
            focus_fn=lambda _h: True,
            switch_tab_fn=lambda _q: desk_mod.DesktopActionResult(ok=True, summary="Switched", app_canonical="chrome"),
            open_url_fn=lambda u: (opened_urls.append(u) or desk_mod.DesktopActionResult(ok=True, summary="Opened")),
            list_buttons_fn=lambda _h: [
                ("Enable Shuffle for Liked Songs", (397, 180, 430, 213)),
                ("Play Liked Songs", (324, 168, 381, 225)),
            ],
            invoke_button_fn=lambda _h, nm, _m: (invoked.append(nm) or True),
            navigate_url_fn=lambda _h, u: (nav_urls.append(u) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(r_liked.ok)
        self.assertEqual(invoked, ["Enable Shuffle for Liked Songs", "Play Liked Songs"])
        self.assertEqual(nav_urls, [])

        # Already playing Liked Songs -> does NOT toggle pause!
        invoked.clear()
        r_liked_ap = desk_mod.spotify_play_liked_songs(
            foreground_fn=lambda: w_chrome,
            enum_windows_fn=lambda: [w_chrome],
            proc_name_fn=lambda p: pmap[p],
            switch_tab_fn=lambda _q: desk_mod.DesktopActionResult(ok=True, summary="Switched", app_canonical="chrome"),
            list_buttons_fn=lambda _h: [("Pause Liked Songs", (324, 168, 381, 225))],
            invoke_button_fn=lambda _h, nm, _m: (invoked.append(nm) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(r_liked_ap.ok)
        self.assertIn("already playing", r_liked_ap.summary.lower())
        self.assertEqual(invoked, [])

        # 3. spotify_play_song_by_artist: instant on-page match vs search navigation vs strict rejection
        invoked.clear()
        nav_urls.clear()
        r_instant = desk_mod.spotify_play_song_by_artist(
            "xxl",
            "lany",
            foreground_fn=lambda: w_chrome,
            enum_windows_fn=lambda: [w_chrome],
            proc_name_fn=lambda p: pmap[p],
            switch_tab_fn=lambda _q: desk_mod.DesktopActionResult(ok=True, summary="Switched", app_canonical="chrome"),
            list_buttons_fn=lambda _h: [("Play Stuck by LANY", (341, 364, 358, 381)), ("Play XXL by LANY", (341, 420, 358, 437))],
            invoke_button_fn=lambda _h, nm, _m: (invoked.append(nm) or True),
            navigate_url_fn=lambda _h, u: (nav_urls.append(u) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(r_instant.ok)
        self.assertEqual(invoked, ["Play XXL by LANY"])
        self.assertEqual(nav_urls, [])

        # Search navigation path: ignores cover/wrong-artist rows and plays ONLY exact Bruno Mars track!
        invoked.clear()
        nav_urls.clear()
        poll_calls = {"n": 0}

        def _fake_search_buttons(_h: int) -> list[tuple[str, tuple[int, int, int, int]]]:
            poll_calls["n"] += 1
            if poll_calls["n"] == 1:
                return [("Play XXL by LANY", (341, 420, 358, 437))]  # Old page before navigating
            return [
                ("Play Somewhere in Brooklyn (Karaoke) by Bruno Mars", (341, 200, 358, 217)),
                ("Play Somewhere in Brooklyn by Cover Band", (341, 250, 358, 267)),
                ("Play Somewhere in Brooklyn by Bruno Mars", (341, 300, 358, 317)),
            ]

        r_search = desk_mod.spotify_play_song_by_artist(
            "somewhere in brooklyn",
            "bruno mars",
            foreground_fn=lambda: w_chrome,
            enum_windows_fn=lambda: [w_chrome],
            proc_name_fn=lambda p: pmap[p],
            switch_tab_fn=lambda _q: desk_mod.DesktopActionResult(ok=True, summary="Switched", app_canonical="chrome"),
            list_buttons_fn=_fake_search_buttons,
            invoke_button_fn=lambda _h, nm, _m: (invoked.append(nm) or True),
            navigate_url_fn=lambda _h, u: (nav_urls.append(u) or True),
            sleep_fn=lambda _s: None,
        )
        self.assertTrue(r_search.ok)
        self.assertEqual(
            nav_urls,
            ["https://open.spotify.com/search/somewhere%20in%20brooklyn%20bruno%20mars/tracks"],
        )
        self.assertEqual(invoked, ["Play Somewhere in Brooklyn by Bruno Mars"])

        # Strict safety: if ONLY wrong artists appear, NEVER click anything!
        invoked.clear()
        r_wrong = desk_mod.spotify_play_song_by_artist(
            "cornelia street",
            "taylor swift",
            foreground_fn=lambda: w_chrome,
            enum_windows_fn=lambda: [w_chrome],
            proc_name_fn=lambda p: pmap[p],
            switch_tab_fn=lambda _q: desk_mod.DesktopActionResult(ok=True, summary="Switched", app_canonical="chrome"),
            list_buttons_fn=lambda _h: [("Play Cornelia Street by Piano Cover", (341, 300, 358, 317))],
            invoke_button_fn=lambda _h, nm, _m: (invoked.append(nm) or True),
            navigate_url_fn=lambda _h, _u: True,
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(r_wrong.ok)
        self.assertEqual(invoked, [])

        # 4. End-to-end Assistant + Controller Speak-First routing & Standby safety
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            logger = logging.getLogger(f"kaboom.test.asst.spotify.{id(self)}")
            logger.handlers.clear()
            logger.addHandler(logging.NullHandler())
            cfg = cfg_mod.RemoteConfig(
                bot_token=FAKE_BOT_TOKEN,
                authorized_user_id=OWNER_UID,
                authorized_chat_id=OWNER_CID,
                voice_assistant_name="DeeDee",
                owner_name="Tester",
            )
            liked_mock = mock.Mock(return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! Playing your Liked Songs on Spotify."))
            song_mock = mock.Mock(side_effect=lambda song="", artist="": desk_mod.DesktopActionResult(ok=True, summary=f"Done! Playing {song} by {artist} on Spotify."))
            media_mock = mock.Mock(return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! Playing."))

            ctrl = ctrl_mod.KaboomRemoteController(
                config=cfg,
                client=_DummyTg(),  # type: ignore[arg-type]
                logger=logger,
                snapshot_path=tmp_dir / "snap.json",
                log_dir=tmp_dir,
                use_global_escape=False,
                hostname="TEST-PC",
                spotify_liked_fn=liked_mock,
                spotify_song_fn=song_mock,
                control_media_fn=media_mock,
            )

            # Liked songs variations
            for phrase, exp_shuffle in [
                ("play liked songs", False),
                ("play my liked songs", False),
                ("play all my liked songs", False),
                ("play all liked songs on spotify", False),
                ("paki play ng liked songs ko", False),
                ("shuffle my liked songs", True),
            ]:
                liked_mock.reset_mock()
                t = ctrl.handle_hud_command(phrase, from_voice=True, require_wake_word=True, defer_execution=True, strict_keywords=True)
                self.assertEqual(t["action"], "spotify_control", f"Expected spotify_control for {phrase!r}")
                ctrl.execute_pending_hud_action(t["pending_action_id"])
                liked_mock.assert_called_once_with(shuffle=exp_shuffle)

            # Detailed Song by Artist variations (MUST include song keyword ID "play"!)
            for phrase, exp_song, exp_artist in [
                ("play xxl by lany", "xxl", "lany"),
                ("play somewhere in brooklyn by bruno mars", "somewhere in brooklyn", "bruno mars"),
                ("play cornelia street by taylor swift", "cornelia street", "taylor swift"),
                ("Playback Burner by NIKI", "backburner", "NIKI"),
                ("search and play xxl by lany on spotify", "xxl", "lany"),
            ]:
                song_mock.reset_mock()
                t = ctrl.handle_hud_command(phrase, from_voice=True, require_wake_word=True, defer_execution=True, strict_keywords=True)
                self.assertEqual(t["action"], "spotify_control", f"Expected spotify_control for {phrase!r}")
                ctrl.execute_pending_hud_action(t["pending_action_id"])
                song_mock.assert_called_once_with(song=exp_song, artist=exp_artist)

            # Without the mandatory "play" song keyword ID, bare "<song> by <artist>" MUST be rejected/ignored!
            d_song_id = asst_mod.DeeDeeAssistant(assistant_name="DeeDee", owner_name="Tester")
            for bare_no_play in (
                "cornelia street by taylor swift",
                "somewhere in brooklyn by bruno mars",
                "xxl by lany",
            ):
                self.assertTrue(
                    d_song_id.respond(bare_no_play, strict_keywords=True).ignored,
                    f"Must reject song without 'play' keyword ID: {bare_no_play!r}",
                )

            # Generic "play" / "play spotify" still routes to universal media_control
            for generic_play in ("play", "play spotify", "play music"):
                media_mock.reset_mock()
                t = ctrl.handle_hud_command(generic_play, from_voice=True, require_wake_word=True, defer_execution=True, strict_keywords=True)
                self.assertEqual(t["action"], "media_control")
                ctrl.execute_pending_hud_action(t["pending_action_id"])
                media_mock.assert_called_once()

            # Strict Standby safety against everyday "X by Y" idioms, TV chatter & Whisper repetition loops!
            d = asst_mod.DeeDeeAssistant(assistant_name="DeeDee", owner_name="Tester")
            for bg in (
                "step by step",
                "one by one",
                "side by side",
                "stand by me",
                "powered by google",
                "written by the author",
                "made by hand",
                "we will finish by tomorrow",
                "Google, open Google, open Google, open Google, open Google, open Google, open Google",
            ):
                r_bg = d.respond(bg, strict_keywords=True, folder_exists_fn=lambda _q: False, installed_app_exists_fn=lambda _q: False)
                self.assertTrue(r_bg.ignored, f"Must ignore everyday idiom/loop in Standby: {bg!r}")

            # Filipino-English Whisper slip "open BScode" routes to VS Code (open_app), not bscode.com!
            r_vs = d.respond("open BScode.", strict_keywords=True)
            self.assertEqual(r_vs.action, "open_app")
            self.assertEqual(r_vs.params.get("app"), "vscode")

            # Option A: Explicit `open app <X>` identifier NEVER falls back to browser/Google Search!
            for app_cmd, exp_app in [
                ("open app UiPath", "UiPath"),
                ("open app BScode", "vscode"),
                ("open app Workbench", "Workbench"),
                ("open app Settings", "Settings"),
                ("open app nonexistentapp999", "nonexistentapp999"),
            ]:
                r_ea = d.respond(app_cmd, strict_keywords=True)
                self.assertEqual(r_ea.action, "open_app", f"Expected open_app for {app_cmd!r}")
                self.assertEqual(r_ea.params.get("app"), exp_app)

            # Option A: Plain `open <unknown>` and noisy `Google Play` / `Google, open Google` NEVER open Chrome!
            for no_browser in (
                "open randomunknownthing999",
                "open nonexistentapp999",
                "Google Play Store, open Google Play store",
                "Google, open Google,",
                "Google Play, open Google Play",
            ):
                r_nb = d.respond(
                    no_browser,
                    strict_keywords=True,
                    folder_exists_fn=lambda _q: False,
                    installed_app_exists_fn=lambda _q: False,
                )
                self.assertTrue(r_nb.ignored, f"Must NEVER blindly open browser for: {no_browser!r}")

    def test_hierarchy_branch_rules_generic_to_inner(self) -> None:
        # 1. Foreground hierarchy context classification across Desktop, App, IDE, Browser Page, Browser New Tab
        self.assertTrue(desk_mod.is_browser_new_tab_title("New Tab - Google Chrome"))
        self.assertTrue(desk_mod.is_browser_new_tab_title("New Incognito Tab - Google Chrome"))
        self.assertTrue(desk_mod.is_browser_new_tab_title("New tab - Microsoft Edge"))
        self.assertFalse(desk_mod.is_browser_new_tab_title("Facebook - Google Chrome"))
        self.assertFalse(desk_mod.is_browser_new_tab_title("YouTube - Google Chrome"))

        w_desk = desk_mod.winapi.WindowInfo(
            hwnd=801, pid=7001, title="Program Manager", class_name="Progman",
            is_visible=True, is_enabled=True, owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        w_ide = desk_mod.winapi.WindowInfo(
            hwnd=802, pid=7002, title="KABOOM - Antigravity", class_name="Chrome_WidgetWin_1",
            is_visible=True, is_enabled=True, owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        w_chrome_page = desk_mod.winapi.WindowInfo(
            hwnd=803, pid=7003, title="Facebook - Google Chrome", class_name="Chrome_WidgetWin_1",
            is_visible=True, is_enabled=True, owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        w_chrome_newtab = desk_mod.winapi.WindowInfo(
            hwnd=804, pid=7003, title="New Tab - Google Chrome", class_name="Chrome_WidgetWin_1",
            is_visible=True, is_enabled=True, owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        pmap = {7001: "explorer.exe", 7002: "antigravity.exe", 7003: "chrome.exe"}

        self.assertEqual(desk_mod.get_foreground_hierarchy_context(lambda: w_desk, lambda p: pmap[p]).branch, "desktop")
        self.assertEqual(desk_mod.get_foreground_hierarchy_context(lambda: w_ide, lambda p: pmap[p]).branch, "ide")
        ctx_page = desk_mod.get_foreground_hierarchy_context(lambda: w_chrome_page, lambda p: pmap[p])
        self.assertEqual((ctx_page.branch, ctx_page.sub_branch), ("browser", "page"))
        ctx_nt = desk_mod.get_foreground_hierarchy_context(lambda: w_chrome_newtab, lambda p: pmap[p])
        self.assertEqual((ctx_nt.branch, ctx_nt.sub_branch), ("browser", "new_tab"))

        # 2. Browser inner commands ("new tab", "open incognito") blocked outside browser, allowed inside browser!
        keys_sent: list[list[int]] = []
        self.assertFalse(
            desk_mod.browser_new_tab(
                foreground_fn=lambda: w_ide, proc_name_fn=lambda p: pmap[p], key_combo_fn=lambda s: (keys_sent.append(s) or True)
            ).ok
        )
        self.assertFalse(
            desk_mod.browser_incognito(
                foreground_fn=lambda: w_ide, proc_name_fn=lambda p: pmap[p], key_combo_fn=lambda s: (keys_sent.append(s) or True)
            ).ok
        )
        self.assertEqual(keys_sent, [])

        self.assertTrue(
            desk_mod.browser_new_tab(
                foreground_fn=lambda: w_chrome_page, proc_name_fn=lambda p: pmap[p], key_combo_fn=lambda s: (keys_sent.append(s) or True)
            ).ok
        )
        self.assertEqual(keys_sent[-1], [desk_mod.VK_CONTROL, ord("T")])
        self.assertTrue(
            desk_mod.browser_incognito(
                foreground_fn=lambda: w_chrome_page, proc_name_fn=lambda p: pmap[p], key_combo_fn=lambda s: (keys_sent.append(s) or True)
            ).ok
        )
        self.assertEqual(keys_sent[-1], [desk_mod.VK_CONTROL, desk_mod.VK_SHIFT, ord("N")])

        # 3. open_website(..., require_new_tab=True): blocked on Desktop/IDE/Existing Tab, approved ONLY on New Tab!
        navs: list[tuple[int, str]] = []
        self.assertFalse(
            desk_mod.open_website(
                "youtube", require_new_tab=True, foreground_fn=lambda: w_desk, proc_name_fn=lambda p: pmap[p],
                navigate_url_fn=lambda h, u: (navs.append((h, u)) or True),
            ).ok
        )
        self.assertFalse(
            desk_mod.open_website(
                "youtube", require_new_tab=True, foreground_fn=lambda: w_chrome_page, proc_name_fn=lambda p: pmap[p],
                navigate_url_fn=lambda h, u: (navs.append((h, u)) or True),
            ).ok
        )
        self.assertEqual(navs, [])
        r_nt_yt = desk_mod.open_website(
            "youtube", require_new_tab=True, foreground_fn=lambda: w_chrome_newtab, proc_name_fn=lambda p: pmap[p],
            navigate_url_fn=lambda h, u: (navs.append((h, u)) or True),
        )
        self.assertTrue(r_nt_yt.ok)
        self.assertEqual(navs, [(804, "https://www.youtube.com")])

        # 4. open_project_folder(..., require_ide_foreground=True): blocked on Desktop/Chrome!
        r_proj_desk = desk_mod.open_project_folder(
            "trackqa", require_ide_foreground=True, foreground_fn=lambda: w_desk, proc_name_fn=lambda p: pmap[p]
        )
        self.assertFalse(r_proj_desk.ok)
        self.assertIn("not inside antigravity", r_proj_desk.summary.lower())

        # 5. End-to-End Controller Hierarchy Enforcement across all 4 foreground branches!
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            logger = logging.getLogger(f"kaboom.test.asst.hier.{id(self)}")
            logger.handlers.clear()
            logger.addHandler(logging.NullHandler())
            cfg = cfg_mod.RemoteConfig(
                bot_token=FAKE_BOT_TOKEN,
                authorized_user_id=OWNER_UID,
                authorized_chat_id=OWNER_CID,
                voice_assistant_name="DeeDee",
                owner_name="Tester",
            )
            cur_ctx = {"val": desk_mod.ForegroundContext(branch="desktop")}
            app_mock = mock.Mock(return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! App open."))
            proj_mock = mock.Mock(return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! Project open."))
            web_mock = mock.Mock(return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! Site open."))
            nt_mock = mock.Mock(return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! Opened a new tab."))
            inc_mock = mock.Mock(return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! Opened Incognito."))
            song_mock = mock.Mock(return_value=desk_mod.DesktopActionResult(ok=True, summary="Done! Playing XXL by LANY."))

            ctrl = ctrl_mod.KaboomRemoteController(
                config=cfg,
                client=_DummyTg(),  # type: ignore[arg-type]
                logger=logger,
                snapshot_path=tmp_dir / "snap.json",
                log_dir=tmp_dir,
                use_global_escape=False,
                hostname="TEST-PC",
                open_app_fn=app_mock,
                open_project_fn=proj_mock,
                open_website_fn=web_mock,
                browser_new_tab_fn=nt_mock,
                browser_incognito_fn=inc_mock,
                spotify_song_fn=song_mock,
                foreground_ctx_fn=lambda: cur_ctx["val"],
                enforce_hierarchy=True,
            )

            # A. Desktop (Level 0): PC apps allowed; IDE/Browser inner commands REJECTED!
            cur_ctx["val"] = desk_mod.ForegroundContext(branch="desktop")
            self.assertEqual(ctrl.handle_hud_command("open antigravity", from_voice=True, defer_execution=True, strict_keywords=True)["action"], "open_app")
            self.assertEqual(ctrl.handle_hud_command("open chrome", from_voice=True, defer_execution=True, strict_keywords=True)["action"], "open_app")
            for blocked in ("open folder", "open project folder trackqa", "open chat panel", "type this prompt", "new tab", "open incognito", "open youtube", "open website github", "search on google python"):
                r = ctrl.handle_hud_command(blocked, from_voice=True, defer_execution=True, strict_keywords=True)
                self.assertEqual(r["action"], "none", f"Must reject {blocked!r} on Desktop")
                self.assertIn("rejected", r["spoken_reply"].lower())

            # B. Inside Antigravity (Branch 1 IDE): 2-turn "open folder" -> "TrackQA", chat/prompt, same-level PC apps, and play <song> allowed; Chrome inner REJECTED!
            cur_ctx["val"] = desk_mod.ForegroundContext(branch="ide", app_canonical="antigravity", hwnd=802)
            # 2-turn interactive folder flow: "open folder" asks for folder name -> "TrackQA" opens it!
            r_ask_f = ctrl.handle_hud_command("open folder", from_voice=True, require_wake_word=True, defer_execution=True, strict_keywords=True)
            self.assertEqual(r_ask_f["action"], "await_folder")
            self.assertTrue(r_ask_f["awake"])
            self.assertIn("name of the folder", r_ask_f["spoken_reply"].lower())
            r_f_name = ctrl.handle_hud_command("TrackQA", from_voice=True, require_wake_word=True, defer_execution=True, strict_keywords=True)
            self.assertEqual(r_f_name["action"], "open_project")
            ctrl.execute_pending_hud_action(r_f_name["pending_action_id"])
            proj_mock.assert_called_once()

            # Cancel during awaiting_folder exits cleanly
            r_ask_f2 = ctrl.handle_hud_command("open folder", from_voice=True, require_wake_word=True, defer_execution=True, strict_keywords=True)
            self.assertEqual(r_ask_f2["action"], "await_folder")
            r_f_cancel = ctrl.handle_hud_command("cancel", from_voice=True, require_wake_word=True, defer_execution=True, strict_keywords=True)
            self.assertEqual(r_f_cancel["action"], "none")
            self.assertIn("cancelled", r_f_cancel["spoken_reply"].lower())

            # Regression guard for 16:02-16:13 remote.log: prompt-echo noise ("Open app", "Open Hub", "Open app, open website") MUST NEVER open a folder or app!
            for echo_noise in (
                "Open app",
                "Open Hub",
                "Open app, open website",
                "Open app, open",
                "Open app, open the internet and write it through",
                "website, open app",
                "Word, open app",
                "Google, open app",
            ):
                r_noise = ctrl.handle_hud_command(echo_noise, from_voice=True, require_wake_word=True, defer_execution=True, strict_keywords=True)
                self.assertTrue(r_noise["ignored"], f"Must ignore Whisper prompt-echo noise: {echo_noise!r}")

            self.assertEqual(ctrl.handle_hud_command("open project folder trackqa", from_voice=True, defer_execution=True, strict_keywords=True)["action"], "open_project")
            self.assertEqual(ctrl.handle_hud_command("open chat panel", from_voice=True, defer_execution=True, strict_keywords=True)["action"], "open_chat_panel")
            self.assertEqual(ctrl.handle_hud_command("open chrome", from_voice=True, defer_execution=True, strict_keywords=True)["action"], "open_app")
            self.assertEqual(ctrl.handle_hud_command("play XXL by LANY", from_voice=True, defer_execution=True, strict_keywords=True)["action"], "spotify_control")
            for blocked in ("new tab", "NewTab", "open incognito", "open youtube", "open website spotify", "search on google python"):
                r = ctrl.handle_hud_command(blocked, from_voice=True, defer_execution=True, strict_keywords=True)
                self.assertEqual(r["action"], "none", f"Must reject Chrome inner {blocked!r} inside Antigravity")
                self.assertIn("rejected", r["spoken_reply"].lower())

            # C. Inside Chrome on Facebook (Branch 2A Browser Page): new tab (including one-word 'NewTab'/'Newtab,') + incognito + same-level PC apps allowed; websites & open folder REJECTED!
            cur_ctx["val"] = desk_mod.ForegroundContext(branch="browser", sub_branch="page", app_canonical="chrome", hwnd=803, title="Facebook - Google Chrome")
            for nt_phrase in ("new tab", "NewTab", "Newtab,"):
                self.assertEqual(
                    ctrl.handle_hud_command(nt_phrase, from_voice=True, defer_execution=True, strict_keywords=True)["action"],
                    "browser_new_tab",
                    f"Must match new tab for {nt_phrase!r}",
                )
            self.assertEqual(ctrl.handle_hud_command("open incognito", from_voice=True, defer_execution=True, strict_keywords=True)["action"], "browser_incognito")
            self.assertEqual(ctrl.handle_hud_command("open antigravity", from_voice=True, defer_execution=True, strict_keywords=True)["action"], "open_app")
            for blocked in ("open youtube", "open website spotify", "search on google python", "open folder", "open project folder trackqa", "open chat panel"):
                r = ctrl.handle_hud_command(blocked, from_voice=True, defer_execution=True, strict_keywords=True)
                self.assertEqual(r["action"], "none", f"Must reject {blocked!r} on existing Browser tab")
                self.assertIn("rejected", r["spoken_reply"].lower())

            # D. Inside Chrome on fresh New Tab (Branch 2B Browser New Tab): ALL websites & Google Search APPROVED; IDE inner REJECTED!
            cur_ctx["val"] = desk_mod.ForegroundContext(branch="browser", sub_branch="new_tab", app_canonical="chrome", hwnd=804, title="New Tab - Google Chrome")
            for allowed_web in ("open youtube", "open spotify", "open onlinejobs.ph", "open website github", "open animepahe", "search on google python"):
                r = ctrl.handle_hud_command(allowed_web, from_voice=True, defer_execution=True, strict_keywords=True)
                self.assertEqual(r["action"], "open_website", f"Must allow {allowed_web!r} on Browser New Tab")
            for blocked in ("open project folder trackqa", "open chat panel"):
                r = ctrl.handle_hud_command(blocked, from_voice=True, defer_execution=True, strict_keywords=True)
                self.assertEqual(r["action"], "none", f"Must reject IDE inner {blocked!r} inside Chrome")

    def test_pc_controls_brightness_volume_and_take_ss(self) -> None:
        from kaboom.remote import screen as screen_mod

        deedee = asst_mod.DeeDeeAssistant(assistant_name="DeeDee", owner_name="Eron")

        # 1. Brightness voice & Taglish parsing (exact, spoken words, relative, max/min)
        for phrase, exp_mode, exp_val in [
            ("adjust brightness to 50", "set", 50),
            ("set brightness to 80%", "set", 80),
            ("brightness fifty", "set", 50),
            ("i-adjust yung brightness sa 35", "set", 35),
            ("max brightness", "set", 100),
            ("min brightness", "set", 10),
            ("increase brightness", "up", 15),
            ("increase brightness by 20", "up", 20),
            ("brightness down", "down", 15),
            ("dim screen", "down", 15),
            ("brighter", "up", 15),
        ]:
            t = deedee.respond(phrase, strict_keywords=True)
            self.assertEqual(t.action, "control_brightness", f"Expected brightness for {phrase!r}")
            self.assertEqual(t.params.get("mode"), exp_mode)
            if exp_mode == "set":
                self.assertEqual(t.params.get("level"), exp_val)
            else:
                self.assertEqual(t.params.get("delta"), exp_val)

        # 2. Volume voice & Taglish parsing (exact, spoken words, relative, mute/unmute)
        for phrase, exp_mode, exp_val in [
            ("adjust volume to 50", "set", 50),
            ("set volume to 30%", "set", 30),
            ("volume twenty five", "set", 25),
            ("volume 0", "set", 0),
            ("max volume", "set", 100),
            ("increase volume", "up", 10),
            ("volume down by 15", "down", 15),
            ("louder", "up", 10),
            ("hinaan ang volume", "down", 10),
            ("mute", "mute", None),
            ("mute volume", "mute", None),
            ("unmute", "unmute", None),
        ]:
            t = deedee.respond(phrase, strict_keywords=True)
            self.assertEqual(t.action, "control_volume", f"Expected volume for {phrase!r}")
            self.assertEqual(t.params.get("mode"), exp_mode)
            if exp_mode == "set":
                self.assertEqual(t.params.get("level"), exp_val)
            elif exp_mode in ("up", "down"):
                self.assertEqual(t.params.get("delta"), exp_val)

        # "mute mic" MUST remain farewell/stop_conversation (never hijacked by volume mute!)
        self.assertEqual(deedee.respond("mute mic", strict_keywords=True).action, "stop_conversation")
        # Random background chatter containing "up" + "sound" or "bottom" must NOT falsely trigger volume control
        self.assertTrue(deedee.respond("app, screen up. We are sound the f-", strict_keywords=True).ignored)
        self.assertTrue(deedee.respond("scroll to the bottom of the page please", strict_keywords=True).ignored)

        # Real Whisper Filipino-English mishearings from live remote.log!
        t_vol_log = deedee.respond("just in the bottom to pip-t", strict_keywords=True)
        self.assertEqual(t_vol_log.action, "control_volume")
        self.assertEqual(t_vol_log.params.get("mode"), "set")
        self.assertEqual(t_vol_log.params.get("level"), 50)

        t_br_log = deedee.respond("and just the brightness of our team.", strict_keywords=True)
        self.assertEqual(t_br_log.action, "control_brightness")
        self.assertEqual(t_br_log.params.get("mode"), "set")
        self.assertEqual(t_br_log.params.get("level"), 40)

        # 2-turn interactive "adjust brightness" / "adjust volume" when no number was heard yet!
        t_ask_b = deedee.respond("and just the brightness.", strict_keywords=True)
        self.assertEqual(t_ask_b.action, "await_brightness")
        t_ans_b = deedee.respond("pip-t", strict_keywords=True)
        self.assertEqual(t_ans_b.action, "control_brightness")
        self.assertEqual(t_ans_b.params.get("level"), 50)

        t_ask_v = deedee.respond("turn body,", strict_keywords=True)
        self.assertEqual(t_ask_v.action, "await_volume")
        t_ans_v = deedee.respond("60", strict_keywords=True)
        self.assertEqual(t_ans_v.action, "control_volume")
        self.assertEqual(t_ans_v.params.get("level"), 60)

        # 3. Take SS parsing (including Whisper phonetic twins of "take ss" + Taglish)
        for ss_phrase in [
            "take ss",
            "take a ss",
            "take s s",
            "take s.s.",
            "take excess",
            "take ass",
            "take screenshot",
            "take a screenshot",
            "screenshot this",
            "pa-ss",
            "mag ss",
            "ss",
        ]:
            t = deedee.respond(ss_phrase, strict_keywords=True)
            self.assertEqual(t.action, "take_screenshot", f"Expected take_screenshot for {ss_phrase!r}")

        # 4. Desktop action execution (100% mocked/offline, never modifies real hardware!)
        b_res = desk_mod.control_brightness(
            mode="set",
            level=50,
            brightness_backend_fn=lambda m, lvl, d: (True, lvl, f"mock_b={lvl}"),
        )
        self.assertTrue(b_res.ok)
        self.assertIn("50 percent", b_res.summary)

        v_res = desk_mod.control_volume(
            mode="set",
            level=45,
            volume_backend_fn=lambda m, lvl, d: (True, lvl, False, f"mock_v={lvl}"),
        )
        self.assertTrue(v_res.ok)
        self.assertIn("45 percent", v_res.summary)

        v_mute = desk_mod.control_volume(
            mode="mute",
            volume_backend_fn=lambda m, lvl, d: (True, 45, True, "mock_muted"),
        )
        self.assertTrue(v_mute.ok)
        self.assertIn("muted", v_mute.summary.lower())

        # 5. take_screenshot saves real PNG to temp dir + controller uploads photo to Telegram!
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            fake_png = screen_mod.encode_bgra_to_png(bytes([40, 80, 120, 255] * 4), width=2, height=2)
            fake_cap = screen_mod.ActiveWindowCapture(
                frame=screen_mod.CapturedFrame(png_bytes=fake_png, width=2, height=2, source_width=2, source_height=2),
                window_title="KABOOM - Antigravity IDE",
                is_full_screen=False,
                clipboard_copied=True,
            )
            ss_res = desk_mod.take_screenshot(
                save_dir=tmp_dir,
                copy_to_clipboard=False,
                capture_fn=lambda: fake_cap,
            )
            self.assertTrue(ss_res.ok)
            saved_file = Path(ss_res.resolved_path)
            self.assertTrue(saved_file.is_file())
            self.assertTrue(saved_file.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertIn("Antigravity IDE", saved_file.name)
            self.assertIn("copied to clipboard", ss_res.summary.lower())

            # Full controller HUD speak-first roundtrip for brightness, volume, and take ss
            uploaded_photos: list[dict[str, Any]] = []

            class _PhotoTg(_DummyTg):
                def send_photo(self, chat_id: int, photo_bytes: bytes, caption: str = "", reply_markup: Any = None) -> int:
                    uploaded_photos.append({"chat_id": chat_id, "bytes": photo_bytes, "caption": caption})
                    return 99

            cfg = cfg_mod.RemoteConfig(
                bot_token="123456789:AAFakeTokenForPCControlTest123456",
                authorized_user_id=900001,
                authorized_chat_id=900001,
                voice_assistant_name="DeeDee",
                owner_name="Eron",
            )
            logger = logging.getLogger("kaboom.test.pccontrol")
            logger.handlers.clear()
            logger.addHandler(logging.NullHandler())

            b_calls: list[dict[str, Any]] = []
            v_calls: list[dict[str, Any]] = []
            ctrl = ctrl_mod.KaboomRemoteController(
                config=cfg,
                client=_PhotoTg(),  # type: ignore[arg-type]
                logger=logger,
                snapshot_path=tmp_dir / "snap.json",
                log_dir=tmp_dir,
                use_global_escape=False,
                hostname="TEST-PC",
                control_brightness_fn=lambda **kw: (b_calls.append(kw), desk_mod.DesktopActionResult(ok=True, summary="Done! Screen brightness is now at 50 percent."))[1],
                control_volume_fn=lambda **kw: (v_calls.append(kw), desk_mod.DesktopActionResult(ok=True, summary="Done! Volume is now at 40 percent."))[1],
                take_screenshot_fn=lambda: ss_res,
                foreground_ctx_fn=lambda: desk_mod.ForegroundContext(branch="desktop", sub_branch="none"),
            )

            rb = ctrl.handle_hud_command("adjust brightness to 50", from_voice=True, defer_execution=True, strict_keywords=True)
            self.assertEqual(rb["action"], "control_brightness")
            rb_done = ctrl.execute_pending_hud_action(rb["pending_action_id"])
            self.assertTrue(rb_done["ok"])
            self.assertEqual(b_calls[-1]["level"], 50)

            rv = ctrl.handle_hud_command("adjust volume to 40", from_voice=True, defer_execution=True, strict_keywords=True)
            self.assertEqual(rv["action"], "control_volume")
            rv_done = ctrl.execute_pending_hud_action(rv["pending_action_id"])
            self.assertTrue(rv_done["ok"])
            self.assertEqual(v_calls[-1]["level"], 40)

            rs = ctrl.handle_hud_command("take ss", from_voice=True, defer_execution=True, strict_keywords=True)
            self.assertEqual(rs["action"], "take_screenshot")
            rs_done = ctrl.execute_pending_hud_action(rs["pending_action_id"])
            self.assertTrue(rs_done["ok"])
            self.assertEqual(len(uploaded_photos), 1)
            self.assertIn("Screenshot saved:", uploaded_photos[0]["caption"])

    def test_universal_text_field_vs_search_bar_detection_and_two_turn_flow(self) -> None:
        win_rc = (0, 0, 1280, 720)

        # 1. Pure UIA classifier: strict distinction between Text Field, Search Bar, Omnibox, and Noise
        # Browser Omnibox -> search_bar (is_omnibox=True), NEVER text_field!
        self.assertEqual(
            desk_mod.classify_uia_input_kind(
                desk_mod._UIA_CTRL_EDIT,
                name="Address and search bar",
                automation_id="view_1012",
                class_name="OmniboxViewViews",
                help_text="Ask Google or type a URL",
                process_name="chrome.exe",
                rect=(150, 50, 1060, 76),
                win_rect=win_rc,
                is_read_only=False,
            ),
            ("search_bar", True),
        )
        # In-page / in-app Search Bars -> ("search_bar", False)
        for nm, aid, cls, aria, pname in [
            ("Search", "search-input", "", "searchbox", "chrome.exe"),
            ("What do you want to play?", "", "", "combobox", "chrome.exe"),
            ("Search Facebook", "", "", "", "chrome.exe"),
            ("Search Box", "SearchEditBox", "", "", "explorer.exe"),
            ("Find a setting", "TextBox", "", "", "systemsettings.exe"),
            ("Search", "search-box", "", "", "antigravity.exe"),
        ]:
            self.assertEqual(
                desk_mod.classify_uia_input_kind(
                    desk_mod._UIA_CTRL_EDIT,
                    name=nm,
                    automation_id=aid,
                    class_name=cls,
                    aria_role=aria,
                    process_name=pname,
                    rect=(200, 100, 620, 136),
                    win_rect=win_rc,
                    is_read_only=False,
                ),
                ("search_bar", False),
                f"Expected search_bar for {nm!r} ({pname})",
            )

        # Editable Text Fields -> ("text_field", False)
        for ct, nm, cls, aria, pname, ro in [
            (desk_mod._UIA_CTRL_COMBOBOX, "Message input", "max-h-[300px]", "combobox", "antigravity.exe", False),
            (desk_mod._UIA_CTRL_DOCUMENT, "Text editor", "RichEditD2DPT", "", "notepad.exe", None),
            (desk_mod._UIA_CTRL_DOCUMENT, "Page 1 content", "_WwG", "", "winword.exe", None),
            (desk_mod._UIA_CTRL_EDIT, "Ask anything", "", "textbox", "chrome.exe", False),
            (desk_mod._UIA_CTRL_EDIT, "Write a comment...", "", "textbox", "chrome.exe", False),
            (desk_mod._UIA_CTRL_EDIT, "Email address", "input-email", "", "chrome.exe", False),
        ]:
            self.assertEqual(
                desk_mod.classify_uia_input_kind(
                    ct,
                    name=nm,
                    class_name=cls,
                    aria_role=aria,
                    process_name=pname,
                    rect=(200, 260, 760, 320),
                    win_rect=win_rc,
                    is_read_only=ro,
                ),
                ("text_field", False),
                f"Expected text_field for {nm!r} ({pname})",
            )

        # Rejected noise: Antigravity RootWebArea, 1px editor, Edge 0x0, read-only dropdown, Explorer Address bar
        self.assertIsNone(
            desk_mod.classify_uia_input_kind(
                desk_mod._UIA_CTRL_DOCUMENT,
                name="KABOOM - Antigravity IDE",
                automation_id="RootWebArea",
                process_name="antigravity.exe",
                rect=(0, 0, 1280, 672),
                win_rect=win_rc,
                is_read_only=True,
            )
        )
        self.assertIsNone(
            desk_mod.classify_uia_input_kind(
                desk_mod._UIA_CTRL_EDIT,
                name="The editor is not accessible at this time.",
                class_name="native-edit-context",
                process_name="antigravity.exe",
                rect=(100, 100, 571, 101),  # 1px height!
                win_rect=win_rc,
                is_read_only=False,
            )
        )
        self.assertIsNone(
            desk_mod.classify_uia_input_kind(
                desk_mod._UIA_CTRL_COMBOBOX,
                name="Sort by",
                process_name="chrome.exe",
                rect=(100, 100, 260, 130),
                win_rect=win_rc,
                is_read_only=None,
            )
        )
        self.assertIsNone(
            desk_mod.classify_uia_input_kind(
                desk_mod._UIA_CTRL_EDIT,
                name="Address: C:\\Projects",
                automation_id="1001",
                process_name="explorer.exe",
                rect=(100, 50, 700, 78),
                win_rect=win_rc,
                is_read_only=False,
            )
        )

        # 2. Effective Omnibox vs. In-Page Search Bar distinction
        omnibox = desk_mod.DetectedInputField(
            hwnd=901, kind="search_bar", name="Address and search bar",
            class_name="OmniboxViewViews", rect=(150, 50, 1060, 76), is_omnibox=True,
        )
        yt_search = desk_mod.DetectedInputField(
            hwnd=901, kind="search_bar", name="Search", aria_role="searchbox",
            rect=(300, 110, 800, 146), is_omnibox=False,
        )
        chatgpt_box = desk_mod.DetectedInputField(
            hwnd=901, kind="text_field", name="Ask anything", aria_role="textbox",
            rect=(260, 520, 920, 590), is_omnibox=False,
        )
        # ChatGPT page: has in-page text field + unfocused omnibox -> ONLY text field (NO search bar!)
        insp_chatgpt = desk_mod._build_screen_input_inspection(
            desk_mod.ForegroundContext(
                hwnd=901, proc_name="chrome.exe", app_canonical="chrome",
                title="ChatGPT - Google Chrome", branch="browser", sub_branch="webpage",
            ),
            [omnibox, chatgpt_box],
        )
        self.assertTrue(insp_chatgpt.has_text_field)
        self.assertFalse(insp_chatgpt.has_search_bar)

        # YouTube page: in-page search + omnibox -> search bar prefers YouTube in-page search (not omnibox!)
        insp_yt = desk_mod._build_screen_input_inspection(
            desk_mod.ForegroundContext(
                hwnd=901, proc_name="chrome.exe", app_canonical="chrome",
                title="YouTube - Google Chrome", branch="browser", sub_branch="webpage",
            ),
            [omnibox, yt_search],
        )
        self.assertFalse(insp_yt.has_text_field)
        self.assertTrue(insp_yt.has_search_bar)
        self.assertEqual(len(insp_yt.search_bars), 1)
        self.assertFalse(insp_yt.search_bars[0].is_omnibox)

        # Chrome New Tab: omnibox IS the search bar, NO text field!
        insp_newtab = desk_mod._build_screen_input_inspection(
            desk_mod.ForegroundContext(
                hwnd=901, proc_name="chrome.exe", app_canonical="chrome",
                title="New Tab - Google Chrome", branch="browser", sub_branch="new_tab",
            ),
            [omnibox],
        )
        self.assertFalse(insp_newtab.has_text_field)
        self.assertTrue(insp_newtab.has_search_bar)
        self.assertTrue(insp_newtab.search_bars[0].is_omnibox)

        # 3. Desktop actions: type_into_text_field vs. search_in_search_bar
        notepad_field = desk_mod.DetectedInputField(
            hwnd=701, kind="text_field", name="Text editor", class_name="RichEditD2DPT",
            rect=(20, 80, 900, 620), has_focus=True, control_type=desk_mod._UIA_CTRL_DOCUMENT,
        )
        insp_notepad = desk_mod.ScreenInputInspection(
            hwnd=701, app_canonical="notepad", process_name="notepad.exe",
            title="Untitled - Notepad", branch="desktop", text_fields=(notepad_field,), search_bars=(),
        )
        pasted: list[str] = []
        combos: list[list[int]] = []
        r_type_ok = desk_mod.type_into_text_field(
            "Hello team, please review this!",
            expected_hwnd=701,
            inspect_fn=lambda: insp_notepad,
            focus_field_fn=lambda _f: True,
            clipboard_fn=lambda s: (pasted.append(s) or True),
            key_combo_fn=lambda seq: (combos.append(seq) or True),
            sleep_fn=lambda _t: None,
        )
        self.assertTrue(r_type_ok.ok)
        self.assertEqual(pasted[-1], "Hello team, please review this!")
        # Text field typing pastes cleanly (Ctrl+V) WITHOUT Ctrl+A wipe or accidental Enter!
        self.assertEqual(combos, [[desk_mod.VK_CONTROL, ord("V")]])

        # Searching on Notepad (only text field, no search bar) MUST reject!
        r_search_reject = desk_mod.search_in_search_bar(
            "python docs",
            expected_hwnd=701,
            inspect_fn=lambda: insp_notepad,
            focus_field_fn=lambda _f: True,
            clipboard_fn=lambda _s: True,
            key_combo_fn=lambda _seq: True,
            sleep_fn=lambda _t: None,
        )
        self.assertFalse(r_search_reject.ok)
        self.assertIn("only see a text field", r_search_reject.summary.lower())

        # Searching on YouTube search bar runs Ctrl+A -> Ctrl+V -> Enter!
        pasted.clear()
        combos.clear()
        r_search_ok = desk_mod.search_in_search_bar(
            "lofi hip hop",
            expected_hwnd=901,
            inspect_fn=lambda: insp_yt,
            focus_field_fn=lambda _f: True,
            clipboard_fn=lambda s: (pasted.append(s) or True),
            key_combo_fn=lambda seq: (combos.append(seq) or True),
            sleep_fn=lambda _t: None,
        )
        self.assertTrue(r_search_ok.ok)
        self.assertEqual(pasted[-1], "lofi hip hop")
        self.assertEqual(
            combos,
            [
                [desk_mod.VK_CONTROL, ord("A")],
                [desk_mod.VK_CONTROL, ord("V")],
                [desk_mod.VK_RETURN],
            ],
        )

        # Typing on YouTube home (only search bar, no text field) MUST reject!
        r_type_reject = desk_mod.type_into_text_field(
            "some text",
            expected_hwnd=901,
            inspect_fn=lambda: insp_yt,
            focus_field_fn=lambda _f: True,
            clipboard_fn=lambda _s: True,
            key_combo_fn=lambda _seq: True,
            sleep_fn=lambda _t: None,
        )
        self.assertFalse(r_type_reject.ok)
        self.assertIn("only see a search bar", r_type_reject.summary.lower())

        # 4. Two-turn DeeDee Assistant + HUD Speak-First flow ("type"/"please type" vs "search"/"please search")
        deedee = asst_mod.DeeDeeAssistant(assistant_name="DeeDee", owner_name="Eron")

        # 4a. On Notepad (text field only): "please type" asks -> Turn 2 preserves "Hello please..." verbatim!
        t1 = deedee.respond("please type", strict_keywords=True, inspect_fields_fn=lambda: insp_notepad)
        self.assertEqual(t1.action, "await_field_type")
        self.assertTrue(t1.expecting_long_speech)
        self.assertIn("what would you like me to type", t1.spoken_reply.lower())

        t2 = deedee.respond("Hello Sir, please check my PR", strict_keywords=True, inspect_fields_fn=lambda: insp_notepad)
        self.assertEqual(t2.action, "type_text_field")
        self.assertEqual(t2.params["text"], "Hello Sir, please check my PR")
        self.assertEqual(t2.params["expected_hwnd"], 701)

        # Bare "type" works identically, and "cancel" aborts cleanly
        t3 = deedee.respond("type", strict_keywords=True, inspect_fields_fn=lambda: insp_notepad)
        self.assertEqual(t3.action, "await_field_type")
        t4 = deedee.respond("cancel", strict_keywords=True, inspect_fields_fn=lambda: insp_notepad)
        self.assertEqual(t4.action, "none")
        self.assertIn("cancelled", t4.spoken_reply.lower())

        # Saying "search" or "please search" on Notepad rejects & guides to "type" / "please type"!
        t_no_sb = deedee.respond("please search", strict_keywords=True, inspect_fields_fn=lambda: insp_notepad)
        self.assertEqual(t_no_sb.action, "none")
        self.assertIn("only see a text field", t_no_sb.spoken_reply.lower())
        self.assertIn("please type", t_no_sb.spoken_reply.lower())

        # 4b. On YouTube (search bar only): "search" / "seach" / "please search" asks -> Turn 2 searches!
        for trig in ("search", "please search", "seach"):
            ts1 = deedee.respond(trig, strict_keywords=True, inspect_fields_fn=lambda: insp_yt)
            self.assertEqual(ts1.action, "await_field_search", f"Trigger {trig!r} should arm search")
            self.assertTrue(ts1.expecting_long_speech)
            ts2 = deedee.respond("python asyncio tutorial", strict_keywords=True, inspect_fields_fn=lambda: insp_yt)
            self.assertEqual(ts2.action, "search_field")
            self.assertEqual(ts2.params["query"], "python asyncio tutorial")
            self.assertEqual(ts2.params["expected_hwnd"], 901)

        # Saying "type" / "please type" on YouTube home rejects & guides to "search" / "please search"!
        t_no_tf = deedee.respond("type", strict_keywords=True, inspect_fields_fn=lambda: insp_yt)
        self.assertEqual(t_no_tf.action, "none")
        self.assertIn("only see a search bar", t_no_tf.spoken_reply.lower())
        self.assertIn("please search", t_no_tf.spoken_reply.lower())

        # 4c. ZERO regressions on Antigravity "type this prompt", Google search, Spotify search, and Standby chatter!
        ag_ctx = desk_mod.ForegroundContext(
            hwnd=801, proc_name="antigravity.exe", app_canonical="antigravity",
            title="KABOOM - Antigravity IDE", branch="ide", sub_branch="workspace",
        )
        t_ag_prompt = deedee.respond(
            "type this prompt",
            strict_keywords=True,
            multi_chunk_prompt=True,
            foreground_ctx=ag_ctx,
            inspect_fields_fn=lambda: insp_notepad,
        )
        self.assertEqual(t_ag_prompt.action, "await_prompt")
        deedee.respond("cancel", strict_keywords=True, multi_chunk_prompt=True, foreground_ctx=ag_ctx)

        self.assertEqual(
            deedee.respond("search on google fastapi docs", strict_keywords=True).action,
            "open_website",
        )
        self.assertEqual(
            deedee.respond("search and play xxl by lany", strict_keywords=True).action,
            "spotify_control",
        )
        self.assertEqual(
            deedee.respond("open search panel", strict_keywords=True).action,
            "open_app",
        )
        for bg_noise in (
            "what type of food do you like",
            "that is my type of music",
            "we need to search for the keys later",
        ):
            self.assertTrue(
                deedee.respond(bg_noise, strict_keywords=True, inspect_fields_fn=lambda: insp_notepad).ignored,
                f"Background speech should be ignored in Standby: {bg_noise!r}",
            )

        # 4d. Full Controller HUD Speak-First roundtrip for both type_text_field and search_field
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg = cfg_mod.RemoteConfig(
                bot_token="123456789:AAFakeTokenForFieldTest1234567890",
                authorized_user_id=900001,
                authorized_chat_id=900001,
                voice_assistant_name="DeeDee",
                owner_name="Eron",
            )
            logger = logging.getLogger("kaboom.test.fields")
            logger.handlers.clear()
            logger.addHandler(logging.NullHandler())

            active_insp = [insp_notepad]
            typed_calls: list[tuple[str, int]] = []
            searched_calls: list[tuple[str, int]] = []

            ctrl = ctrl_mod.KaboomRemoteController(
                config=cfg,
                client=_DummyTg(),  # type: ignore[arg-type]
                logger=logger,
                snapshot_path=tmp_dir / "snap.json",
                log_dir=tmp_dir,
                use_global_escape=False,
                hostname="TEST-PC",
                inspect_fields_fn=lambda: active_insp[0],
                type_text_field_fn=lambda txt, expected_hwnd=0: (
                    typed_calls.append((txt, expected_hwnd)),
                    desk_mod.DesktopActionResult(ok=True, summary="Done! Typed it into the text field."),
                )[1],
                search_field_fn=lambda q, expected_hwnd=0: (
                    searched_calls.append((q, expected_hwnd)),
                    desk_mod.DesktopActionResult(ok=True, summary=f"Done! Searched for {q}."),
                )[1],
                foreground_ctx_fn=lambda: desk_mod.ForegroundContext(branch="desktop", sub_branch="none"),
            )

            # Text Field HUD roundtrip
            h1 = ctrl.handle_hud_command("please type", from_voice=True, defer_execution=True, strict_keywords=True)
            self.assertEqual(h1["action"], "await_field_type")
            self.assertTrue(h1["expecting_long_speech"])
            self.assertEqual(h1["pending_action_id"], "")
            h2 = ctrl.handle_hud_command("Good morning everyone", from_voice=True, defer_execution=True, strict_keywords=True)
            self.assertEqual(h2["action"], "type_text_field")
            self.assertTrue(h2["pending_action_id"])
            h2_done = ctrl.execute_pending_hud_action(h2["pending_action_id"])
            self.assertTrue(h2_done["ok"])
            self.assertEqual(typed_calls, [("Good morning everyone", 701)])

            # Search Bar HUD roundtrip
            active_insp[0] = insp_yt
            s1 = ctrl.handle_hud_command("please search", from_voice=True, defer_execution=True, strict_keywords=True)
            self.assertEqual(s1["action"], "await_field_search")
            self.assertTrue(s1["expecting_long_speech"])
            s2 = ctrl.handle_hud_command("kaboom remote demo", from_voice=True, defer_execution=True, strict_keywords=True)
            self.assertEqual(s2["action"], "search_field")
            self.assertTrue(s2["pending_action_id"])
            s2_done = ctrl.execute_pending_hud_action(s2["pending_action_id"])
            self.assertTrue(s2_done["ok"])
            self.assertEqual(searched_calls, [("kaboom remote demo", 901)])

        # Whisper prompt hint includes new phrases within budget
        from kaboom.remote.intents import RuleBasedIntentParser

        hint = RuleBasedIntentParser("DeeDee").build_whisper_prompt_hint(["TrackQA"])
        self.assertIn("please type", hint)
        self.assertIn("please search", hint)
        self.assertIn("press enter", hint)
        self.assertLessEqual(len(hint), 500)

        # 5. Universal "enter" / "press enter" / "submit" command
        w_chrome = desk_mod.winapi.WindowInfo(
            hwnd=901, pid=5001, title="ChatGPT - Google Chrome",
            class_name="Chrome_WidgetWin_1", is_visible=True, is_enabled=True,
            owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        w_search_host = desk_mod.winapi.WindowInfo(
            hwnd=902, pid=5002, title="Search",
            class_name="Windows.UI.Core.CoreWindow", is_visible=True, is_enabled=True,
            owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        w_desktop = desk_mod.winapi.WindowInfo(
            hwnd=903, pid=5003, title="Program Manager",
            class_name="Progman", is_visible=True, is_enabled=True,
            owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        ent_keys: list[list[int]] = []
        r_ent_ok = desk_mod.press_enter_active(
            foreground_fn=lambda: w_chrome,
            proc_name_fn=lambda _p: "chrome.exe",
            key_combo_fn=lambda seq: (ent_keys.append(seq) or True),
        )
        self.assertTrue(r_ent_ok.ok)
        self.assertEqual(ent_keys, [[desk_mod.VK_RETURN]])

        # Windows Start Search Panel (`SearchHost.exe`) is ALLOWED for Enter!
        r_ent_search = desk_mod.press_enter_active(
            foreground_fn=lambda: w_search_host,
            proc_name_fn=lambda _p: "searchhost.exe",
            key_combo_fn=lambda seq: (ent_keys.append(seq) or True),
        )
        self.assertTrue(r_ent_search.ok)
        self.assertEqual(len(ent_keys), 2)

        # Bare Desktop wallpaper (`Progman`) is PROTECTED from stray Enter!
        r_ent_desk = desk_mod.press_enter_active(
            foreground_fn=lambda: w_desktop,
            proc_name_fn=lambda _p: "explorer.exe",
            key_combo_fn=lambda seq: (ent_keys.append(seq) or True),
        )
        self.assertFalse(r_ent_desk.ok)
        self.assertEqual(len(ent_keys), 2)

        for phrase in (
            "enter",
            "Enter.",
            "please enter",
            "enter please",
            "press enter",
            "hit enter",
            "paki enter",
            "enter na",
            "submit",
            "please submit",
            "submit it",
            "paki submit",
        ):
            te = deedee.respond(phrase, strict_keywords=True)
            self.assertEqual(te.action, "press_enter", f"Expected press_enter for {phrase!r}")

        for noise in (
            "enter the room quietly",
            "please enter your password",
            "submit the report tomorrow",
        ):
            self.assertTrue(deedee.respond(noise, strict_keywords=True).ignored, f"Should ignore: {noise!r}")

        # Saying "enter" while dictating text into a field types "enter" literally instead of triggering press_enter!
        t_lit_1 = deedee.respond("please type", strict_keywords=True, inspect_fields_fn=lambda: insp_notepad)
        self.assertEqual(t_lit_1.action, "await_field_type")
        t_lit_2 = deedee.respond("enter your name here", strict_keywords=True, inspect_fields_fn=lambda: insp_notepad)
        self.assertEqual(t_lit_2.action, "type_text_field")
        self.assertEqual(t_lit_2.params["text"], "enter your name here")

        # Full HUD Speak-First roundtrip for "enter"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg = cfg_mod.RemoteConfig(
                bot_token="123456789:AAFakeTokenForEnterTest1234567890",
                authorized_user_id=900001,
                authorized_chat_id=900001,
                voice_assistant_name="DeeDee",
                owner_name="Eron",
            )
            logger = logging.getLogger("kaboom.test.enter")
            logger.handlers.clear()
            logger.addHandler(logging.NullHandler())
            enter_called: list[bool] = []
            ctrl = ctrl_mod.KaboomRemoteController(
                config=cfg,
                client=_DummyTg(),  # type: ignore[arg-type]
                logger=logger,
                snapshot_path=tmp_dir / "snap.json",
                log_dir=tmp_dir,
                use_global_escape=False,
                hostname="TEST-PC",
                press_enter_fn=lambda: (
                    enter_called.append(True),
                    desk_mod.DesktopActionResult(ok=True, summary="Done! Submitted."),
                )[1],
                foreground_ctx_fn=lambda: desk_mod.ForegroundContext(branch="browser", sub_branch="webpage"),
            )
            he = ctrl.handle_hud_command("enter", from_voice=True, defer_execution=True, strict_keywords=True)
            self.assertEqual(he["action"], "press_enter")
            self.assertTrue(he["pending_action_id"])
            he_done = ctrl.execute_pending_hud_action(he["pending_action_id"])
            self.assertTrue(he_done["ok"])
            self.assertEqual(enter_called, [True])

    def test_antigravity_accept_and_reject_with_mandatory_confirmation(self) -> None:
        win_rc = (0, 0, 1280, 720)
        btn_rc = (1020, 520, 1110, 548)

        # 1. Pure UIA button classifier: strict Accept/Reject review buttons ONLY!
        for nm, exp_dec, exp_all in [
            ("Accept all", "accept", True),
            ("Accept All (Alt+Enter)", "accept", True),
            ("Accept all changes", "accept", True),
            ("Accept all (3)", "accept", True),
            ("Keep all", "accept", True),
            ("Accept", "accept", False),
            ("Accept (Alt+Enter)", "accept", False),
            ("Accept File", "accept", False),
            ("Accept Changes", "accept", False),
            ("Reject all", "reject", True),
            ("Reject All (Alt+Backspace)", "reject", True),
            ("Reject all changes", "reject", True),
            ("Reject", "reject", False),
            ("Reject File", "reject", False),
            ("Reject Changes", "reject", False),
        ]:
            res = desk_mod.classify_ide_review_button(nm, rect=btn_rc, win_rect=win_rc)
            self.assertIsNotNone(res, f"Should classify {nm!r}")
            assert res is not None
            self.assertEqual((res[0], res[1]), (exp_dec, exp_all), f"Wrong classification for {nm!r}")

        # Dangerous / unrelated Antigravity buttons MUST NEVER match!
        for bad_nm in (
            "Discard Changes",
            "Undo to this point",
            "Cancel (Ctrl+D)",
            "Open Changes",
            "KABOOM (Git) - Synchronize Changes",
            "Run Python File",
            "Accept Incoming Change",
            "Accept Current Change",
            "Accept Both Changes",
            "Accept Cookies",
            "Send message",
        ):
            self.assertIsNone(
                desk_mod.classify_ide_review_button(bad_nm, rect=btn_rc, win_rect=win_rc),
                f"Must NEVER match unrelated button: {bad_nm!r}",
            )

        # 2. Scope preference: auto/all prefers "Accept all"; file prefers "Accept File"
        b_all = desk_mod.IDEReviewButton(hwnd=801, decision="accept", name="Accept all", rect=(1120, 520, 1200, 548), is_all=True, rank=0)
        b_one = desk_mod.IDEReviewButton(hwnd=801, decision="accept", name="Accept File", rect=(700, 100, 780, 128), is_all=False, rank=11)
        b_rej = desk_mod.IDEReviewButton(hwnd=801, decision="reject", name="Reject all", rect=(1030, 520, 1110, 548), is_all=True, rank=0)
        self.assertEqual(desk_mod._pick_best_ide_review_button([b_one, b_all], "accept", "auto"), b_all)
        self.assertEqual(desk_mod._pick_best_ide_review_button([b_one, b_all], "accept", "all"), b_all)
        self.assertEqual(desk_mod._pick_best_ide_review_button([b_one, b_all], "accept", "file"), b_one)

        # 3. execute_ide_review_action safety checks (IDE-only + expected_hwnd lock)
        w_ag = desk_mod.winapi.WindowInfo(
            hwnd=801, pid=4001, title="KABOOM - Antigravity IDE",
            class_name="Chrome_WidgetWin_1", is_visible=True, is_enabled=True,
            owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        w_chrome = desk_mod.winapi.WindowInfo(
            hwnd=901, pid=5001, title="YouTube - Google Chrome",
            class_name="Chrome_WidgetWin_1", is_visible=True, is_enabled=True,
            owner_hwnd=0, is_cloaked=False, ex_style=0,
        )
        pmap = {4001: "antigravity.exe", 5001: "chrome.exe"}

        invoked: list[tuple[int, str, str, str]] = []
        r_ok = desk_mod.execute_ide_review_action(
            decision="accept",
            scope="auto",
            expected_hwnd=801,
            expected_button_name="Accept all",
            foreground_fn=lambda: w_ag,
            proc_name_fn=lambda p: pmap[p],
            invoke_button_fn=lambda h, d, s, p: (invoked.append((h, d, s, p)), (True, "Accept all"))[1],
        )
        self.assertTrue(r_ok.ok)
        self.assertIn("Accept all", r_ok.summary)
        self.assertEqual(invoked, [(801, "accept", "auto", "Accept all")])

        # Outside Antigravity -> rejected!
        r_not_ide = desk_mod.execute_ide_review_action(
            decision="reject",
            foreground_fn=lambda: w_chrome,
            proc_name_fn=lambda p: pmap[p],
            invoke_button_fn=lambda h, d, s, p: (True, "Reject all"),
        )
        self.assertFalse(r_not_ide.ok)
        self.assertIn("not inside antigravity", r_not_ide.summary.lower())

        # Window changed between prompt and confirmation -> safely cancelled!
        r_changed = desk_mod.execute_ide_review_action(
            decision="accept",
            expected_hwnd=999,
            foreground_fn=lambda: w_ag,
            proc_name_fn=lambda p: pmap[p],
            invoke_button_fn=lambda h, d, s, p: (True, "Accept all"),
        )
        self.assertFalse(r_changed.ok)
        self.assertIn("changed", r_changed.summary.lower())

        # 4. Mandatory Two-Turn Confirmation in DeeDeeAssistant
        deedee = asst_mod.DeeDeeAssistant(assistant_name="DeeDee", owner_name="Eron")
        ag_ctx = desk_mod.ForegroundContext(
            hwnd=801, proc_name="antigravity.exe", app_canonical="antigravity",
            title="KABOOM - Antigravity IDE", branch="ide", sub_branch="workspace",
        )
        chrome_ctx = desk_mod.ForegroundContext(
            hwnd=901, proc_name="chrome.exe", app_canonical="chrome",
            title="YouTube - Google Chrome", branch="browser", sub_branch="webpage",
        )

        def _mock_inspect(dec: str, _sc: str) -> desk_mod.IDEReviewButton | None:
            return b_all if dec == "accept" else b_rej

        # 4a. Reject outside Antigravity
        r_out = deedee.respond("accept", strict_keywords=True, foreground_ctx=chrome_ctx, inspect_ide_review_fn=_mock_inspect)
        self.assertEqual(r_out.action, "none")
        self.assertIn("not inside antigravity", r_out.spoken_reply.lower())

        # 4b. When no Accept button is visible on Antigravity -> tell user right away (no useless confirmation)
        r_none = deedee.respond("accept", strict_keywords=True, foreground_ctx=ag_ctx, inspect_ide_review_fn=lambda _d, _s: None)
        self.assertEqual(r_none.action, "none")
        self.assertIn("couldn't find", r_none.spoken_reply.lower())
        self.assertFalse(deedee.has_pending_ide_review_confirm())

        # 4c. Accept -> asks confirmation -> ignores random chatter -> confirms on "yes" -> executes!
        t1 = deedee.respond("accept", strict_keywords=True, foreground_ctx=ag_ctx, inspect_ide_review_fn=_mock_inspect)
        self.assertEqual(t1.action, "await_ide_review_confirm")
        self.assertIn("are you sure", t1.spoken_reply.lower())
        self.assertIn("Accept all", t1.spoken_reply)
        self.assertTrue(deedee.has_pending_ide_review_confirm())

        # Unrelated noise while waiting for confirmation -> quietly ignored, still pending!
        t_noise = deedee.respond("what time is it right now", strict_keywords=True, foreground_ctx=ag_ctx)
        self.assertTrue(t_noise.ignored)
        self.assertTrue(deedee.has_pending_ide_review_confirm())

        t2 = deedee.respond("yes", strict_keywords=True, foreground_ctx=ag_ctx)
        self.assertEqual(t2.action, "ide_review_action")
        self.assertEqual(t2.params["decision"], "accept")
        self.assertEqual(t2.params["expected_hwnd"], 801)
        self.assertFalse(deedee.has_pending_ide_review_confirm())

        # 4d. Reject -> asks confirmation -> "no" / "cancel" aborts cleanly!
        tr1 = deedee.respond("reject", strict_keywords=True, foreground_ctx=ag_ctx, inspect_ide_review_fn=_mock_inspect)
        self.assertEqual(tr1.action, "await_ide_review_confirm")
        self.assertIn("Reject all", tr1.spoken_reply)
        tr_cancel = deedee.respond("no", strict_keywords=True, foreground_ctx=ag_ctx)
        self.assertEqual(tr_cancel.action, "none")
        self.assertIn("cancelled", tr_cancel.spoken_reply.lower())
        self.assertFalse(deedee.has_pending_ide_review_confirm())

        # Saying "reject" while confirming "accept" cancels safely instead of clicking accept!
        deedee.respond("accept all", strict_keywords=True, foreground_ctx=ag_ctx, inspect_ide_review_fn=_mock_inspect)
        t_opp = deedee.respond("reject", strict_keywords=True, foreground_ctx=ag_ctx)
        self.assertEqual(t_opp.action, "none")
        self.assertIn("cancelled", t_opp.spoken_reply.lower())

        # Taglish confirmation ("oo" / "sige") proceeds cleanly for reject!
        deedee.respond("please reject", strict_keywords=True, foreground_ctx=ag_ctx, inspect_ide_review_fn=_mock_inspect)
        tr_go = deedee.respond("sige", strict_keywords=True, foreground_ctx=ag_ctx)
        self.assertEqual(tr_go.action, "ide_review_action")
        self.assertEqual(tr_go.params["decision"], "reject")

        # Standby background chatter safety
        for bg in (
            "i accept your apology",
            "they will reject the proposal later",
            "except for tomorrow morning",
        ):
            self.assertTrue(
                deedee.respond(bg, strict_keywords=True, foreground_ctx=ag_ctx, inspect_ide_review_fn=_mock_inspect).ignored,
                f"Should ignore background chatter: {bg!r}",
            )

        # 5. Controller HUD Speak-First + Telegram chat confirmation roundtrip
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sent_msgs: list[str] = []

            class _CapTg(_DummyTg):
                def send_message(self, chat_id: int, text: str, reply_markup: Any = None) -> int:
                    sent_msgs.append(text)
                    return len(sent_msgs)

            cfg = cfg_mod.RemoteConfig(
                bot_token="123456789:AAFakeTokenForIdeReview1234567890",
                authorized_user_id=900001,
                authorized_chat_id=900001,
                voice_assistant_name="DeeDee",
                owner_name="Eron",
            )
            logger = logging.getLogger("kaboom.test.idereview")
            logger.handlers.clear()
            logger.addHandler(logging.NullHandler())

            review_calls: list[dict[str, Any]] = []
            ctrl = ctrl_mod.KaboomRemoteController(
                config=cfg,
                client=_CapTg(),  # type: ignore[arg-type]
                logger=logger,
                snapshot_path=tmp_dir / "snap.json",
                log_dir=tmp_dir,
                use_global_escape=False,
                hostname="TEST-PC",
                inspect_ide_review_fn=_mock_inspect,
                ide_review_action_fn=lambda **kw: (
                    review_calls.append(kw),
                    desk_mod.DesktopActionResult(ok=True, summary=f"Done! Clicked {kw.get('expected_button_name') or kw['decision']} in Antigravity."),
                )[1],
                foreground_ctx_fn=lambda: ag_ctx,
            )

            # HUD Speak-First: "accept" asks -> "confirm" defers -> execute clicks!
            h1 = ctrl.handle_hud_command("accept", from_voice=True, defer_execution=True, strict_keywords=True)
            self.assertEqual(h1["action"], "await_ide_review_confirm")
            self.assertEqual(h1["pending_action_id"], "")
            self.assertEqual(review_calls, [])

            h2 = ctrl.handle_hud_command("confirm", from_voice=True, defer_execution=True, strict_keywords=True)
            self.assertEqual(h2["action"], "ide_review_action")
            self.assertTrue(h2["pending_action_id"])
            h2_done = ctrl.execute_pending_hud_action(h2["pending_action_id"])
            self.assertTrue(h2_done["ok"])
            self.assertEqual(len(review_calls), 1)
            self.assertEqual(review_calls[-1]["decision"], "accept")

            # Telegram chat: "reject" asks -> "yes" resolves IDE confirmation (NOT "No pending Rest Well")!
            ctrl._dispatch_natural_command("reject", source="text")
            self.assertTrue(any("are you sure" in m.lower() for m in sent_msgs))
            ctrl._dispatch_natural_command("yes", source="text")
            self.assertEqual(len(review_calls), 2)
            self.assertEqual(review_calls[-1]["decision"], "reject")

        # Whisper prompt hint includes accept/reject AND dynamic folder names within budget
        from kaboom.remote.intents import RuleBasedIntentParser

        hint = RuleBasedIntentParser("DeeDee").build_whisper_prompt_hint(["TrackQA"])
        for kw in ("accept", "accept all", "reject", "reject all", "TrackQA"):
            self.assertIn(kw, hint)
        self.assertLessEqual(len(hint), 500)


if __name__ == "__main__":
    unittest.main()
