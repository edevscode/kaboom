"""Conversational AI brain & multi-turn memory for DeeDee Program Assistant.

Combines:
1. Ultra-fast deterministic English + Taglish understanding for greetings, small talk,
   program assistant actions (`open_app`, `open_project`, `send_ai_prompt`), KABOOM Core
   commands, and visual monitoring — works cleanly even without an LLM API key.
2. Optional Groq Llama 3.3 (`llama-3.3-70b-versatile`) conversational fallback using the
   same free Groq API key (pure stdlib HTTPS JSON, zero extra deps) for natural open-ended
   dialogue and flexible multi-turn phrasings, strictly bounded to allowlisted actions.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import http.client
import json
import re
import ssl
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from kaboom.remote.config import DEFAULT_LLM_MODEL, redact_token
from kaboom.remote.desktop_actions import (
    ForegroundContext,
    IDEReviewButton,
    ScreenInputInspection,
    find_installed_pc_app,
    find_project_folder,
    is_known_website_name,
    is_special_windows_tool,
    normalize_app_key,
)
from kaboom.remote.intents import RuleBasedIntentParser, _detect_visual_modifier, strip_assistant_prefix
from kaboom.remote.voice import GROQ_API_BASE


ALLOWED_ASSISTANT_ACTIONS: frozenset[str] = frozenset(
    {
        "none",
        "open_app",
        "open_website",
        "browser_new_tab",
        "browser_incognito",
        "media_control",
        "spotify_control",
        "control_brightness",
        "control_volume",
        "await_brightness",
        "await_volume",
        "take_screenshot",
        "smart_close",
        "window_state",
        "open_project",
        "await_folder",
        "open_chat_panel",
        "close_window",
        "switch_window",
        "switch_tab",
        "close_tab",
        "await_prompt",
        "prompt_append",
        "prompt_confirm",
        "send_ai_prompt",
        "await_field_type",
        "await_field_search",
        "type_text_field",
        "search_field",
        "press_enter",
        "await_ide_review_confirm",
        "ide_review_action",
        "rest_well",
        "restart",
        "confirm",
        "cancel",
        "wake_up",
        "dry_run_rest_well",
        "dry_run_restart",
        "dry_run_wake_up",
        "dry_run_menu",
        "status",
        "menu",
        "live_screen",
        "screenshot",
        "visual_monitor_on",
        "visual_monitor_off",
        "stop_conversation",
    }
)


@dataclass(frozen=True)
class AssistantTurnResult:
    """Structured conversational response + optional allowlisted desktop/KABOOM action."""

    spoken_reply: str
    action: str = "none"
    params: dict[str, Any] = field(default_factory=dict)
    show_live: Optional[bool] = None
    continue_listening: bool = True
    awake: bool = True
    ignored: bool = False
    expecting_long_speech: bool = False
    prompt_mode: str = "idle"      # "idle" | "collecting" | "confirming"
    prompt_has_text: bool = False
    display_reply: str = ""

    @property
    def ui_text(self) -> str:
        return self.display_reply or self.spoken_reply


@dataclass
class ConversationMemory:
    """Thread-safe short-term multi-turn context for DeeDee."""

    max_turns: int = 10
    last_app: str = "antigravity"
    last_project_name: str = ""
    last_project_path: str = ""
    chat_panel_open: bool = False
    awaiting_folder_until: float = 0.0
    awaiting_level_kind: str = ""  # "" | "brightness" | "volume"
    awaiting_level_until: float = 0.0
    awaiting_field_mode: str = ""  # "" | "type" | "search"
    awaiting_field_until: float = 0.0
    awaiting_field_hwnd: int = 0
    awaiting_ide_review_decision: str = ""  # "" | "accept" | "reject"
    awaiting_ide_review_scope: str = "auto"  # "auto" | "all" | "file"
    awaiting_ide_review_label: str = ""
    awaiting_ide_review_hwnd: int = 0
    awaiting_ide_review_until: float = 0.0
    prompt_stage: str = "idle"  # "idle" | "collecting" | "confirming"
    prompt_chunks: list[str] = field(default_factory=list)
    turns: deque[dict[str, str]] = field(default_factory=lambda: deque(maxlen=20))

    @property
    def awaiting_prompt(self) -> bool:
        return self.prompt_stage == "collecting"

    @awaiting_prompt.setter
    def awaiting_prompt(self, value: bool) -> None:
        self.prompt_stage = "collecting" if value else "idle"
        if not value:
            self.prompt_chunks.clear()

    def record(self, user_text: str, assistant_text: str) -> None:
        if user_text:
            self.turns.append({"role": "user", "content": user_text[:400]})
        if assistant_text:
            self.turns.append({"role": "assistant", "content": assistant_text[:400]})
        while len(self.turns) > self.max_turns * 2:
            self.turns.popleft()


# --- Program Assistant & Conversational Regex Matchers ---

_FAREWELL_RE = re.compile(
    r"^(?:bye|goodbye|bye\s+bye|see\s+you|stop\s+listening|pause\s+listening|mute\s+mic|"
    r"that'?s\s+all|that\s+is\s+all|i'?m\s+done|all\s+done|we'?re\s+done|no\s+more|"
    r"nothing\s+else|i\s+don'?t\s+need\s+you|don'?t\s+need\s+anything|"
    r"go\s+to\s+sleep|standby|stand\s+by(?!\s+me\b)|dismiss|sleep\s+deedee|"
    r"tapos\s+na|okay\s+na|ok\s+na|ayos\s+na|tama\s+na\s+muna|pahinga\s+ka\s+muna|"
    r"wala\s+na|salamat\s+okay\s+na|thanks\s+that'?s\s+all|thank\s+you\s+that'?s\s+all)(?:[\s,!.]+.*)?$",
    re.IGNORECASE,
)
_THANKS_RE = re.compile(
    r"^(?:thanks|thank\s+you|thx|ty|salamat|maraming\s+salamat)(?:[\s,!.]+.*)?$",
    re.IGNORECASE,
)
_HOW_ARE_YOU_RE = re.compile(
    r"^(?:how\s+are\s+you|how'?s\s+it\s+going|what'?s\s+up|kamusta\s+ka|kumusta\s+ka)\b",
    re.IGNORECASE,
)
_IM_GOOD_RE = re.compile(
    r"^(?:i'?m\s+(?:good|fine|great|okay|ok)|doing\s+(?:good|great|well)|okay\s+lang|ok\s+lang|mabuti|ayos\s+lang)\b",
    re.IGNORECASE,
)
_WHO_ARE_YOU_RE = re.compile(
    r"\b(?:who\s+are\s+you|what\s+is\s+your\s+name|sino\s+ka|anong\s+pangalan\s+mo)\b",
    re.IGNORECASE,
)

# AI chat panel & prompt patterns (step-by-step workflow: open chat panel -> ask prompt -> send prompt)
_OPEN_CHAT_ONLY_RE = re.compile(
    r"\b(?:open|buksan|focus|go\s+to|show|pull\s+up)\b\s+(?:the\s+|my\s+)?(?:ai\s+)?(?:chat\s*(?:panel|box|window)?|agent\s*(?:panel|chat))\b",
    re.IGNORECASE,
)

# Request to type a prompt WITHOUT providing the prompt text yet -> DeeDee asks "Okay, what's your prompt?"
# Forgives Whisper punctuation pauses like "Type, This Prompt." or repeated "Type this prompt, type this prompt."
_ASK_PROMPT_RE = re.compile(
    r"^(?:(?:if\s+it'?s\s+(?:already\s+)?open|kung\s+naka\s*open\s+na|it'?s\s+(?:already\s+)?open)[\s,]*)*"
    r"(?:(?:can\s+you|please|i\s+want\s+to|let'?s|paki)[\s,]+)?"
    r"(?:(?:type|write|send|enter|put|input|give|lagay)[\s,]+"
    r"(?:(?:on|in|into|to|sa)[\s,]+(?:the[\s,]+)?(?:ai[\s,]*)?(?:chat(?:[\s,]*(?:panel|box))?)[\s,]+)?"
    r"(?:(?:this|a|the|my|ng)[\s,]+)?prompt(?:[\s,]+(?:on|in|into|to|sa)[\s,]+(?:the[\s,]*)?(?:ai[\s,]*)?(?:chat(?:[\s,]*(?:panel|box))?))?(?:[\s,]+(?:please|pls|na))?[\s,.!?]*)+$",
    re.IGNORECASE,
)

# Universal active-screen Text Field ("type" / "please type") vs. Search Bar ("search" / "please search") triggers.
# Strictly full-utterance anchored so conversational sentences in Standby never false-trigger,
# and NEVER collides with "type this prompt", "search on google <q>", "search and play <song>", or "open search panel".
_ASK_FIELD_TYPE_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|pls|paki|pakisuyo|mag)[\s,\-]+)?"
    r"(?:i[\-\s]?)?type"
    r"(?:[\s,]+(?:mo|na|naman))?"
    r"(?:[\s,]+(?:here|now|sa\s+(?:text\s*)?field|(?:on|in|into)\s+(?:the\s+|this\s+)?(?:text\s*)?field))?"
    r"(?:[\s,]+(?:please|pls|na|now))?[\s,.!?]*$",
    re.IGNORECASE,
)
_ASK_FIELD_SEARCH_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|pls|paki|pakisuyo|mag)[\s,\-]+)?"
    r"(?:(?:i[\-\s]?)?(?:search|seach|serch)|hanapin|maghanap)"
    r"(?:[\s,]+(?:mo|na|naman))?"
    r"(?:[\s,]+(?:here|now|bar|sa\s+search\s*bar|(?:on|in|into)\s+(?:the\s+|this\s+)?search\s*bar))?"
    r"(?:[\s,]+(?:please|pls|na|now))?[\s,.!?]*$",
    re.IGNORECASE,
)

# Universal submit / press Enter command ("enter", "please enter", "press enter", "hit enter", "submit", "paki enter")
# Strictly full-utterance anchored so conversational sentences in Standby never false-trigger!
_PRESS_ENTER_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|pls|paki|pakisuyo)[\s,\-]+)?"
    r"(?:"
    r"(?:(?:press|hit|tap|click|push|i[\-\s]?)[\s,]+(?:the[\s,]+)?)?enter(?:[\s,]+key)?"
    r"|(?:i[\-\s]?)?submit(?:[\s,]+(?:it|this|that|now|mo|na))?"
    r")"
    r"(?:[\s,]+(?:mo|na|naman|now|please|pls))?[\s,.!?]*$",
    re.IGNORECASE,
)

# Antigravity / IDE file-edit Accept & Reject commands (strictly full-utterance anchored + always requires confirmation!)
_IDE_ACCEPT_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|pls|paki|pakisuyo)[\s,\-]+)?"
    r"(?:(?:click|press|hit|tap)[\s,]+(?:the[\s,]+)?)?"
    r"(?:(?:i[\-\s]?)?accept(?:[\s,]+(?:mo|na|naman))?"
    r"(?:[\s,]+(?:the[\s,]+|this[\s,]+|these[\s,]+)?)?"
    r"(?:(all)(?:[\s,]+(?:the[\s,]+)?(?:changes|edits|files))?|(file|this[\s,]+file)|(changes|edits|it|this|that))?"
    r"|except[\s,]+(all)(?:[\s,]+(?:changes|edits|files))?"
    r"|except[\s,]+(changes|edits|file))"
    r"(?:[\s,]+(?:in|on|sa)[\s,]+antigravity)?"
    r"(?:[\s,]+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)
_IDE_REJECT_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|pls|paki|pakisuyo)[\s,\-]+)?"
    r"(?:(?:click|press|hit|tap)[\s,]+(?:the[\s,]+)?)?"
    r"(?:i[\-\s]?)?reject(?:[\s,]+(?:mo|na|naman))?"
    r"(?:[\s,]+(?:the[\s,]+|this[\s,]+|these[\s,]+)?)?"
    r"(?:(all)(?:[\s,]+(?:the[\s,]+)?(?:changes|edits|files))?|(file|this[\s,]+file)|(changes|edits|it|this|that))?"
    r"(?:[\s,]+(?:in|on|sa)[\s,]+antigravity)?"
    r"(?:[\s,]+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)
_IDE_REVIEW_CANCEL_RE = re.compile(
    r"^(?:no|nope|nah|no\s+thanks|no\s+thank\s+you|cancel|never\s*mind|nevermind|stop|abort|"
    r"don'?t|do\s+not|hindi|hindi\s+na|huwag|huwag\s+na|wag|wag\s+na|bawi|skip)(?:[\s,.!?]+.*)?$",
    re.IGNORECASE,
)
_IDE_REVIEW_CONFIRM_RE = re.compile(
    r"^(?:yes|yeah|yep|yup|confirm|confirmed|proceed|go|go\s+ahead|go\s+na|do\s+it|ok|okay|"
    r"oo|oo\s+na|oo\s+sige|sige|sige\s+na|tuloy|tuloy\s+na|ituloy|ituloy\s+na|ituloy\s+mo|"
    r"yes\s+please|yes\s+confirm|yes\s+proceed|confirm\s+it|proceed\s+now|go\s+ahead\s+and\s+(?:accept|reject))"
    r"(?:[\s,]+(?:please|pls|na|now|deedee))?[\s,.!?]*$",
    re.IGNORECASE,
)

_CANCEL_PROMPT_RE = re.compile(
    r"^(?:cancel(?:\s+(?:the\s+|this\s+)?prompt)?|never\s*mind|nevermind|stop(?:\s+(?:prompt|listening))?|abort|"
    r"bye|bye[\s\-]+bye|goodbye|delete\s+(?:the\s+)?prompt|erase\s+(?:the\s+)?prompt|wag\s+na|huwag\s+na|hindi\s+na|skip)[\s,.!?]*$",
    re.IGNORECASE,
)

# Phrases during prompt_confirm ("Do you have anything else to add?") meaning "No, send it now!"
_PROMPT_CONFIRM_SEND_RE = re.compile(
    r"^(?:no|nope|nah|none|nothing|nothing\s+else|no\s+more|no\s+thanks|no\s+thank\s+you|"
    r"that'?s\s+all|that\s+is\s+all|that'?s\s+it|that\s+is\s+it|all\s+good|i'?m\s+done|done|send|send\s+it|send\s+now|type\s+it|submit|"
    r"go\s+ahead|proceed|okay\s+na|ok\s+na|wala|wala\s+na|tapos\s+na|sige\s+send|oo\s+send|yes\s+send)(?:[\s,.!?]+.*)?$",
    re.IGNORECASE,
)

# Phrases during prompt_confirm meaning "Yes, I want to add more!" (optionally with extra text right after)
_PROMPT_CONFIRM_ADD_RE = re.compile(
    r"^(?:yes|yeah|yep|yup|oo|meron|meron\s+pa|add|add\s+more|wait|hold\s+on|more|dagdag|may\s+idadagdag)"
    r"(?:[\s,.:;!?-]+(.*))?$",
    re.IGNORECASE,
)

# Explicit auto-confirm phrases while collecting prompt chunks (skips 15s idle & "anything else?" question!)
_PROMPT_COLLECT_DONE_RE = re.compile(
    r"^(?:that'?s\s+all|that\s+is\s+all|that'?s\s+it|that\s+is\s+it|i'?m\s+done|all\s+done|done|"
    r"done\s+prompt|finish\s+prompt|send\s+it|send\s+now|submit|tapos\s+na|wala\s+na|okay\s+na|ok\s+na)"
    r"(?:[\s,.!?]+(?:please|pls|deedee|didi|now|thanks|thank\s+you))?[\s,.!?]*$",
    re.IGNORECASE,
)

# Trailing auto-confirm phrase at the end of a prompt sentence (e.g. "Hello, fix login bug, that's all")
_PROMPT_TRAILING_DONE_RE = re.compile(
    r"[\s,.;:!?-]+(?:that'?s\s+all|that\s+is\s+all|that'?s\s+it|that\s+is\s+it|tapos\s+na|wala\s+na|send\s+it\s+now|send\s+it)"
    r"(?:[\s,.!?]+(?:please|pls|deedee|didi|now|thanks|thank\s+you))?[\s,.!?]*$",
    re.IGNORECASE,
)

# Universal single-word close ("close", "close it", "close this", "isara", "paki close")
_SMART_CLOSE_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:close|closed|isara|sara)(?:[\s,]+(?:mo|na|naman))?"
    r"(?:[\s,]+(?:it|this|that|yan|to))?"
    r"(?:[\s,]+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)

# Window maximize / minimize / restore patterns (strictly full-utterance anchored for Standby safety)
_WINDOW_STATE_GENERIC_NOUNS: frozenset[str] = frozenset(
    {"window", "this", "it", "that", "screen", "app", "current", "active", "current window", "active window"}
)
_WINDOW_MAXIMIZE_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:maximize|maximise|full\s*screen|palakihin)"
    r"(?:[\s,]+(?:mo|na|naman))?"
    r"(?:[\s,]+(?:the|this|my|current|active|yung))?"
    r"(?:[\s,]+([a-zA-Z0-9][a-zA-Z0-9\s\-]{0,28}?))?"
    r"(?:[\s,]+(?:window|app))?(?:[\s,]+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)
_WINDOW_MINIMIZE_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:minimize|minimise|hide\s+(?:the\s+|this\s+|current\s+)?window|paliitin)"
    r"(?:[\s,]+(?:mo|na|naman))?"
    r"(?:[\s,]+(?:the|this|my|current|active|yung))?"
    r"(?:[\s,]+([a-zA-Z0-9][a-zA-Z0-9\s\-]{0,28}?))?"
    r"(?:[\s,]+(?:window|app))?(?:[\s,]+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)
_WINDOW_RESTORE_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:restore\s+(?:the\s+|this\s+|current\s+)?window|unmaximize|unmaximise|normal\s+size)"
    r"(?:[\s,]+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)

# Close current window patterns ("close current window", "close this window", "close antigravity window")
_CLOSE_WINDOW_RE = re.compile(
    r"\b(?:close|isara|sara|exit)\b\s+(?:the\s+|this\s+|my\s+)?(?:(current|active|focused|this)\s+)?"
    r"(?:(antigravity(?:\s+ide)?|anti[\s\-]?gravity|entigravity|vs\s*code|vscode|cursor|windsurf|"
    r"google\s+chrome|chrome|microsoft\s+edge|edge|firefox|notepad|terminal|explorer)\s+)?"
    r"window\b",
    re.IGNORECASE,
)

# Tab workflow patterns (checked BEFORE switch_window so "switch to tab 2" always routes to switch_tab!)
# Includes common Whisper homophones & Tagalog numbers (e.g. "Switch the tab to" -> 2, "Switched to dev vibe" -> 5)
_TAB_WORD_TO_NUM: dict[str, int] = {
    "1": 1, "one": 1, "first": 1, "won": 1, "wan": 1, "uno": 1, "isa": 1,
    "2": 2, "two": 2, "second": 2, "to": 2, "too": 2, "tu": 2, "do": 2, "dos": 2, "dalawa": 2,
    "3": 3, "three": 3, "third": 3, "tree": 3, "free": 3, "tri": 3, "tres": 3, "tatlo": 3,
    "4": 4, "four": 4, "fourth": 4, "for": 4, "fore": 4, "por": 4, "apat": 4,
    "5": 5, "five": 5, "fifth": 5, "fibe": 5, "vibe": 5, "pipe": 5, "lima": 5,
    "6": 6, "six": 6, "sixth": 6, "siks": 6, "anim": 6,
    "7": 7, "seven": 7, "seventh": 7, "siben": 7, "pito": 7,
    "8": 8, "eight": 8, "eighth": 8, "ate": 8, "eyt": 8, "walo": 8,
    "9": 9, "nine": 9, "ninth": 9, "nayn": 9, "siyam": 9,
}
_TAB_NUM_TOKEN_PAT = (
    r"[1-9]|one|won|wan|uno|isa|two|to|too|tu|do|dos|dalawa|three|tree|free|tri|tres|tatlo|"
    r"four|for|fore|por|apat|five|fibe|vibe|pipe|lima|six|siks|anim|seven|siben|pito|"
    r"eight|ate|eyt|walo|nine|nayn|siyam"
)

_CLOSE_TAB_RE = re.compile(
    r"\b(?:close|closed|isara|sara)\b[\s,]+(?:the[\s,]+|this[\s,]+|my[\s,]+)?(?:current[\s,]+|active[\s,]+)?(?:tab|tabs|tap|top)\b",
    re.IGNORECASE,
)
_SWITCH_TAB_NUM_RE = re.compile(
    rf"(?:\b(?:switch(?:ed)?|sweet|swish|swit|go|open|jump|lipat)(?:[\s,]+(?:to|the|sa))?[\s,]+)?"
    rf"\btabs?[\s,]+(?:number[\s,]+)?({_TAB_NUM_TOKEN_PAT})\b"
    rf"|\b(?:switch(?:ed)?|sweet|swish|swit|go[\s,]+to|jump[\s,]+to|lipat(?:[\s,]+sa)?)[\s,]+(?:to[\s,]+|the[\s,]+|a[\s,]+)?"
    rf"(?:dev|dab|tap|top|tam|time)[\s,]+(?:number[\s,]+)?({_TAB_NUM_TOKEN_PAT})\b"
    rf"|\b(?:switch(?:ed)?|sweet|swish|swit|go|open|lipat)(?:[\s,]+(?:to|sa))?[\s,]+(?:the[\s,]+)?"
    rf"(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth)[\s,]+(?:tab|tabs|tap|top)\b",
    re.IGNORECASE,
)
_SWITCH_TAB_DIR_RE = re.compile(
    r"\b(previous|prev|last|back)[\s,]+(?:tab|tabs|tap|top|tub)\b"
    r"|\b(next|switch(?:ed)?|sweet|swish|swit|twitch|witch|which|change|lipat|palit)[\s,]+(?:(?:to|ng|sa|the|a)[\s,]+)*(?:(previous|prev|next|other|kabilang|sunod(?:\s+na)?)[\s,]+)?(?:tab|tabs|tap|top|tub|time|tam)\b"
    r"|\b(?:sunod(?:\s+na)?|kabilang)[\s,]+(?:tab|tabs|tap)\b"
    r"|\bswitch[\-\s]?t(?:ab|am|ap|op|ub)\b",
    re.IGNORECASE,
)

# Standalone phonetic recovery for Whisper's common mishearings of "switch tab"
# (e.g. "Switched up.", "Switched down!", "Switch top", "Switch tub", "Sleep, stuff.")
# Anchored to full utterance so conversational sentences like "I switched off the light" never trigger.
_SWITCH_TAB_PHONETIC_RE = re.compile(
    r"^(?:(?:can\s+you|please|pls|paki)[\s,]+)?"
    r"(?:switch(?:ed)?|sweet|swish|swit|twitch|witch|which|sleep|slip|sweep)[\s,\-]+"
    r"(?:(?:the|a|to)[\s,]+)?"
    r"(?:up|down|out|off|at|top|tap|tub|dab|dev|stab|stub|staff|stuff|step|stop|cap|cab|tab|tabs|tam|time)"
    r"(?:[\s,]+(?:please|pls|na|now))?[\s,.!?]*$",
    re.IGNORECASE,
)

# Window switching patterns ("switch window", "Sweet, you window.", "next window", "Switched Antigravity", "switch to Chrome")
_SWITCH_WINDOW_CYCLE_RE = re.compile(
    r"^(?:can\s+you[\s,]+|please[\s,]+)?"
    r"(?:(?:(previous|prev|last)[\s,]+windows?|"
    r"(?:(switch(?:ed)?|sweet|swish|swit|change|lipat)[\s,]+(?:to[\s,]+)?(?:the[\s,]+|you[\s,]+|your[\s,]+|a[\s,]+)?(?:(previous|prev|next|other)[\s,]+)?windows?)|"
    r"(next|other)[\s,]+windows?)[\s,.!?]*)+$",
    re.IGNORECASE,
)
_SWITCH_WINDOW_TARGET_RE = re.compile(
    r"\b(?:switch(?:ed)?(?:\s+window)?\s+to|go\s+to|focus(?:\s+on)?|lipat\s+sa)\s+(?:the\s+|my\s+)?"
    r"([a-zA-Z0-9][a-zA-Z0-9._\-\s]{0,44}?)(?:\s+(?:window|app|tab))?[\s,.!?]*$",
    re.IGNORECASE,
)
_SWITCH_BARE_APP_RE = re.compile(
    r"^(?:can\s+you[\s,]+|please[\s,]+)?(?:switch(?:ed)?|sweet|swish|lipat)[\s,]+(?:the[\s,]+|my[\s,]+)?"
    r"([a-zA-Z0-9][a-zA-Z0-9_\-\s]{1,30}?)(?:\s+(?:window|app))?[\s,.!?]*$",
    re.IGNORECASE,
)

# Custom Spotify controls: Play ALL Liked Songs + Detailed `<Song> by <Artist>` search & play
_SPOTIFY_LIKED_SONGS_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:(shuffle)|(?:i[\-\s]?play|play|resume))"
    r"(?:[\s,]+(?:mo|na|naman))?"
    r"(?:[\s,]+(?:all|lahat|ng|ang|yung|the|my|ko))*"
    r"[\s,]+(?:spotify[\s,]+)?(?:liked|like)[\s,]+songs?"
    r"(?:[\s,]+(?:ko|playlist))?"
    r"(?:[\s,]+(?:on|in|sa)[\s,]+spotify)?"
    r"(?:[\s,]+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)

_SPOTIFY_PLAY_SONG_BY_ARTIST_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:(playback)[\s,]+|(?:(?:search[\s,]+(?:and|then|&)[\s,]+)?(?:i[\-\s]?play|play)|spotify[\s,]+play)"
    r"(?:[\s,]+(?:mo|na|naman))?"
    r"(?:[\s,]+(?:the[\s,]+song|song|track|yung|ang|ng))?[\s,]+)"
    r"[\"'\u201c]?(.+?)[\"'\u201d]?[\s,]+\bby\b[\s,]+[\"'\u201c]?(.+?)[\"'\u201d]?"
    r"(?:[\s,]+(?:on|in|sa)[\s,]+spotify)?"
    r"(?:[\s,]+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)

# PC Hardware Controls: Brightness, Volume, and Take SS (current open window screenshot)
_PERCENT_WORD_UNITS: dict[str, int] = {
    "zero": 0, "oh": 0,
    "one": 1, "two": 2, "three": 3, "four": 4, "por": 4, "five": 5, "fibe": 5, "pibe": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "sampu": 10, "dalawampu": 20, "tatlumpu": 30, "apatnapu": 40,
    "limampu": 50, "animnapu": 60, "pitumpu": 70, "walumpu": 80, "siyamnapu": 90,
}
_PERCENT_WORD_TENS: dict[str, int] = {
    "twenty": 20, "twenti": 20,
    "thirty": 30, "terty": 30, "tirty": 30,
    "forty": 40, "fourty": 40, "porty": 40, "porti": 40,
    "fifty": 50, "fifti": 50, "pipty": 50, "pipti": 50, "pepti": 50, "pipt": 50, "pept": 50,
    "sixty": 60, "siksti": 60,
    "seventy": 70, "sebenti": 70, "sibenti": 70,
    "eighty": 80, "eyti": 80,
    "ninety": 90, "naynti": 90,
}
_PERCENT_PHONETIC_PHRASES: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"\b(?:pip[\s\-]+t|pip[\s\-]+ti|pip[\s\-]+tea|fifth[\s\-]+t|pep[\s\-]+t|fip[\s\-]+t)\b", re.IGNORECASE), 50),
    (re.compile(r"\b(?:for[\s\-]+tea|four[\s\-]+tea|our[\s\-]+team|for[\s\-]+team|four[\s\-]+team|por[\s\-]+ti)\b", re.IGNORECASE), 40),
    (re.compile(r"\b(?:eight[\s\-]+tea|ate[\s\-]+tea)\b", re.IGNORECASE), 80),
    (re.compile(r"\b(?:nine[\s\-]+tea)\b", re.IGNORECASE), 90),
    (re.compile(r"\b(?:six[\s\-]+tea)\b", re.IGNORECASE), 60),
    (re.compile(r"\b(?:seven[\s\-]+tea)\b", re.IGNORECASE), 70),
)


def _parse_percent_number(text: str) -> Optional[int]:
    """Extract an integer percentage (0-100) from digits or spoken English/Tagalog/Whisper words."""
    s = (text or "").lower().strip()
    if not s:
        return None
    m_dig = re.search(r"\b(\d{1,3})\s*(?:%|percent)?\b", s)
    if m_dig:
        val = int(m_dig.group(1))
        if 0 <= val <= 100:
            return val
    if re.search(r"\b(?:one\s+hundred|a\s+hundred|hundred|isang\s+daan)\b", s):
        return 100
    if re.search(r"\bhalf\b", s):
        return 50
    for pat, num in _PERCENT_PHONETIC_PHRASES:
        if pat.search(s):
            return num
    toks = re.findall(r"[a-z]+", s)
    for idx, tok in enumerate(toks):
        if tok in _PERCENT_WORD_TENS:
            base = _PERCENT_WORD_TENS[tok]
            if idx + 1 < len(toks) and toks[idx + 1] in _PERCENT_WORD_UNITS and 1 <= _PERCENT_WORD_UNITS[toks[idx + 1]] <= 9:
                return min(100, base + _PERCENT_WORD_UNITS[toks[idx + 1]])
            return base
        if tok in _PERCENT_WORD_UNITS:
            return _PERCENT_WORD_UNITS[tok]
    return None


def _extract_relative_delta(text: str, default_delta: int) -> int:
    m_by = re.search(r"\bby\s+([a-z0-9%\-\s]{1,20})", text, re.IGNORECASE)
    if m_by:
        val = _parse_percent_number(m_by.group(1))
        if val is not None and 1 <= val <= 100:
            return val
    return default_delta


_BRIGHTER_STANDALONE_RE = re.compile(
    r"^(?:(?:can\s+you|please|paki)[\s,]+)?(?:make\s+(?:the\s+|my\s+)?(?:screen|display|it)\s+)?brighter(?:[\s,]+by\s+\d+%?)?[\s,.!?]*$",
    re.IGNORECASE,
)
_DIMMER_STANDALONE_RE = re.compile(
    r"^(?:(?:can\s+you|please|paki)[\s,]+)?(?:(?:make\s+(?:the\s+|my\s+)?(?:screen|display|it)\s+)?dimmer|dim\s+(?:the\s+|my\s+)?(?:screen|display))(?:[\s,]+by\s+\d+%?)?[\s,.!?]*$",
    re.IGNORECASE,
)
_BRIGHTNESS_WORD_RE = re.compile(
    r"\bbright(?:ness|nes)\b|\b(?:adjust|set|change|make|lower|raise|increase|decrease)\b.*\bbrightest\b",
    re.IGNORECASE,
)


def _parse_brightness_command(clean_body: str) -> Optional[dict[str, Any]]:
    """Parse English/Taglish brightness commands into `{mode, level?, delta?}`."""
    s = (clean_body or "").strip()
    if not s or len(s.split()) > 9:
        return None
    if _BRIGHTER_STANDALONE_RE.match(s):
        return {"mode": "up", "delta": _extract_relative_delta(s, 15)}
    if _DIMMER_STANDALONE_RE.match(s):
        return {"mode": "down", "delta": _extract_relative_delta(s, 15)}
    if not _BRIGHTNESS_WORD_RE.search(s):
        return None

    low = s.lower()
    if re.search(r"\b(?:max|maximum|full|highest)\b", low):
        return {"mode": "set", "level": 100}
    if re.search(r"\b(?:min|minimum|lowest)\b", low):
        return {"mode": "set", "level": 10}
    if re.search(r"\b(?:increase|raise|turn\s+up|up|higher|brighter|lakasan|taasan|dagdag)\b", low):
        if re.search(r"\b(?:to|sa)\s+(?:\d{1,3}|[a-z]+)\b", low) and not re.search(r"\bby\b", low):
            lvl = _parse_percent_number(re.sub(r"^.*\b(?:to|sa)\b", "", low))
            if lvl is not None:
                return {"mode": "set", "level": lvl}
        return {"mode": "up", "delta": _extract_relative_delta(low, 15)}
    if re.search(r"\b(?:decrease|lower|turn\s+down|down|dim|dimmer|hinaan|babaan|bawas)\b", low):
        if re.search(r"\b(?:to|sa)\s+(?:\d{1,3}|[a-z]+)\b", low) and not re.search(r"\bby\b", low):
            lvl = _parse_percent_number(re.sub(r"^.*\b(?:to|sa)\b", "", low))
            if lvl is not None:
                return {"mode": "set", "level": lvl}
        return {"mode": "down", "delta": _extract_relative_delta(low, 15)}
    lvl = _parse_percent_number(low)
    if lvl is not None:
        return {"mode": "set", "level": lvl}
    if re.search(r"\b(?:what(?:'s|\s+is)|check|current|ano)\b", low):
        return {"mode": "get"}
    # User said "adjust brightness" / "and just the brightness" / "set brightness" without a number -> ask cleanly!
    if re.search(r"\b(?:adjust|just|set|change|i[\-\s]?adjust)\b", low):
        return {"mode": "ask"}
    return None


_MUTE_STANDALONE_RE = re.compile(
    r"^(?:(?:can\s+you|please|pls|paki)[\s,]+)?(?:i[\-\s]?)?mute"
    r"(?:[\s,]+(?:the|my|yung|ang))?"
    r"(?:[\s,]+(?:volume|audio|sound|pc|laptop|computer|speaker|speakers|system))?"
    r"(?:[\s,]+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)
_UNMUTE_STANDALONE_RE = re.compile(
    r"^(?:(?:can\s+you|please|pls|paki)[\s,]+)?(?:i[\-\s]?)?un[\-\s]?mute"
    r"(?:[\s,]+(?:the|my|yung|ang))?"
    r"(?:[\s,]+(?:volume|audio|sound|pc|laptop|computer|speaker|speakers|system))?"
    r"(?:[\s,]+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)
_LOUDER_STANDALONE_RE = re.compile(
    r"^(?:(?:can\s+you|please|paki)[\s,]+)?(?:(?:make\s+it|turn\s+it)\s+)?(?:louder|turn\s+it\s+up)(?:[\s,]+by\s+\d+%?)?[\s,.!?]*$",
    re.IGNORECASE,
)
_QUIETER_STANDALONE_RE = re.compile(
    r"^(?:(?:can\s+you|please|paki)[\s,]+)?(?:(?:make\s+it|turn\s+it)\s+)?(?:quieter|softer|turn\s+it\s+down)(?:[\s,]+by\s+\d+%?)?[\s,.!?]*$",
    re.IGNORECASE,
)
_VOLUME_WORD_RE = re.compile(
    r"\b(?:volume|vol|bolyum)\b"
    r"|\b(?:adjust|set|change|increase|decrease|raise|lower|turn\s+(?:up|down)|mute|un[\-\s]?mute|max|min|lakasan|hinaan|taasan|babaan)\b[\s,]+(?:the[\s,]+|my[\s,]+|ang[\s,]+|yung[\s,]+)?(?:audio|sound|speaker|speakers)\b"
    r"|\b(?:audio|sound)\b[\s,]+(?:up|down|level|to\s+\d|\d{1,3}\b)"
    # Real Whisper mishearings of "adjust the volume to <N>" / "turn volume" from live logs ("just in the bottom to pip-t", "turn body")
    r"|^(?:(?:and[\s,]+)?(?:a[\s,]*)?just|adjust|set|turn)(?:[\s,]+(?:in|the|my|up|down))*\s+(?:bottom|body|ballroom|value)\b",
    re.IGNORECASE,
)


def _parse_volume_command(clean_body: str) -> Optional[dict[str, Any]]:
    """Parse English/Taglish volume & mute commands into `{mode, level?, delta?}`."""
    s = (clean_body or "").strip()
    if not s or len(s.split()) > 9:
        return None
    if _UNMUTE_STANDALONE_RE.match(s):
        return {"mode": "unmute"}
    if _MUTE_STANDALONE_RE.match(s):
        return {"mode": "mute"}
    if _LOUDER_STANDALONE_RE.match(s):
        return {"mode": "up", "delta": _extract_relative_delta(s, 10)}
    if _QUIETER_STANDALONE_RE.match(s):
        return {"mode": "down", "delta": _extract_relative_delta(s, 10)}
    if not _VOLUME_WORD_RE.search(s):
        return None

    low = s.lower()
    if re.search(r"\bun[\-\s]?mute\b", low):
        return {"mode": "unmute"}
    if re.search(r"\bmute\b", low):
        return {"mode": "mute"}
    if re.search(r"\b(?:max|maximum|full|highest)\b", low):
        return {"mode": "set", "level": 100}
    if re.search(r"\b(?:min|minimum|lowest)\b", low):
        return {"mode": "set", "level": 0}
    if re.search(r"\b(?:increase|raise|turn\s+up|up|higher|louder|lakasan|taasan|dagdag)\b", low):
        if re.search(r"\b(?:to|sa)\s+(?:\d{1,3}|[a-z]+)\b", low) and not re.search(r"\bby\b", low):
            lvl = _parse_percent_number(re.sub(r"^.*\b(?:to|sa)\b", "", low))
            if lvl is not None:
                return {"mode": "set", "level": lvl}
        return {"mode": "up", "delta": _extract_relative_delta(low, 10)}
    if re.search(r"\b(?:decrease|lower|turn\s+down|down|quieter|softer|hinaan|babaan|bawas)\b", low):
        if re.search(r"\b(?:to|sa)\s+(?:\d{1,3}|[a-z]+)\b", low) and not re.search(r"\bby\b", low):
            lvl = _parse_percent_number(re.sub(r"^.*\b(?:to|sa)\b", "", low))
            if lvl is not None:
                return {"mode": "set", "level": lvl}
        return {"mode": "down", "delta": _extract_relative_delta(low, 10)}
    lvl = _parse_percent_number(low)
    if lvl is not None:
        return {"mode": "set", "level": lvl}
    if re.search(r"\b(?:what(?:'s|\s+is)|check|current|ano)\b", low):
        return {"mode": "get"}
    # User said "adjust volume" / "set volume" / "turn body" without a number -> ask cleanly!
    if re.search(r"\b(?:adjust|just|set|change|turn|i[\-\s]?adjust)\b", low):
        return {"mode": "ask"}
    return None


_TAKE_SS_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|pls|paki|pakisuyo)[\s,]+)?"
    r"(?:"
    r"(?:take|takes|grab|capture|get|do|kumuha\s+ng|kuha\s+ng)[\s,]+(?:a[\s,]+|an[\s,]+|the[\s,]+|this[\s,]+)?"
    r"(?:ss|s[\s.,\-]+s|s\.s\.?|screenshot|screen[\s\-]+shot|excess|asset|ass|ess)"
    r"|(?:pa[\s\-]?|mag[\s\-]?)?(?:ss|screenshot|screen[\s\-]+shot)(?:[\s,]+(?:this|window|current[\s,]+window|the[\s,]+window|the[\s,]+screen|ito|na|mo|please|pls))?"
    r"|(?:capture|snap)[\s,]+(?:this|the|current|active)[\s,]+(?:window|app)"
    r")(?:[\s,]+(?:of[\s,]+(?:this|the|current|active)[\s,]+(?:window|screen|app)|now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)


# Two-turn interactive folder request inside Antigravity ("open folder" -> "What is the name of the folder?")
_ASK_FOLDER_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:open|buksan|load)[\s,]+(?:a[\s,]+|the[\s,]+|my[\s,]+)?"
    r"(?:project[\s,]+folder|folder|project)(?:[\s,]+(?:inside|in|on|sa)[\s,]+antigravity)?"
    r"(?:[\s,]+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)

# Browser-only inner branch commands ("new tab", "NewTab", "open new tab", "open incognito")
_BROWSER_NEW_TAB_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:(?:open|add|create|buksan)[\s,]+(?:a[\s,]+|another[\s,]+)?)?"
    r"(?:new[\s,]*tab|bagong[\s,]+tab)"
    r"(?:[\s,]+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)
_BROWSER_INCOGNITO_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:(?:open|launch|start|buksan)[\s,]+(?:a[\s,]+|new[\s,]+)?)?"
    r"(?:incognito|in[\s\-]?cognito|private)[\s,]*(?:window|tab|mode|browser)?"
    r"(?:[\s,]+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)

# Universal media play/pause/skip patterns (strictly full-utterance anchored for Standby safety)
_MEDIA_NOUN_PAT = (
    r"(?:(?:tiktok|tik\s+tok|youtube|spotify)\s+)?"
    r"(?:video|vid|music|song|track|audio|media|playback|player|clip|reel|short)|"
    r"spotify|youtube|tiktok|tik\s+tok|it|that"
)
_MEDIA_PLAY_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:(?:click|press|hit|tap)[\s,]+(?:the[\s,]+)?)?"
    r"(?:i[\-\s]?play|play|resume|unpause|continue\s+playing)"
    r"(?:[\s,]+(?:mo|na|naman))?"
    rf"(?:[\s,]+(?:the|this|my|a|yung|ang|si|ng))?(?:[\s,]+({_MEDIA_NOUN_PAT}))?"
    r"(?:[\s,]+(?:button|now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)
_MEDIA_PAUSE_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:(?:click|press|hit|tap)[\s,]+(?:the[\s,]+)?)?"
    r"(?:i[\-\s]?pause|paused?|paws|pose|post|pos|paus|boss)"
    r"(?:[\s,]+(?:mo|na|naman))?"
    rf"(?:[\s,]+(?:the|this|my|a|yung|ang|si|ng))?(?:[\s,]+({_MEDIA_NOUN_PAT}))?"
    r"(?:[\s,]+(?:button|now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)
_MEDIA_STOP_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"stop(?:[\s,]+(?:mo|na))?"
    r"[\s,]+(?:the[\s,]+|this[\s,]+|my[\s,]+|yung[\s,]+)?"
    r"(video|vid|music|song|track|audio|media|spotify|youtube|tiktok|tik\s+tok)"
    r"(?:[\s,]+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)
_MEDIA_SKIP_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(next|skip|previous|prev|last|back)"
    r"[\s,]+(?:to[\s,]+)?(?:the[\s,]+|this[\s,]+)?"
    r"(song|track|music|video|vid)"
    r"(?:[\s,]+(?:please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)

# Explicit PC-app-ONLY identifier ("open app UiPath", "open app VS Code", "open program Word") — ZERO browser fallback!
# Requires space (not comma!) after 'app' so Whisper prompt echoes like "Open app, open website" are rejected.
_OPEN_APP_EXPLICIT_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:open|launch|start|buksan)\s+(?:the\s+|my\s+)?"
    r"(?:app|application|program|software|tool)\s+([a-zA-Z0-9][a-zA-Z0-9._\-\s]{1,36}?)"
    r"(?:\s+(?:now|please|pls|na))?[\s,.!?]*$",
    re.IGNORECASE,
)
_EXPLICIT_APP_BLOCKED_FIRST_WORDS: frozenset[str] = frozenset(
    {"open", "website", "site", "app", "application", "folder", "project", "google", "the", "a", "an", "to", "for", "and", "or", "on", "in"}
)

# Explicit open-website & Google search patterns (NO bare "Google <anything>" so "Google Play" never false-triggers!)
_OPEN_WEBSITE_EXPLICIT_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:open|buksan|visit|browse|load|go\s+to)[\s,]+(?:the[\s,]+)?"
    r"(?:website|web\s*site|site|url|link|webpage|web\s*page)[\s,:-]+(.+?)"
    r"(?:[\s,]+(?:on|in|sa)[\s,]+(?:google\s+)?chrome)?[\s,.!?]*$",
    re.IGNORECASE,
)
_VISIT_BROWSE_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:visit|browse)[\s,]+(.+?)"
    r"(?:[\s,]+(?:on|in|sa)[\s,]+(?:google\s+)?chrome)?[\s,.!?]*$",
    re.IGNORECASE,
)
_GOOGLE_SEARCH_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:google[\s,]+search|search[\s,]+(?:(?:on|in|sa)[\s,]+google|the[\s,]+web|web|google))[\s,:-]+(.+?)"
    r"(?:[\s,]+(?:on|in|sa)[\s,]+(?:google\s+)?chrome)?[\s,.!?]*$",
    re.IGNORECASE,
)
_GO_TO_DOMAIN_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?go\s+to[\s,]+(.+?)"
    r"(?:[\s,]+(?:on|in|sa)[\s,]+(?:google\s+)?chrome)?[\s,.!?]*$",
    re.IGNORECASE,
)

# Curated safe non-destructive commands for short-utterance fuzzy pronunciation recovery
# (NEVER includes destructive `rest_well` so noisy audio can never trigger shutdown!)
_FUZZY_SAFE_COMMANDS: tuple[tuple[str, str, dict[str, Any]], ...] = (
    ("switch window", "switch_window", {"target": "", "direction": "next"}),
    ("next window", "switch_window", {"target": "", "direction": "next"}),
    ("previous window", "switch_window", {"target": "", "direction": "previous"}),
    ("switch tab", "switch_tab", {"direction": "next"}),
    ("next tab", "switch_tab", {"direction": "next"}),
    ("previous tab", "switch_tab", {"direction": "previous"}),
    ("close tab", "close_tab", {}),
    ("close current tab", "close_tab", {}),
    ("new tab", "browser_new_tab", {}),
    ("open new tab", "browser_new_tab", {}),
    ("open incognito", "browser_incognito", {}),
    ("close window", "close_window", {"app": ""}),
    ("close current window", "close_window", {"app": ""}),
    ("maximize window", "window_state", {"state": "maximize", "target": ""}),
    ("minimize window", "window_state", {"state": "minimize", "target": ""}),
    ("take screenshot", "take_screenshot", {}),
    ("take a screenshot", "take_screenshot", {}),
    ("increase brightness", "control_brightness", {"mode": "up", "delta": 15}),
    ("decrease brightness", "control_brightness", {"mode": "down", "delta": 15}),
    ("brightness up", "control_brightness", {"mode": "up", "delta": 15}),
    ("brightness down", "control_brightness", {"mode": "down", "delta": 15}),
    ("increase volume", "control_volume", {"mode": "up", "delta": 10}),
    ("decrease volume", "control_volume", {"mode": "down", "delta": 10}),
    ("volume up", "control_volume", {"mode": "up", "delta": 10}),
    ("volume down", "control_volume", {"mode": "down", "delta": 10}),
    ("mute volume", "control_volume", {"mode": "mute"}),
    ("unmute volume", "control_volume", {"mode": "unmute"}),
    ("open antigravity", "open_app", {"app": "antigravity", "new_window": True}),
    ("open chrome", "open_app", {"app": "chrome", "new_window": True}),
    ("open edge", "open_app", {"app": "edge", "new_window": True}),
    ("open settings", "open_app", {"app": "settings", "new_window": False}),
    ("open search panel", "open_app", {"app": "search panel", "new_window": False}),
    ("open file manager", "open_app", {"app": "file manager", "new_window": False}),
    ("open file explorer", "open_app", {"app": "file explorer", "new_window": False}),
    ("open notepad", "open_app", {"app": "notepad", "new_window": False}),
    ("open word", "open_app", {"app": "word", "new_window": False}),
    ("open excel", "open_app", {"app": "excel", "new_window": False}),
    ("open workbench", "open_app", {"app": "workbench", "new_window": False}),
    ("open uipath", "open_app", {"app": "uipath", "new_window": False}),
    ("open telegram", "open_app", {"app": "telegram", "new_window": False}),
    ("open discord", "open_app", {"app": "discord", "new_window": False}),
    ("open youtube", "open_website", {"query": "youtube", "force_search": False}),
    ("open spotify", "open_website", {"query": "spotify", "force_search": False}),
    ("open tiktok", "open_website", {"query": "tiktok", "force_search": False}),
    ("open github", "open_website", {"query": "github", "force_search": False}),
    ("open facebook", "open_website", {"query": "facebook", "force_search": False}),
    ("open onlinejobs", "open_website", {"query": "onlinejobs.ph", "force_search": False}),
    ("play video", "media_control", {"action": "play", "target": "video"}),
    ("play music", "media_control", {"action": "play", "target": "music"}),
    ("play spotify", "media_control", {"action": "play", "target": "spotify"}),
    ("play youtube", "media_control", {"action": "play", "target": "youtube"}),
    ("play liked songs", "spotify_control", {"mode": "liked_songs", "shuffle": False}),
    ("play my liked songs", "spotify_control", {"mode": "liked_songs", "shuffle": False}),
    ("play all liked songs", "spotify_control", {"mode": "liked_songs", "shuffle": False}),
    ("shuffle liked songs", "spotify_control", {"mode": "liked_songs", "shuffle": True}),
    ("pause video", "media_control", {"action": "pause", "target": "video"}),
    ("pause music", "media_control", {"action": "pause", "target": "music"}),
    ("next song", "media_control", {"action": "next", "target": "song"}),
    ("previous song", "media_control", {"action": "previous", "target": "song"}),
    ("switch to chrome", "switch_window", {"target": "chrome", "direction": "next"}),
    ("switch to antigravity", "switch_window", {"target": "antigravity", "direction": "next"}),
    ("switch to youtube", "switch_window", {"target": "youtube", "direction": "next"}),
    ("switch to spotify", "switch_window", {"target": "spotify", "direction": "next"}),
    ("switch to github", "switch_window", {"target": "github", "direction": "next"}),
    ("open chat panel", "open_chat_panel", {"app": "antigravity"}),
    ("open ai chat panel", "open_chat_panel", {"app": "antigravity"}),
    ("open folder", "await_folder", {}),
    ("open project folder", "await_folder", {}),
    ("type this prompt", "await_prompt", {}),
    ("press enter", "press_enter", {}),
    ("hit enter", "press_enter", {}),
    ("submit it", "press_enter", {}),
    ("accept all", "await_ide_review_confirm", {"decision": "accept", "scope": "all"}),
    ("accept changes", "await_ide_review_confirm", {"decision": "accept", "scope": "auto"}),
    ("reject all", "await_ide_review_confirm", {"decision": "reject", "scope": "all"}),
    ("reject changes", "await_ide_review_confirm", {"decision": "reject", "scope": "auto"}),
    ("wake up", "wake_up", {}),
    ("status", "status", {}),
    ("live screen", "live_screen", {}),
)


def _match_fuzzy_safe_command(clean_body: str) -> Optional[tuple[str, dict[str, Any]]]:
    """Recover mispronounced / lightly garbled short commands (1-6 words) safely via SequenceMatcher."""
    norm = re.sub(r"[^a-z0-9\s]", " ", (clean_body or "").lower())
    norm = re.sub(r"\s+", " ", norm).strip()
    if not norm or len(norm) > 42:
        return None
    words = norm.split()
    if len(words) < 2 or len(words) > 6:
        return None
    best_score = 0.0
    best_match: Optional[tuple[str, dict[str, Any]]] = None
    for phrase, action, params in _FUZZY_SAFE_COMMANDS:
        # Avoid matching a 5-word sentence against a 2-word command
        p_words = phrase.split()
        if abs(len(words) - len(p_words)) > 2:
            continue
        # Prevent shared verb prefix ("open ", "switch ", "play ", "pause ") from inflating unrelated 2-word utterances
        w0_norm = "switch" if words[0] == "switched" else words[0]
        if w0_norm == p_words[0] and w0_norm in ("open", "play", "pause", "close", "switch") and len(words) >= 2 and len(p_words) >= 2:
            if w0_norm != "switch" and words[1] in _NON_WEBSITE_OPEN_WORDS:
                continue
            tail_ratio = SequenceMatcher(None, " ".join(words[1:]), " ".join(p_words[1:])).ratio()
            if tail_ratio < 0.72:
                continue
        ratio = SequenceMatcher(None, norm, phrase).ratio()
        if ratio > best_score:
            best_score = ratio
            best_match = (action, dict(params))
    if best_score >= 0.76 and best_match is not None:
        return best_match
    return None

# Combined prompt WITH inline prompt text
_AI_PROMPT_PATTERNS: tuple[tuple[re.Pattern[str], bool], ...] = (
    (
        re.compile(
            r"(?:open|buksan)\s+(?:the\s+)?(?:ai\s*)?(?:chat(?:\s*(?:panel|box))?)\b.*?"
            r"\b(?:type|write|send|enter|put|ask|input|lagay)\b(?:\s+(?:this|the|a))?(?:\s+prompt)?[\s:,\-\"'\u201c\u201d]+(.+)",
            re.IGNORECASE,
        ),
        True,
    ),
    (
        re.compile(
            r"\b(?:type|write|send|enter|put|input)\b\s+(?:on|in|into|to|sa)\s+(?:the\s+)?(?:ai\s*)?(?:chat(?:\s*(?:panel|box))?)"
            r"(?:\s+(?:this|the|a))?(?:\s+prompt)?[\s:,\-\"'\u201c\u201d]+(.+)",
            re.IGNORECASE,
        ),
        False,
    ),
    (
        re.compile(
            r"\b(?:type|write|send|ask|enter)\b\s+(?:this\s+|the\s+|a\s+)?prompt[\s:,\-\"'\u201c\u201d]+(.+)",
            re.IGNORECASE,
        ),
        False,
    ),
)

# Project folder patterns (including forgiving Whisper omissions & commas like "open project folder, track QA")
_PROJECT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:open|buksan|load|launch|can\s+you(?:\s+open)?)\s+(?:the\s+|my\s+)?(?:project\s+folder|project|folder|repo|repository)[\s,:-]+"
        r"(?:(?:named|called|na)[\s,:-]+)?[\"'`]?([a-zA-Z0-9][a-zA-Z0-9_\-\s]{0,44}?)[\"'`]?"
        r"(?:\s+(?:in|inside|on|sa)\s+(antigravity(?:\s+ide)?|entigravity|anti[\s\-]?gravity|vs\s*code|vscode|cursor|windsurf|explorer))?(?:[\s,.!?]*)$",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:open|buksan|load)\s+[\"'`]?([a-zA-Z0-9][a-zA-Z0-9_\-\s]{1,36}?)[\"'`]?\s+(?:project\s+folder|project|folder|repo)"
        r"(?:\s+(?:in|inside|on|sa)\s+(antigravity(?:\s+ide)?|entigravity|anti[\s\-]?gravity|vs\s*code|vscode|cursor|windsurf|explorer))?(?:[\s,.!?]*)$",
        re.IGNORECASE,
    ),
)

# Direct short project or unlimited website open ("open youtube", "open onlinejobs.ph", "open trackqa", "open animepahe")
_DIRECT_OPEN_TARGET_RE = re.compile(
    r"^(?:(?:can\s+you|could\s+you|please|paki)[\s,]+)?"
    r"(?:open|buksan|load|launch)\s+(?:(the|my)\s+)?"
    r"[\"'`]?([a-zA-Z0-9][a-zA-Z0-9._/\-\s]{0,62}?)[\"'`]?"
    r"(?:[\s,]+(?:website|site|page))?(?:[\s,]+(?:on|in|sa)[\s,]+(?:google\s+)?chrome)?(?:[\s,.!?]*)$",
    re.IGNORECASE,
)
_NON_PROJECT_OPEN_WORDS: frozenset[str] = frozenset(
    {
        "app",
        "apps",
        "application",
        "website",
        "site",
        "folder",
        "project",
        "open",
        "chat",
        "chat panel",
        "ai chat",
        "ai chat panel",
        "screen",
        "live",
        "live screen",
        "live view",
        "menu",
        "status",
        "my apps",
        "workspace",
        "my workspace",
        "browser",
        "tabs",
        "window",
        "another window",
    }
)

# Everyday non-website words blocked from bare "open <phrase>" fallback so Standby ignores TV/background speech
_NON_WEBSITE_OPEN_WORDS: frozenset[str] = frozenset(
    {
        "door", "doors", "window", "windows", "eyes", "eye", "mouth", "heart", "mind",
        "book", "books", "bottle", "bag", "box", "room", "house", "car", "gate", "gates",
        "fridge", "fire", "air", "space", "road", "water", "source", "letter", "question",
        "case", "arms", "hand", "hands", "ears", "phone", "laptop", "pc", "computer",
        "file", "files", "folder", "folders", "settings", "camera", "mic", "microphone",
        "volume", "sound", "light", "lights", "tv", "fan", "aircon", "kitchen",
        "up", "out", "down", "in", "on", "off", "back", "again", "here", "there", "now",
        "please", "pls", "it", "that", "this", "these", "those", "one", "more", "some",
        "any", "all", "every", "other", "another", "your", "my", "his", "her", "their",
        "our", "its", "me", "him", "them", "us", "a", "an", "the", "for", "with", "to",
    }
)


def _is_safe_bare_website_candidate(cand: str, article: str = "") -> bool:
    """Guard bare 'open <cand>' Google/DNS website fallback against everyday spoken sentences."""
    if not cand:
        return False
    if is_known_website_name(cand):
        return True
    if article:
        return False
    low = re.sub(r"\s+", " ", cand.strip().lower())
    if low in _NON_PROJECT_OPEN_WORDS:
        return False
    words = low.split()
    if not (1 <= len(words) <= 4):
        return False
    if any(w in _NON_WEBSITE_OPEN_WORDS for w in words):
        return False
    if len(words) == 1 and len(words[0]) < 2:
        return False
    return True


# Application launch patterns (includes phonetic Whisper spellings of Antigravity + common PC tools; Spotify routes to Chrome!)
_OPEN_APP_RE = re.compile(
    r"\b(?:open|launch|start|buksan)\b\s+(?:up\s+)?(?:(a|an|another|new|the)\s+)?"
    r"(antigravity(?:\s+ide)?|anti[\s\-]?gravity|entigravity|enti[\s\-]?gravity|auntie\s+gravity|and\s+gravity|"
    r"vs\s*code|vscode|bs\s*code|bscode|visual\s+studio\s+code|cursor|windsurf|"
    r"google\s+chrome|chrome|microsoft\s+edge|edge|firefox|notepad|windows\s+terminal|terminal|"
    r"file\s+explorer|file\s+manager|explorer|discord|telegram|"
    r"microsoft\s+word|ms\s+word|word|microsoft\s+excel|ms\s+excel|excel|"
    r"microsoft\s+powerpoint|ms\s+powerpoint|powerpoint|power\s+point|"
    r"mysql\s+workbench|workbench|uipath(?:\s+studio|\s+assistant)?|ui\s+path|"
    r"search\s+panel|windows\s+search|windows\s+settings|settings|"
    r"task\s+manager|control\s+panel|calculator|calc|paint|snipping\s+tool|"
    r"command\s+prompt|cmd|powershell|power\s+shell|microsoft\s+teams|teams)\b(?:\s+window)?",
    re.IGNORECASE,
)

# Strip leading sequence fillers like "now," / "next," / "then," / "okay now"
# (NEVER strip "next" when part of "next song/track/video/tab/window"!)
_SEQ_PREFIX_RE = re.compile(
    r"^(?:okay|ok|alright|now|next(?!\s+(?:window|windows|tab|tabs|song|track|music|video|vid)\b)|"
    r"then|after\s+that|tapos|ngayon|sunod)\b[\s,.:;!?-]*",
    re.IGNORECASE,
)


def _strip_sequence_fillers(text: str) -> str:
    working = (text or "").strip()
    for _ in range(3):
        nxt = _SEQ_PREFIX_RE.sub("", working).strip()
        if nxt == working:
            break
        working = nxt
    return working


def _strip_trailing_visual_clause(text: str) -> str:
    cleaned = re.sub(
        r"[\s,]*(?:and\s+)?(?:show(?:\s+me)?\s+while\s+doing\s+it|with\s+(?:live\s+)?screen|pakita(?:\s+mo)?\s+habang\s+ginagawa|wag(?:\s+mo)?\s+na\s+ipakita(?:\s+yung)?\s+screen)[\s.!?]*$",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return cleaned.strip()


def _clean_prompt_value(raw: str) -> str:
    cleaned = (raw or "").strip()
    cleaned = cleaned.strip('"\'\u201c\u201d`')
    return cleaned.strip()


class GroqChatClient:
    """Pure-stdlib HTTPS client for Groq Chat Completions (`llama-3.3-70b-versatile`)."""

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_LLM_MODEL,
        api_base: str = GROQ_API_BASE,
        ssl_context: Optional[ssl.SSLContext] = None,
        timeout: float = 12.0,
        connection_factory: Optional[Callable[[str, int, float, ssl.SSLContext], http.client.HTTPConnection]] = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._model = (model or DEFAULT_LLM_MODEL).strip()
        parsed = urlparse(api_base.rstrip("/"))
        self._scheme = (parsed.scheme or "https").lower()
        self._host = parsed.hostname or "api.groq.com"
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._ssl_ctx = ssl_context or ssl.create_default_context()
        self._timeout = max(4.0, float(timeout))
        self._factory = connection_factory

    def _open_conn(self) -> http.client.HTTPConnection:
        if self._factory is not None:
            return self._factory(self._host, self._port, self._timeout, self._ssl_ctx)
        if self._scheme == "http":
            return http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        return http.client.HTTPSConnection(
            self._host,
            self._port,
            timeout=self._timeout,
            context=self._ssl_ctx,
        )

    def complete_json(self, messages: list[dict[str, str]]) -> Optional[dict[str, Any]]:
        """Request a compact JSON decision from Groq Llama 3.3 (returns None on any error)."""
        if not self._api_key:
            return None
        payload = json.dumps(
            {
                "model": self._model,
                "messages": messages,
                "temperature": 0.3,
                "max_tokens": 220,
                "response_format": {"type": "json_object"},
            }
        ).encode("utf-8")
        path = f"{self._base_path}/chat/completions"
        conn: Optional[http.client.HTTPConnection] = None
        try:
            conn = self._open_conn()
            conn.request(
                "POST",
                path,
                body=payload,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                    "Content-Length": str(len(payload)),
                    "User-Agent": "KABOOM-Remote/1.5",
                },
            )
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            if resp.status != 200:
                return None
            parsed = json.loads(raw)
            content = (
                parsed.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
            )
            if not isinstance(content, str) or not content.strip():
                return None
            obj = json.loads(content)
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


class DeeDeeAssistant:
    """Two-way conversational Voice Program Assistant with memory and allowlisted actions."""

    def __init__(
        self,
        assistant_name: str = "DeeDee",
        owner_name: str = "",
        groq_api_key: str = "",
        llm_model: str = DEFAULT_LLM_MODEL,
        hostname: str = "your PC",
        llm_client: Optional[GroqChatClient] = None,
    ) -> None:
        self.assistant_name = (assistant_name or "DeeDee").strip()
        self.owner_name = (owner_name or "").strip()
        self.hostname = hostname or "your PC"
        self.memory = ConversationMemory()
        self._lock = threading.Lock()
        self._intent_parser = RuleBasedIntentParser(assistant_name=self.assistant_name)
        if llm_client is not None:
            self._llm: Optional[GroqChatClient] = llm_client
        elif groq_api_key:
            self._llm = GroqChatClient(api_key=groq_api_key, model=llm_model)
        else:
            self._llm = None

    def update_profile(
        self,
        assistant_name: str,
        owner_name: str,
        groq_api_key: str,
        llm_model: str = DEFAULT_LLM_MODEL,
    ) -> None:
        """Hot-reload assistant identity / Groq key without losing conversation memory."""
        with self._lock:
            self.assistant_name = (assistant_name or "DeeDee").strip()
            self.owner_name = (owner_name or "").strip()
            self._intent_parser = RuleBasedIntentParser(assistant_name=self.assistant_name)
            self._llm = GroqChatClient(api_key=groq_api_key, model=llm_model) if groq_api_key else None

    def _owner_suffix(self) -> str:
        return f" {self.owner_name}" if self.owner_name else ""

    def note_action_context(
        self,
        app: str = "",
        project_name: str = "",
        project_path: str = "",
        chat_panel_open: Optional[bool] = None,
    ) -> None:
        with self._lock:
            if app:
                self.memory.last_app = app
            if project_name:
                self.memory.last_project_name = project_name
            if project_path:
                self.memory.last_project_path = project_path
            if chat_panel_open is not None:
                self.memory.chat_panel_open = bool(chat_panel_open)

    def _target_ide_app_locked(self) -> str:
        """Return the last-used IDE key when directing AI chat actions (never leak Chrome/non-IDE)."""
        last = (self.memory.last_app or "").strip().lower()
        return last if last in {"antigravity", "vscode", "cursor", "windsurf"} else "antigravity"

    def build_greeting(self) -> str:
        who = self._owner_suffix()
        return f"Hi{who}, I'm {self.assistant_name}! How are you? How may I help you?"

    def has_pending_ide_review_confirm(self) -> bool:
        """Return True when DeeDee is waiting for Yes/Cancel confirmation on an IDE Accept/Reject action."""
        with self._lock:
            return bool(
                self.memory.awaiting_ide_review_decision
                and self.memory.awaiting_ide_review_until > time.monotonic()
            )

    def _clear_ide_review_locked(self) -> None:
        self.memory.awaiting_ide_review_decision = ""
        self.memory.awaiting_ide_review_scope = "auto"
        self.memory.awaiting_ide_review_label = ""
        self.memory.awaiting_ide_review_hwnd = 0
        self.memory.awaiting_ide_review_until = 0.0

    def finalize_prompt_after_idle(self) -> AssistantTurnResult:
        """Called after 15 seconds of silence while collecting a prompt; asks if user wants to add more."""
        who = self._owner_suffix()
        with self._lock:
            if self.memory.prompt_stage != "collecting" or not self.memory.prompt_chunks:
                self.memory.prompt_stage = "idle"
                self.memory.prompt_chunks.clear()
                return AssistantTurnResult(
                    spoken_reply="",
                    action="none",
                    awake=False,
                    ignored=True,
                    prompt_mode="idle",
                    prompt_has_text=False,
                )
            self.memory.prompt_stage = "confirming"
        reply = f"Do you have anything else to add to your prompt{who}?"
        self._remember("[15s prompt idle]", reply)
        return AssistantTurnResult(
            spoken_reply=reply,
            action="prompt_confirm",
            awake=True,
            prompt_mode="confirming",
            prompt_has_text=True,
        )

    def _apply_hierarchy_guard(
        self,
        res: AssistantTurnResult,
        foreground_ctx: Optional[ForegroundContext],
        strict_keywords: bool,
    ) -> AssistantTurnResult:
        """Enforce generic-to-inner branch hierarchy strictly based on the live foreground window."""
        if foreground_ctx is None or res.ignored or res.action == "none":
            return res

        who = self._owner_suffix()
        act = res.action
        branch = foreground_ctx.branch
        sub = foreground_ctx.sub_branch

        # Branch 1: IDE inner actions ONLY allowed when focused inside an IDE (Antigravity / VS Code / etc.)
        if act in (
            "open_project",
            "await_folder",
            "open_chat_panel",
            "await_prompt",
            "send_ai_prompt",
            "await_ide_review_confirm",
            "ide_review_action",
        ):
            if branch != "ide":
                if act == "await_prompt":
                    with self._lock:
                        self.memory.prompt_stage = "idle"
                        self.memory.prompt_chunks.clear()
                elif act == "await_folder":
                    with self._lock:
                        self.memory.awaiting_folder_until = 0.0
                elif act in ("await_ide_review_confirm", "ide_review_action"):
                    with self._lock:
                        self._clear_ide_review_locked()
                if act in ("open_project", "await_folder"):
                    msg = f"Rejected{who}, you are not inside Antigravity. Open or switch to Antigravity first before opening a folder."
                else:
                    msg = f"Rejected{who}, you are not inside Antigravity. Open or switch to Antigravity first."
                return AssistantTurnResult(
                    spoken_reply=msg,
                    action="none",
                    awake=not strict_keywords,
                    prompt_mode="idle",
                    prompt_has_text=False,
                )

        # Branch 2A: Browser inner actions ONLY allowed when focused inside a Browser (Chrome / Edge / Firefox)
        if act in ("browser_new_tab", "browser_incognito"):
            if branch != "browser":
                if act == "browser_incognito":
                    msg = f"Rejected{who}, Incognito belongs to Chrome, not your current window. Open or switch to Chrome first."
                else:
                    msg = f"Rejected{who}, you are not inside Chrome. Open or switch to Chrome first before opening a new tab."
                return AssistantTurnResult(
                    spoken_reply=msg,
                    action="none",
                    awake=not strict_keywords,
                )

        # Branch 2B: Website / Google Search ONLY allowed inside a Browser on a fresh New Tab!
        if act == "open_website":
            if branch != "browser":
                msg = f"Rejected{who}, you are not inside Chrome. Open or switch to Chrome first, then open a new tab."
                return AssistantTurnResult(
                    spoken_reply=msg,
                    action="none",
                    awake=not strict_keywords,
                )
            if sub != "new_tab":
                msg = f"Rejected{who}, you are not on a new tab. Say new tab first before opening a website."
                return AssistantTurnResult(
                    spoken_reply=msg,
                    action="none",
                    awake=not strict_keywords,
                )

        return res

    def respond(
        self,
        user_text: str,
        confirm_pending: bool = False,
        busy_action: Optional[str] = None,
        require_wake_word: bool = False,
        strict_keywords: bool = False,
        multi_chunk_prompt: bool = False,
        folder_exists_fn: Optional[Callable[[str], bool]] = None,
        installed_app_exists_fn: Optional[Callable[[str], bool]] = None,
        foreground_ctx: Optional[ForegroundContext] = None,
        confirm_action: str = "rest_well",
        inspect_fields_fn: Optional[Callable[[], ScreenInputInspection]] = None,
        inspect_ide_review_fn: Optional[Callable[[str, str], Optional[IDEReviewButton]]] = None,
    ) -> AssistantTurnResult:
        """Interpret a user utterance and enforce generic-to-inner hierarchy branch rules."""
        res = self._respond_core(
            user_text=user_text,
            confirm_pending=confirm_pending,
            busy_action=busy_action,
            require_wake_word=require_wake_word,
            strict_keywords=strict_keywords,
            multi_chunk_prompt=multi_chunk_prompt,
            folder_exists_fn=folder_exists_fn,
            installed_app_exists_fn=installed_app_exists_fn,
            foreground_ctx=foreground_ctx,
            confirm_action=confirm_action,
            inspect_fields_fn=inspect_fields_fn,
            inspect_ide_review_fn=inspect_ide_review_fn,
        )
        return self._apply_hierarchy_guard(res, foreground_ctx=foreground_ctx, strict_keywords=strict_keywords)

    def _respond_core(
        self,
        user_text: str,
        confirm_pending: bool = False,
        busy_action: Optional[str] = None,
        require_wake_word: bool = False,
        strict_keywords: bool = False,
        multi_chunk_prompt: bool = False,
        folder_exists_fn: Optional[Callable[[str], bool]] = None,
        installed_app_exists_fn: Optional[Callable[[str], bool]] = None,
        foreground_ctx: Optional[ForegroundContext] = None,
        confirm_action: str = "rest_well",
        inspect_fields_fn: Optional[Callable[[], ScreenInputInspection]] = None,
        inspect_ide_review_fn: Optional[Callable[[str, str], Optional[IDEReviewButton]]] = None,
    ) -> AssistantTurnResult:
        """Interpret a user utterance and return both a spoken reply and an allowlisted action.

        - When `strict_keywords=True` (Standby keyword-gated mode): DeeDee stays completely
          silent (`ignored=True`) on background chatter and ONLY engages when hearing her wake
          word ("DeeDee") or an explicit workflow/KABOOM command keyword (or while inside active
          prompt collection / prompt confirmation).
        - When `multi_chunk_prompt=True`: "type this prompt" collects chunks across turns until
          15s idle, asks "Do you have anything else to add to your prompt?", and only then sends!
        """
        raw = (user_text or "").strip()
        if not raw:
            if require_wake_word or strict_keywords:
                with self._lock:
                    pmode = self.memory.prompt_stage
                    phas = bool(self.memory.prompt_chunks)
                return AssistantTurnResult(
                    spoken_reply="",
                    action="none",
                    awake=(pmode != "idle"),
                    ignored=True,
                    prompt_mode=pmode,
                    prompt_has_text=phas,
                )
            return AssistantTurnResult(
                spoken_reply=f"I'm listening{self._owner_suffix()}. Go ahead!",
                action="none",
                awake=True,
            )

        who = self._owner_suffix()
        stripped, addressed = strip_assistant_prefix(raw, assistant_name=self.assistant_name)
        body = _strip_sequence_fillers(stripped)
        visual_mod = _detect_visual_modifier(body.lower()) if body else None
        clean_body = _strip_trailing_visual_clause(body)

        with self._lock:
            p_stage = self.memory.prompt_stage
            mem_app = self._target_ide_app_locked()
            now_mono = time.monotonic()
            awaiting_folder = self.memory.awaiting_folder_until > now_mono
            if not awaiting_folder and self.memory.awaiting_folder_until > 0.0:
                self.memory.awaiting_folder_until = 0.0
            awaiting_level_kind = (
                self.memory.awaiting_level_kind if self.memory.awaiting_level_until > now_mono else ""
            )
            if not awaiting_level_kind and self.memory.awaiting_level_until > 0.0:
                self.memory.awaiting_level_kind = ""
                self.memory.awaiting_level_until = 0.0
            awaiting_field_mode = (
                self.memory.awaiting_field_mode if self.memory.awaiting_field_until > now_mono else ""
            )
            awaiting_field_hwnd = self.memory.awaiting_field_hwnd if awaiting_field_mode else 0
            if not awaiting_field_mode and self.memory.awaiting_field_until > 0.0:
                self.memory.awaiting_field_mode = ""
                self.memory.awaiting_field_until = 0.0
                self.memory.awaiting_field_hwnd = 0
            awaiting_ide_dec = (
                self.memory.awaiting_ide_review_decision
                if self.memory.awaiting_ide_review_until > now_mono
                else ""
            )
            awaiting_ide_scope = self.memory.awaiting_ide_review_scope if awaiting_ide_dec else "auto"
            awaiting_ide_label = self.memory.awaiting_ide_review_label if awaiting_ide_dec else ""
            awaiting_ide_hwnd = self.memory.awaiting_ide_review_hwnd if awaiting_ide_dec else 0
            if not awaiting_ide_dec and self.memory.awaiting_ide_review_until > 0.0:
                self._clear_ide_review_locked()

        # Guard against degenerate Whisper repetition-loop hallucinations (e.g. "Google, open Google, open Google...")
        if strict_keywords and p_stage == "idle":
            _loop_toks = [t.strip(".,!?;:\"'").lower() for t in raw.split() if t.strip(".,!?;:\"'")]
            if len(_loop_toks) >= 8 and (len(set(_loop_toks)) / float(len(_loop_toks))) < 0.30:
                return AssistantTurnResult(
                    spoken_reply="",
                    action="none",
                    awake=False,
                    ignored=True,
                    continue_listening=True,
                    prompt_mode="idle",
                    prompt_has_text=False,
                )

        # 0A. Active Prompt Collection Mode ("collecting"):
        #     Accumulate spoken prompt chunks silently until 15s idle (or explicit cancel/done)!
        if p_stage == "collecting" and not require_wake_word:
            if _CANCEL_PROMPT_RE.match(clean_body or raw):
                with self._lock:
                    self.memory.prompt_stage = "idle"
                    self.memory.prompt_chunks.clear()
                reply = f"Okay{who}, cancelled the prompt."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="none",
                    awake=not strict_keywords,
                    prompt_mode="idle",
                    prompt_has_text=False,
                )

            if multi_chunk_prompt:
                # 1) Standalone auto-confirm ("that's all", "that's it", "done", "tapos na", "send it")
                if _PROMPT_COLLECT_DONE_RE.match(clean_body or raw):
                    with self._lock:
                        full_prompt = " ".join(self.memory.prompt_chunks).strip()
                        if full_prompt:
                            self.memory.prompt_stage = "idle"
                            self.memory.prompt_chunks.clear()
                    if full_prompt:
                        reply = f"Okay{who}, I will now type and send your prompt."
                        self._remember(raw, reply)
                        return AssistantTurnResult(
                            spoken_reply=reply,
                            action="send_ai_prompt",
                            params={"prompt": full_prompt, "app": mem_app, "submit": True, "open_panel": True},
                            show_live=visual_mod,
                            awake=not strict_keywords,
                            prompt_mode="idle",
                            prompt_has_text=False,
                        )
                    reply = f"I haven't heard your prompt yet{who}. Go ahead, or say cancel."
                    return AssistantTurnResult(
                        spoken_reply=reply,
                        action="await_prompt",
                        awake=True,
                        expecting_long_speech=True,
                        prompt_mode="collecting",
                        prompt_has_text=False,
                    )

                # 2) Trailing auto-confirm at end of sentence (e.g., "Hello, fix the bug, that's all" / "that's it")
                m_trail = _PROMPT_TRAILING_DONE_RE.search(raw)
                if m_trail:
                    clean_head = _clean_prompt_value(raw[: m_trail.start()])
                    with self._lock:
                        if clean_head:
                            self.memory.prompt_chunks.append(clean_head)
                        full_prompt = " ".join(self.memory.prompt_chunks).strip()
                        if full_prompt:
                            self.memory.prompt_stage = "idle"
                            self.memory.prompt_chunks.clear()
                    if full_prompt:
                        reply = f"Okay{who}, I will now type and send your prompt."
                        self._remember(raw, reply)
                        return AssistantTurnResult(
                            spoken_reply=reply,
                            action="send_ai_prompt",
                            params={"prompt": full_prompt, "app": mem_app, "submit": True, "open_panel": True},
                            show_live=visual_mod,
                            awake=not strict_keywords,
                            prompt_mode="idle",
                            prompt_has_text=False,
                        )

                chunk = _clean_prompt_value(raw)
                with self._lock:
                    if chunk:
                        self.memory.prompt_chunks.append(chunk)
                    has_text = bool(self.memory.prompt_chunks)
                return AssistantTurnResult(
                    spoken_reply="",
                    action="prompt_append",
                    awake=True,
                    expecting_long_speech=True,
                    prompt_mode="collecting",
                    prompt_has_text=has_text,
                )

            # Single-turn legacy dictation mode (used by direct non-chunk callers/tests)
            with self._lock:
                self.memory.prompt_stage = "idle"
                self.memory.prompt_chunks.clear()
            prompt_payload = _clean_prompt_value(raw)
            reply = f"Got it{who}, typing your prompt into the chat panel now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="send_ai_prompt",
                params={"prompt": prompt_payload, "app": mem_app, "submit": True, "open_panel": True},
                show_live=visual_mod,
                awake=True,
                prompt_mode="idle",
                prompt_has_text=False,
            )

        # 0B. Active Prompt Add-More Confirmation ("confirming" after 15s idle):
        #     DeeDee asked "Do you have anything else to add to your prompt?"
        if p_stage == "confirming":
            target_txt = clean_body or raw
            if _CANCEL_PROMPT_RE.match(target_txt):
                with self._lock:
                    self.memory.prompt_stage = "idle"
                    self.memory.prompt_chunks.clear()
                reply = f"Okay{who}, cancelled the prompt."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="none",
                    awake=not strict_keywords,
                    prompt_mode="idle",
                    prompt_has_text=False,
                )

            if _PROMPT_CONFIRM_SEND_RE.match(target_txt):
                with self._lock:
                    full_prompt = " ".join(self.memory.prompt_chunks).strip()
                    self.memory.prompt_stage = "idle"
                    self.memory.prompt_chunks.clear()
                if not full_prompt:
                    return AssistantTurnResult(
                        spoken_reply=f"Your prompt is empty{who}.",
                        action="none",
                        awake=not strict_keywords,
                        prompt_mode="idle",
                        prompt_has_text=False,
                    )
                reply = f"Okay{who}, I will now type and send your prompt."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="send_ai_prompt",
                    params={"prompt": full_prompt, "app": mem_app, "submit": True, "open_panel": True},
                    show_live=visual_mod,
                    awake=not strict_keywords,
                    prompt_mode="idle",
                    prompt_has_text=False,
                )

            m_add = _PROMPT_CONFIRM_ADD_RE.match(target_txt)
            if m_add:
                extra = _clean_prompt_value(m_add.group(1) or "")
                with self._lock:
                    if extra:
                        self.memory.prompt_chunks.append(extra)
                    self.memory.prompt_stage = "collecting"
                    has_text = bool(self.memory.prompt_chunks)
                reply = (
                    f"Added that{who}. Keep going or pause for 15 seconds when you're done."
                    if extra
                    else f"Sure{who}, go ahead and add to your prompt."
                )
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="await_prompt",
                    awake=True,
                    expecting_long_speech=True,
                    prompt_mode="collecting",
                    prompt_has_text=has_text,
                )

            # Unrelated chatter during prompt_confirm -> quietly ignore & stay waiting for Yes/No/Cancel
            return AssistantTurnResult(
                spoken_reply="",
                action="none",
                awake=True,
                ignored=True,
                prompt_mode="confirming",
                prompt_has_text=True,
            )

        # 0C. Active Two-Turn Folder Name Prompt ("open folder" -> DeeDee asked "What is the name of the folder?"):
        if awaiting_folder and p_stage == "idle":
            target_txt = (clean_body or raw).strip()
            if _CANCEL_PROMPT_RE.match(target_txt):
                with self._lock:
                    self.memory.awaiting_folder_until = 0.0
                reply = f"Okay{who}, cancelled opening a folder."
                self._remember(raw, reply)
                return AssistantTurnResult(spoken_reply=reply, action="none", awake=not strict_keywords)

            if foreground_ctx is not None and foreground_ctx.branch != "ide":
                with self._lock:
                    self.memory.awaiting_folder_until = 0.0
                reply = f"Rejected{who}, focus left Antigravity. Switch back to Antigravity and say open folder again."
                self._remember(raw, reply)
                return AssistantTurnResult(spoken_reply=reply, action="none", awake=not strict_keywords)

            cand_folder = re.sub(
                r"^(?:(?:open|the|my|folder|project(?:\s+folder)?|named|called)\s+)+",
                "",
                target_txt,
                flags=re.IGNORECASE,
            ).strip(" .,:;!?\"'`")
            cand_folder = re.sub(r"\s+(?:folder|project)$", "", cand_folder, flags=re.IGNORECASE).strip(" .,:;!?\"'`")

            if (
                cand_folder
                and len(cand_folder.split()) <= 4
                and cand_folder.lower() not in _NON_PROJECT_OPEN_WORDS
                and cand_folder.lower() not in _NON_WEBSITE_OPEN_WORDS
            ):
                checker = folder_exists_fn or (lambda q: find_project_folder(q) is not None)
                if folder_exists_fn is None or bool(checker(cand_folder)):
                    with self._lock:
                        self.memory.awaiting_folder_until = 0.0
                        target_app = (
                            foreground_ctx.app_canonical
                            if (foreground_ctx is not None and foreground_ctx.app_canonical)
                            else self._target_ide_app_locked()
                        )
                    ide_label = "Antigravity" if target_app == "antigravity" else target_app.title()
                    reply = f"Okay{who}, I will open the {cand_folder} folder inside {ide_label} now."
                    self._remember(raw, reply)
                    return AssistantTurnResult(
                        spoken_reply=reply,
                        action="open_project",
                        params={"project": cand_folder, "app": target_app, "new_window": False},
                        show_live=visual_mod,
                        awake=not strict_keywords,
                    )
                with self._lock:
                    self.memory.awaiting_folder_until = time.monotonic() + 30.0
                reply = f"I couldn't find a folder named {cand_folder}{who}. Say the folder name again, or say cancel."
                self._remember(raw, reply)
                return AssistantTurnResult(spoken_reply=reply, action="await_folder", awake=True)

            # Unrelated chatter while awaiting folder name -> stay waiting quietly
            return AssistantTurnResult(spoken_reply="", action="none", awake=True, ignored=True)

        # 0F. Active Two-Turn Antigravity Accept / Reject Confirmation:
        #     Wait explicitly for Confirm/Yes or Cancel/No before clicking Accept or Reject!
        if awaiting_ide_dec and not confirm_pending and p_stage == "idle":
            conf_probe = (clean_body or raw).strip()
            verb_ing = "accepting" if awaiting_ide_dec == "accept" else "rejecting"
            btn_label = awaiting_ide_label or awaiting_ide_dec.title()

            # Explicit cancel OR saying the opposite decision ("reject" while confirming "accept") -> cancel safely!
            said_opposite = (
                (awaiting_ide_dec == "accept" and bool(_IDE_REJECT_RE.match(conf_probe)))
                or (awaiting_ide_dec == "reject" and bool(_IDE_ACCEPT_RE.match(conf_probe)))
            )
            if _IDE_REVIEW_CANCEL_RE.match(conf_probe) or said_opposite:
                with self._lock:
                    self._clear_ide_review_locked()
                reply = f"Okay{who}, cancelled {verb_ing} the changes in Antigravity."
                self._remember(raw, reply)
                return AssistantTurnResult(spoken_reply=reply, action="none", awake=not strict_keywords)

            said_same_decision = (
                (awaiting_ide_dec == "accept" and bool(_IDE_ACCEPT_RE.match(conf_probe)))
                or (awaiting_ide_dec == "reject" and bool(_IDE_REJECT_RE.match(conf_probe)))
            )
            if _IDE_REVIEW_CONFIRM_RE.match(conf_probe) or said_same_decision:
                with self._lock:
                    self._clear_ide_review_locked()
                if foreground_ctx is not None and foreground_ctx.branch != "ide":
                    reply = f"Rejected{who}, focus left Antigravity before I could proceed."
                    self._remember(raw, reply)
                    return AssistantTurnResult(spoken_reply=reply, action="none", awake=not strict_keywords)
                reply = f"Confirmed{who}, clicking {btn_label} in Antigravity now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="ide_review_action",
                    params={
                        "decision": awaiting_ide_dec,
                        "scope": awaiting_ide_scope,
                        "expected_hwnd": awaiting_ide_hwnd,
                        "button_name": btn_label,
                    },
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

            # Unrelated chatter while awaiting Accept/Reject confirmation -> stay safely silent!
            return AssistantTurnResult(spoken_reply="", action="none", awake=True, ignored=True)

        # 0D. Active Two-Turn Brightness / Volume Level Prompt ("adjust brightness" -> "What level from 0 to 100?"):
        if awaiting_level_kind and p_stage == "idle":
            lvl_txt = (clean_body or raw).strip()
            if _CANCEL_PROMPT_RE.match(lvl_txt):
                with self._lock:
                    self.memory.awaiting_level_kind = ""
                    self.memory.awaiting_level_until = 0.0
                reply = f"Okay{who}, cancelled adjusting {awaiting_level_kind}."
                self._remember(raw, reply)
                return AssistantTurnResult(spoken_reply=reply, action="none", awake=not strict_keywords)

            low_lvl = lvl_txt.lower()
            is_vol = awaiting_level_kind == "volume"
            act_name = "control_volume" if is_vol else "control_brightness"
            parsed_params: Optional[dict[str, Any]] = None
            if is_vol and re.search(r"\bun[\-\s]?mute\b", low_lvl):
                parsed_params = {"mode": "unmute"}
            elif is_vol and re.search(r"\bmute\b", low_lvl):
                parsed_params = {"mode": "mute"}
            elif re.search(r"\b(?:max|maximum|full|highest)\b", low_lvl):
                parsed_params = {"mode": "set", "level": 100}
            elif re.search(r"\b(?:min|minimum|lowest)\b", low_lvl):
                parsed_params = {"mode": "set", "level": 0 if is_vol else 10}
            elif re.search(r"\b(?:up|higher|increase|raise|louder|brighter|lakasan|taasan)\b", low_lvl):
                parsed_params = {"mode": "up", "delta": 10 if is_vol else 15}
            elif re.search(r"\b(?:down|lower|decrease|quieter|dimmer|hinaan|babaan)\b", low_lvl):
                parsed_params = {"mode": "down", "delta": 10 if is_vol else 15}
            else:
                num_val = _parse_percent_number(low_lvl)
                if num_val is not None:
                    parsed_params = {"mode": "set", "level": num_val}

            if parsed_params is not None:
                with self._lock:
                    self.memory.awaiting_level_kind = ""
                    self.memory.awaiting_level_until = 0.0
                pm = parsed_params["mode"]
                if pm == "set":
                    reply = f"Okay{who}, setting {awaiting_level_kind} to {parsed_params['level']} percent now."
                elif pm == "mute":
                    reply = f"Okay{who}, muting the volume now."
                elif pm == "unmute":
                    reply = f"Okay{who}, unmuting the volume now."
                elif pm == "up":
                    reply = f"Okay{who}, increasing {awaiting_level_kind} now."
                else:
                    reply = f"Okay{who}, lowering {awaiting_level_kind} now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action=act_name,
                    params=parsed_params,
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

            # Unrelated chatter while waiting for level -> stay waiting quietly
            return AssistantTurnResult(spoken_reply="", action="none", awake=True, ignored=True)

        # 0F. Active Two-Turn Antigravity Accept / Reject Confirmation:
        #     Wait explicitly for Confirm/Yes or Cancel/No before clicking Accept or Reject!
        if awaiting_ide_dec and not confirm_pending and p_stage == "idle":
            conf_probe = (clean_body or raw).strip()
            verb_ing = "accepting" if awaiting_ide_dec == "accept" else "rejecting"
            btn_label = awaiting_ide_label or awaiting_ide_dec.title()

            # Explicit cancel OR saying the opposite decision ("reject" while confirming "accept") -> cancel safely!
            said_opposite = (
                (awaiting_ide_dec == "accept" and bool(_IDE_REJECT_RE.match(conf_probe)))
                or (awaiting_ide_dec == "reject" and bool(_IDE_ACCEPT_RE.match(conf_probe)))
            )
            if _IDE_REVIEW_CANCEL_RE.match(conf_probe) or said_opposite:
                with self._lock:
                    self._clear_ide_review_locked()
                reply = f"Okay{who}, cancelled {verb_ing} the changes in Antigravity."
                self._remember(raw, reply)
                return AssistantTurnResult(spoken_reply=reply, action="none", awake=not strict_keywords)

            said_same_decision = (
                (awaiting_ide_dec == "accept" and bool(_IDE_ACCEPT_RE.match(conf_probe)))
                or (awaiting_ide_dec == "reject" and bool(_IDE_REJECT_RE.match(conf_probe)))
            )
            if _IDE_REVIEW_CONFIRM_RE.match(conf_probe) or said_same_decision:
                with self._lock:
                    self._clear_ide_review_locked()
                if foreground_ctx is not None and foreground_ctx.branch != "ide":
                    reply = f"Rejected{who}, focus left Antigravity before I could proceed."
                    self._remember(raw, reply)
                    return AssistantTurnResult(spoken_reply=reply, action="none", awake=not strict_keywords)
                reply = f"Confirmed{who}, clicking {btn_label} in Antigravity now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="ide_review_action",
                    params={
                        "decision": awaiting_ide_dec,
                        "scope": awaiting_ide_scope,
                        "expected_hwnd": awaiting_ide_hwnd,
                        "button_name": btn_label,
                    },
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

            # Unrelated chatter while awaiting Accept/Reject confirmation -> stay safely silent!
            return AssistantTurnResult(spoken_reply="", action="none", awake=True, ignored=True)

        # 0E. Active Two-Turn Universal Text Field ("type"/"please type") or Search Bar ("search"/"please search"):
        #     Preserve `raw` verbatim (so greetings like "Hello..." or "Please..." are NOT stripped!).
        if awaiting_field_mode and p_stage == "idle":
            cancel_probe = (clean_body or raw).strip()
            if _CANCEL_PROMPT_RE.match(cancel_probe):
                with self._lock:
                    self.memory.awaiting_field_mode = ""
                    self.memory.awaiting_field_until = 0.0
                    self.memory.awaiting_field_hwnd = 0
                noun = "searching" if awaiting_field_mode == "search" else "typing"
                reply = f"Okay{who}, cancelled {noun}."
                self._remember(raw, reply)
                return AssistantTurnResult(spoken_reply=reply, action="none", awake=not strict_keywords)

            payload = _clean_prompt_value(raw)
            if payload:
                with self._lock:
                    self.memory.awaiting_field_mode = ""
                    self.memory.awaiting_field_until = 0.0
                    self.memory.awaiting_field_hwnd = 0
                if awaiting_field_mode == "search":
                    reply = f"Okay{who}, searching for {payload} now."
                    self._remember(raw, reply)
                    return AssistantTurnResult(
                        spoken_reply=reply,
                        action="search_field",
                        params={"query": payload, "expected_hwnd": awaiting_field_hwnd},
                        show_live=visual_mod,
                        awake=not strict_keywords,
                    )
                reply = f"Okay{who}, typing that into the text field now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="type_text_field",
                    params={"text": payload, "expected_hwnd": awaiting_field_hwnd},
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

            return AssistantTurnResult(spoken_reply="", action="none", awake=True, ignored=True)

        # 0F. Active Two-Turn Antigravity Accept / Reject Confirmation:
        #     Wait explicitly for Confirm/Yes or Cancel/No before clicking Accept or Reject!
        if awaiting_ide_dec and not confirm_pending and p_stage == "idle":
            conf_probe = (clean_body or raw).strip()
            verb_ing = "accepting" if awaiting_ide_dec == "accept" else "rejecting"
            btn_label = awaiting_ide_label or awaiting_ide_dec.title()

            # Explicit cancel OR saying the opposite decision ("reject" while confirming "accept") -> cancel safely!
            said_opposite = (
                (awaiting_ide_dec == "accept" and bool(_IDE_REJECT_RE.match(conf_probe)))
                or (awaiting_ide_dec == "reject" and bool(_IDE_ACCEPT_RE.match(conf_probe)))
            )
            if _IDE_REVIEW_CANCEL_RE.match(conf_probe) or said_opposite:
                with self._lock:
                    self._clear_ide_review_locked()
                reply = f"Okay{who}, cancelled {verb_ing} the changes in Antigravity."
                self._remember(raw, reply)
                return AssistantTurnResult(spoken_reply=reply, action="none", awake=not strict_keywords)

            said_same_decision = (
                (awaiting_ide_dec == "accept" and bool(_IDE_ACCEPT_RE.match(conf_probe)))
                or (awaiting_ide_dec == "reject" and bool(_IDE_REJECT_RE.match(conf_probe)))
            )
            if _IDE_REVIEW_CONFIRM_RE.match(conf_probe) or said_same_decision:
                with self._lock:
                    self._clear_ide_review_locked()
                if foreground_ctx is not None and foreground_ctx.branch != "ide":
                    reply = f"Rejected{who}, focus left Antigravity before I could proceed."
                    self._remember(raw, reply)
                    return AssistantTurnResult(spoken_reply=reply, action="none", awake=not strict_keywords)
                reply = f"Confirmed{who}, clicking {btn_label} in Antigravity now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="ide_review_action",
                    params={
                        "decision": awaiting_ide_dec,
                        "scope": awaiting_ide_scope,
                        "expected_hwnd": awaiting_ide_hwnd,
                        "button_name": btn_label,
                    },
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

            # Unrelated chatter while awaiting Accept/Reject confirmation -> stay safely silent!
            return AssistantTurnResult(spoken_reply="", action="none", awake=True, ignored=True)

        # In Standby require_wake_word mode (when NOT in strict_keywords universal-trigger mode),
        # ignore background chatter unless user calls DeeDee's name or urgent shutdown cancel/confirm.
        if require_wake_word and not addressed and not strict_keywords:
            urgent_plan = self._intent_parser.parse(raw)
            is_urgent = (
                (urgent_plan.primary_action == "cancel" and (busy_action in ("Rest Well", "Restart") or confirm_pending))
                or (urgent_plan.primary_action == "confirm" and confirm_pending)
            )
            if not is_urgent:
                return AssistantTurnResult(
                    spoken_reply="",
                    action="none",
                    awake=False,
                    ignored=True,
                    continue_listening=True,
                )

        # 1. Pure wake-name call ("DeeDee", "Hey DeeDee!", "Hi DeeDee") -> Wake & Greet!
        if addressed and not clean_body:
            reply = f"How are you{who}? How may I help you?"
            self._remember(raw, reply)
            return AssistantTurnResult(spoken_reply=reply, action="none", awake=not strict_keywords)

        # 2. Farewell / dismiss -> politely return to Standby
        if _FAREWELL_RE.match(clean_body):
            with self._lock:
                self.memory.prompt_stage = "idle"
                self.memory.prompt_chunks.clear()
                self.memory.awaiting_field_mode = ""
                self.memory.awaiting_field_until = 0.0
                self.memory.awaiting_field_hwnd = 0
                self._clear_ide_review_locked()
            reply = f"Alright{who}, going back to standby now. Just call my name whenever you need me!"
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="stop_conversation",
                continue_listening=True,
                awake=False,
            )

        # 3. Safety-first KABOOM intents: cancel / confirm
        plan = self._intent_parser.parse(raw)
        is_power_busy = busy_action in ("Rest Well", "Restart")
        if plan.primary_action == "cancel" and (
            is_power_busy or confirm_pending or not _MEDIA_STOP_RE.match(clean_body)
        ):
            # In strict standby, only speak on cancel when an action/confirm is actually active (or addressed directly)
            if strict_keywords and not addressed and not is_power_busy and not confirm_pending:
                return AssistantTurnResult(spoken_reply="", action="none", awake=False, ignored=True)
            if busy_action == "Restart":
                reply = f"Cancelling restart right away{who}!"
            elif busy_action == "Rest Well":
                reply = f"Cancelling shutdown right away{who}!"
            elif confirm_pending:
                reply = f"Okay{who}, I cancelled that."
            else:
                reply = f"There's no active shutdown or restart running right now{who}."
            self._remember(raw, reply)
            return AssistantTurnResult(spoken_reply=reply, action="cancel", awake=not strict_keywords)

        if plan.primary_action == "confirm" and confirm_pending:
            if confirm_action == "restart":
                reply = f"Confirmed{who}. Starting Restart on {self.hostname} now. Your workspace will auto-recover after reboot."
            else:
                reply = f"Confirmed{who}. Starting Rest Well on {self.hostname} now."
            self._remember(raw, reply)
            return AssistantTurnResult(spoken_reply=reply, action="confirm", awake=not strict_keywords)

        # 4. Step-by-Step Program Assistant Workflow (One Clear Task At A Time!):
        #    4a. Two-turn "type this prompt" (no prompt text yet) -> DeeDee asks "Okay, what's your prompt?"
        if _ASK_PROMPT_RE.match(clean_body):
            with self._lock:
                self.memory.prompt_stage = "collecting"
                self.memory.prompt_chunks.clear()
            reply = f"Okay{who}, what's your prompt?"
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="await_prompt",
                expecting_long_speech=True,
                show_live=visual_mod,
                awake=True,
                prompt_mode="collecting",
                prompt_has_text=False,
            )

        #    4b. Inline prompt WITH prompt text ("type this prompt hello" or "open chat panel and type this prompt ...")
        for pat, should_open_panel in _AI_PROMPT_PATTERNS:
            m = pat.search(clean_body)
            if m:
                prompt_val = _clean_prompt_value(m.group(1))
                if prompt_val:
                    # In multi-chunk HUD mode (without "open chat panel"):
                    # If the user already ended with "that's all" / "that's it", auto-confirm immediately!
                    if multi_chunk_prompt and not should_open_panel:
                        m_inline_done = _PROMPT_TRAILING_DONE_RE.search(prompt_val)
                        if m_inline_done:
                            stripped_prompt = _clean_prompt_value(prompt_val[: m_inline_done.start()])
                            if stripped_prompt:
                                with self._lock:
                                    target_app = self._target_ide_app_locked()
                                    self.memory.prompt_stage = "idle"
                                    self.memory.prompt_chunks.clear()
                                reply = f"Okay{who}, I will now type and send your prompt."
                                self._remember(raw, reply)
                                return AssistantTurnResult(
                                    spoken_reply=reply,
                                    action="send_ai_prompt",
                                    params={"prompt": stripped_prompt, "app": target_app, "submit": True, "open_panel": True},
                                    show_live=visual_mod,
                                    awake=not strict_keywords,
                                    prompt_mode="idle",
                                    prompt_has_text=False,
                                )
                        with self._lock:
                            self.memory.prompt_stage = "collecting"
                            self.memory.prompt_chunks = [prompt_val]
                        reply = f"Okay{who}, I'm taking your prompt. Say that's all when done, or pause for 15 seconds."
                        self._remember(raw, reply)
                        return AssistantTurnResult(
                            spoken_reply=reply,
                            action="await_prompt",
                            expecting_long_speech=True,
                            show_live=visual_mod,
                            awake=True,
                            prompt_mode="collecting",
                            prompt_has_text=True,
                        )
                    with self._lock:
                        target_app = self._target_ide_app_locked()
                        already_open = self.memory.chat_panel_open
                    open_now = bool(should_open_panel and not already_open)
                    reply = (
                        f"Okay{who}, I will open the AI chat panel and send your prompt now."
                        if open_now
                        else f"Okay{who}, I will type your prompt into the chat panel now."
                    )
                    self._remember(raw, reply)
                    return AssistantTurnResult(
                        spoken_reply=reply,
                        action="send_ai_prompt",
                        params={"prompt": prompt_val, "app": target_app, "submit": True, "open_panel": True},
                        show_live=visual_mod,
                        awake=not strict_keywords,
                    )

        #    4c. Standalone "open chat panel" / "open AI chat panel"
        if _OPEN_CHAT_ONLY_RE.search(clean_body):
            with self._lock:
                target_app = self._target_ide_app_locked()
            reply = f"Okay{who}, I will open the AI chat panel now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="open_chat_panel",
                params={"app": target_app},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        #    4c-0. Universal Active-Screen Text Field ("type" / "please type") vs. Search Bar ("search" / "please search"):
        #          Runs AFTER "type this prompt" (4a/4b) so Antigravity's AI chat prompt workflow stays 100% intact!
        if _ASK_FIELD_TYPE_RE.match(clean_body):
            detected_hwnd = 0
            if inspect_fields_fn is not None:
                inspection = inspect_fields_fn()
                detected_hwnd = int(inspection.hwnd or 0)
                if not inspection.has_text_field:
                    if inspection.has_search_bar:
                        reply = (
                            f"I only see a search bar here, not a text field{who}. "
                            "Say search or please search if you want to search."
                        )
                    else:
                        reply = f"I couldn't find a text field on the current screen{who}."
                    self._remember(raw, reply)
                    return AssistantTurnResult(
                        spoken_reply=reply,
                        action="none",
                        show_live=visual_mod,
                        awake=not strict_keywords,
                    )
            with self._lock:
                self.memory.awaiting_field_mode = "type"
                self.memory.awaiting_field_until = time.monotonic() + 35.0
                self.memory.awaiting_field_hwnd = detected_hwnd
            reply = f"Okay{who}, what would you like me to type?"
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="await_field_type",
                expecting_long_speech=True,
                show_live=visual_mod,
                awake=True,
            )

        if _ASK_FIELD_SEARCH_RE.match(clean_body):
            detected_hwnd = 0
            if inspect_fields_fn is not None:
                inspection = inspect_fields_fn()
                detected_hwnd = int(inspection.hwnd or 0)
                if not inspection.has_search_bar:
                    if inspection.has_text_field:
                        reply = (
                            f"I only see a text field here, not a search bar{who}. "
                            "Say type or please type if you want to type there."
                        )
                    else:
                        reply = f"I couldn't find a search bar on the current screen{who}."
                    self._remember(raw, reply)
                    return AssistantTurnResult(
                        spoken_reply=reply,
                        action="none",
                        show_live=visual_mod,
                        awake=not strict_keywords,
                    )
            with self._lock:
                self.memory.awaiting_field_mode = "search"
                self.memory.awaiting_field_until = time.monotonic() + 35.0
                self.memory.awaiting_field_hwnd = detected_hwnd
            reply = f"Okay{who}, what would you like me to search?"
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="await_field_search",
                expecting_long_speech=True,
                show_live=visual_mod,
                awake=True,
            )

        #    4c-0b. Universal Enter / Submit command ("enter", "press enter", "please enter", "submit")
        if _PRESS_ENTER_RE.match(clean_body):
            reply = f"Okay{who}, pressing enter now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="press_enter",
                params={},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        #    4c-0c. Antigravity / IDE File-Edit Accept & Reject (ALWAYS asks for confirmation first!)
        m_ide_acc = _IDE_ACCEPT_RE.match(clean_body)
        m_ide_rej = None if m_ide_acc else _IDE_REJECT_RE.match(clean_body)
        if m_ide_acc or m_ide_rej:
            ide_dec = "accept" if m_ide_acc else "reject"
            if m_ide_acc:
                ide_scope = "all" if (m_ide_acc.group(1) or m_ide_acc.group(4)) else ("file" if m_ide_acc.group(2) else "auto")
            else:
                assert m_ide_rej is not None
                ide_scope = "all" if m_ide_rej.group(1) else ("file" if m_ide_rej.group(2) else "auto")

            if foreground_ctx is not None and foreground_ctx.branch != "ide":
                reply = f"Rejected{who}, you are not inside Antigravity. Open or switch to Antigravity first."
                self._remember(raw, reply)
                return AssistantTurnResult(spoken_reply=reply, action="none", awake=not strict_keywords)

            btn_label = f"{ide_dec.title()} all" if ide_scope == "all" else ide_dec.title()
            btn_hwnd = int(foreground_ctx.hwnd) if foreground_ctx is not None else 0
            if inspect_ide_review_fn is not None:
                found_btn = inspect_ide_review_fn(ide_dec, ide_scope)
                if found_btn is None:
                    reply = f"I couldn't find a {ide_dec.title()} button in Antigravity right now{who}."
                    self._remember(raw, reply)
                    return AssistantTurnResult(
                        spoken_reply=reply,
                        action="none",
                        show_live=visual_mod,
                        awake=not strict_keywords,
                    )
                btn_label = found_btn.name or btn_label
                btn_hwnd = int(found_btn.hwnd or btn_hwnd)

            with self._lock:
                self.memory.awaiting_ide_review_decision = ide_dec
                self.memory.awaiting_ide_review_scope = ide_scope
                self.memory.awaiting_ide_review_label = btn_label
                self.memory.awaiting_ide_review_hwnd = btn_hwnd
                self.memory.awaiting_ide_review_until = time.monotonic() + 25.0
            reply = f"Are you sure you want me to click {btn_label} in Antigravity{who}? Say confirm or yes to proceed, or cancel."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="await_ide_review_confirm",
                params={"decision": ide_dec, "scope": ide_scope, "button_name": btn_label},
                show_live=visual_mod,
                awake=True,
            )

        #    4c-1. Custom Spotify Controls: Play ALL Liked Songs + Detailed `<Song> by <Artist>` Search & Play
        m_liked = _SPOTIFY_LIKED_SONGS_RE.match(clean_body)
        if m_liked:
            do_shuffle = bool(m_liked.group(1))
            reply = (
                f"Okay{who}, shuffling your Liked Songs on Spotify now."
                if do_shuffle
                else f"Okay{who}, playing your Liked Songs on Spotify now."
            )
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="spotify_control",
                params={"mode": "liked_songs", "shuffle": do_shuffle},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        m_sp_song = _SPOTIFY_PLAY_SONG_BY_ARTIST_RE.match(clean_body)
        if m_sp_song:
            is_playback_merge = bool(m_sp_song.group(1))
            sp_song = m_sp_song.group(2).strip(" .,:;!?\"'\u201c\u201d")
            if is_playback_merge and sp_song and not sp_song.lower().startswith("back"):
                # Whisper merged "Play Backburner" -> "Playback Burner"
                sp_song = f"back{sp_song.lower()}" if len(sp_song.split()) == 1 else f"back {sp_song}"
            sp_artist = m_sp_song.group(3).strip(" .,:;!?\"'\u201c\u201d")
            if sp_song and sp_artist and len(sp_song.split()) <= 8 and len(sp_artist.split()) <= 5:
                reply = f"Okay{who}, searching and playing {sp_song} by {sp_artist} on Spotify now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="spotify_control",
                    params={"mode": "song", "song": sp_song, "artist": sp_artist},
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

        #    4c-2. Universal Media Play / Pause / Next / Previous control (Spotify, YouTube, TikTok, any player)
        m_play = _MEDIA_PLAY_RE.match(clean_body)
        if m_play:
            target = (m_play.group(1) or "").strip()
            target_phrase = f" {target}" if target and target.lower() not in ("it", "that") else ""
            reply = f"Okay{who}, playing{target_phrase} now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="media_control",
                params={"action": "play", "target": target},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        m_pause = _MEDIA_PAUSE_RE.match(clean_body) or _MEDIA_STOP_RE.match(clean_body)
        if m_pause:
            target = (m_pause.group(1) or "").strip()
            target_phrase = f" {target}" if target and target.lower() not in ("it", "that") else ""
            reply = f"Okay{who}, pausing{target_phrase} now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="media_control",
                params={"action": "pause", "target": target},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        m_skip = _MEDIA_SKIP_RE.match(clean_body)
        if m_skip:
            skip_word = (m_skip.group(1) or "").lower()
            target = (m_skip.group(2) or "").strip()
            m_act = "previous" if skip_word in ("previous", "prev", "last", "back") else "next"
            reply = (
                f"Okay{who}, going back to the previous track now."
                if m_act == "previous"
                else f"Okay{who}, skipping to the next track now."
            )
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="media_control",
                params={"action": m_act, "target": target},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        #    4c-1b. PC Hardware Controls: Brightness, Volume, and Take SS (current open window screenshot)
        if _TAKE_SS_RE.match(clean_body):
            reply = f"Okay{who}, taking a screenshot of the current window now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="take_screenshot",
                params={},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        bright_cmd = _parse_brightness_command(clean_body)
        if bright_cmd is not None:
            b_mode = bright_cmd.get("mode", "set")
            if b_mode == "ask":
                with self._lock:
                    self.memory.awaiting_level_kind = "brightness"
                    self.memory.awaiting_level_until = time.monotonic() + 25.0
                reply = f"Okay{who}, what brightness level from 0 to 100?"
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="await_brightness",
                    show_live=visual_mod,
                    awake=True,
                )
            if b_mode == "set":
                reply = f"Okay{who}, setting brightness to {bright_cmd['level']} percent now."
            elif b_mode == "up":
                reply = f"Okay{who}, increasing screen brightness now."
            elif b_mode == "down":
                reply = f"Okay{who}, lowering screen brightness now."
            else:
                reply = f"Okay{who}, checking screen brightness now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="control_brightness",
                params=bright_cmd,
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        vol_cmd = _parse_volume_command(clean_body)
        if vol_cmd is not None:
            v_mode = vol_cmd.get("mode", "set")
            if v_mode == "ask":
                with self._lock:
                    self.memory.awaiting_level_kind = "volume"
                    self.memory.awaiting_level_until = time.monotonic() + 25.0
                reply = f"Okay{who}, what volume level from 0 to 100?"
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="await_volume",
                    show_live=visual_mod,
                    awake=True,
                )
            if v_mode == "set":
                reply = f"Okay{who}, setting volume to {vol_cmd['level']} percent now."
            elif v_mode == "up":
                reply = f"Okay{who}, turning the volume up now."
            elif v_mode == "down":
                reply = f"Okay{who}, turning the volume down now."
            elif v_mode == "mute":
                reply = f"Okay{who}, muting the volume now."
            elif v_mode == "unmute":
                reply = f"Okay{who}, unmuting the volume now."
            else:
                reply = f"Okay{who}, checking the volume level now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="control_volume",
                params=vol_cmd,
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        #    4c-2a. Browser inner commands ("new tab", "open new tab", "open incognito")
        if _BROWSER_NEW_TAB_RE.match(clean_body):
            reply = f"Okay{who}, opening a new tab now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="browser_new_tab",
                params={},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        if _BROWSER_INCOGNITO_RE.match(clean_body):
            reply = f"Okay{who}, opening an Incognito window now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="browser_incognito",
                params={},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        #    4c-2b. Explicit PC-App-ONLY identifier ("open app UiPath", "open app VS Code", "open app Word")
        #           NEVER falls back to browser or Google Search! Rejects prompt-echo noise like "Open app, open website".
        m_app_exp = _OPEN_APP_EXPLICIT_RE.match(clean_body)
        if m_app_exp:
            exp_app = m_app_exp.group(1).strip(" .,:;!?\"'`")
            exp_words = exp_app.lower().split()
            if (
                exp_app
                and 1 <= len(exp_words) <= 3
                and exp_words[0] not in _EXPLICIT_APP_BLOCKED_FIRST_WORDS
                and exp_app.lower() not in _NON_PROJECT_OPEN_WORDS
            ):
                canon_exp = normalize_app_key(exp_app)
                if canon_exp in ("antigravity", "vscode", "cursor", "windsurf", "chrome", "edge", "firefox"):
                    label = "Antigravity" if canon_exp == "antigravity" else canon_exp.title()
                    reply = f"Okay{who}, I will open {label} now."
                    self._remember(raw, reply)
                    return AssistantTurnResult(
                        spoken_reply=reply,
                        action="open_app",
                        params={"app": canon_exp, "new_window": True},
                        show_live=visual_mod,
                        awake=not strict_keywords,
                    )
                label = exp_app.title() if exp_app.islower() else exp_app
                reply = f"Okay{who}, I will open {label} on your PC now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="open_app",
                    params={"app": exp_app, "new_window": False},
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

        #    4c-3. Explicit Website / Google Search / "go to <domain>" commands (unlimited sites in Chrome)
        m_web_exp = _OPEN_WEBSITE_EXPLICIT_RE.match(clean_body)
        if m_web_exp:
            web_q = m_web_exp.group(1).strip(" .,:;!?\"'`")
            if web_q:
                reply = f"Okay{who}, I will open {web_q} in Chrome now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="open_website",
                    params={"query": web_q, "force_search": False},
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

        m_visit = _VISIT_BROWSE_RE.match(clean_body)
        if m_visit:
            web_q = m_visit.group(1).strip(" .,:;!?\"'`")
            if web_q and _is_safe_bare_website_candidate(web_q):
                reply = f"Okay{who}, I will open {web_q} in Chrome now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="open_website",
                    params={"query": web_q, "force_search": False},
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

        m_gsearch = _GOOGLE_SEARCH_RE.match(clean_body)
        if m_gsearch:
            search_q = m_gsearch.group(1).strip(" .,:;!?\"'`")
            if search_q and len(search_q.split()) <= 12:
                reply = f"Okay{who}, I will search Google for {search_q} in Chrome now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="open_website",
                    params={"query": search_q, "force_search": True},
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

        m_goto_dom = _GO_TO_DOMAIN_RE.match(clean_body)
        if m_goto_dom:
            dom_q = m_goto_dom.group(1).strip(" .,:;!?\"'`")
            if dom_q and ("." in dom_q or re.search(r"\bdot\b", dom_q, re.IGNORECASE)) and is_known_website_name(dom_q):
                reply = f"Okay{who}, I will open {dom_q} in Chrome now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="open_website",
                    params={"query": dom_q, "force_search": False},
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

        #    4c-4. Universal Smart Close ("close", "close it", "close this", "isara")
        if _SMART_CLOSE_RE.match(clean_body):
            reply = f"Okay{who}, closing it now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="smart_close",
                params={},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        #    4c-5. Window Maximize / Minimize / Restore ("maximize", "minimize", "maximize chrome", "restore window")
        app_checker = installed_app_exists_fn or (lambda q: find_installed_pc_app(q) is not None)
        for state_name, pat in (
            ("maximize", _WINDOW_MAXIMIZE_RE),
            ("minimize", _WINDOW_MINIMIZE_RE),
        ):
            m_ws = pat.match(clean_body)
            if m_ws:
                raw_tgt = (m_ws.group(1) or "").strip(" .,:;!?")
                tgt_low = raw_tgt.lower()
                valid_tgt = ""
                allowed = False
                if not raw_tgt or tgt_low in _WINDOW_STATE_GENERIC_NOUNS:
                    allowed = True
                    valid_tgt = ""
                elif normalize_app_key(raw_tgt) is not None or app_checker(raw_tgt):
                    allowed = True
                    valid_tgt = raw_tgt
                if allowed:
                    verb_ing = "maximizing" if state_name == "maximize" else "minimizing"
                    label_tgt = valid_tgt if valid_tgt else "the window"
                    reply = f"Okay{who}, {verb_ing} {label_tgt} now."
                    self._remember(raw, reply)
                    return AssistantTurnResult(
                        spoken_reply=reply,
                        action="window_state",
                        params={"state": state_name, "target": valid_tgt},
                        show_live=visual_mod,
                        awake=not strict_keywords,
                    )

        if _WINDOW_RESTORE_RE.match(clean_body):
            reply = f"Okay{who}, restoring the window now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="window_state",
                params={"state": "restore", "target": ""},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        #    4d. Close current tab ("close tab", "close current tab")
        if _CLOSE_TAB_RE.search(clean_body):
            reply = f"Okay{who}, closing the current tab now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="close_tab",
                params={},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        #    4e. Switch tab by number ("switch to tab 2", "Switch the tab to", "Switched to dev vibe") or direction
        m_tab_num = _SWITCH_TAB_NUM_RE.search(clean_body)
        if m_tab_num:
            tok = (m_tab_num.group(1) or m_tab_num.group(2) or m_tab_num.group(3) or "").lower()
            tab_n = _TAB_WORD_TO_NUM.get(tok)
            if tab_n is not None:
                reply = f"Okay{who}, switching to tab {tab_n} now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="switch_tab",
                    params={"tab_number": tab_n},
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

        m_tab_dir = _SWITCH_TAB_DIR_RE.search(clean_body)
        if m_tab_dir:
            is_prev = bool(m_tab_dir.group(1)) or (m_tab_dir.group(3) or "").lower() in ("previous", "prev")
            direction = "previous" if is_prev else "next"
            reply = f"Okay{who}, switching to the {direction} tab now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="switch_tab",
                params={"direction": direction},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        if _SWITCH_TAB_PHONETIC_RE.match(clean_body):
            reply = f"Okay{who}, switching to the next tab now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="switch_tab",
                params={"direction": "next"},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        #    4f. Switch window (cycle: "switch window" / "next window" / "previous window"; or named: "switch to Armarium")
        m_sw_cycle = _SWITCH_WINDOW_CYCLE_RE.match(clean_body)
        if m_sw_cycle:
            is_prev = bool(m_sw_cycle.group(1)) or (m_sw_cycle.group(3) or "").lower() in ("previous", "prev")
            direction = "previous" if is_prev else "next"
            reply = f"Okay{who}, switching to the {direction} window now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="switch_window",
                params={"target": "", "direction": direction},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        m_sw_target = _SWITCH_WINDOW_TARGET_RE.search(clean_body)
        if m_sw_target:
            sw_target = m_sw_target.group(1).strip(" .,:;!?")
            if sw_target and not re.match(r"^(?:tab\b|chat\b|standby\b|sleep\b)", sw_target, re.IGNORECASE):
                reply = f"Okay{who}, switching to {sw_target} now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="switch_window",
                    params={"target": sw_target, "direction": "next"},
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

        # Forgive omitted "to" before a known app name (e.g. "Switched Antigravity." / "Switch Chrome")
        m_sw_bare = _SWITCH_BARE_APP_RE.match(clean_body)
        if m_sw_bare:
            bare_cand = m_sw_bare.group(1).strip(" .,:;!?")
            bare_canon = normalize_app_key(bare_cand)
            if bare_canon:
                label = "Antigravity" if bare_canon == "antigravity" else bare_canon.title()
                reply = f"Okay{who}, switching to {label} now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="switch_window",
                    params={"target": bare_canon, "direction": "next"},
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

        #    4g. Close current window ("close current window", "close this window", "close antigravity window")
        m_close = _CLOSE_WINDOW_RE.search(clean_body)
        if m_close:
            named_app = m_close.group(2) or ""
            canon_close = normalize_app_key(named_app) if named_app else ""
            target_label = (
                ("the Antigravity window" if canon_close == "antigravity" else f"the {canon_close.title()} window")
                if canon_close
                else "the current window"
            )
            reply = f"Okay{who}, closing {target_label} now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="close_window",
                params={"app": canon_close or ""},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        #    4e-0. Two-Turn Interactive Folder Prompt ("open folder" / "open project folder" -> DeeDee asks for folder name!)
        if _ASK_FOLDER_RE.match(clean_body):
            with self._lock:
                self.memory.awaiting_folder_until = time.monotonic() + 30.0
            reply = f"Okay{who}, what is the name of the folder you want to open?"
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="await_folder",
                show_live=visual_mod,
                awake=True,
            )

        #    4e. Open ANY Project Folder Dynamically ("open project folder <NAME>", "open folder <NAME>")
        for pat in _PROJECT_PATTERNS:
            m = pat.search(clean_body)
            if m:
                proj = m.group(1).strip(" .,:;!?")
                ide_hint = m.group(2) if m.lastindex and m.lastindex >= 2 and m.group(2) else ""
                with self._lock:
                    target_app = normalize_app_key(ide_hint) if ide_hint else (self.memory.last_app or "antigravity")
                if not target_app:
                    target_app = "antigravity"
                ide_label = "Antigravity" if target_app == "antigravity" else target_app.title()
                reply = f"Okay{who}, I will open the {proj} project folder inside {ide_label} now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="open_project",
                    params={"project": proj, "app": target_app, "new_window": False},
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )

        #    4f. Open Application ("open Antigravity", "open Word", "open Workbench", "open Settings", "open Search Panel", etc.)
        m_app = _OPEN_APP_RE.search(clean_body)
        if m_app:
            modifier_word = (m_app.group(1) or "").lower()
            raw_app = m_app.group(2).strip(" .,:;!?")
            canon = normalize_app_key(raw_app)
            if canon in ("antigravity", "vscode", "cursor", "windsurf", "chrome", "edge", "firefox"):
                new_win = modifier_word in ("another", "new", "a", "an", "the", "")
                label = "Antigravity" if canon == "antigravity" else canon.title()
                win_phrase = "another " if modifier_word == "another" else "a new "
                reply = f"Okay{who}, I will open {win_phrase}{label} window now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="open_app",
                    params={"app": canon, "new_window": new_win},
                    show_live=visual_mod,
                    awake=not strict_keywords,
                )
            label = raw_app.title() if raw_app.islower() else raw_app
            reply = f"Okay{who}, I will open {label} now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="open_app",
                params={"app": raw_app, "new_window": False},
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        #    4g. Plain "open <name>" (Option A — Zero Blind Browser Fallback!):
        #        ONLY matches 100%-verified targets:
        #          (1) special Windows panels/tools -> open_app,
        #          (2) known website shortcut (including Spotify!) or explicit dotted domain -> open_website,
        #          (3) real local project folder on PC -> open_project,
        #          (4) real installed app on PC (Start Menu / App Paths / StartApps) -> open_app.
        #        NEVER randomly opens Chrome/Google Search for unverified words — use "open website <X>" or "search on google <X>"!
        m_direct = _DIRECT_OPEN_TARGET_RE.match(clean_body)
        if m_direct and not (plan.matched and plan.primary_action not in (None, "confirm", "menu")):
            article = (m_direct.group(1) or "").strip().lower()
            cand = m_direct.group(2).strip(" .,:;!?")
            if cand and cand.lower() not in _NON_PROJECT_OPEN_WORDS:
                # 1) Special Windows panel / system tool (Settings, Search Panel, File Manager, etc.)
                if is_special_windows_tool(cand):
                    label = cand.title() if cand.islower() else cand
                    reply = f"Okay{who}, I will open {label} now."
                    self._remember(raw, reply)
                    return AssistantTurnResult(
                        spoken_reply=reply,
                        action="open_app",
                        params={"app": cand, "new_window": False},
                        show_live=visual_mod,
                        awake=not strict_keywords,
                    )

                # 2) Known website shortcut (including Spotify -> Chrome!) or explicit dotted domain
                if is_known_website_name(cand):
                    reply = f"Okay{who}, I will open {cand} in Chrome now."
                    self._remember(raw, reply)
                    return AssistantTurnResult(
                        spoken_reply=reply,
                        action="open_website",
                        params={"query": cand, "force_search": False},
                        show_live=visual_mod,
                        awake=not strict_keywords,
                    )

                # 3) Universal installed PC app discovery (Start Menu .lnk + App Paths + Windows StartApps)
                #    NOTE: Plain "open <word>" NEVER opens project folders anymore (zero random 'app'/'Hub' folder opens!).
                #    To open a project folder inside Antigravity, say "open folder" -> DeeDee asks for the folder name!
                if not article and cand.lower() not in _NON_WEBSITE_OPEN_WORDS and bool(app_checker(cand)):
                    label = cand.title() if cand.islower() else cand
                    reply = f"Okay{who}, I will open {label} now."
                    self._remember(raw, reply)
                    return AssistantTurnResult(
                        spoken_reply=reply,
                        action="open_app",
                        params={"app": cand, "new_window": False},
                        show_live=visual_mod,
                        awake=not strict_keywords,
                    )

                # 4) Inside Browser -> New Tab branch ONLY: allow unlimited bare website open ("open animepahe")!
                if (
                    foreground_ctx is not None
                    and foreground_ctx.branch == "browser"
                    and foreground_ctx.sub_branch == "new_tab"
                    and normalize_app_key(cand) is None
                    and _is_safe_bare_website_candidate(cand, article=article)
                ):
                    reply = f"Okay{who}, I will open {cand} in your new tab now."
                    self._remember(raw, reply)
                    return AssistantTurnResult(
                        spoken_reply=reply,
                        action="open_website",
                        params={"query": cand, "force_search": False},
                        show_live=visual_mod,
                        awake=not strict_keywords,
                    )

        # 5. KABOOM Core + Visual Monitoring commands with natural spoken replies
        if plan.matched and plan.primary_action not in (None, "confirm", "menu"):
            act = plan.primary_action
            spoken_map: dict[str, str] = {
                "rest_well": f"Got it{who}. Before I shut down {self.hostname}, please tap Confirm or say confirm within 30 seconds.",
                "restart": f"Got it{who}. Before I restart {self.hostname} and auto-recover your workspace, please tap Confirm or say confirm within 30 seconds.",
                "wake_up": f"Okay{who}, waking up your workspace and restoring your apps now!",
                "dry_run_rest_well": f"Sure{who}, let me check your open apps and temporary files without closing anything.",
                "dry_run_restart": f"Sure{who}, let me preview what Restart would save, close, clean, and auto-recover without rebooting.",
                "dry_run_wake_up": f"Sure{who}, previewing your saved workspace snapshot now.",
                "dry_run_menu": f"Would you like me to preview Rest Well, Restart, or Wake Up{who}?",
                "status": f"Checking {self.hostname} status for you now{who}.",
                "visual_monitor_on": f"Sure{who}, turning on live screen view so you can watch while I work!",
                "visual_monitor_off": f"Okay{who}, hiding the live screen now.",
                "live_screen": f"Opening the live screen view for you now{who}.",
                "screenshot": f"Grabbing a quick view of your screen now{who}.",
            }
            reply = spoken_map.get(act, f"On it{who}!")
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action=act,
                show_live=plan.visual_monitor,
                awake=not strict_keywords,
            )

        # 5b. Fuzzy short-utterance recovery for unclear pronunciation / Filipino-English accent slips
        fuzzy_hit = _match_fuzzy_safe_command(clean_body)
        if fuzzy_hit is not None:
            f_act, f_params = fuzzy_hit
            if f_act == "await_folder":
                with self._lock:
                    self.memory.awaiting_folder_until = time.monotonic() + 30.0
                reply = f"Okay{who}, what is the name of the folder you want to open?"
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="await_folder",
                    show_live=visual_mod,
                    awake=True,
                )
            if f_act == "await_prompt":
                with self._lock:
                    self.memory.prompt_stage = "collecting"
                    self.memory.prompt_chunks.clear()
                reply = f"Okay{who}, what's your prompt?"
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="await_prompt",
                    expecting_long_speech=True,
                    show_live=visual_mod,
                    awake=True,
                    prompt_mode="collecting",
                    prompt_has_text=False,
                )
            if f_act == "open_chat_panel":
                with self._lock:
                    f_params["app"] = self._target_ide_app_locked()
                reply = f"Okay{who}, I will open the AI chat panel now."
            elif f_act == "switch_window":
                tgt = str(f_params.get("target") or "")
                direction = str(f_params.get("direction") or "next")
                reply = f"Okay{who}, switching to {tgt.title()} now." if tgt else f"Okay{who}, switching to the {direction} window now."
            elif f_act == "switch_tab":
                direction = str(f_params.get("direction") or "next")
                reply = f"Okay{who}, switching to the {direction} tab now."
            elif f_act == "close_tab":
                reply = f"Okay{who}, closing the current tab now."
            elif f_act == "browser_new_tab":
                reply = f"Okay{who}, opening a new tab now."
            elif f_act == "browser_incognito":
                reply = f"Okay{who}, opening an Incognito window now."
            elif f_act == "close_window":
                reply = f"Okay{who}, closing the current window now."
            elif f_act == "smart_close":
                reply = f"Okay{who}, closing it now."
            elif f_act == "window_state":
                st = str(f_params.get("state") or "maximize")
                verb_ing = "minimizing" if st == "minimize" else ("restoring" if st == "restore" else "maximizing")
                reply = f"Okay{who}, {verb_ing} the window now."
            elif f_act == "open_app":
                app_k = str(f_params.get("app") or "antigravity")
                label = "Antigravity" if app_k == "antigravity" else app_k.title()
                reply = f"Okay{who}, I will open {label} now."
            elif f_act == "open_website":
                web_q = str(f_params.get("query") or "the website")
                reply = f"Okay{who}, I will open {web_q} in Chrome now."
            elif f_act == "spotify_control":
                if f_params.get("shuffle"):
                    reply = f"Okay{who}, shuffling your Liked Songs on Spotify now."
                else:
                    reply = f"Okay{who}, playing your Liked Songs on Spotify now."
            elif f_act == "media_control":
                m_act = str(f_params.get("action") or "play")
                if m_act == "pause":
                    reply = f"Okay{who}, pausing now."
                elif m_act == "next":
                    reply = f"Okay{who}, skipping to the next track now."
                elif m_act == "previous":
                    reply = f"Okay{who}, going back to the previous track now."
                else:
                    reply = f"Okay{who}, playing now."
            elif f_act == "control_brightness":
                reply = f"Okay{who}, {'lowering' if f_params.get('mode') == 'down' else 'increasing'} screen brightness now."
            elif f_act == "control_volume":
                vm = str(f_params.get("mode") or "up")
                if vm == "mute":
                    reply = f"Okay{who}, muting the volume now."
                elif vm == "unmute":
                    reply = f"Okay{who}, unmuting the volume now."
                else:
                    reply = f"Okay{who}, turning the volume {'down' if vm == 'down' else 'up'} now."
            elif f_act == "take_screenshot":
                reply = f"Okay{who}, taking a screenshot of the current window now."
            elif f_act == "press_enter":
                reply = f"Okay{who}, pressing enter now."
            elif f_act == "await_ide_review_confirm":
                ide_dec = str(f_params.get("decision") or "accept")
                ide_scope = str(f_params.get("scope") or "auto")
                if foreground_ctx is not None and foreground_ctx.branch != "ide":
                    reply = f"Rejected{who}, you are not inside Antigravity. Open or switch to Antigravity first."
                    self._remember(raw, reply)
                    return AssistantTurnResult(spoken_reply=reply, action="none", awake=not strict_keywords)
                btn_label = f"{ide_dec.title()} all" if ide_scope == "all" else ide_dec.title()
                btn_hwnd = int(foreground_ctx.hwnd) if foreground_ctx is not None else 0
                if inspect_ide_review_fn is not None:
                    found_btn = inspect_ide_review_fn(ide_dec, ide_scope)
                    if found_btn is None:
                        reply = f"I couldn't find a {ide_dec.title()} button in Antigravity right now{who}."
                        self._remember(raw, reply)
                        return AssistantTurnResult(spoken_reply=reply, action="none", awake=not strict_keywords)
                    btn_label = found_btn.name or btn_label
                    btn_hwnd = int(found_btn.hwnd or btn_hwnd)
                with self._lock:
                    self.memory.awaiting_ide_review_decision = ide_dec
                    self.memory.awaiting_ide_review_scope = ide_scope
                    self.memory.awaiting_ide_review_label = btn_label
                    self.memory.awaiting_ide_review_hwnd = btn_hwnd
                    self.memory.awaiting_ide_review_until = time.monotonic() + 25.0
                reply = f"Are you sure you want me to click {btn_label} in Antigravity{who}? Say confirm or yes to proceed, or cancel."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="await_ide_review_confirm",
                    params={"decision": ide_dec, "scope": ide_scope, "button_name": btn_label},
                    show_live=visual_mod,
                    awake=True,
                )
            elif f_act == "wake_up":
                reply = f"Okay{who}, waking up your workspace and restoring your apps now!"
            elif f_act == "status":
                reply = f"Checking {self.hostname} status for you now{who}."
            elif f_act == "live_screen":
                reply = f"Opening the live screen view for you now{who}."
            else:
                reply = f"On it{who}!"
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action=f_act,
                params=f_params,
                show_live=visual_mod,
                awake=not strict_keywords,
            )

        # Strict Keyword-Only Standby Mode: ignore any random chatter that did NOT match a command!
        if strict_keywords:
            return AssistantTurnResult(
                spoken_reply="",
                action="none",
                awake=False,
                ignored=True,
                continue_listening=True,
                prompt_mode="idle",
                prompt_has_text=False,
            )

        # 6. Warm deterministic small-talk responses
        if _HOW_ARE_YOU_RE.match(clean_body):
            reply = f"I'm doing great{who}, and {self.hostname} is online and ready! How can I help you?"
            self._remember(raw, reply)
            return AssistantTurnResult(spoken_reply=reply, action="none")

        if _IM_GOOD_RE.match(clean_body):
            reply = f"Glad to hear that{who}! What would you like me to do on your PC?"
            self._remember(raw, reply)
            return AssistantTurnResult(spoken_reply=reply, action="none")

        if _THANKS_RE.match(clean_body):
            reply = f"You're welcome{who}! Just let me know what's next."
            self._remember(raw, reply)
            return AssistantTurnResult(spoken_reply=reply, action="none")

        if _WHO_ARE_YOU_RE.search(clean_body):
            reply = (
                f"I'm {self.assistant_name}, your personal voice PC assistant! "
                "I can open Antigravity or project folders, send prompts to your AI chat, "
                "show your live screen, or run Rest Well and Wake Up."
            )
            self._remember(raw, reply)
            return AssistantTurnResult(spoken_reply=reply, action="none")

        # 7. Optional Groq Llama 3.3 conversational brain for natural Q&A or flexible phrasings
        if self._llm is not None:
            llm_res = self._ask_llm(raw, confirm_pending=confirm_pending, busy_action=busy_action)
            if llm_res is not None:
                self._remember(raw, llm_res.spoken_reply)
                return llm_res

        # 8. Friendly fallback (still conversational, never robotic!)
        reply = (
            f"Sorry{who}, I didn't quite catch that. "
            "You can ask me to open Antigravity, open a project folder, open chat panel, "
            "type this prompt, or run Status, Dry Run, Wake Up, or Rest Well."
        )
        self._remember(raw, reply)
        return AssistantTurnResult(spoken_reply=reply, action="none")

    def _remember(self, user_text: str, assistant_text: str) -> None:
        with self._lock:
            self.memory.record(user_text, assistant_text)

    def _ask_llm(
        self,
        user_text: str,
        confirm_pending: bool,
        busy_action: Optional[str],
    ) -> Optional[AssistantTurnResult]:
        assert self._llm is not None
        with self._lock:
            history = list(self.memory.turns)[-10:]
            last_app = self.memory.last_app
            last_proj = self.memory.last_project_name

        owner_line = f"The user's name is {self.owner_name}." if self.owner_name else ""
        system_prompt = (
            f"You are {self.assistant_name}, a friendly, warm, concise voice PC assistant controlling "
            f"the user's Windows PC ({self.hostname}). {owner_line} "
            f"Current context: last_app={last_app}, last_project={last_proj or 'none'}, "
            f"confirm_pending={confirm_pending}, busy_action={busy_action or 'none'}. "
            "Respond ONLY with a valid JSON object matching this exact schema:\n"
            '{"spoken_reply": "short natural 1-2 sentence spoken response without markdown or emojis", '
            '"action": "none|open_app|open_website|browser_new_tab|browser_incognito|media_control|spotify_control|control_brightness|control_volume|take_screenshot|smart_close|window_state|open_project|send_ai_prompt|rest_well|restart|confirm|cancel|wake_up|'
            'dry_run_rest_well|dry_run_restart|dry_run_wake_up|status|live_screen|screenshot|visual_monitor_on|'
            'visual_monitor_off|stop_conversation", '
            '"params": {"app": "", "project": "", "prompt": "", "query": "", "action": "", "new_window": true}, '
            '"show_live": null}\n'
            "Rules: Use action='none' for general conversation/questions. "
            "Only use action='confirm' if confirm_pending is true. "
            "If the user asks to open a folder/project, use action='open_project' with params.project. "
            "If the user asks to type/send a prompt in AI chat, use action='send_ai_prompt' with params.prompt. "
            "Keep spoken_reply warm, natural, and brief (suitable for text-to-speech)."
        )

        messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
        messages.extend(history)
        messages.append({"role": "user", "content": user_text[:500]})

        obj = self._llm.complete_json(messages)
        if not obj:
            return None

        spoken = str(obj.get("spoken_reply") or "").strip()
        if not spoken:
            return None
        action = str(obj.get("action") or "none").strip().lower()
        if action not in ALLOWED_ASSISTANT_ACTIONS:
            action = "none"
        if action == "confirm" and not confirm_pending:
            action = "none"

        raw_params = obj.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        show_live_raw = obj.get("show_live")
        show_live: Optional[bool] = show_live_raw if isinstance(show_live_raw, bool) else None

        return AssistantTurnResult(
            spoken_reply=redact_token(spoken),
            action=action,
            params=params,
            show_live=show_live,
            continue_listening=(action != "stop_conversation"),
        )
