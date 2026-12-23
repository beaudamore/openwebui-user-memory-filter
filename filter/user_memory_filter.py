"""
title: User Memory
author: beaudamore
date: 2026-12-21
version: 8.11
license: MIT
description: Per-user fact memory on PostgreSQL + pgvector. Inlet embeds the recent chat and gives the model the nearest facts, each with its sentiment, confidence and first/last stated dates, as a hidden tool result right after the latest user message (no relevance model); outlet saves that hidden tool result with the reply, so every later turn replays it unchanged and nothing shows in the chat bubble; a fact already recalled earlier in the chat is not sent again until it changes; then extracts fact changes in the background with the memory-manager model and de-duplicates by vector similarity. Embeddings come from Open WebUI's own configured embedding model. ADMIN: after changing the embedding model, restart Open WebUI; the filter checks the model once per start and then re-embeds every fact (reindex on change). PII: none, built-in regexes, or a local PII-Tracer server (valve pii_engine).
required_open_webui_version: >= 0.13.3
requirements: psycopg[binary], aiohttp
"""

from __future__ import annotations

import json
import logging
import math
import asyncio
import re
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional
from urllib.parse import quote_plus, urlparse

from pydantic import BaseModel, Field
from fastapi import Request

import aiohttp
import psycopg

# Open WebUI imports
from open_webui.models.config import Config
from open_webui.models.models import Models
from open_webui.models.users import Users
from open_webui.utils.chat import generate_chat_completion
from open_webui.utils.misc import convert_output_to_messages
from open_webui.utils.payload import apply_model_controls, apply_model_params_to_body_openai


logger = logging.getLogger("openwebui.filters.user_memory")
logger.setLevel(logging.INFO)

# The recalled facts reach the model as the result of a tool call with this name. It is not a tool the
# model can call; Open WebUI shows the same kind of entry for its own list_available_skills.
RECALL_TOOL_NAME = "recall_user_memories"
# Recalled facts waiting for their reply to finish (inlet -> outlet). Replies that never reach the
# outlet (errors, cancelled requests) leave an entry behind; the oldest are dropped past this count.
PENDING_RECALL_MAX = 256
# The extraction model call is given this long; after it the turn's memory update is skipped and
# the per-user lock is released.
EXTRACTION_TIMEOUT_SECONDS = 300
# The inlet waits this long for the previous turn's extraction to finish, then recalls without
# that turn's new facts instead of holding the user's message back.
INLET_WAIT_FOR_EXTRACTION_SECONDS = 30
# A failure is shown to the user as an error notification; the reason is cut to this many characters.
ERROR_NOTICE_MAX_CHARS = 240
# Storing one update (embedding its facts, then the database write) is given this long. An attempt
# that runs out of time has written nothing and is tried again with the next, longer limit; after
# the last one the update fails.
APPLY_TIMEOUTS_SECONDS = (60, 180, 360)
RECALL_FAILED_NOTICE = "Memory: your memories were NOT loaded for this message"
SAVE_FAILED_NOTICE = "Memory: nothing was saved from this message"
DEPENDENTS_FAILED_NOTICE = "Memory: saved, but the facts that depend on the change were NOT checked"
# The dependent-facts check looks at this many stored facts nearest to each fact that changed.
DEPENDENTS_NEAREST_PER_CHANGE = 8
# System prompt of the dependent-facts check (valve dependent_facts_check): one narrow question,
# asked only after an update changed something.
DEPENDENTS_SYSTEM_PROMPT = """You check a user's stored facts for consistency after a change.

You receive the USER MESSAGE, WHAT CHANGED in the stored facts because of it, and a numbered list of OTHER STORED FACTS.
For each numbered fact decide: can it still be true now, exactly as it is written?

A fact is NO LONGER TRUE when it only makes sense if something the change denies were the case:
- a plan, modification, accessory, purchase or goal for a thing the user turns out not to have, never had, or gave up on
- a detail of a situation (a job, a home, a relationship, a project) that the change says has ended or never existed

A fact STAYS when it can still be true: an opinion, something that happened in the past, the reason for a decision, or a fact that merely shares the topic.
A fact that says the same thing as the change, in other words or under another name, STAYS.
A fact marked [recorded as depending on ...] was stored as depending on the changed fact. If that fact was REMOVED, or CHANGED so that the dependency no longer holds, the marked fact is no longer true unless it plainly still makes sense on its own.
A fact of which only a part is no longer true is listed too: a listed fact is not deleted here, it is handed back to be rewritten or removed.
When you are not sure, the fact stays.

Return ONLY this JSON, no markdown, no explanation:
{"untrue": [numbers of the facts that are no longer true]}
If every fact can still be true, return {"untrue": []}."""


class MemoryUpdateError(Exception):
    """A memory update failed at a step. The text is the reason shown to the user; `notice` is the
    headline it is shown under (by default: nothing was saved)."""

    def __init__(self, reason: str, notice: str = SAVE_FAILED_NOTICE):
        super().__init__(reason)
        self.notice = notice

# A fact is a dict: {type, subject, value, sentiment, confidence, first_mentioned, last_updated,
# first_model, last_model (the chat model it was told to), depends_on (the facts it only makes sense with)},
# one row per fact in table user_facts, plus an `embedding` vector of "subject: value". The types that may be
# stored, their headings and their order are the fact_types valve, which is also sent to the
# extraction model with every call. Facts are unique per user on lower-cased (type, subject), which is how they are
# stored; see _fact_key.


# ============================================================================
# PII Detection & Scrubbing
# ============================================================================

# Compiled regex patterns for PII detection - ordered by specificity
PII_PATTERNS: List[Dict[str, Any]] = [
    # Social Security Numbers (XXX-XX-XXXX, XXXXXXXXX, XXX XX XXXX)
    {
        "name": "ssn",
        "label": "Social Security Number",
        "pattern": re.compile(r"\b(\d{3}[-\s]?\d{2}[-\s]?\d{4})\b"),
        "validator": lambda m: not m.group(1)
        .replace("-", "")
        .replace(" ", "")
        .startswith("000"),
    },
    # Credit Card Numbers (major brands, with or without separators)
    {
        "name": "credit_card",
        "label": "Credit Card Number",
        "pattern": re.compile(r"\b([3-6]\d{3}[-\s]?\d{4}[-\s]?\d{4}[-\s]?\d{3,4})\b"),
    },
    # US Phone Numbers (various formats)
    {
        "name": "phone",
        "label": "Phone Number",
        "pattern": re.compile(
            r"(?<!\d)"  # not preceded by digit
            r"(?:\+?1[-.\s]?)?"  # optional country code
            r"(?:\(?\d{3}\)?[-.\s]?)"  # area code
            r"(?:\d{3}[-.\s]?\d{4})"  # subscriber number
            r"(?!\d)",  # not followed by digit
        ),
    },
    # Email Addresses
    {
        "name": "email",
        "label": "Email Address",
        "pattern": re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),
    },
    # US Street Addresses (number + street name + suffix)
    {
        "name": "street_address",
        "label": "Street Address",
        "pattern": re.compile(
            r"\b\d{1,6}\s+"  # house number
            r"(?:[NSEW]\.?\s+)?"  # optional direction
            r"[A-Z][a-zA-Z\s]{1,30}\s+"  # street name
            r"(?:Street|St|Avenue|Ave|Boulevard|Blvd|Drive|Dr"
            r"|Lane|Ln|Road|Rd|Court|Ct|Circle|Cir|Way|Place|Pl"
            r"|Terrace|Ter|Trail|Trl|Parkway|Pkwy|Highway|Hwy)"
            r"\.?"
            r"(?:\s*(?:#|Apt|Suite|Ste|Unit|Fl|Floor)\s*\w+)?",  # optional unit
            re.IGNORECASE,
        ),
    },
    # Passport Numbers (US format: 1 letter + 8 digits, or 9 digits)
    {
        "name": "passport",
        "label": "Passport Number",
        "pattern": re.compile(
            r"\b(?:passport\s*(?:#|number|num|no)?:?\s*)([A-Z]\d{8}|\d{9})\b",
            re.IGNORECASE,
        ),
    },
    # Driver's License (state-pattern agnostic: mentioned + alphanumeric ID)
    {
        "name": "drivers_license",
        "label": "Driver's License Number",
        "pattern": re.compile(
            r"(?:driver'?s?\s*license\s*(?:#|number|num|no)?:?\s*)([A-Z0-9]{5,15})",
            re.IGNORECASE,
        ),
    },
    # Bank Account / Routing Numbers (when labelled)
    {
        "name": "bank_account",
        "label": "Bank Account Number",
        "pattern": re.compile(
            r"(?:account|routing|acct)\s*(?:#|number|num|no)?:?\s*(\d{6,17})",
            re.IGNORECASE,
        ),
    },
    # Date of Birth (when labelled — we allow general dates in context)
    {
        "name": "dob",
        "label": "Date of Birth",
        "pattern": re.compile(
            r"(?:(?:date\s*of\s*birth|dob|born\s*on|birthday\s*is)\s*:?\s*)"
            r"(\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4})",
            re.IGNORECASE,
        ),
    },
    # IP Addresses (v4)
    {
        "name": "ip_address",
        "label": "IP Address",
        "pattern": re.compile(r"\b(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\b"),
        "validator": lambda m: all(0 <= int(x) <= 255 for x in m.group(1).split(".")),
    },
]


# Fact subjects that should ALWAYS be blocked even if the regex doesn't fire
PII_SUBJECT_BLOCKLIST = {
    "ssn",
    "social security",
    "social security number",
    "credit card",
    "credit card number",
    "card number",
    "bank account",
    "routing number",
    "account number",
    "passport",
    "passport number",
    "drivers license",
    "driver's license",
    "license number",
    "ip address",
}

# PII-Tracer engine (pii_engine = "pii_tracer"): the nine labels the model emits.
PII_TRACER_LABELS = [
    "private_person",
    "private_email",
    "private_phone",
    "private_address",
    "private_url",
    "private_date",
    "account_number",
    "secret",
    "other_pii",
]
# Default labels for the memory path. Left out: names and dates, so identity facts ("name = Beau",
# a birthday) stay storable, as with the regex engine, which never matched names; and other_pii, the
# model's catch-all, which flags ordinary personal facts (it marked "I am actually 187 lbs", and the
# whole message was redacted before extraction).
PII_TRACER_MEMORY_LABELS = [
    l for l in PII_TRACER_LABELS if l not in ("private_person", "private_date", "other_pii")
]




def content_to_text(content: Any) -> str:
    """
    Flatten an Open WebUI message `content` field to plain text.

    When a user attaches an image, `content` is a list of parts
    ({"type": "text", ...}, {"type": "image_url", ...}) instead of a string.
    Only the text parts are kept; image data is dropped so it never reaches
    the PII regexes or the extraction/relevance models. No length cap is
    applied: a raw paste larger than the helper model's context makes that
    helper call fail, and the filter then skips the memory update for the
    turn (keep "Paste Large Text as File" enabled in Open WebUI).
    """
    if content is None:
        text = ""
    elif isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
        text = "\n".join(p for p in parts if p)
    elif isinstance(content, dict) and content.get("type") == "text":
        text = str(content.get("text", ""))
    else:
        text = str(content)
    return text


def _change_links(change: Dict[str, Any]) -> Optional[List[tuple]]:
    """The facts a change says it depends on, as _fact_key tuples, in order and without repeats.
    None when the change has no usable "depends_on" list: the stored links are then kept.
    An empty list clears them. Entries that are not {type, subject} texts are left out."""
    links = change.get("depends_on")
    if not isinstance(links, list):
        return None
    keys: List[tuple] = []
    for link in links:
        if not isinstance(link, dict):
            continue
        type_, subject = link.get("type"), link.get("subject")
        if isinstance(type_, str) and type_.strip() and isinstance(subject, str) and subject.strip():
            key = _fact_key(link)
            if key not in keys:
                keys.append(key)
    return keys


def _fact_key(fact: Dict[str, Any]) -> tuple:
    """Identity of a fact for upsert purposes: normalized type + subject."""
    return (
        str(fact.get("type", "other")).strip().lower(),
        str(fact.get("subject", "")).strip().lower(),
    )


def _type_title(fact_type: str) -> str:
    """The heading for a fact type that has none of its own: "work_rule" -> "Work Rule"."""
    return fact_type.replace("_", " ").title()


def _fact_confidence(fact: Dict[str, Any]) -> float:
    """The confidence the extraction model gave a fact; 0.8 when missing or not a finite number."""
    try:
        confidence = float(fact.get("confidence", 0.8))
    except (TypeError, ValueError):
        return 0.8
    return confidence if math.isfinite(confidence) else 0.8


def _fact_marked_removed(fact: Dict[str, Any]) -> bool:
    """True when the extraction model explicitly asks to drop this fact."""
    if fact.get("remove") is True or fact.get("removed") is True:
        return True
    status = str(fact.get("status", "")).strip().lower()
    return status in ("removed", "remove", "deleted", "superseded", "obsolete")


def detect_pii(text: str, patterns: Optional[List[str]] = None) -> List[Dict[str, str]]:
    """
    Detect PII in text. Returns list of matches with type and matched value.

    Args:
        text: Text to scan
        patterns: Optional list of pattern names to check (None = all)

    Returns:
        List of {"type": "ssn", "label": "Social Security Number", "match": "123-45-6789"}
    """
    if not text:
        return []

    findings = []
    for pii in PII_PATTERNS:
        if patterns is not None and pii["name"] not in patterns:
            continue
        for match in pii["pattern"].finditer(text):
            # Run optional validator (e.g., SSN can't start with 000)
            validator = pii.get("validator")
            if validator and not validator(match):
                continue
            findings.append(
                {
                    "type": pii["name"],
                    "label": pii["label"],
                    "match": match.group(0),
                }
            )
    return findings


def scrub_pii(
    text: str, replacement: str = "[REDACTED]", patterns: Optional[List[str]] = None
) -> str:
    """
    Replace all PII matches in text with a redaction placeholder.

    Args:
        text: Text to scrub
        replacement: What to replace PII with (default: [REDACTED])
        patterns: Optional list of pattern names to scrub (None = all)

    Returns:
        Scrubbed text
    """
    if not text:
        return text

    for pii in PII_PATTERNS:
        if patterns is not None and pii["name"] not in patterns:
            continue

        def _replace(match):
            validator = pii.get("validator")
            if validator and not validator(match):
                return match.group(0)  # keep non-matching
            return replacement

        text = pii["pattern"].sub(_replace, text)

    return text


class Filter:
    class Valves(BaseModel):
        """Configuration for the User Memory filter"""

        # Execution Priority
        priority: int = Field(
            default=10,
            description="Filter execution priority. Lower numbers run first. Safety filters (antivirus, content policy, prompt injection, llamaguard) should run BEFORE memory (e.g., -100 to -10), so set this to positive (10-50) to run after safety checks pass.",
        )

        # PostgreSQL address. Independent of how the database is deployed.
        postgres_url: str = Field(
            default="",
            description="URL of the PostgreSQL server: scheme://host or scheme://host:port (port defaults to 5432). The scheme is http, https or postgresql. Examples: http://langgraph-pgvector, http://10.5.10.100:5432, https://db.example.org:5435. Required. The server needs the pgvector extension (image pgvector/pgvector).",
        )
        postgres_database: str = Field(
            default="langgraph_memory", description="PostgreSQL database name"
        )
        postgres_user: str = Field(
            default="langgraph", description="PostgreSQL username"
        )
        postgres_password: str = Field(
            default="langgraph_password_change_me",
            description="PostgreSQL password (CHANGE IN PRODUCTION!)",
        )

        # LLM Configuration for Extraction
        extraction_model_id: str = Field(
            default="memory-manager",
            description="Open WebUI model id for fact extraction. Create a workspace model with prompt/MERGE_PROMPT_memory-manager.md as its system prompt.",
        )
        extraction_task_name: str = Field(
            default="memory_extraction",
            description="Sent as metadata.task on the extraction call, so a connection header such as X-OpenWebUI-Task: {{TASK}} marks it as a side task like Open WebUI's own title/tags calls. Without it the call inherits the chat's id and a prompt-cache shim (e.g. llama.cpp-ssd-cache-shim) runs it in the chat's slot and discards the chat's cached prompt, forcing a full re-prefill on the next turn (measured 2026-11-04: 25k tokens, 135 s). Empty = send no task marker.",
        )

        # UI Configuration
        show_status: bool = Field(
            default=True, description="Show memory processing status messages"
        )

        # PII Protection
        pii_engine: Literal["none", "regex", "pii_tracer"] = Field(
            default="regex",
            description="What finds PII before a fact is stored. 'none': nothing is checked or scrubbed, facts are stored exactly as extracted. 'regex': the built-in patterns (pii_patterns_enabled). 'pii_tracer': Perplexity's PII-Tracer model on a local server (pii_tracer_url, pii_tracer_labels); it reads context, so it also catches values the patterns cannot describe.",
        )
        pii_scrub_input: bool = Field(
            default=True,
            description="Scrub PII from messages BEFORE sending to extraction model. Prevents PII from even reaching the LLM. Ignored when pii_engine is 'none'.",
        )
        pii_patterns_enabled: List[str] = Field(
            default=[
                "ssn",
                "credit_card",
                "phone",
                "email",
                "street_address",
                "passport",
                "drivers_license",
                "bank_account",
                "dob",
                "ip_address",
            ],
            description="Which PII pattern types to detect (regex engine, and the regex fallback of the pii_tracer engine). Remove items to allow them through. Options: ssn, credit_card, phone, email, street_address, passport, drivers_license, bank_account, dob, ip_address",
        )
        pii_tracer_url: str = Field(
            default="",
            description="PII-Tracer server base URL, e.g. http://pii-tracer:8193 or http://10.5.10.100:8193. Required when pii_engine is 'pii_tracer'; unused otherwise.",
        )
        pii_tracer_timeout: float = Field(
            default=15.0, description="Per-request timeout to the PII-Tracer server, seconds."
        )
        pii_tracer_labels: List[str] = Field(
            default=list(PII_TRACER_MEMORY_LABELS),
            description="PII-Tracer labels treated as PII on the memory path. Default leaves out private_person and private_date, so names and birthdays can still be stored as identity facts, and other_pii, the model's catch-all, which redacts ordinary personal facts such as a body weight. Options: " + ", ".join(PII_TRACER_LABELS),
        )
        pii_tracer_min_score: float = Field(
            default=0.0, ge=0.0, le=1.0,
            description="PII-Tracer gives a finding a score from 0 to 1. A finding below this score is ignored (logged, not acted on), in the pre-scrub and in the check of extracted facts; one without a usable score is always acted on. 0 = act on every finding. The log line of a blocked fact shows the score of each finding, which is how to pick a value.",
        )
        pii_tracer_fallback: Literal["regex", "allow"] = Field(
            default="regex",
            description="When the PII-Tracer server is down, unset or times out: 'regex' = use the built-in patterns for this update, 'allow' = treat the text as clean.",
        )

        # Retrieval (vector search; no relevance model)
        query_window_messages: int = Field(
            default=6,
            description="How many of the most recent chat messages (user and assistant turns) are embedded as the search text for memory retrieval. 1 = only the latest user message. Larger windows keep the topic across turns; smaller ones react faster to a topic change.",
        )
        relevance_threshold: float = Field(
            default=0.45,
            description="Minimum cosine similarity (0 to 1) between the search text and a stored fact ('subject: value') for the fact to be a candidate. 0 disables the cutoff so the reranker/max_memories alone decide. The scale depends on the embedding model: measured with bge-m3 on short facts, unrelated facts score 0.40-0.50 and on-topic ones 0.50-0.65, so cosine alone separates weakly and a reranker (Open WebUI Documents > Reranking) does the real ordering. Lower it if memories are missed, raise it if unrelated facts show up. Facts in always_inject_types ignore it.",
        )
        max_memories: int = Field(
            default=20,
            description="Maximum number of facts injected per turn, not counting always_inject_types: the top N after the similarity cutoff, ordered by Open WebUI's reranker when one is configured (Admin Panel > Documents > Reranking), by vector similarity otherwise. Also the number of nearest existing facts the extraction model sees as context. 0 = no cap.",
        )
        always_inject_types: List[str] = Field(
            default=["identity"],
            description="Fact types that are ALWAYS injected regardless of similarity. Identity facts (name, job, location) are usually always useful.",
        )
        dependent_facts_check: bool = Field(
            default=True,
            description="After an update that changed, added or removed a fact, ask a model one narrow question: which of the stored facts nearest to the changed fact can no longer be true as written? Those are handed back to the extraction model, which removes each one or rewrites it to the part that is still true (example: 'I never owned the truck' also removes the goal of fitting a towing package to it). One extra model call on turns where a fact changed, a second one when a fact is handed back, none on other turns. A fact in always_inject_types is handed back only when it is recorded as depending on the changed fact.",
        )
        dependent_facts_model_id: str = Field(
            default="",
            description="Model for the dependent-facts check. Empty = extraction_model_id. The model's parameters and model controls apply; its own system prompt is not sent on this call, the check's prompt takes its place. The call carries the user's (PII-scrubbed) message and stored facts, so use a model on a server you trust with them.",
        )
        confidence_floor: float = Field(
            default=0.0,
            ge=0.0,
            le=1.0,
            description="A fact the extraction model rates below this confidence is not stored. The reference prompt uses 1.0 for an explicit statement, 0.8 for a clear implication and 0.6 for an inference, so 0.7 drops inferences. 0 = store everything. Facts already stored are not affected.",
        )
        fact_types: List[str] = Field(
            default=[
                "identity: About You",
                "status: Current Status",
                "ownership: You Own",
                "relationship: Relationships",
                "preference: Preferences",
                "skill: Skills/Interests",
                "goal: Goals",
                "event: Events/Dates",
            ],
            description="The fact types, one entry each, written `type` or `type: Heading`. This is the only list of types in the filter. A fact of any other type is not stored (checked in code). Recalled facts are grouped under the heading, in this order; without a heading the type's own name is used. A heading cannot contain a comma (the valve form splits entries on commas). Empty list = any type is stored. The extraction model is sent these names with every call (ALLOWED TYPES). Requests to forget a fact are never blocked by this list.",
        )
        dedupe_threshold: float = Field(
            default=0.9,
            description="Cosine similarity (0 to 1) above which a newly extracted fact is treated as the same fact as an existing one of the same type with a different subject wording (e.g. 'job' vs 'occupation'): the existing row is updated instead of a second row being added. 1 disables the merge. Keep it high; 0.85-0.95 is the useful range.",
        )

        # Debug
        debug_mode: bool = Field(
            default=False, description="Enable detailed debug logging"
        )

    class UserValves(BaseModel):
        """Per-user configuration"""

        enabled: bool = Field(
            default=True, description="Enable memory for this user"
        )
        show_status: bool = Field(
            default=True, description="Show status messages for this user"
        )

    def __init__(self):
        self.name = "User Memory"
        self.valves = self.Valves()
        self._conninfo: Optional[str] = None
        self._init_lock = asyncio.Lock()
        # One lock per user: the outlet's background extraction and the next
        # inlet's facts read for the same user never overlap.
        self._user_locks: Dict[str, asyncio.Lock] = {}
        # Keep references to background extraction tasks so they are not
        # garbage-collected before they finish.
        self._bg_tasks: set = set()
        # (chat id, assistant message id) -> the hidden tool result the inlet sent for that reply;
        # the outlet saves it with the reply and removes it here.
        self._pending_recall: "OrderedDict[tuple, List[Dict[str, Any]]]" = OrderedDict()
        # Set at the start of each memory update; the PII-Tracer failure is logged once per update.
        self._pii_down_logged = False

    def _log(self, message: str, level: str = "info"):
        """Centralized logging"""
        if level == "debug" and not self.valves.debug_mode:
            return
        # Print to stdout for Docker logs visibility
        print(f"[User Memory] [{level.upper()}] {message}", flush=True)
        getattr(logger, level, logger.info)(f"[User Memory] {message}")

    async def _notify_error(
        self,
        emitter: Optional[Callable[[Any], Awaitable[None]]],
        user: Optional[Dict[str, Any]],
        notice: str,
        reason: str,
    ):
        """Show a failure to the user as an error notification. Not tied to show_status: a failure is never silent.
        The reason can name hosts, ports and model ids, so only an admin sees it; it is in the server log for everyone else."""
        if not emitter:
            return
        if (user or {}).get("role") == "admin":
            text = f"{notice}: {reason}"
        else:
            text = f"{notice}. Ask your administrator to check the Open WebUI log."
        if len(text) > ERROR_NOTICE_MAX_CHARS:
            text = text[: ERROR_NOTICE_MAX_CHARS - 1] + "…"
        try:
            await emitter({"type": "notification", "data": {"type": "error", "content": text}})
        except Exception as e:
            self._log(f"Could not show the error notification: {type(e).__name__}: {e}", "error")

    def _model_failure(self, what: str, model_id: Optional[str] = None) -> MemoryUpdateError:
        """The error for a failed model step; names the model (the extraction model unless another id
        is given) so the user knows which preset to check."""
        if model_id is None:
            return MemoryUpdateError(f"the extraction model '{self.valves.extraction_model_id}' {what}")
        return MemoryUpdateError(f"the model '{model_id}' {what}")

    def _user_valves(self, __user__: Dict[str, Any]) -> "Filter.UserValves":
        """The calling user's own valves; Open WebUI puts them in __user__["valves"]."""
        valves = __user__.get("valves")
        return valves if isinstance(valves, self.UserValves) else self.UserValves()

    async def _resolve_user(self, __user__: Optional[Dict[str, Any]]):
        """
        Resolve the __user__ dict into a real UserModel.

        generate_chat_completion() and its downstream cache key builders use
        attribute access (user.id, user.role) — e.g. openai.get_all_models is
        decorated with key_builder=lambda ...: f"openai_all_models_{user.id}".
        Passing the raw __user__ dict raises:
            AttributeError: 'dict' object has no attribute 'id'
        """
        if not __user__:
            return None
        if not isinstance(__user__, dict):
            return __user__

        user_id = __user__.get("id")
        if not user_id:
            return None

        try:
            result = Users.get_user_by_id(user_id)
            # Users.get_user_by_id is async in Open WebUI >= 0.11, sync before that
            if asyncio.iscoroutine(result):
                result = await result
            if result is None:
                self._log(f"UserModel not found for {user_id[:8]}...", "error")
            return result
        except Exception as e:
            self._log(
                f"Failed to resolve UserModel for {user_id[:8]}...: {type(e).__name__}: {e}",
                "error",
            )
            return None

    # ------------------------------------------------------------------
    # Embeddings: Open WebUI's own configured embedding model
    # ------------------------------------------------------------------
    @staticmethod
    def _fact_text(fact: Dict[str, Any]) -> str:
        """The text that is embedded for a fact. Type is not included: it is a
        category word and is already matched in SQL."""
        return f"{str(fact.get('subject', '')).strip()}: {str(fact.get('value', '')).strip()}"

    async def _embedding_model_name(self, request: Any) -> str:
        """engine/model as Open WebUI has it configured, for change detection.
        Open WebUI >= 0.12 keeps it in the config table (keys rag.embedding_engine,
        rag.embedding_model); older versions on request.app.state.config."""
        engine = model = None
        try:
            cfg = await Config.get_many("rag.embedding_engine", "rag.embedding_model")
            engine, model = cfg.get("rag.embedding_engine"), cfg.get("rag.embedding_model")
        except Exception as e:
            self._log(f"Config table not readable ({type(e).__name__}); using app.state.config", "debug")
        if not model:
            cfg = getattr(getattr(getattr(request, "app", None), "state", None), "config", None)
            engine = getattr(cfg, "RAG_EMBEDDING_ENGINE", engine)
            model = getattr(cfg, "RAG_EMBEDDING_MODEL", None)
        return f"{engine or 'local'}/{model or 'unknown'}"

    async def _embed(
        self, texts: List[str], request: Any, user: Any, kind: Literal["query", "content"]
    ) -> List[List[float]]:
        """Embed texts with request.app.state.EMBEDDING_FUNCTION (list in, list of vectors out).
        `kind` picks the prefix Open WebUI has saved for searches ("query") or for stored text
        ("content"): the same setting its own document search and memories read, so there is
        one place to set it (Admin Panel > Settings > Documents)."""
        fn = getattr(getattr(getattr(request, "app", None), "state", None), "EMBEDDING_FUNCTION", None)
        if fn is None:
            raise RuntimeError(
                "Open WebUI has no embedding function configured (Admin Panel > Settings > Documents > Embedding)."
            )
        prefix = await Config.get(f"rag.embedding_{kind}_prefix")
        result = fn(texts, prefix=prefix, user=user)
        if asyncio.iscoroutine(result):
            result = await result
        if not isinstance(result, list) or len(result) != len(texts):
            raise RuntimeError(f"Embedding function returned {type(result).__name__} for {len(texts)} texts")
        return [list(map(float, v)) for v in result]

    @staticmethod
    def _vec(v: List[float]) -> str:
        """pgvector input literal."""
        return "[" + ",".join(repr(x) for x in v) + "]"

    async def _rerank(
        self, query_text: str, facts: List[Dict[str, Any]], request: Any, user: Any
    ) -> Optional[List[float]]:
        """Scores from request.app.state.RERANKING_FUNCTION (Open WebUI's configured
        reranker), one per fact. None when no reranker is configured or when it fails or
        returns no usable scores; the caller then keeps the vector order."""
        fn = getattr(getattr(getattr(request, "app", None), "state", None), "RERANKING_FUNCTION", None)
        if fn is None or len(facts) < 2:
            return None

        class _Doc:  # the reranker reads .page_content
            __slots__ = ("page_content",)

            def __init__(self, text: str):
                self.page_content = text

        docs = [_Doc(self._fact_text(f)) for f in facts]
        try:
            result = await asyncio.to_thread(fn, query_text, docs, user=user)
            if asyncio.iscoroutine(result):
                result = await result
            # Open WebUI's local rerankers return a numpy array; its external one returns a
            # list, or None on any HTTP error.
            if hasattr(result, "tolist"):
                result = result.tolist()
            if not isinstance(result, (list, tuple)) or len(result) != len(facts):
                raise ValueError(f"got {type(result).__name__} for {len(facts)} facts")
            return [float(x) for x in result]
        except Exception as e:
            self._log(f"Reranker failed ({type(e).__name__}: {e}); using vector order", "warning")
            return None

    # ------------------------------------------------------------------
    # Storage: one row per fact in table user_facts (+ embedding), meta in user_facts_meta
    # ------------------------------------------------------------------
    async def _connect(self) -> psycopg.AsyncConnection:
        """One plain connection per query. No pool: psycopg ships with Open WebUI,
        psycopg-pool does not, and frontmatter requirements are not pip-installed
        on a default Open WebUI install."""
        return await psycopg.AsyncConnection.connect(
            self._conninfo, autocommit=True, connect_timeout=15
        )

    async def _init_store(self, request: Any, user: Any):
        """First use: check the connection, create extension/tables, and make sure
        every row's embedding matches Open WebUI's current embedding model."""
        if self._conninfo is not None:
            return
        async with self._init_lock:
            if self._conninfo is not None:
                return
            url = urlparse(self.valves.postgres_url.strip())
            if url.scheme not in ("http", "https", "postgresql", "postgres") or not url.hostname:
                raise ConnectionError(
                    "Valve postgres_url must be scheme://host or scheme://host:port, "
                    "e.g. http://langgraph-pgvector or http://10.5.10.100:5432."
                )
            host, port = url.hostname, url.port or 5432
            conninfo = (
                f"postgresql://{self.valves.postgres_user}:"
                f"{quote_plus(self.valves.postgres_password)}@"
                f"{host}:{port}/"
                f"{self.valves.postgres_database}"
            )
            self._log(f"Connecting to PostgreSQL at {host}:{port}")
            try:
                async with await psycopg.AsyncConnection.connect(
                    conninfo, autocommit=True, connect_timeout=15
                ) as conn:
                    await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS user_facts (
                            user_id         TEXT        NOT NULL,
                            type            TEXT        NOT NULL,
                            subject         TEXT        NOT NULL,
                            value           TEXT        NOT NULL,
                            sentiment       TEXT,
                            confidence      REAL        NOT NULL DEFAULT 0.8,
                            first_mentioned TIMESTAMPTZ NOT NULL DEFAULT now(),
                            last_updated    TIMESTAMPTZ NOT NULL DEFAULT now(),
                            PRIMARY KEY (user_id, type, subject)
                        )
                        """
                    )
                    # Added in v8.9. first_model / last_model: the chat model the user was talking to
                    # when the fact was first stored and when it last changed (NULL for older rows).
                    # depends_on: the facts this fact only makes sense with, [{"type", "subject"}, ...].
                    await conn.execute(
                        """
                        ALTER TABLE user_facts
                            ADD COLUMN IF NOT EXISTS first_model TEXT,
                            ADD COLUMN IF NOT EXISTS last_model  TEXT,
                            ADD COLUMN IF NOT EXISTS depends_on  JSONB NOT NULL DEFAULT '[]'
                        """
                    )
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS user_facts_meta (
                            id              INT         PRIMARY KEY DEFAULT 1 CHECK (id = 1),
                            embedding_model TEXT        NOT NULL,
                            embedding_dim   INT         NOT NULL,
                            updated         TIMESTAMPTZ NOT NULL DEFAULT now()
                        )
                        """
                    )
                    await self._sync_embeddings(conn, request, user)
                self._conninfo = conninfo
                self._log("User memory store ready (table user_facts, pgvector)", "info")
            except Exception as e:
                self._log(f"Failed to open the memory store: {e}", "error")
                raise ConnectionError(
                    f"Cannot open the memory store at {host}:{port}: {e}"
                )

    async def _sync_embeddings(self, conn: psycopg.AsyncConnection, request: Any, user: Any):
        """Rebuild the embedding column and every row's vector when Open WebUI's
        embedding model or its dimension differs from what the table was built with."""
        model = await self._embedding_model_name(request)
        dim = len((await self._embed(["dimension probe"], request, user, "content"))[0])

        cur = await conn.execute("SELECT embedding_model, embedding_dim FROM user_facts_meta WHERE id = 1")
        meta = await cur.fetchone()
        cur = await conn.execute(
            "SELECT atttypmod FROM pg_attribute WHERE attrelid = 'user_facts'::regclass "
            "AND attname = 'embedding' AND NOT attisdropped"
        )
        col = await cur.fetchone()
        col_dim = col[0] if col else None

        if meta and meta[0] == model and meta[1] == dim and col_dim == dim:
            return
        self._log(
            f"Embedding change: stored={meta[0] if meta else None}/{meta[1] if meta else None} "
            f"column={col_dim} current={model}/{dim}. Rebuilding every fact embedding.",
            "warning",
        )
        async with conn.transaction():
            await conn.execute("DROP INDEX IF EXISTS user_facts_embedding_idx")
            await conn.execute("ALTER TABLE user_facts DROP COLUMN IF EXISTS embedding")
            await conn.execute(f"ALTER TABLE user_facts ADD COLUMN embedding vector({dim})")
            cur = await conn.execute("SELECT user_id, type, subject, value FROM user_facts ORDER BY user_id, type, subject")
            rows = await cur.fetchall()
            batch = 64
            for i in range(0, len(rows), batch):
                chunk = rows[i : i + batch]
                vectors = await self._embed(
                    [self._fact_text({"subject": r[2], "value": r[3]}) for r in chunk],
                    request, user, "content",
                )
                for r, v in zip(chunk, vectors):
                    await conn.execute(
                        "UPDATE user_facts SET embedding = %s::vector WHERE user_id = %s AND type = %s AND subject = %s",
                        (self._vec(v), r[0], r[1], r[2]),
                    )
            if dim <= 2000:  # hnsw on `vector` is limited to 2000 dims
                await conn.execute(
                    "CREATE INDEX user_facts_embedding_idx ON user_facts USING hnsw (embedding vector_cosine_ops)"
                )
            await conn.execute(
                """
                INSERT INTO user_facts_meta (id, embedding_model, embedding_dim, updated)
                VALUES (1, %s, %s, now())
                ON CONFLICT (id) DO UPDATE SET embedding_model = EXCLUDED.embedding_model,
                    embedding_dim = EXCLUDED.embedding_dim, updated = now()
                """,
                (model, dim),
            )
        self._log(f"Re-embedded {len(rows)} fact(s) with {model} ({dim} dims)", "info")

    @staticmethod
    def _row_to_fact(row: tuple) -> Dict[str, Any]:
        (type_, subject, value, sentiment, confidence, first_mentioned, last_updated,
         first_model, last_model, depends_on) = row[:10]
        fact = {
            "type": type_,
            "subject": subject,
            "value": value,
            "sentiment": sentiment,
            "confidence": confidence,
            "first_mentioned": first_mentioned.isoformat(),
            "last_updated": last_updated.isoformat(),
            "first_model": first_model,
            "last_model": last_model,
            "depends_on": depends_on or [],
        }
        if len(row) > 10:
            fact["similarity"] = round(float(row[10]), 3)
        return fact

    _FACT_COLS = (
        "type, subject, value, sentiment, confidence, first_mentioned, last_updated, "
        "first_model, last_model, depends_on"
    )

    async def _get_all_facts(self, user_id: str) -> List[Dict[str, Any]]:
        """All stored facts for the user, oldest first (empty list when none)."""
        async with await self._connect() as conn:
            cur = await conn.execute(
                f"SELECT {self._FACT_COLS} FROM user_facts WHERE user_id = %s ORDER BY first_mentioned, type, subject",
                (user_id,),
            )
            rows = await cur.fetchall()
        return [self._row_to_fact(r) for r in rows]

    # Called by the User Memory Management action (action/user_memory_management.py),
    # which has no store code of its own.
    async def list_facts(self, __user__: Dict[str, Any], request: Any) -> List[Dict[str, Any]]:
        """Every stored fact of this user, oldest first."""
        # No per-user lock: a read does not have to wait for a running extraction.
        await self._init_store(request, await self._resolve_user(__user__))
        return await self._get_all_facts(__user__["id"])

    async def remove_facts(self, __user__: Dict[str, Any], facts: List[Dict[str, Any]], request: Any) -> int:
        """Delete these facts of this user, matched on type + subject exactly as stored;
        returns how many rows went."""
        user = await self._resolve_user(__user__)
        keys = [(str(f.get("type")), str(f.get("subject"))) for f in facts]
        async with self._user_lock(__user__["id"]):
            await self._init_store(request, user)
            async with await self._connect() as conn:
                async with conn.transaction():
                    return len(await self._delete_facts(conn, __user__["id"], keys))

    @staticmethod
    def _links_json(keys: List[tuple]) -> str:
        """Fact keys as the JSON stored in user_facts.depends_on."""
        return json.dumps([{"type": t, "subject": s} for t, s in keys])

    async def _unlink_dependents(
        self, conn: psycopg.AsyncConnection, user_id: str, gone: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        """Take the link to the deleted row `gone` out of every fact that has one. Returns those
        facts as {type, subject, value, depends_on_changed}: they were recorded as depending on it."""
        link = self._links_json([(gone["type"], gone["subject"])])
        cur = await conn.execute(
            "UPDATE user_facts SET depends_on = COALESCE((SELECT jsonb_agg(e) FROM "
            "jsonb_array_elements(depends_on) e WHERE e <> (%s::jsonb -> 0)), '[]'::jsonb) "
            "WHERE user_id = %s AND depends_on @> %s::jsonb RETURNING type, subject, value",
            (link, user_id, link),
        )
        return [
            {"type": r[0], "subject": r[1], "value": r[2], "depends_on_changed": f"{gone['type']} / {gone['subject']}"}
            for r in await cur.fetchall()
        ]

    async def _delete_facts(self, conn: psycopg.AsyncConnection, user_id: str, keys: List[tuple]) -> List[Dict[str, Any]]:
        """DELETE one row per (type, subject). Returns the rows that went, as {type, subject,
        value, dependents}; `dependents` are the facts that were linked to the row and have
        just lost that link (see _unlink_dependents), so no fact keeps pointing at a deleted one."""
        removed: List[Dict[str, Any]] = []
        for type_, subject in keys:
            cur = await conn.execute(
                "DELETE FROM user_facts WHERE user_id = %s AND type = %s AND subject = %s "
                "RETURNING type, subject, value",
                (user_id, type_, subject),
            )
            for r in await cur.fetchall():
                row = {"type": r[0], "subject": r[1], "value": r[2]}
                removed.append({**row, "dependents": await self._unlink_dependents(conn, user_id, row)})
        return removed

    async def _search_facts(
        self,
        user_id: str,
        query_text: str,
        request: Any,
        user: Any,
        threshold: float,
        limit: int,
    ) -> List[Dict[str, Any]]:
        """always_inject_types facts, plus the facts nearest to query_text:
        cosine similarity >= threshold, ordered by Open WebUI's reranker when one is
        configured (vector order otherwise), at most `limit` (0 = no cap)."""
        always = list(self.valves.always_inject_types)
        has_reranker = getattr(getattr(getattr(request, "app", None), "state", None), "RERANKING_FUNCTION", None) is not None
        # With a reranker, give it more candidates than the final cap to choose from.
        fetch = limit * 3 if (limit > 0 and has_reranker) else limit
        async with await self._connect() as conn:
            cur = await conn.execute(
                f"SELECT {self._FACT_COLS} FROM user_facts WHERE user_id = %s AND type = ANY(%s) "
                "ORDER BY first_mentioned, type, subject",
                (user_id, always),
            )
            always_facts = [self._row_to_fact(r) for r in await cur.fetchall()]
            if not query_text.strip():
                return always_facts
            qvec = self._vec((await self._embed([query_text], request, user, "query"))[0])
            sql = (
                f"SELECT {self._FACT_COLS}, 1 - (embedding <=> %s::vector) AS similarity "
                "FROM user_facts WHERE user_id = %s AND NOT (type = ANY(%s)) AND embedding IS NOT NULL "
                "ORDER BY embedding <=> %s::vector"
            )
            params: List[Any] = [qvec, user_id, always, qvec]
            if fetch > 0:
                sql += " LIMIT %s"
                params.append(fetch)
            cur = await conn.execute(sql, params)
            near = [self._row_to_fact(r) for r in await cur.fetchall()]
        self._log(
            "Vector search: " + ", ".join(f"{f['type']}/{f['subject']}={f['similarity']}" for f in near),
            "debug",
        )
        kept = [f for f in near if f["similarity"] >= threshold]
        scores = await self._rerank(query_text, kept, request, user) if has_reranker else None
        if scores is not None:
            for f, sc in zip(kept, scores):
                f["rerank"] = round(sc, 3)
            kept.sort(key=lambda f: f["rerank"], reverse=True)
            self._log(
                "Reranked: " + ", ".join(f"{f['type']}/{f['subject']}={f['rerank']}" for f in kept),
                "debug",
            )
        if limit > 0:
            kept = kept[:limit]
        return always_facts + kept

    @staticmethod
    def _parse_changes(changes: List[Dict[str, Any]]) -> tuple:
        """Split a change list (already checked by _usable_changes) into
        upserts [(type, subject, value, sentiment, confidence)], removals [(type, subject)] and
        links [(position in upserts, the keys that change depends on)]."""
        upserts: List[tuple] = []
        removals: List[tuple] = []
        links: List[tuple] = []
        for fact in changes:
            type_, subject = _fact_key(fact)
            if _fact_marked_removed(fact):
                removals.append((type_, subject))
                continue
            keys = _change_links(fact)
            if keys is not None:
                links.append((len(upserts), keys))
            upserts.append((
                type_, subject, str(fact.get("value") or "").strip(),
                str(fact.get("sentiment") or "").strip().lower() or None, _fact_confidence(fact),
            ))
        return upserts, removals, links

    async def _merge_target(
        self, conn: psycopg.AsyncConnection, user_id: str, type_: str, subject: str, vlit: str
    ) -> Optional[str]:
        """The subject of the stored fact a new (type, subject) should be merged into: no row has
        this exact key, and the nearest row of the same type is at least dedupe_threshold similar.
        None when the change keeps its own subject."""
        if self.valves.dedupe_threshold >= 1:
            return None
        cur = await conn.execute(
            "SELECT subject, 1 - (embedding <=> %s::vector) AS similarity FROM user_facts "
            "WHERE user_id = %s AND type = %s AND subject <> %s AND embedding IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM user_facts e WHERE e.user_id = %s AND e.type = %s AND e.subject = %s) "
            "ORDER BY embedding <=> %s::vector LIMIT 1",
            (vlit, user_id, type_, subject, user_id, type_, subject, vlit),
        )
        near = await cur.fetchone()
        if not near or float(near[1]) < self.valves.dedupe_threshold:
            return None
        self._log(f"Merging {type_}/{subject} into existing {type_}/{near[0]} (similarity {float(near[1]):.3f})", "info")
        return near[0]

    @staticmethod
    async def _upsert_fact(
        conn: psycopg.AsyncConnection, user_id: str, fact: tuple, vlit: str, chat_model: Optional[str]
    ) -> Optional[str]:
        """INSERT the fact (type, subject, value, sentiment, confidence), or UPDATE the row with
        that key when value, sentiment or confidence differs. `chat_model` becomes first_model
        on an INSERT and last_model on every write. Returns "added", "updated", or None when the
        stored fact is identical and was not touched."""
        cur = await conn.execute(
            """
            INSERT INTO user_facts
                (user_id, type, subject, value, sentiment, confidence, embedding, first_model, last_model)
            VALUES (%s, %s, %s, %s, %s, %s, %s::vector, %s, %s)
            ON CONFLICT (user_id, type, subject) DO UPDATE
                SET value        = EXCLUDED.value,
                    sentiment    = EXCLUDED.sentiment,
                    confidence   = EXCLUDED.confidence,
                    embedding    = EXCLUDED.embedding,
                    last_model   = COALESCE(EXCLUDED.last_model, user_facts.last_model),
                    last_updated = now()
                WHERE user_facts.value      IS DISTINCT FROM EXCLUDED.value
                   OR user_facts.sentiment  IS DISTINCT FROM EXCLUDED.sentiment
                   OR user_facts.confidence IS DISTINCT FROM EXCLUDED.confidence
            RETURNING (xmax = 0) AS inserted
            """,
            (user_id, *fact, vlit, chat_model, chat_model),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return "added" if row[0] else "updated"

    @staticmethod
    def _no_counts() -> Dict[str, Any]:
        """The result of _apply_changes when nothing was written."""
        return {"updated": 0, "added": 0, "removed": 0, "merged": 0, "written": []}

    async def _apply_changes(
        self, user_id: str, changes: List[Dict[str, Any]], request: Any, user: Any,
        chat_model: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Apply the extraction model's change list, one row per fact, in one transaction.

        - Fact flagged removed (see _fact_marked_removed): DELETE by key (see _delete_facts).
        - Otherwise the fact is embedded ("subject: value"), merged into a near-identical
          stored fact of the same type when there is one (see _merge_target), and written
          (see _upsert_fact). An unchanged fact is not touched, so last_updated only moves
          when the fact did.
        - `chat_model` is the model the user was talking to; it is stored with each write.
        - A change with a "depends_on" list has its links stored (see _store_links).
        - Facts the model did not mention are left alone.
        Returns the counts updated, added, removed, merged, and under "written" the rows that
        really changed: {type, subject, value, action} with action added | updated | removed, the
        subject as stored (after a merge) and, for a removal, the value that was deleted and
        the `dependents` that were linked to it.
        """
        counts = self._no_counts()
        upserts, removals, links = self._parse_changes(changes)
        stored_as: Dict[tuple, tuple] = {}   # key as the model gave it -> (type, subject) as stored
        vectors = (
            await self._embed(
                [self._fact_text({"subject": u[1], "value": u[2]}) for u in upserts],
                request, user, "content",
            )
            if upserts else []
        )

        async with await self._connect() as conn:
            async with conn.transaction():
                gone = await self._delete_facts(conn, user_id, removals)
                counts["removed"] = len(gone)
                counts["written"] += [{**row, "action": "removed"} for row in gone]
                for (type_, subject, value, sentiment, confidence), vec in zip(upserts, vectors):
                    vlit = self._vec(vec)
                    merged_into = await self._merge_target(conn, user_id, type_, subject, vlit)
                    counts["merged"] += 1 if merged_into else 0
                    stored_subject = merged_into or subject
                    stored_as[(type_, subject)] = (type_, stored_subject)
                    action = await self._upsert_fact(
                        conn, user_id, (type_, stored_subject, value, sentiment, confidence), vlit, chat_model
                    )
                    if action is None:
                        continue  # identical to the stored fact: not written
                    counts[action] += 1
                    counts["written"].append({"type": type_, "subject": stored_subject, "value": value, "action": action})
                for position, keys in links:
                    await self._store_links(conn, user_id, stored_as[upserts[position][:2]], keys, stored_as)
        self._log(
            f"Applied changes for user {user_id[:8]}...: {counts['updated']} updated, "
            f"{counts['added']} added, {counts['removed']} removed, {counts['merged']} merged",
            "info",
        )
        return counts

    async def _store_links(
        self, conn: psycopg.AsyncConnection, user_id: str, fact: tuple, keys: List[tuple],
        stored_as: Dict[tuple, tuple],
    ) -> None:
        """Set the depends_on of `fact` ((type, subject) as stored) to the facts in `keys`
        (_fact_key tuples as the model named them). A key is stored with the spelling of the
        row it points at; one that names no stored fact of this user, or the fact itself, is
        dropped. `stored_as` maps the keys of this update's own changes to their stored rows
        (a change can be merged into another subject). last_updated does not move: a link is
        not a statement by the user."""
        targets: List[tuple] = []
        for key in keys:
            target = stored_as.get(key)
            if target is None:
                cur = await conn.execute(
                    "SELECT type, subject FROM user_facts WHERE user_id = %s AND lower(type) = %s AND lower(subject) = %s LIMIT 1",
                    (user_id, key[0], key[1]),
                )
                target = await cur.fetchone()
            if target is None:
                self._log(f"Link from {fact[0]}/{fact[1]} to unknown fact {key[0]}/{key[1]} dropped", "warning")
            elif tuple(target) != tuple(fact) and tuple(target) not in targets:
                targets.append(tuple(target))
        await conn.execute(
            "UPDATE user_facts SET depends_on = %s::jsonb WHERE user_id = %s AND type = %s AND subject = %s",
            (self._links_json(targets), user_id, fact[0], fact[1]),
        )

    async def _linked_facts(self, user_id: str, written: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """The facts recorded as depending on one of the `written` rows. Each carries
        "depends_on_changed": the "type / subject" of the written row. For a removed row they
        are the `dependents` the delete reported (their link is already gone); for an added
        or updated row they are read from the table."""
        linked: List[Dict[str, Any]] = []
        kept = [row for row in written if row["action"] != "removed"]
        for row in written:
            linked += row.get("dependents") or []
        if not kept:
            return linked
        async with await self._connect() as conn:
            for row in kept:
                cur = await conn.execute(
                    f"SELECT {self._FACT_COLS} FROM user_facts WHERE user_id = %s AND depends_on @> %s::jsonb "
                    "ORDER BY first_mentioned, type, subject",
                    (user_id, self._links_json([(row["type"], row["subject"])])),
                )
                for r in await cur.fetchall():
                    linked.append({**self._row_to_fact(r), "depends_on_changed": f"{row['type']} / {row['subject']}"})
        return linked

    async def _apply_changes_with_longer_limits(
        self, user_id: str, changes: List[Dict[str, Any]], request: Any, user: Any,
        chat_model: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        _apply_changes under each limit of APPLY_TIMEOUTS_SECONDS in turn. The write is one
        transaction, so an attempt that runs out of time (while embedding or while writing)
        leaves nothing behind and the next attempt starts clean. Raises MemoryUpdateError when the last limit runs out too.
        """
        for limit in APPLY_TIMEOUTS_SECONDS:
            try:
                return await asyncio.wait_for(
                    self._apply_changes(user_id, changes, request, user, chat_model), timeout=limit
                )
            except asyncio.TimeoutError:
                self._log(f"Writing the facts took longer than {limit} s - nothing written", "warning")
        raise MemoryUpdateError(f"writing the facts took longer than {APPLY_TIMEOUTS_SECONDS[-1]} s")

    async def _dependent_fact_candidates(
        self, user_id: str, written: List[Dict[str, Any]], request: Any, user: Any
    ) -> List[Dict[str, Any]]:
        """The facts recorded as depending on a written fact (see _linked_facts), then the stored
        facts nearest to each written fact (DEPENDENTS_NEAREST_PER_CHANGE each, without
        always_inject_types facts); never the written facts themselves."""
        changed = {_fact_key(w) for w in written}
        found: "OrderedDict[tuple, Dict[str, Any]]" = OrderedDict()
        for fact in await self._linked_facts(user_id, written):
            if _fact_key(fact) not in changed:
                found.setdefault(_fact_key(fact), fact)
        for row in written:
            near = await self._search_facts(
                user_id, self._fact_text(row), request, user, threshold=0.0, limit=DEPENDENTS_NEAREST_PER_CHANGE
            )
            for fact in near:
                # _search_facts puts the always_inject_types facts first; only searched facts have a similarity.
                if "similarity" in fact and _fact_key(fact) not in changed:
                    found.setdefault(_fact_key(fact), fact)
        return list(found.values())

    @staticmethod
    def _describe_written(row: Dict[str, Any], old: Optional[Dict[str, Any]]) -> str:
        """One line of WHAT CHANGED (see _changed_text). `old` is the fact as it was, when known."""
        name = f"{row.get('type')} / {row.get('subject')}"
        value = str(row.get("value") or "").strip()
        if row["action"] == "removed":
            return f'- REMOVED {name}: "{value}"'
        if row["action"] == "added":
            return f'- NEW {name}: "{value}"'
        old_value = str((old or {}).get("value") or "").strip()
        if old_value and old_value != value:
            return f'- CHANGED {name}: was "{old_value}", is now "{value}"'
        return f'- CHANGED {name}: is now "{value}"'

    @staticmethod
    def _dependents_prompt(message_text: str, changed: str, candidates: List[Dict[str, Any]]) -> str:
        """The question of the dependent-facts check: the message, what changed (see _changed_text),
        the numbered nearby facts."""
        others = "\n".join(
            f"{n}. {f.get('type')} / {f.get('subject')}: {f.get('value')}"
            + (f" [recorded as depending on {f['depends_on_changed']}]" if f.get("depends_on_changed") else "")
            for n, f in enumerate(candidates, 1)
        )
        return f"USER MESSAGE:\n{message_text}\n\nWHAT CHANGED:\n{changed}\n\nOTHER STORED FACTS:\n{others}"

    def _untrue_facts(self, answer: str, candidates: List[Dict[str, Any]], model_id: str) -> List[Dict[str, Any]]:
        """The candidates the model's answer {"untrue": [numbers]} names; an answer of any other
        shape, or a number that is not in the list, raises MemoryUpdateError."""
        numbers = self._parse_json_object(answer, model_id).get("untrue")
        if not isinstance(numbers, list) or not all(
            isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= len(candidates) for n in numbers
        ):
            raise self._model_failure("returned no usable list of fact numbers", model_id)
        return [candidates[n - 1] for n in sorted(set(numbers))]

    def _changed_text(self, written: List[Dict[str, Any]], before: Dict[tuple, Dict[str, Any]]) -> str:
        """WHAT CHANGED: one line per written row (see _describe_written)."""
        return "\n".join(self._describe_written(w, before.get(_fact_key(w))) for w in written)

    def _only_handed_back(self, items: List[Any], untrue: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        The items of a review answer that may be applied: changes to the facts in `untrue` (the
        facts handed back), nothing else.
        - A rewrite keeps the stored confidence, and the stored sentiment unless the answer
          gives one: it is the same statement by the user, cut down, so it is not rated again
          (and the confidence_floor valve cannot drop it).
        - A removal is not applied when the same answer also rewrites that fact, or holds
          anything about another fact: the model may have moved the still-true part to a fact
          that is dropped here, and deleting the row would lose it. The fact then stays.
        """
        stored = {_fact_key(f): f for f in untrue}
        handed = [i for i in items if isinstance(i, dict) and _fact_key(i) in stored]
        other = len(items) - len(handed)
        if other:
            self._log(f"Dependent-facts check: {other} item(s) about facts that were not handed back dropped", "warning")
        rewritten = {_fact_key(i) for i in handed if not _fact_marked_removed(i)}
        kept: List[Dict[str, Any]] = []
        for item in handed:
            fact = stored[_fact_key(item)]
            if not _fact_marked_removed(item):
                confidence = fact.get("confidence")
                kept.append({
                    **item,
                    "sentiment": item.get("sentiment") or fact.get("sentiment"),
                    "confidence": item.get("confidence") if confidence is None else confidence,
                })
            elif other or _fact_key(item) in rewritten:
                self._log(
                    f"Dependent-facts check: removal of {fact.get('type')}/{fact.get('subject')} not applied "
                    "(the same answer rewrites it or changes other facts)", "warning",
                )
            else:
                kept.append(item)
        return kept

    async def _rewrite_untrue_facts(
        self, user_id: str, new_message: Dict[str, str], changed: str, untrue: List[Dict[str, Any]],
        request: Any, user: Any, chat_model: Optional[str],
    ) -> Dict[str, Any]:
        """
        Hand the facts the dependent-facts check found untrue back to the memory manager: the
        same call as a normal update (see _ask_memory_manager), with `untrue` as the only
        EXISTING FACTS and `changed` as WHAT CHANGED. It removes a fact that is untrue as a
        whole and rewrites one that is untrue in part, so the still-true part of a mixed fact
        is kept. Only changes to the facts handed over are applied (see _only_handed_back); a
        fact it returns nothing for stays as it is. Returns the counts of _apply_changes.
        """
        items = await self._ask_memory_manager(untrue, [], new_message, user, request, changed)
        changes = await self._checked_changes(self._only_handed_back(items, untrue))
        if not changes:
            self._log("Dependent-facts check: the memory manager left the handed-back facts as they are", "info")
            return self._no_counts()
        return await self._apply_changes_with_longer_limits(user_id, changes, request, user, chat_model)

    async def _review_dependent_facts(
        self, user_id: str, new_message: Dict[str, str], written: List[Dict[str, Any]],
        before: Dict[tuple, Dict[str, Any]], request: Any, user: Any, chat_model: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        The dependent-facts check (valve dependent_facts_check), run after `written` (the rows an
        update really changed, see _apply_changes) were stored: ask one model which of the stored
        facts nearest to them can no longer be true as written, and hand those back to the
        memory manager to be removed or rewritten (see _rewrite_untrue_facts). `new_message` is
        the user's message ({role, content}); `before` holds facts as they were before the
        update, by _fact_key. Returns the counts of what was then written. Any failure raises
        MemoryUpdateError under DEPENDENTS_FAILED_NOTICE: the update itself is already stored.
        """
        model_id = self.valves.dependent_facts_model_id.strip() or self.valves.extraction_model_id
        try:
            candidates = await self._dependent_fact_candidates(user_id, written, request, user)
            if not candidates:
                return self._no_counts()
            self._log(f"Dependent-facts check: {len(written)} change(s), {len(candidates)} nearby fact(s)", "info")
            changed = self._changed_text(written, before)
            answer = await self._within_model_time(
                self._call_model(
                    model_id,
                    [
                        {"role": "system", "content": DEPENDENTS_SYSTEM_PROMPT},
                        {"role": "user", "content": self._dependents_prompt(new_message["content"], changed, candidates)},
                    ],
                    user, request, own_system_prompt=True,
                ),
                model_id,
            )
            untrue = self._untrue_facts(answer, candidates, model_id)
            if not untrue:
                self._log("Dependent-facts check: every nearby fact can still be true", "info")
                return self._no_counts()
            for fact in untrue:
                self._log(
                    f"Dependent-facts check: {fact.get('type')}/{fact.get('subject')} handed back to the memory manager",
                    "info",
                )
            return await self._rewrite_untrue_facts(user_id, new_message, changed, untrue, request, user, chat_model)
        except MemoryUpdateError as e:
            raise MemoryUpdateError(str(e), notice=DEPENDENTS_FAILED_NOTICE) from e
        except Exception as e:
            self._log(f"Dependent-facts check failed: {type(e).__name__}: {e}", "error")
            raise MemoryUpdateError(f"{type(e).__name__}: {e}", notice=DEPENDENTS_FAILED_NOTICE) from e

    def _user_lock(self, user_id: str) -> asyncio.Lock:
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        return lock

    def _clean_model_response(self, text: str) -> str:
        """Strip <think> tags and other noise from model response"""
        if not text:
            return ""

        # Remove <think> blocks (thinking models like DeepSeek-R1, QwQ, etc)
        # re.DOTALL matches newlines, re.IGNORECASE for case insensitivity
        cleaned = re.sub(
            r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE
        )

        return cleaned.strip()

    async def _apply_model_controls(self, payload: Dict[str, Any]) -> None:
        """
        Add to `payload` the parameters of the default option of each model control (for example
        Thinking) that the payload's model has in Workspace > Models. Open WebUI expands a model's
        controls only for a chat request; a direct call like the extraction call gets the model's
        plain parameters and nothing from its controls. A model without controls is left as it is.
        """
        model = await Models.get_model_by_id(payload["model"])
        params = model.params.model_dump() if model and model.params else {}
        controls = params.get("model_controls") or {}
        if not controls:
            return
        before = set(payload)
        apply_model_params_to_body_openai(apply_model_controls({}, controls, {}), payload)
        self._log(f"Model controls of {payload['model']} added: {sorted(set(payload) - before)}", "info")

    async def _call_extraction_model(
        self,
        prompt: str,
        user: Optional[Dict[str, Any]] = None,
        request: Optional[Any] = None,
    ) -> str:
        """
        Ask the extraction model (valve extraction_model_id: a base model, or a workspace model
        whose system prompt is the memory-manager prompt) for the fact changes.
        Returns the model's text; any failure raises MemoryUpdateError with the reason.
        """
        return await self._call_model(None, [{"role": "user", "content": prompt}], user, request)

    async def _within_model_time(self, call: Awaitable[str], model_id: Optional[str] = None) -> str:
        """The result of a model call, or MemoryUpdateError when it takes longer than
        EXTRACTION_TIMEOUT_SECONDS. model_id None = the extraction model."""
        try:
            return await asyncio.wait_for(call, timeout=EXTRACTION_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as e:
            self._log(f"The model gave no answer in {EXTRACTION_TIMEOUT_SECONDS} s", "warning")
            raise self._model_failure(f"gave no answer in {EXTRACTION_TIMEOUT_SECONDS} s", model_id) from e

    async def _call_model(
        self,
        model_id: Optional[str],
        messages: List[Dict[str, str]],
        user: Optional[Dict[str, Any]] = None,
        request: Optional[Any] = None,
        own_system_prompt: bool = False,
    ) -> str:
        """
        One non-streamed side call through Open WebUI's internal library, marked with the
        extraction_task_name so a prompt-cache shim keeps it out of the chat's slot.
        model_id None = the extraction model. own_system_prompt: `messages` carries the system
        prompt, so the model's own (workspace) system prompt is not added; its parameters still
        apply. Returns the model's text; any failure raises MemoryUpdateError naming the model
        and the reason.
        """
        called = model_id or self.valves.extraction_model_id

        def failure(what: str) -> MemoryUpdateError:
            return self._model_failure(what, model_id)

        try:
            self._log("=== CALLING MODEL ===", "info")
            self._log(f"Model ID: {called}", "info")
            self._log(f"User provided: {user is not None}", "info")
            self._log(f"Request provided: {request is not None}", "info")

            if user is None:
                self._log(
                    "WARNING: user is None - generate_chat_completion may fail!",
                    "error",
                )
            if request is None:
                self._log(
                    "WARNING: request is None - generate_chat_completion may fail!",
                    "error",
                )

            # Build payload for generate_chat_completion
            payload = {
                "model": called,
                "messages": messages,
                "stream": False,
            }
            # Open WebUI merges the chat's request.state.metadata over this dict
            # (utils/chat.py), so chat_id still arrives; the chat metadata has no
            # "task" key, so ours survives and the connection's {{TASK}} header renders it.
            task_name = self.valves.extraction_task_name.strip()
            if task_name:
                payload["metadata"] = {"task": task_name}

            await self._apply_model_controls(payload)

            prompt_len = sum(len(m["content"]) for m in messages)
            self._log(f"Model call payload: model={payload['model']}, prompt_len={prompt_len}", "info")

            # Call OpenWebUI's internal API (bypasses filters to avoid recursion)
            self._log("Calling generate_chat_completion...", "info")
            response = await generate_chat_completion(
                request=request,
                form_data=payload,
                user=user,
                bypass_filter=True,
                bypass_system_prompt=own_system_prompt,
            )
            self._log(
                f"generate_chat_completion returned type: {type(response)}", "info"
            )

            # Parse response
            if isinstance(response, dict):
                self._log(f"Response keys: {list(response.keys())}", "info")
                choices = response.get("choices", [])
                if not choices:
                    self._log(
                        f"No choices in the model response (keys: {list(response.keys())})",
                        "error",
                    )
                    raise failure("returned no choices")

                message = choices[0].get("message", {})
                response_text = message.get("content", "")

                if not response_text:
                    self._log("The model returned empty content", "warning")
                    raise failure("returned an empty answer")

                self._log(
                    f"Model response length: {len(response_text)} chars",
                    "debug",
                )
                return self._clean_model_response(response_text)
            else:
                self._log(f"Unexpected response type from the model: {type(response)}", "error")
                raise failure(f"returned an unexpected response ({type(response).__name__})")

        except MemoryUpdateError:
            raise
        except Exception as e:
            self._log(f"Model call failed: {type(e).__name__}: {e}", "error")
            import traceback

            self._log(f"Model call traceback: {traceback.format_exc()}", "debug")
            raise failure(f"failed: {type(e).__name__}: {e}") from e

    # ------------------------------------------------------------------
    # PII engine: the built-in regexes or the PII-Tracer model (valve pii_engine)
    # ------------------------------------------------------------------

    def _pii_enabled(self) -> bool:
        return self.valves.pii_engine != "none"

    def _pii_use_model(self) -> bool:
        return self.valves.pii_engine == "pii_tracer"

    def _pii_fallback(self, err: BaseException) -> bool:
        """Log a PII-Tracer failure once per memory update. True when the regexes should take over."""
        if not self._pii_down_logged:
            self._pii_down_logged = True
            self._log(
                f"PII-Tracer unavailable at {self.valves.pii_tracer_url} ({type(err).__name__}: {err}); "
                f"fallback={self.valves.pii_tracer_fallback}",
                "warning",
            )
        return self.valves.pii_tracer_fallback == "regex"

    async def _pii_tracer_request(self, text: str) -> List[Dict[str, Any]]:
        """Every span {label, start, end, score} the PII-Tracer server finds in text. Raises on failure."""
        if not text or not text.strip():
            return []
        if not self.valves.pii_tracer_url.strip():
            raise RuntimeError("valve pii_tracer_url is empty")
        url = self.valves.pii_tracer_url.strip().rstrip("/") + "/v1/pii/detect"
        timeout = aiohttp.ClientTimeout(total=self.valves.pii_tracer_timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json={"text": text, "mask": False}) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
                data = await resp.json()
        return data.get("spans", [])

    def _pii_spans_acted_on(self, text: str, spans: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """The spans that count as PII: a label in pii_tracer_labels and, when pii_tracer_min_score
        is above 0, a score of at least that. A span whose score is missing or not a number is
        kept. A span left out for its score is logged (see _describe_pii_finding)."""
        wanted = set(self.valves.pii_tracer_labels)
        floor = self.valves.pii_tracer_min_score
        kept: List[Dict[str, Any]] = []
        for span in spans:
            if span.get("label") not in wanted:
                continue
            finding = self._span_finding(text, span)
            if floor > 0 and finding["score"] is not None and finding["score"] < floor:
                self._log(
                    f"PII-Tracer finding below pii_tracer_min_score ignored: {self._describe_pii_finding(finding)}", "info"
                )
                continue
            kept.append(span)
        return kept

    async def _pii_tracer_spans(self, text: str) -> List[Dict[str, Any]]:
        """The PII-Tracer spans in text that count as PII (see _pii_spans_acted_on). Raises on failure."""
        return self._pii_spans_acted_on(text, await self._pii_tracer_request(text))

    @classmethod
    def _span_finding(cls, text: str, span: Dict[str, Any]) -> Dict[str, Any]:
        """A PII-Tracer span as a finding (see _pii_finding); a score that is not a number counts as none."""
        try:
            score = float(span["score"])
        except (KeyError, TypeError, ValueError):
            score = None
        return cls._pii_finding(span["label"], text[int(span["start"]):int(span["end"])], score)

    @staticmethod
    def _pii_finding(label: Any, match: str, score: Optional[float] = None) -> Dict[str, Any]:
        """One PII finding: {label, match, score}. `match` is the PII itself; score is None for a regex finding."""
        return {"label": str(label), "match": match, "score": score}

    @staticmethod
    def _describe_pii_finding(finding: Dict[str, Any]) -> str:
        """A finding for a log line: its label, its score when it has one, and the shape of the
        matched text (length and number of digits), never the text itself."""
        match = finding["match"]
        shape = f"{len(match)} chars, {sum(c.isdigit() for c in match)} digits"
        if finding["score"] is None:
            return f"{finding['label']} ({shape})"
        return f"{finding['label']} (score {finding['score']:.2f}, {shape})"

    def _pii_regex_findings(self, text: str) -> List[Dict[str, Any]]:
        """Findings of the built-in patterns (pii_patterns_enabled) in text."""
        return [self._pii_finding(p["label"], p["match"]) for p in detect_pii(text, self.valves.pii_patterns_enabled)]

    async def _pii_detect(self, text: str) -> List[Dict[str, Any]]:
        """Findings (see _pii_finding) in text with the configured engine. `match` is the PII itself
        and never goes in a log line; callers report a finding with _describe_pii_finding."""
        if not self._pii_use_model():
            return self._pii_regex_findings(text)
        try:
            spans = await self._pii_tracer_spans(text)
        except Exception as e:  # connection, timeout, bad status, bad JSON
            return self._pii_regex_findings(text) if self._pii_fallback(e) else []
        return [self._span_finding(text, s) for s in spans]

    async def _pii_scrub(self, text: str) -> str:
        """text with every PII finding replaced by [REDACTED], with the configured engine."""
        if not self._pii_use_model():
            return scrub_pii(text, replacement="[REDACTED]", patterns=self.valves.pii_patterns_enabled)
        try:
            spans = await self._pii_tracer_spans(text)
        except Exception as e:
            if self._pii_fallback(e):
                return scrub_pii(text, replacement="[REDACTED]", patterns=self.valves.pii_patterns_enabled)
            return text
        for s in sorted(spans, key=lambda s: -int(s["start"])):
            text = text[: int(s["start"])] + "[REDACTED]" + text[int(s["end"]) :]
        return text

    async def _validate_fact(self, fact: Dict[str, Any]) -> Dict[str, Any]:
        """PII check of one extracted fact with the configured engine: its subject against
        the blocklist, its subject and value for PII. Returns {"clean": bool,
        "blocked_reasons": [text]}; reasons describe each finding (see _describe_pii_finding),
        never the matched text."""
        subject = str(fact.get("subject", "") or "")
        value = str(fact.get("value", "") or "")
        reasons: List[str] = []
        if subject.lower().strip() in PII_SUBJECT_BLOCKLIST:
            reasons.append(f"Blocked subject: '{subject}'")
        reasons.extend(f"{self._describe_pii_finding(h)} detected in value" for h in await self._pii_detect(value))
        reasons.extend(f"{self._describe_pii_finding(h)} detected in subject" for h in await self._pii_detect(subject))
        return {"clean": not reasons, "blocked_reasons": reasons}

    async def _filter_facts_pii(self, facts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """The facts that pass the PII check. A fact that fails is dropped whole; the other
        facts from the same message are kept."""
        cleaned: List[Dict[str, Any]] = []
        for fact in facts:
            result = await self._validate_fact(fact)
            if result["clean"]:
                cleaned.append(fact)
                continue
            # Type and reasons only: the subject may itself hold the PII.
            self._log(
                f"PII filter: PII blocked in a {fact.get('type')} fact: {', '.join(result['blocked_reasons'])}",
                "warning",
            )
        return cleaned

    async def _update_user_memory_state(
        self,
        user_id: str,
        conversation_id: str,
        earlier_messages: List[Dict[str, str]],
        new_message: Dict[str, str],
        user: Optional[Dict[str, Any]] = None,
        request: Optional[Any] = None,
        chat_model: Optional[str] = None,
    ):
        """
        Ask the extraction model which facts change because of `new_message`
        and apply those changes row by row (see _apply_changes). `chat_model` is the id of
        the model the user was talking to; it is stored with the facts this turn writes.
        Runs in the background after the reply (see outlet).
        Raises MemoryUpdateError when a step fails; "nothing to store" is not a failure.
        """
        try:
            self._log(f"Starting memory update for user {user_id[:8]}...", "info")
            self._pii_down_logged = False
            await self._init_store(request, user)

            async def _scrub(msg: Dict[str, str]) -> Dict[str, str]:
                text = content_to_text(msg.get("content", ""))
                if self._pii_enabled() and self.valves.pii_scrub_input:
                    scrubbed = await self._pii_scrub(text)
                    if scrubbed != text:
                        self._log(f"PII pre-scrub ({self.valves.pii_engine}): redacted PII in message", "info")
                    text = scrubbed
                return {"role": msg.get("role", "user"), "content": text}

            earlier_scrubbed = [await _scrub(m) for m in earlier_messages]
            new_scrubbed = await _scrub(new_message)

            # Context for the extraction model: the always-inject facts plus the
            # existing facts nearest to the new message (no similarity cutoff, so a
            # fact being corrected is seen even when worded differently).
            existing_facts = await self._search_facts(
                user_id, new_scrubbed["content"], request, user,
                threshold=0.0, limit=self.valves.max_memories,
            )

            changes = await self._checked_changes(
                await self._ask_memory_manager(existing_facts, earlier_scrubbed, new_scrubbed, user, request)
            )

            if not changes:
                self._log("No changes - skipping store", "info")
                return

            counts = await self._apply_changes_with_longer_limits(user_id, changes, request, user, chat_model)
            if not (counts["updated"] or counts["added"] or counts["removed"]):
                self._log(f"No changes to facts ({len(existing_facts)} candidates unchanged)", "info")
                return
            self._log(
                f"Memory updated for user {user_id[:8]}: "
                f"{counts['updated']} updated, {counts['added']} added, {counts['removed']} removed, "
                f"{counts['merged']} merged",
                "info",
            )
            # Only the rows that really changed are checked.
            written = counts["written"]
            if self.valves.dependent_facts_check and written:
                reviewed = await self._review_dependent_facts(
                    user_id, new_scrubbed, written,
                    {_fact_key(f): f for f in existing_facts}, request, user, chat_model,
                )
                self._log(
                    f"Dependent-facts check: {reviewed['removed']} fact(s) removed, {reviewed['updated']} rewritten",
                    "info",
                )

        except MemoryUpdateError:
            raise
        except asyncio.TimeoutError as e:
            # A timeout raised by the embedding, reranker or PII call before anything was written.
            self._log("Memory update timed out before the facts were written", "warning")
            raise MemoryUpdateError("an embedding, reranker or PII call timed out") from e
        except Exception as e:
            self._log(
                f"Failed to update memory state: {type(e).__name__}: {e}", "error"
            )
            import traceback

            self._log(f"State update traceback: {traceback.format_exc()}", "error")
            raise MemoryUpdateError(f"{type(e).__name__}: {e}") from e

    def _fact_for_prompt(self, f: Dict[str, Any]) -> Dict[str, Any]:
        """A stored fact as the extraction model is shown it under EXISTING FACTS."""
        out = {"type": f.get("type"), "subject": f.get("subject"), "value": f.get("value")}
        if f.get("sentiment"):
            out["sentiment"] = f["sentiment"]
        stated = self._local_date(f.get("last_updated"))
        if stated:
            out["last_updated"] = stated
        if f.get("depends_on"):
            out["depends_on"] = f["depends_on"]
        return out

    def _extraction_prompt(
        self, existing_facts: List[Dict[str, Any]], earlier: List[Dict[str, str]], new_message: Dict[str, str],
        already_stored: str = "",
    ) -> str:
        """
        The user message of an extraction call. TODAY is the local date of the server (honours
        the container's TZ), so "this year" and "last month" resolve the way the user means
        them. The types of the fact_types valve are sent on every call, so the valve is the one
        place they are set; the model's own prompt only explains what they mean.
        `already_stored` (see _changed_text) makes it a review call: the message was already
        processed, and EXISTING FACTS holds the facts handed back by the dependent-facts check.
        """
        parts = [
            f"ALLOWED TYPES: {', '.join(self._fact_types()) or 'any'}",
            f"TODAY: {datetime.now().astimezone().strftime('%Y-%m-%d')}",
            "EXISTING FACTS:\n" + json.dumps([self._fact_for_prompt(f) for f in existing_facts], indent=2),
            "EARLIER MESSAGES (context only, already processed):\n" + json.dumps(earlier, indent=2),
            "NEW MESSAGE:\n" + json.dumps(new_message, indent=2),
        ]
        if already_stored:
            parts.append("WHAT CHANGED (already stored from the NEW MESSAGE):\n" + already_stored)
        return "\n\n".join(parts)

    async def _ask_memory_manager(
        self, existing_facts: List[Dict[str, Any]], earlier: List[Dict[str, str]], new_message: Dict[str, str],
        user: Any, request: Any, already_stored: str = "",
    ) -> List[Any]:
        """One call to the extraction model (see _extraction_prompt for the arguments); returns
        the change items of its answer as it gave them, unchecked (see _parse_extraction_answer)."""
        answer = await self._within_model_time(
            self._call_extraction_model(
                self._extraction_prompt(existing_facts, earlier, new_message, already_stored),
                user=user, request=request,
            )
        )
        # The answer holds the user's facts and has not been PII-checked yet: length only.
        self._log(f"Merge model returned {len(answer)} chars", "info")
        changes = self._parse_extraction_answer(answer)
        self._log(f"Merge model returned {len(changes)} change(s)", "info")
        return changes

    async def _checked_changes(self, items: List[Any]) -> List[Dict[str, Any]]:
        """The usable, PII-checked changes among the items of an answer (see _usable_changes).
        A removal stores nothing, so it is not PII-checked: a fact with a blocked subject
        ("forget my passport") must still be removable."""
        changes = self._usable_changes(items)
        if not (self._pii_enabled() and changes):
            return changes
        removals = [c for c in changes if _fact_marked_removed(c)]
        to_store = [c for c in changes if not _fact_marked_removed(c)]
        checked = await self._filter_facts_pii(to_store)
        if len(to_store) - len(checked) > 0:
            self._log(
                f"PII post-validation: blocked {len(to_store) - len(checked)} fact(s) containing PII",
                "warning",
            )
        return removals + checked

    def _fact_types(self) -> Dict[str, str]:
        """type -> heading, in the order of the fact_types valve (entries `type` or
        `type: Heading`). Empty when the valve is empty, which means any type."""
        types: Dict[str, str] = {}
        for entry in self.valves.fact_types:
            name, _, heading = str(entry).partition(":")
            name = name.strip().lower()
            if name:
                types[name] = heading.strip() or _type_title(name)
        return types

    def _parse_json_object(self, text: str, model_id: Optional[str] = None) -> Dict[str, Any]:
        """A model's answer as a JSON object, with or without a code fence. Anything else raises
        MemoryUpdateError naming the model (the extraction model unless another id is given)."""
        cleaned = text.strip()
        if cleaned.startswith("```"):
            lines = cleaned.split("\n")
            cleaned = "\n".join(lines[1:-1] if len(lines) > 2 else lines)
        if cleaned.startswith("json"):
            cleaned = cleaned[4:].strip()
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError as e:
            self._log(f"The model's answer is not valid JSON: {e}", "error")
            raise self._model_failure("returned an answer that is not valid JSON", model_id) from e
        if not isinstance(data, dict):
            self._log("The model's answer is not a JSON object", "warning")
            raise self._model_failure("returned an answer that is not a JSON object", model_id)
        return data

    def _parse_extraction_answer(self, text: str) -> List[Any]:
        """The change items in the extraction model's answer: {"facts": [...]}.
        An answer of any other shape stores nothing and raises MemoryUpdateError."""
        changes = self._parse_json_object(text).get("facts", []) or []
        if not isinstance(changes, list):
            self._log("Merge result 'facts' is not a list - skipping store", "warning")
            raise self._model_failure("returned an answer with no list of facts")
        return changes

    def _usable_changes(self, changes: List[Any]) -> List[Dict[str, Any]]:
        """The change items the rest of the update can use. Each item is checked on its own,
        in code, so one bad item from the model cannot abort the whole turn's update:
        - it must be a dict with a text type and subject;
        - a removal passes as it is (matched on type + subject; its value is not used);
        - anything to be stored also needs a type on the fact_types valve (when that list
          is not empty), a confidence of at least the confidence_floor valve, and a text or
          finite numeric value (a number is stored as text).
        The rest are skipped. This is the only place the shape of an item is checked;
        _apply_changes relies on it. When every item is malformed the model is not following
        the contract at all, and that raises MemoryUpdateError instead of passing as "no changes"."""
        allowed = self._fact_types()
        floor = self.valves.confidence_floor
        usable: List[Dict[str, Any]] = []
        skipped = {"malformed": 0, "type not allowed": 0, "below the confidence floor": 0}
        for item in changes:
            if not isinstance(item, dict):
                skipped["malformed"] += 1
                continue
            type_, subject, value = item.get("type"), item.get("subject"), item.get("value")
            if not (isinstance(type_, str) and type_.strip() and isinstance(subject, str) and subject.strip()):
                skipped["malformed"] += 1
            elif _fact_marked_removed(item):
                usable.append({**item, "value": value if isinstance(value, str) else ""})
            elif allowed and _fact_key(item)[0] not in allowed:
                skipped["type not allowed"] += 1
            elif floor > 0 and _fact_confidence(item) < floor:
                skipped["below the confidence floor"] += 1
            elif isinstance(value, str) and value.strip():
                usable.append(item)
            elif isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                usable.append({**item, "value": str(value)})
            else:
                skipped["malformed"] += 1
        if len(usable) != len(changes):
            self._log(
                "Skipped change item(s) from the model: "
                + ", ".join(f"{n} {why}" for why, n in skipped.items() if n),
                "warning",
            )
        if changes and skipped["malformed"] == len(changes):
            raise self._model_failure(f"returned {len(changes)} fact(s), all malformed (no type, subject or value)")
        return usable

    def _query_text(self, messages: List[Dict[str, Any]]) -> str:
        """The search text: the last query_window_messages user/assistant messages that have text.
        Assistant messages that only carry a tool call (the hidden recall entry, Open WebUI's own
        hidden skill and knowledge entries, real tool calls) have no text and do not use up the window."""
        n = max(1, int(self.valves.query_window_messages))
        texts = [
            content_to_text(m.get("content"))
            for m in messages
            if m.get("role") in ("user", "assistant")
        ]
        return "\n".join([t for t in texts if t][-n:])

    @staticmethod
    def _recall_items(text: str) -> List[Dict[str, Any]]:
        """The recalled facts as a hidden tool call and its result, in the item format Open WebUI
        stores in an assistant message's `output` (same shape as its own hidden_tool_result)."""
        call_id = f"fc_{uuid.uuid4().hex[:24]}"
        return [
            {
                "type": "function_call",
                "id": call_id,
                "call_id": call_id,
                "name": RECALL_TOOL_NAME,
                "hidden": True,
                "arguments": "{}",
                "status": "completed",
            },
            {
                "type": "function_call_output",
                "id": f"fco_{uuid.uuid4().hex[:24]}",
                "call_id": call_id,
                "output": [{"type": "input_text", "text": text}],
                "status": "completed",
            },
        ]

    @staticmethod
    def _sent_fact_lines(messages: List[Dict[str, Any]]) -> set:
        """Every line of the earlier recalls that are still in this chat's history. Open WebUI
        compacts the history before the inlet runs, so a recall it summarized away is not here
        and its facts are sent again."""
        call_ids = {
            call.get("id")
            for m in messages
            for call in m.get("tool_calls") or []
            if (call.get("function") or {}).get("name") == RECALL_TOOL_NAME
        }
        lines: set = set()
        for m in messages:
            if m.get("role") == "tool" and m.get("tool_call_id") in call_ids:
                lines.update(content_to_text(m.get("content")).splitlines())
        return lines

    def _keep_recall(self, body: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
        """Outlet: put the hidden tool result the inlet sent for this reply at the front of the
        reply's stored output. Open WebUI saves the changed output and replays it on every later
        turn. Returns the reply's new output, or None when nothing was added."""
        message_id = body.get("id")
        recall = self._pending_recall.pop((body.get("chat_id"), message_id), None)
        if not recall:
            return None
        for message in body.get("messages", []):
            if message.get("id") == message_id and message.get("role") == "assistant":
                output = message.get("output")
                if isinstance(output, list) and output:
                    message["output"] = recall + output
                    self._log("Outlet: recalled memories saved with the reply", "info")
                    return message["output"]
                self._log("Outlet: reply has no stored output; recalled memories not saved for this turn", "warning")
                return None
        self._log("Outlet: reply message not found; recalled memories not saved for this turn", "warning")
        return None

    @staticmethod
    def _local_date(iso: Any) -> str:
        """YYYY-MM-DD of an ISO timestamp in the server's local zone; '' when unparseable."""
        try:
            return datetime.fromisoformat(str(iso)).astimezone().strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            return ""

    @staticmethod
    def _told_to(f: Dict[str, Any]) -> List[str]:
        """The chat model(s) a fact was told to, as fact_line details; nothing for a fact stored before v8.9."""
        first, last = f.get("first_model"), f.get("last_model")
        if first and last and first != last:
            return [f"first told to {first}", f"last told to {last}"]
        if first:
            return [f"told to {first}"]
        # A fact stored before v8.9 and changed since: the model it was first told to is unknown.
        return [f"last told to {last}"] if last else []

    @staticmethod
    def _depends_on_text(f: Dict[str, Any]) -> List[str]:
        """The facts a fact depends on, as a fact_line detail."""
        names = [_type_title(str(d.get("subject", ""))) for d in f.get("depends_on") or [] if isinstance(d, dict)]
        return [f"depends on {', '.join(n for n in names if n)}"] if any(names) else []

    def fact_line(self, f: Dict[str, Any]) -> str:
        """One fact as the model sees it. Every stored value is shown: subject, value,
        sentiment, confidence, the dates it was first and last stated, the chat model(s) it
        was told to, and the facts it depends on, so the chat model can tell a fact from
        last night apart from one from last year, a firm fact from a tentative one, and a
        fact told to itself from one told to another model."""
        subject = str(f.get("subject", "")).replace("_", " ").title()
        value = f.get("value", "")
        details = []
        if f.get("sentiment"):
            details.append(f"sentiment {f['sentiment']}")
        if f.get("confidence") is not None:
            details.append(f"confidence {f['confidence']:g}")
        first = self._local_date(f.get("first_mentioned"))
        if first:
            details.append(f"first stated {first}")
        last = self._local_date(f.get("last_updated"))
        if last:
            details.append(f"last stated {last}")
        details += self._told_to(f) + self._depends_on_text(f)
        suffix = f" ({', '.join(details)})" if details else ""
        return f"  - {subject}: {value}{suffix}"

    def _format_memory_context(self, facts: List[Dict[str, Any]], partial: bool = False) -> str:
        """Render the facts grouped by type under a header carrying today's date. Every
        type is rendered; no caps. `partial`: other facts were recalled earlier in this
        chat and left out here; the header then says they still apply."""
        if not facts:
            return ""
        by_type: Dict[str, List[Dict[str, Any]]] = {}
        for f in facts:
            by_type.setdefault(str(f.get("type", "other")), []).append(f)
        headers = self._fact_types()
        order = list(headers) + sorted(t for t in by_type if t not in headers)
        today = datetime.now().astimezone().strftime("%Y-%m-%d")
        parts = [
            f"=== USER MEMORY PROFILE (today is {today}; each fact shows its sentiment, the confidence it "
            "was recorded with (0 to 1), the dates it was first and last stated, and where known the chat model it was told to and the fact it depends on; words like "
            "'this morning' or 'yesterday' inside a fact refer to its last stated date, not to today"
            + ("; these facts are new or changed: a changed fact replaces its earlier version, and the other facts recalled earlier in this chat still apply" if partial else "")
            + ") ==="
        ]
        for t in order:
            if t not in by_type:
                continue
            parts.append("")
            parts.append(f"{headers.get(t) or _type_title(t)}:")
            parts.extend(self.fact_line(f) for f in by_type[t])
        parts.append("")
        parts.append("=== END MEMORY PROFILE ===")
        return "\n".join(parts)

    async def inlet(
        self,
        body: Dict[str, Any],
        __event_emitter__: Optional[Callable[[Any], Awaitable[None]]] = None,
        __user__: Optional[Dict[str, Any]] = None,
        __request__: Optional[Request] = None,
        __metadata__: Optional[Dict[str, Any]] = None,
        __model__: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Inlet: embed the recent chat, pull the nearest facts, give them to the model as a
        hidden tool result right after the latest user message. No model call; the outlet
        saves the same tool result with the reply; extraction runs after the reply.
        """
        self._log("=== INLET START ===", "info")
        if not __user__ or not __user__.get("id"):
            self._log("No user ID, skipping memory processing", "info")
            return body
        user_valves = self._user_valves(__user__)
        if not user_valves.enabled:
            self._log("Memory disabled by this user, skipping", "info")
            return body

        user_id = __user__["id"]
        conversation_id = body.get("chat_id", "default")
        self._log(f"Processing user={user_id[:8]}... chat={str(conversation_id)[:8]}...", "info")
        user_obj = await self._resolve_user(__user__)

        async def status(text: str, done: bool):
            if self.valves.show_status and user_valves.show_status and __event_emitter__:
                await __event_emitter__(
                    {"type": "status", "data": {"description": text, "done": done}}
                )

        async def recall_failed(log_text: str, status_text: str, reason: str):
            """Log a failed recall and tell the user; the chat goes on without the stored facts."""
            self._log(log_text, "error")
            await self._notify_error(__event_emitter__, __user__, RECALL_FAILED_NOTICE, reason)
            try:
                await status(status_text, True)
            except Exception as e:
                self._log(f"Could not show the status line: {type(e).__name__}: {e}", "error")

        try:
            await status("🔍 Loading your memories...", False)
            messages = body.get("messages", [])
            # Wait for a still-running extraction from the previous turn so the newest
            # facts are included, but not for long: a read is safe without the lock.
            lock = self._user_lock(user_id)
            try:
                await asyncio.wait_for(lock.acquire(), timeout=INLET_WAIT_FOR_EXTRACTION_SECONDS)
                locked = True
            except asyncio.TimeoutError:
                locked = False
                self._log(
                    f"Previous extraction still running after {INLET_WAIT_FOR_EXTRACTION_SECONDS} s; "
                    "recalling without its facts",
                    "warning",
                )
            try:
                await self._init_store(__request__, user_obj)
                injected_facts = await self._search_facts(
                    user_id, self._query_text(messages), __request__, user_obj,
                    threshold=self.valves.relevance_threshold, limit=self.valves.max_memories,
                )
            finally:
                if locked:
                    lock.release()
            self._log(f"Retrieved {len(injected_facts)} facts", "info")

            # Facts already recalled earlier in this chat are replayed from the saved chat, so
            # only new and changed ones are sent.
            sent_lines = self._sent_fact_lines(messages)
            # A value with a line break renders as several lines; all of them must be there.
            new_facts = [
                f for f in injected_facts
                if not all(line in sent_lines for line in self.fact_line(f).splitlines())
            ]
            already_sent = len(injected_facts) - len(new_facts)
            memory_context = self._format_memory_context(new_facts, partial=already_sent > 0)
            # Only on a new turn (the user's message is last). When a reply is being continued,
            # its recalled facts are already in the history.
            # A reply resumed after a tool approval also arrives with the user's message last
            # (Open WebUI takes the paused reply out of `messages` before the inlet and puts it
            # back after). The recall is sent again then, and it must be: the paused request
            # never reached the outlet, so its recall was not saved with the reply.
            new_turn = bool(messages) and messages[-1].get("role") == "user"
            if new_turn:
                self._log(f"{len(new_facts)} facts to send, {already_sent} already in this chat", "info")
            if memory_context and new_turn:
                # The facts go in as a hidden tool call and its result, right after the
                # user's message, and the outlet saves the same pair with the reply
                # (_keep_recall). Open WebUI then replays it from the saved chat on every
                # later turn, so nothing in the past ever changes and the server reuses its
                # prompt cache up to the new message. Until 7.5 the block was appended to
                # the latest user message for that one request only, so on the next turn
                # that message went out without it and the server re-read everything after
                # it (measured 2026-11-08). The messages are built by Open WebUI's own
                # converter with the reasoning format it uses for this model, the same
                # call it makes for its own hidden entries, so the live turn and the
                # replay are the same text.
                # Imported here, not at the top: loading this filter must not depend on the
                # middleware module's own import chain.
                from open_webui.utils.middleware import get_reasoning_format

                recall = self._recall_items(f"[Relevant memories about the user]\n{memory_context}")
                messages.extend(
                    convert_output_to_messages(
                        recall, raw=True, reasoning_format=get_reasoning_format(__model__ or {})
                    )
                )
                body["messages"] = messages
                key = ((__metadata__ or {}).get("chat_id"), (__metadata__ or {}).get("message_id"))
                if all(key):
                    self._pending_recall[key] = recall
                    while len(self._pending_recall) > PENDING_RECALL_MAX:
                        self._pending_recall.popitem(last=False)

            if injected_facts and new_turn:
                await status(
                    f"💭 {len(injected_facts)} memories relevant to this chat "
                    f"({len(new_facts)} new, {already_sent} recalled earlier)",
                    True,
                )
            elif injected_facts:
                await status(f"💭 {len(injected_facts)} memories relevant to this chat", True)
            else:
                await status("👋 Getting to know you...", True)

            self._log("=== INLET COMPLETE ===", "info")
        except ConnectionError as e:
            await recall_failed(
                f"Memory store error: {e}",
                "⚠️ Cannot open the memory database. Check postgres_url and the server log.",
                str(e),
            )
        except ImportError as e:
            await recall_failed(
                f"Missing dependencies: {e}",
                "⚠️ Missing dependencies. Install: psycopg[binary]",
                f"missing dependency, install psycopg[binary] ({e})",
            )
        except Exception as e:
            import traceback

            self._log(f"Inlet traceback: {traceback.format_exc()}", "error")
            await recall_failed(
                f"Inlet processing error: {type(e).__name__}: {e}",
                f"⚠️ Memory system error: {str(e)[:60]}",
                f"{type(e).__name__}: {e}",
            )

        return body

    async def outlet(
        self,
        body: Dict[str, Any],
        __event_emitter__: Optional[Callable[[Any], Awaitable[None]]] = None,
        __user__: Optional[Dict[str, Any]] = None,
        __request__: Optional[Request] = None,
        __model__: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Outlet: save the recalled facts with the reply (hidden tool result), then start
        fact extraction for the latest user message in the background and return
        immediately, so the reply is never delayed.
        """
        if not __user__ or not __user__.get("id"):
            return body
        kept_output = self._keep_recall(body)
        if kept_output and __event_emitter__:
            # The open chat page got the reply's output before this outlet ran, and Open WebUI
            # only tells it about outlet changes to the visible text. Without this event the
            # page's copy lacks the hidden entry, and the next thing that saves the chat from
            # the page (rating, editing, switching branches) would write that copy over the
            # saved one. A temporary chat lives only in the page, so this is also what keeps
            # the entry there.
            await __event_emitter__({"type": "chat:completion", "data": {"output": kept_output}})
        if not self._user_valves(__user__).enabled:
            return body
        user_id = __user__["id"]
        conversation_id = body.get("chat_id", "default")

        # Only USER messages are sent: system prompts carry persona text that the
        # extraction model would misread as facts about the user.
        user_messages = [m for m in body.get("messages", []) if m.get("role") == "user"]
        if not user_messages:
            return body
        new_message = user_messages[-1]
        earlier_messages = user_messages[-4:-1]

        user_obj = await self._resolve_user(__user__)

        # The model the user was talking to, stored with the facts this turn writes.
        chat_model = str((__model__ or {}).get("id") or body.get("model") or "").strip() or None

        async def run():
            async with self._user_lock(user_id):
                try:
                    await self._update_user_memory_state(
                        user_id,
                        conversation_id,
                        earlier_messages,
                        new_message,
                        user=user_obj,
                        request=__request__,
                        chat_model=chat_model,
                    )
                except MemoryUpdateError as e:
                    await self._notify_error(__event_emitter__, __user__, e.notice, str(e))

        task = asyncio.create_task(run())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        self._log("Outlet: background memory update scheduled", "info")
        return body

