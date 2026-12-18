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
import http.client
import json
import re
import ssl
import threading
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from kaboom.remote.config import DEFAULT_LLM_MODEL, redact_token
from kaboom.remote.desktop_actions import normalize_app_key
from kaboom.remote.intents import RuleBasedIntentParser, _detect_visual_modifier, strip_assistant_prefix
from kaboom.remote.voice import GROQ_API_BASE


ALLOWED_ASSISTANT_ACTIONS: frozenset[str] = frozenset(
    {
        "none",
        "open_app",
        "open_project",
        "open_chat_panel",
        "await_prompt",
        "send_ai_prompt",
        "rest_well",
        "confirm",
        "cancel",
        "wake_up",
        "dry_run_rest_well",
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
    awaiting_prompt: bool = False
    turns: deque[dict[str, str]] = field(default_factory=lambda: deque(maxlen=20))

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
    r"go\s+to\s+sleep|standby|stand\s+by|dismiss|sleep\s+deedee|"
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
_ASK_PROMPT_RE = re.compile(
    r"^(?:(?:if\s+it'?s\s+(?:already\s+)?open|kung\s+naka\s*open\s+na|it'?s\s+(?:already\s+)?open)[\s,]*)*"
    r"(?:can\s+you\s+|please\s+|i\s+want\s+to\s+|let'?s\s+|paki\s*)?"
    r"(?:type|write|send|enter|put|input|give|lagay)\s+"
    r"(?:(?:on|in|into|to|sa)\s+(?:the\s+)?(?:ai\s*)?(?:chat(?:\s*(?:panel|box))?)\s+)?"
    r"(?:this\s+|a\s+|the\s+|my\s+|ng\s+)?prompt(?:\s+(?:on|in|into|to|sa)\s+(?:the\s+)?(?:ai\s*)?(?:chat(?:\s*(?:panel|box))?))?(?:\s+(?:please|pls|na))?"
    r"[\s,.!?]*$",
    re.IGNORECASE,
)

_CANCEL_PROMPT_RE = re.compile(
    r"^(?:cancel|never\s*mind|nevermind|stop|abort|wag\s+na|huwag\s+na|hindi\s+na|skip)[\s,.!?]*$",
    re.IGNORECASE,
)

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

# Direct short project launch ("open trackqa" / "open track QA" when not a known app/screen/chat)
_DIRECT_OPEN_TARGET_RE = re.compile(
    r"^(?:open|buksan|load)\s+(?:the\s+|my\s+)?[\"'`]?([a-zA-Z0-9][a-zA-Z0-9_\-\s]{1,32}?)[\"'`]?(?:[\s,.!?]*)$",
    re.IGNORECASE,
)
_NON_PROJECT_OPEN_WORDS: frozenset[str] = frozenset(
    {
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
        "apps",
        "my apps",
        "workspace",
        "my workspace",
        "browser",
        "tabs",
        "window",
        "another window",
    }
)

# Application launch patterns (includes phonetic Whisper spellings of Antigravity)
_OPEN_APP_RE = re.compile(
    r"\b(?:open|launch|start|buksan)\b\s+(?:up\s+)?(?:(a|an|another|new|the)\s+)?"
    r"(antigravity(?:\s+ide)?|anti[\s\-]?gravity|entigravity|enti[\s\-]?gravity|auntie\s+gravity|and\s+gravity|"
    r"vs\s*code|vscode|visual\s+studio\s+code|cursor|windsurf|"
    r"google\s+chrome|chrome|microsoft\s+edge|edge|firefox|notepad|windows\s+terminal|terminal|"
    r"file\s+explorer|explorer|spotify|discord)\b(?:\s+window)?",
    re.IGNORECASE,
)

# Strip leading sequence fillers like "now," / "next," / "then," / "okay now"
_SEQ_PREFIX_RE = re.compile(
    r"^(?:okay|ok|alright|now|next|then|after\s+that|tapos|ngayon|sunod)\b[\s,.:;!?-]*",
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

    def build_greeting(self) -> str:
        who = self._owner_suffix()
        return f"Hi{who}, I'm {self.assistant_name}! How are you? How may I help you?"

    def respond(
        self,
        user_text: str,
        confirm_pending: bool = False,
        busy_action: Optional[str] = None,
        require_wake_word: bool = False,
    ) -> AssistantTurnResult:
        """Interpret a user utterance and return both a spoken reply and an allowlisted action.

        When `require_wake_word=True` (Standby mode), background speech that does NOT call
        the assistant's name (and is not an urgent shutdown confirm/cancel) is quietly
        ignored (`ignored=True, awake=False`) so DeeDee only gives attention when called.
        """
        raw = (user_text or "").strip()
        if not raw:
            if require_wake_word:
                return AssistantTurnResult(spoken_reply="", action="none", awake=False, ignored=True)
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

        # In Standby mode, ignore background chatter unless user calls DeeDee's name
        # (always still allow urgent shutdown cancel/confirm even without wake word!)
        if require_wake_word and not addressed:
            urgent_plan = self._intent_parser.parse(raw)
            is_urgent = (
                (urgent_plan.primary_action == "cancel" and (busy_action == "Rest Well" or confirm_pending))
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

        # 0. Interactive two-turn prompt dictation: if DeeDee just asked "Okay, what's your prompt?"
        with self._lock:
            waiting_for_prompt = self.memory.awaiting_prompt
            mem_app = self.memory.last_app or "antigravity"
        if waiting_for_prompt and not require_wake_word:
            with self._lock:
                self.memory.awaiting_prompt = False
            if _CANCEL_PROMPT_RE.match(clean_body or raw):
                reply = f"Okay{who}, cancelled the prompt. What would you like to do next?"
                self._remember(raw, reply)
                return AssistantTurnResult(spoken_reply=reply, action="none", awake=True)
            prompt_payload = _clean_prompt_value(raw)
            reply = f"Got it{who}, typing your prompt into the chat panel now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="send_ai_prompt",
                params={"prompt": prompt_payload, "app": mem_app, "submit": True, "open_panel": False},
                show_live=visual_mod,
                awake=True,
            )

        # 1. Pure wake-name call ("DeeDee", "Hey DeeDee!", "Hi DeeDee") -> Wake & Greet!
        if addressed and not clean_body:
            reply = f"How are you{who}? How may I help you?"
            self._remember(raw, reply)
            return AssistantTurnResult(spoken_reply=reply, action="none", awake=True)

        # 2. Farewell / dismiss -> politely return to Standby
        if _FAREWELL_RE.match(clean_body):
            with self._lock:
                self.memory.awaiting_prompt = False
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
        if plan.primary_action == "cancel":
            reply = (
                f"Cancelling shutdown right away{who}!"
                if busy_action == "Rest Well"
                else (
                    f"Okay{who}, I cancelled that."
                    if confirm_pending
                    else f"There's no active shutdown running right now{who}."
                )
            )
            self._remember(raw, reply)
            return AssistantTurnResult(spoken_reply=reply, action="cancel")

        if plan.primary_action == "confirm" and confirm_pending:
            reply = f"Confirmed{who}. Starting Rest Well on {self.hostname} now."
            self._remember(raw, reply)
            return AssistantTurnResult(spoken_reply=reply, action="confirm")

        # 4. Step-by-Step Program Assistant Workflow (One Clear Task At A Time!):
        #    4a. Two-turn "type this prompt" (no prompt text yet) -> DeeDee asks "Okay, what's your prompt?"
        if _ASK_PROMPT_RE.match(clean_body):
            with self._lock:
                self.memory.awaiting_prompt = True
            reply = f"Okay{who}, what's your prompt?"
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="await_prompt",
                expecting_long_speech=True,
                show_live=visual_mod,
            )

        #    4b. Inline prompt WITH prompt text ("type this prompt: ..." or "open chat panel and type this prompt ...")
        for pat, should_open_panel in _AI_PROMPT_PATTERNS:
            m = pat.search(clean_body)
            if m:
                prompt_val = _clean_prompt_value(m.group(1))
                if prompt_val:
                    with self._lock:
                        target_app = self.memory.last_app or "antigravity"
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
                        params={"prompt": prompt_val, "app": target_app, "submit": True, "open_panel": open_now},
                        show_live=visual_mod,
                    )

        #    4c. Standalone "open chat panel" / "open AI chat panel"
        if _OPEN_CHAT_ONLY_RE.search(clean_body):
            with self._lock:
                target_app = self.memory.last_app or "antigravity"
            reply = f"Okay{who}, I will open the AI chat panel now."
            self._remember(raw, reply)
            return AssistantTurnResult(
                spoken_reply=reply,
                action="open_chat_panel",
                params={"app": target_app},
                show_live=visual_mod,
            )

        #    4d. Open Project Folder ("open project folder trackQA", "open folder trackQA")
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
                )

        #    4e. Open Application ("open Antigravity", "open another Antigravity window", etc.)
        m_app = _OPEN_APP_RE.search(clean_body)
        if m_app:
            modifier_word = (m_app.group(1) or "").lower()
            raw_app = m_app.group(2)
            canon = normalize_app_key(raw_app)
            if canon:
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
                )

        #    4f. Short direct project open ("open trackqa" / "open track QA") when not a known app or KABOOM command
        m_direct = _DIRECT_OPEN_TARGET_RE.match(clean_body)
        if m_direct and not (plan.matched and plan.primary_action not in (None, "confirm", "menu")):
            cand = m_direct.group(1).strip(" .,:;!?")
            if cand and cand.lower() not in _NON_PROJECT_OPEN_WORDS and normalize_app_key(cand) is None:
                with self._lock:
                    target_app = self.memory.last_app or "antigravity"
                ide_label = "Antigravity" if target_app == "antigravity" else target_app.title()
                reply = f"Okay{who}, I will open the {cand} project folder inside {ide_label} now."
                self._remember(raw, reply)
                return AssistantTurnResult(
                    spoken_reply=reply,
                    action="open_project",
                    params={"project": cand, "app": target_app, "new_window": False},
                    show_live=visual_mod,
                )

        # 5. KABOOM Core + Visual Monitoring commands with natural spoken replies
        if plan.matched and plan.primary_action not in (None, "confirm", "menu"):
            act = plan.primary_action
            spoken_map: dict[str, str] = {
                "rest_well": f"Got it{who}. Before I shut down {self.hostname}, please tap Confirm or say confirm within 30 seconds.",
                "wake_up": f"Okay{who}, waking up your workspace and restoring your apps now!",
                "dry_run_rest_well": f"Sure{who}, let me check your open apps and temporary files without closing anything.",
                "dry_run_wake_up": f"Sure{who}, previewing your saved workspace snapshot now.",
                "dry_run_menu": f"Would you like me to preview Rest Well or Wake Up{who}?",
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
            '"action": "none|open_app|open_project|send_ai_prompt|rest_well|confirm|cancel|wake_up|'
            'dry_run_rest_well|dry_run_wake_up|status|live_screen|screenshot|visual_monitor_on|'
            'visual_monitor_off|stop_conversation", '
            '"params": {"app": "", "project": "", "prompt": "", "new_window": true}, '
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
