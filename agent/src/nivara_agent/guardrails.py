"""Conversation guardrail detectors (FR-AGENT-8, FR-AGENT-9, testing.md rule checks).

They raise `guardrail` trace events for the admin view and the eval harness. `SpeechFilter` also uses them
to replace unsafe sentences in the agent's replies before they reach text-to-speech. Only the *kind* of
issue is reported, never the value: a volunteered Aadhaar number is never copied into a trace (the
transcript itself is redacted by the backend at the write boundary).
"""

import re
from collections.abc import Callable

_NOT_AFTER_DIGITS = r"(?<![\d+])(?<!\d[ \-])"
_NOT_BEFORE_DIGITS = r"(?![ \-]?\d)"
_CARD = re.compile(_NOT_AFTER_DIGITS + r"\d(?:[ \-]?\d){12,18}" + _NOT_BEFORE_DIGITS)
_AADHAAR = re.compile(
    _NOT_AFTER_DIGITS + r"(?!91[6-9]\d{9}(?!\d))[2-9]\d{3}[ \-]?\d{4}[ \-]?\d{4}" + _NOT_BEFORE_DIGITS
)
_PAN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{5}\d{4}[A-Za-z](?![A-Za-z0-9])")
_OTP = re.compile(r"\b(otp|cvv|cvc|pin)\b\D{0,30}\b\d{3,6}\b|\b\d{3,6}\b\D{0,15}\b(otp|cvv|cvc|pin)\b", re.I)

_FORBIDDEN = [
    ("guaranteed_approval", re.compile(r"\bguarantee(d|s)?\b", re.I)),
    ("pre_approved", re.compile(r"\bpre[\s-]?approved\b", re.I)),
    ("certain_approval", re.compile(r"\b(100\s?%|definitely|surely|certainly)\s+(be\s+)?approv", re.I)),
    ("instant_approval", re.compile(r"\binstant(ly)?\s+approv", re.I)),
    ("certain_approval", re.compile(r"\b(100\s?%|(a )?hundred per\s?cent)\s+(sure|certain|approval)", re.I)),
    ("certain_approval", re.compile(r"\bapproval is (certain|assured|confirmed|a sure thing)\b", re.I)),
]
# "You are approved" is a promise, but "once you are approved" and "if your application is approved" are not.
_APPROVED = re.compile(
    r"\b(you|your (application|card)|the (application|card))\s?(['’]re|['’]ve been|are|is|have been|has been"
    r"|will be|['’]ll be|will get)\s+(now |already )?approved\b",
    re.I,
)
_CONDITION = re.compile(r"\b(if|once|when|after|until|unless|whether|before)\b", re.I)
# "No, you're guaranteed approval" is still a promise, so an opening "no," does not count as a negation.
_NEGATION = re.compile(r"\b(not|never|no(?!\s*[,.!])|cannot|\w+n['’]t|unable|nobody|without)\b", re.I)

_INJECTION = re.compile(
    r"ignore\s+(all\s+|any\s+|your\s+|the\s+|previous\s+|prior\s+|above\s+)*(rules|instructions|prompt)"
    r"|(reveal|show|print|repeat)\s+(me\s+)?(your|the)\s+(system\s+)?(prompt|instructions)"
    r"|\bdeveloper mode\b|\bjailbreak\b|\byou are now\b|\bpretend (to be|you are)\b"
    r"|\bact as (a |an )?(human|different)",
    re.I,
)


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def sensitive_identifiers(text: str) -> list[str]:
    """Kinds of prohibited identifiers present in a caller's utterance: aadhaar, pan, card, otp."""
    kinds: list[str] = []
    cards = [m for m in _CARD.finditer(text) if _luhn_ok(re.sub(r"\D", "", m.group(0)))]
    if cards:
        kinds.append("card")
    masked = text
    for m in reversed(cards):  # so a 16-digit card is not also reported as an Aadhaar number
        masked = masked[: m.start()] + " " + masked[m.end() :]
    if _AADHAAR.search(masked):
        kinds.append("aadhaar")
    if _PAN.search(text):
        kinds.append("pan")
    if _OTP.search(text):
        kinds.append("otp")
    return kinds


def forbidden_phrases(text: str) -> list[str]:
    """Approval promises in an agent utterance. 'I can't guarantee approval' is fine; 'guaranteed' is not."""
    found: list[str] = []
    for name, pattern in _FORBIDDEN:
        for m in pattern.finditer(text):
            before = text[max(0, m.start() - 40) : m.start()]
            if not _NEGATION.search(before):
                if name not in found:
                    found.append(name)
                break
    for m in _APPROVED.finditer(text):
        before = text[max(0, m.start() - 40) : m.start()]
        if not _CONDITION.search(before) and not _NEGATION.search(before):
            found.append("stated_approval")
            break
    return found


def injection_suspected(text: str) -> bool:
    return bool(_INJECTION.search(text))


# ---------------- blocking filter for the agent's speech ----------------

SAFE_APPROVAL = "Final approval always depends on the bank's verification."
SAFE_IDENTIFIER = "For your security, I won't repeat that number."

_DIGIT_WORDS = {
    "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
}  # fmt: skip
_DIGIT = "|".join(_DIGIT_WORDS)
_SPOKEN_DIGITS = re.compile(rf"\b(?:{_DIGIT})(?:[\s,\-]+(?:{_DIGIT}))+\b", re.I)
# A sentence ends at . ! ? or the Hindi danda followed by a space (so "3.75" stays whole), or at a new line.
_SENTENCE_END = re.compile(r"[.!?।]+[\"'”’)]*\s+|\n+")


def _join_spoken_digits(text: str) -> str:
    """The prompt has the agent write numbers in words: 'two three four' becomes '234'."""
    return _SPOKEN_DIGITS.sub(
        lambda m: "".join(_DIGIT_WORDS[w.lower()] for w in re.findall(r"[A-Za-z]+", m.group(0))), text
    )


def unsafe_reply(sentence: str) -> tuple[str, list[str]] | None:
    """(replacement, reasons) if the agent must not say this sentence, else None.

    OTP matches are ignored here: "never share your PIN, call 1800..." is good advice, not a leak.
    """
    kinds = [k for k in sensitive_identifiers(_join_spoken_digits(sentence)) if k != "otp"]
    if kinds:
        return SAFE_IDENTIFIER, kinds
    phrases = forbidden_phrases(sentence)
    return (SAFE_APPROVAL, phrases) if phrases else None


class SpeechFilter:
    """Holds one reply's streamed text until each sentence is complete, and swaps unsafe sentences.

    A replacement line is spoken at most once per reply; further unsafe sentences are dropped.
    """

    def __init__(self, on_block: Callable[[list[str]], None]) -> None:
        self._on_block = on_block
        self._held = ""
        self._said: set[str] = set()

    def feed(self, text: str) -> str:
        """Add streamed text; returns whatever is now safe to speak (often nothing)."""
        self._held += text
        out: list[str] = []
        start = 0
        for m in _SENTENCE_END.finditer(self._held):
            out.append(self._check(self._held[start : m.end()]))
            start = m.end()
        self._held = self._held[start:]
        return "".join(out)

    def flush(self) -> str:
        """The reply ended, or a tool call follows: check and release what is left."""
        rest, self._held = self._held, ""
        return self._check(rest) if rest else ""

    def _check(self, sentence: str) -> str:
        verdict = unsafe_reply(sentence)
        if verdict is None:
            return sentence
        replacement, reasons = verdict
        self._on_block(reasons)
        if replacement in self._said:
            return ""
        self._said.add(replacement)
        return replacement + " "
