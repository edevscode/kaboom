"""Extensible voice & natural-text intent parser for KABOOM - Remote ("DeeDee").

Architecture:
- Phase 1 (built-in): Deterministic, zero-latency English + Taglish parser for KABOOM
  Core commands (`rest_well`, `confirm`, `cancel`, `wake_up`, `status`,
  `dry_run_rest_well`, `dry_run_wake_up`, `dry_run_menu`, `menu`), with safety-first
  precedence (`cancel` and `dry_run_*` ALWAYS take priority over `rest_well`).
- Phase 2 (future automation): `IntentPlan` represents a sequence of typed `ActionStep`
  items so an LLM multi-step planner (e.g., "DeeDee open antigravity, open folder
  trackqa, send prompt ...") can drop in cleanly using the exact same `IntentParser`
  protocol without rewriting the Telegram controller.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Optional, Protocol


@dataclass(frozen=True)
class ActionStep:
    """Single executable action step inside an IntentPlan."""

    action: str
    params: dict[str, Any] = field(default_factory=dict)
    requires_confirmation: bool = False


@dataclass(frozen=True)
class IntentPlan:
    """Parsed intent result containing zero, one, or multiple ordered ActionSteps."""

    raw_text: str
    normalized_text: str
    steps: tuple[ActionStep, ...] = ()
    matched_rule: str = ""
    addressed_assistant: bool = False
    visual_monitor: Optional[bool] = None  # True = show live while operating, False = hide, None = default

    @property
    def primary_action(self) -> Optional[str]:
        return self.steps[0].action if self.steps else None

    @property
    def matched(self) -> bool:
        return bool(self.steps)


class IntentParser(Protocol):
    """Protocol for deterministic or LLM-backed command/workflow parsers."""

    def parse(self, text: str) -> IntentPlan:
        ...


# Common Whisper phonetic renderings of "DeeDee" so voice wake-word stripping stays forgiving
_DEEDEE_ALIASES: tuple[str, ...] = (
    "deedee",
    "dee dee",
    "deede",
    "didi",
    "di di",
    "diddy",
    "dede",
    "bebe",
    "dd",
    "d d",
    "d.d.",
    "d.d",
)

_GREETING_PREFIX_RE = re.compile(
    r"^(?:hey|hi|hello|ok|okay|yo|hoy|uy|oy|oi|psst)\b[\s,.:;!?-]*",
    re.IGNORECASE,
)
_POLITE_FILLER_RE = re.compile(
    r"^(?:please|pls|plz|can\s+you|could\s+you|would\s+you|pwede\s+ba|pwede\s+mo\s+bang|paki|pakisuyo|pre|bro|boss(?=[\s,]+\w))\b[\s,.:;!?-]*",
    re.IGNORECASE,
)


def _normalize_whitespace_and_punct(text: str) -> str:
    cleaned = re.sub(r"[^\w\s'\-]", " ", text.lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def strip_assistant_prefix(text: str, assistant_name: str = "DeeDee") -> tuple[str, bool]:
    """Strip optional greeting + assistant wake-name + polite fillers.

    Returns `(cleaned_command_text, addressed_assistant)`.
    """
    working = (text or "").strip()
    if not working:
        return "", False

    addressed = False

    # Strip leading greetings like "Hey ..."
    working = _GREETING_PREFIX_RE.sub("", working).strip()

    # Build candidate wake-name patterns (configured name + phonetic aliases for DeeDee)
    name_clean = re.sub(r"\s+", " ", (assistant_name or "DeeDee").strip())
    aliases: list[str] = []
    if name_clean:
        aliases.append(name_clean)
    if name_clean.lower() in ("deedee", "dee dee", "didi", "dd"):
        aliases.extend(_DEEDEE_ALIASES)

    # Deduplicate longest-first so "dee dee" matches before "dd"
    unique_aliases = sorted({a.lower() for a in aliases if a}, key=len, reverse=True)
    if unique_aliases:
        alias_pattern = "|".join(re.escape(a) for a in unique_aliases)
        wake_re = re.compile(rf"^(?:{alias_pattern})\b[\s,.:;!?-]*", re.IGNORECASE)
        m = wake_re.match(working)
        if m:
            addressed = True
            working = working[m.end():].strip()

    # Strip trailing polite fillers after the wake name (up to 3 chained fillers like "pre, can you please")
    for _ in range(3):
        next_w = _POLITE_FILLER_RE.sub("", working).strip()
        if next_w == working:
            break
        working = next_w

    return working, addressed


# --- Safety-Ordered KABOOM Core Regex Rules (English + Taglish) ---

# 1. Cancel ALWAYS checked first so "wag mag rest well" / "cancel shutdown" / "cancel restart" never triggers power action
_CANCEL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(cancel|abort|nevermind|never mind)\b"),
    re.compile(r"\b(stop|halt)\b(?:\s+(?:shutdown|shut down|rest well|restwell|restart|reboot|it|na|muna))?"),
    re.compile(r"\b(huwag|wag)\b(?:\s+(?:na|muna|ituloy|mag|i))?"),
    re.compile(r"\b(tigil|itigil|tama na|bawi|bawiin)\b"),
)

# 2. Dry-Run Rest Well checked BEFORE Rest Well
_DRY_RUN_REST_WELL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(preview|dry\s*run|simulate|test|silip|silipin)\b.*\b(rest\s*well|rest\s*will|shutdown|shut\s*down|temp|close)\b"),
    re.compile(r"\b(rest\s*well|rest\s*will|shutdown|shut\s*down)\b.*\b(preview|dry\s*run|simulate|test)\b"),
    re.compile(r"\b(check\s+open\s+apps|anong\s+nakabukas|ano\s+nakabukas|open\s+apps)\b"),
)

# 2b. Dry-Run Restart checked BEFORE Restart
_DRY_RUN_RESTART_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(preview|dry\s*run|simulate|test|silip|silipin)\b.*\b(restart|reboot)\b"),
    re.compile(r"\b(restart|reboot)\b.*\b(preview|dry\s*run|simulate|test)\b"),
)

# 3. Dry-Run Wake Up checked BEFORE Wake Up
_DRY_RUN_WAKE_UP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(preview|dry\s*run|simulate|test|silip|silipin)\b.*\b(wake\s*up|restore|snapshot|workspace)\b"),
    re.compile(r"\b(wake\s*up|restore|snapshot)\b.*\b(preview|dry\s*run|simulate|test)\b"),
    re.compile(r"\b(check\s+snapshot|anong\s+naka\s*save|ano\s+naka\s*save)\b"),
)

# 4. Generic Dry Run menu
_DRY_RUN_MENU_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:dry\s*run|preview|simulate)(?:\s+menu|\s+na|\s+muna)?$"),
)

# 5. Short strict confirmation phrases (only honored when a 30s Rest Well nonce is pending)
_CONFIRM_EXACT_PHRASES: frozenset[str] = frozenset(
    {
        "confirm",
        "confirmed",
        "confirm rest well",
        "confirm restart",
        "confirm reboot",
        "confirm shutdown",
        "confirm shut down",
        "yes",
        "yes confirm",
        "yes please",
        "yes rest well",
        "yes restart",
        "yes reboot",
        "yes shutdown",
        "yeah",
        "yep",
        "yup",
        "oo",
        "oo na",
        "oo sige",
        "sige",
        "sige na",
        "go",
        "go na",
        "go ahead",
        "g",
        "g na",
        "ituloy",
        "ituloy mo",
        "ituloy na",
        "tuloy",
        "tuloy na",
        "proceed",
        "do it",
        "ok",
        "okay",
        "ok sige",
        "okay sige",
    }
)

# 6. Rest Well (shutdown — always flagged requires_confirmation=True)
_REST_WELL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(rest\s*well|rest\s*will|restwell)\b"),
    re.compile(r"\b(shut\s*down|shutdown|power\s*off|turn\s*off)\b(?:\s+(?:the\s+|my\s+)?(?:pc|laptop|computer|windows))?"),
    re.compile(r"\b(patayin|i-?shut\s*down|patay\s+na)\b(?:\s+(?:na|mo|yung|ang|pc|laptop))?"),
    re.compile(r"\b(matulog\s+na|tulog\s+na|good\s*night|sleep\s+well)\b"),
)

# 6b. Restart (cleanup + reboot + automatic Wake Up recovery — ALWAYS requires confirmation!
#     Strict patterns prevent accidental PC reboot on phrases like "restart spotify" or "restart the song".)
_RESTART_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^(?:kaboom\s+)?(?:restart|reboot|irestart|i[\s-]*restart|mag[\s-]*restart)"
        r"(?:\s+(?:mo|na|muna|now|please|pls|natin))?$"
    ),
    re.compile(
        r"\b(?:restart|reboot|irestart|i[\s-]*restart|mag[\s-]*restart)\b\s+"
        r"(?:(?:mo|na|natin)\s+)?(?:the\s+|my\s+|this\s+|ang\s+|yung\s+|ung\s+)?"
        r"(?:pc|laptop|computer|windows|system|machine|unit|device)\b"
    ),
    re.compile(r"\bkaboom\s+(?:restart|reboot)\b"),
)

# 7. Wake Up (workspace restoration)
_WAKE_UP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(wake\s*up|wakeup)\b"),
    re.compile(r"\b(restore|reopen|re-?open|open|resume)\b.*\b(workspace|apps|work|tabs|session|snapshot)\b"),
    re.compile(r"\b(buksan|ibukas|bukas)\b.*\b(apps|workspace|tabs|work|lahat|browser)\b"),
    re.compile(r"\b(gising\s+na|back\s+to\s+work|start\s+work)\b"),
)

# 8. Status
_STATUS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(status|uptime)\b"),
    re.compile(r"\b(kamusta|kumusta)\b"),
    re.compile(r"\b(online\s+ka\s+ba|online\s+ba|buhay\s+ka\s+ba|is\s+(?:my\s+)?(?:pc|laptop)\s+online)\b"),
)

# 9. Menu / Help
_MENU_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(menu|buttons|help|commands|what\s+can\s+you\s+do)\b"),
)


# --- Visual Monitoring Modifiers & Intents (English + Taglish) ---

_VISUAL_MONITOR_OFF_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(stop|end|off|turn\s+off|disable|close|hide|tama\s+na)\b.*\b(live\s*(?:screen|view|monitor)?|watching|screen|visual\s*monitor)\b"),
    re.compile(r"\b(don'?t|do\s+not|dont|no|without|wag|huwag)\b.*\b(show|live|screen|pakita|ipakita|tingin|view)\b"),
)

_VISUAL_WHILE_DOING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(show|watch|monitor)\b.*\b(while\s+(?:doing|running|operating|working)|live)\b"),
    re.compile(r"\b(with\s+(?:live\s+)?screen|with\s+live\s+view|live\s+while\s+doing)\b"),
    re.compile(r"\b(pakita|ipakita|patingin|makita|tingnan)\b.*\b(habang\s+(?:ginagawa|tumatakbo|nag)|live)\b"),
    re.compile(r"\b(turn\s+on|enable)\b.*\b(live\s*(?:screen|view)|visual\s*monitor|screen\s*monitor)\b"),
    re.compile(r"\b(gusto\s+ko\s+makita)\b"),
)

_LIVE_SCREEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(live\s+screen|live\s+view|live\s+monitor|watch\s+(?:my\s+)?screen|panoorin\s+(?:ang\s+|yung\s+)?screen|start\s+live)\b"),
)

_SCREENSHOT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:snap\s*screen|capture\s+screen)\b"),
    re.compile(r"^(?:screen\s*shot)$"),
    re.compile(r"\b(show|check|see|view)\b.*\b(screen|desktop|monitor)\b"),
    re.compile(r"\b(patingin|silip|silipin|pakita|ipakita|tingin)\b.*\b(screen|desktop|monitor)\b"),
    re.compile(r"\b(what'?s\s+on\s+(?:my\s+)?screen|ano(?:ng)?\s+nasa\s+screen|patingin\s+nga)\b"),
)


def _detect_visual_modifier(norm: str) -> Optional[bool]:
    """Detect inline visual-monitoring requests such as 'show while doing it' or 'hide screen'."""
    for pat in _VISUAL_MONITOR_OFF_PATTERNS:
        if pat.search(norm):
            return False
    for pat in _VISUAL_WHILE_DOING_PATTERNS:
        if pat.search(norm):
            return True
    return None


class RuleBasedIntentParser:
    """Fast, zero-dependency English + Taglish intent parser for KABOOM Core."""

    def __init__(self, assistant_name: str = "DeeDee") -> None:
        self.assistant_name = assistant_name or "DeeDee"

    def build_whisper_prompt_hint(self, extra_folder_names: Optional[list[str]] = None) -> str:
        """Compact, non-repetitive Whisper hint (avoids repeating verbs so silence never parrots commands)."""
        base = (
            f"{self.assistant_name}, Antigravity, Chrome, VS Code, UiPath, Workbench, Notepad, Word, "
            "Settings, YouTube, Spotify, LANY, NIKI, new tab, switch tab, next tab, previous tab, "
            "switch window, incognito, open folder, chat panel, type this prompt, please type, please search, "
            "press enter, submit, accept, accept all, reject, reject all, maximize, minimize, close, play, pause, "
            "liked songs, adjust brightness, adjust volume, fifty, forty, mute, unmute, take SS, "
            "Wake Up, Rest Well, Restart"
        )
        if extra_folder_names:
            extras: list[str] = []
            budget = 490 - len(base)
            for name in extra_folder_names:
                clean = (name or "").strip()
                if not clean or clean.lower() in ("app", "apps", "open", "new"):
                    continue
                part = f", {clean}"
                if len(part) <= budget:
                    extras.append(part)
                    budget -= len(part)
            if extras:
                base += "".join(extras)
        return base + "."

    def parse(self, text: str) -> IntentPlan:
        raw = (text or "").strip()
        stripped, addressed = strip_assistant_prefix(raw, assistant_name=self.assistant_name)
        norm = _normalize_whitespace_and_punct(stripped)

        if not norm:
            # User just said "Hey DeeDee!" with no command -> show menu cleanly
            if addressed:
                return IntentPlan(
                    raw_text=raw,
                    normalized_text="",
                    steps=(ActionStep(action="menu"),),
                    matched_rule="wake_name_only",
                    addressed_assistant=True,
                )
            return IntentPlan(raw_text=raw, normalized_text="", addressed_assistant=addressed)

        visual_mod = _detect_visual_modifier(norm)
        norm_no_visual = norm
        if visual_mod is not None:
            for vpat in (*_VISUAL_MONITOR_OFF_PATTERNS, *_VISUAL_WHILE_DOING_PATTERNS):
                norm_no_visual = vpat.sub(" ", norm_no_visual)
            # Clean up trailing connectors/pronouns left behind by inline visual clauses ("... and show while doing it")
            norm_no_visual = re.sub(r"\b(?:and|at|tapos|then)\s+(?:it|this|that)\b", " ", norm_no_visual)
            norm_no_visual = re.sub(r"\b(?:and|at|tapos|then)\s*$", "", norm_no_visual)
            norm_no_visual = re.sub(r"\s+", " ", norm_no_visual).strip()

        # 0. Explicit "stop/hide live screen" checked before generic cancel so
        #    "wag na ipakita screen" disables visual monitor cleanly.
        if visual_mod is False:
            # Only return standalone visual_monitor_off if no primary action like rest_well/restart/wake_up is also requested
            has_primary = any(
                pat.search(norm_no_visual)
                for pat in (
                    *_REST_WELL_PATTERNS,
                    *_RESTART_PATTERNS,
                    *_WAKE_UP_PATTERNS,
                    *_DRY_RUN_REST_WELL_PATTERNS,
                    *_DRY_RUN_RESTART_PATTERNS,
                    *_DRY_RUN_WAKE_UP_PATTERNS,
                )
            )
            if not has_primary:
                return IntentPlan(
                    raw_text=raw,
                    normalized_text=norm,
                    steps=(ActionStep(action="visual_monitor_off"),),
                    matched_rule="visual_monitor_off",
                    addressed_assistant=addressed,
                    visual_monitor=False,
                )

        # 1. Cancel (highest safety precedence over rest_well/shutdown).
        #    When an inline visual-off phrase ("wag ipakita screen") is paired with another
        #    command ("wake up, wag ipakita screen"), strip the visual-off clause first so
        #    bare "wag" doesn't hijack the primary command as a cancel.
        cancel_text = norm
        if visual_mod is False:
            for vpat in _VISUAL_MONITOR_OFF_PATTERNS:
                cancel_text = vpat.sub(" ", cancel_text)
            cancel_text = re.sub(r"\s+", " ", cancel_text).strip()
        for pat in _CANCEL_PATTERNS:
            if pat.search(cancel_text):
                return IntentPlan(
                    raw_text=raw,
                    normalized_text=norm,
                    steps=(ActionStep(action="cancel"),),
                    matched_rule="cancel",
                    addressed_assistant=addressed,
                )

        # 2. Dry Run Rest Well
        for pat in _DRY_RUN_REST_WELL_PATTERNS:
            if pat.search(norm):
                return IntentPlan(
                    raw_text=raw,
                    normalized_text=norm,
                    steps=(ActionStep(action="dry_run_rest_well"),),
                    matched_rule="dry_run_rest_well",
                    addressed_assistant=addressed,
                    visual_monitor=visual_mod,
                )

        # 2b. Dry Run Restart
        for pat in _DRY_RUN_RESTART_PATTERNS:
            if pat.search(norm):
                return IntentPlan(
                    raw_text=raw,
                    normalized_text=norm,
                    steps=(ActionStep(action="dry_run_restart"),),
                    matched_rule="dry_run_restart",
                    addressed_assistant=addressed,
                    visual_monitor=visual_mod,
                )

        # 3. Dry Run Wake Up
        for pat in _DRY_RUN_WAKE_UP_PATTERNS:
            if pat.search(norm):
                return IntentPlan(
                    raw_text=raw,
                    normalized_text=norm,
                    steps=(ActionStep(action="dry_run_wake_up"),),
                    matched_rule="dry_run_wake_up",
                    addressed_assistant=addressed,
                    visual_monitor=visual_mod,
                )

        # 4. Generic Dry Run menu
        for pat in _DRY_RUN_MENU_PATTERNS:
            if pat.match(norm):
                return IntentPlan(
                    raw_text=raw,
                    normalized_text=norm,
                    steps=(ActionStep(action="dry_run_menu"),),
                    matched_rule="dry_run_menu",
                    addressed_assistant=addressed,
                )

        # 5. Short confirmation phrase
        if norm in _CONFIRM_EXACT_PHRASES:
            return IntentPlan(
                raw_text=raw,
                normalized_text=norm,
                steps=(ActionStep(action="confirm"),),
                matched_rule="confirm",
                addressed_assistant=addressed,
            )

        # 6. Rest Well (requires confirmation!)
        for pat in _REST_WELL_PATTERNS:
            if pat.search(norm):
                return IntentPlan(
                    raw_text=raw,
                    normalized_text=norm,
                    steps=(ActionStep(action="rest_well", requires_confirmation=True),),
                    matched_rule="rest_well",
                    addressed_assistant=addressed,
                    visual_monitor=visual_mod,
                )

        # 6b. Restart (requires confirmation!)
        for pat in _RESTART_PATTERNS:
            if pat.search(norm_no_visual):
                return IntentPlan(
                    raw_text=raw,
                    normalized_text=norm,
                    steps=(ActionStep(action="restart", requires_confirmation=True),),
                    matched_rule="restart",
                    addressed_assistant=addressed,
                    visual_monitor=visual_mod,
                )

        # 7. Wake Up
        for pat in _WAKE_UP_PATTERNS:
            if pat.search(norm):
                return IntentPlan(
                    raw_text=raw,
                    normalized_text=norm,
                    steps=(ActionStep(action="wake_up"),),
                    matched_rule="wake_up",
                    addressed_assistant=addressed,
                    visual_monitor=visual_mod,
                )

        # 8. Standalone visual monitoring intents ("show while doing it", "live screen", "screenshot")
        if visual_mod is True:
            return IntentPlan(
                raw_text=raw,
                normalized_text=norm,
                steps=(ActionStep(action="visual_monitor_on"),),
                matched_rule="visual_monitor_on",
                addressed_assistant=addressed,
                visual_monitor=True,
            )

        for pat in _LIVE_SCREEN_PATTERNS:
            if pat.search(norm):
                return IntentPlan(
                    raw_text=raw,
                    normalized_text=norm,
                    steps=(ActionStep(action="live_screen"),),
                    matched_rule="live_screen",
                    addressed_assistant=addressed,
                    visual_monitor=True,
                )

        for pat in _SCREENSHOT_PATTERNS:
            if pat.search(norm):
                return IntentPlan(
                    raw_text=raw,
                    normalized_text=norm,
                    steps=(ActionStep(action="screenshot"),),
                    matched_rule="screenshot",
                    addressed_assistant=addressed,
                )

        # 9. Status
        for pat in _STATUS_PATTERNS:
            if pat.search(norm):
                return IntentPlan(
                    raw_text=raw,
                    normalized_text=norm,
                    steps=(ActionStep(action="status"),),
                    matched_rule="status",
                    addressed_assistant=addressed,
                )

        # 10. Menu / Help
        for pat in _MENU_PATTERNS:
            if pat.search(norm):
                return IntentPlan(
                    raw_text=raw,
                    normalized_text=norm,
                    steps=(ActionStep(action="menu"),),
                    matched_rule="menu",
                    addressed_assistant=addressed,
                )

        return IntentPlan(
            raw_text=raw,
            normalized_text=norm,
            steps=(),
            matched_rule="",
            addressed_assistant=addressed,
            visual_monitor=visual_mod,
        )
