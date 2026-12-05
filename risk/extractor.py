"""
LLM layer: free text -> factor answers.

The LLM only classifies. It never produces a score or a level.
Rules given to the model:
  * YES only if the user clearly states it happened / is true.
  * NO only if the user clearly denies it.
  * Everything else is UNKNOWN (silence is not a "no").
"""
from __future__ import annotations

import json
import re
from typing import Callable, Protocol

try:
    from .risk_engine import FACTORS, FACTOR_BY_ID, Answer, Answers
except ImportError:
    from risk_engine import FACTORS, FACTOR_BY_ID, Answer, Answers


class Extractor(Protocol):
    def extract(self, text: str, factor_ids: list[str] | None = None) -> Answers: ...


EXTRACTION_PROMPT = """You are a classifier inside a domestic-violence support tool.
Read the user's message and decide, for each risk factor below, whether the user has said it is true.

Rules:
- "yes": the user clearly states or plainly describes it (paraphrase counts: "he put his hands around my neck" = strangulation).
- "no": the user clearly says it has NOT happened / is not true.
- "unknown": not mentioned, ambiguous, or the user declines to answer. Never guess. Silence is NOT "no".
- Only judge the abuser's behaviour toward the user (and their children where stated).

Factors (id: description):
{factor_list}

User message:
<message>
{text}
</message>

Return ONLY a JSON object mapping every factor id above to
{{"answer": "yes"|"no"|"unknown", "evidence": "<short quote from message, or empty>"}}."""


def build_prompt(text: str, factor_ids: list[str] | None = None) -> str:
    ids = factor_ids or [f.id for f in FACTORS]
    factor_list = "\n".join(f"- {fid}: {FACTOR_BY_ID[fid].description}" for fid in ids)
    return EXTRACTION_PROMPT.format(factor_list=factor_list, text=text)


def parse_llm_json(raw: str, factor_ids: list[str] | None = None) -> Answers:
    """Tolerant parser: strips code fences, ignores unknown ids, defaults to UNKNOWN."""
    ids = factor_ids or [f.id for f in FACTORS]
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    data = json.loads(m.group(0)) if m else {}
    out: Answers = {}
    for fid in ids:
        v = data.get(fid, {})
        val = v.get("answer") if isinstance(v, dict) else v
        try:
            out[fid] = Answer(str(val).lower())
        except ValueError:
            out[fid] = Answer.UNKNOWN
    return out


class LLMExtractor:
    """Model-agnostic: pass any `complete(prompt) -> str` function."""

    def __init__(self, complete: Callable[[str], str]):
        self.complete = complete

    def extract(self, text: str, factor_ids: list[str] | None = None) -> Answers:
        try:
            return parse_llm_json(self.complete(build_prompt(text, factor_ids)), factor_ids)
        except Exception:
            # Fail safe: if the LLM call/parse fails, we learned nothing.
            return {fid: Answer.UNKNOWN for fid in (factor_ids or FACTOR_BY_ID)}


def claude_complete(model: str = "claude-sonnet-5-5") -> Callable[[str], str]:
    """Example backend using the Anthropic SDK (pip install anthropic)."""
    import anthropic
    client = anthropic.Anthropic()

    def _complete(prompt: str) -> str:
        msg = client.messages.create(
            model=model, max_tokens=2000, temperature=0,
            messages=[{"role": "user", "content": prompt}],
        )
        return msg.content[0].text
    return _complete


def gemini_complete(api_key: str, model_name: str = "gemini-2.5-flash") -> Callable[[str], str]:
    """Gemini backend using google.generativeai (configured in Pia's backend)."""
    import google.generativeai as genai
    genai.configure(api_key=api_key)
    model = genai.GenerativeModel(model_name)

    def _complete(prompt: str) -> str:
        res = model.generate_content(
            prompt,
            generation_config=genai.types.GenerationConfig(
                temperature=0.0,
            ),
        )
        return res.text if hasattr(res, "text") and res.text else "{}"
    return _complete


# Quick heuristic for whether a message has any interpersonal/safety/financial-control
# cues worth sending to the 28-factor LLM extractor, avoiding unnecessary latency on
# pure investment/401k math questions when no risk session is active yet.
_RISK_CUE_RE = re.compile(
    r"\b("
    r"husband|partner|boyfriend|ex|spouse|wife|fiance|he|him|his|"
    r"hurt|hit|slap|push|choke|strangl|neck|beat|punch|kick|bruise|injur|weapon|gun|knife|"
    r"threat|kill|die|afraid|scared|fear|unsafe|danger|safe|stalk|follow|watch|"
    r"control|isolat|track|phone|message|password|account|allow|forbid|let me|stop me|"
    r"jealous|possess|pregnant|child|kids|custody|immigra|visa|"
    r"insult|yell|scream|humiliat|crazy|gaslight|break|wall|door|"
    r"abuse|abusive|violent|violence|coerc|trapped|leave|leaving|escape|hide|secret"
    r")\b",
    re.I,
)


def has_risk_cues(text: str) -> bool:
    return bool(_RISK_CUE_RE.search(text or ""))


# ---------------------------------------------------------------------------
# Follow-up answers ("yes", "no", "I'd rather not say", or a longer reply)
# ---------------------------------------------------------------------------

_YES = re.compile(r"^\s*(yes|yeah|yep|yup|y|he has|she has|they have|it has|i am|correct|true)\b", re.I)
_NO = re.compile(r"^\s*(no|nope|nah|n|never|not really|he hasn'?t|she hasn'?t|they haven'?t|i'?m not)\b", re.I)
_SKIP = re.compile(r"(skip|rather not|don'?t want to|not sure|don'?t know|idk|pass|prefer not)", re.I)


def interpret_followup(reply: str, factor_id: str, extractor: Extractor | None) -> Answers:
    """
    Returns answers for the asked factor AND anything else the reply mentions
    (users often answer one question and volunteer three more facts).
    """
    if _SKIP.search(reply):
        quick = Answer.UNKNOWN
    elif _YES.match(reply):
        quick = Answer.YES
    elif _NO.match(reply):
        quick = Answer.NO
    else:
        quick = None

    extra: Answers = {}
    if extractor and len(reply.split()) > 3:
        extra = {k: v for k, v in extractor.extract(reply).items() if v != Answer.UNKNOWN}

    if quick is not None:
        extra[factor_id] = quick
    return extra
