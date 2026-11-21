"""
Conversation controller — the flow in the architecture diagram:

  narrative --LLM extract--> answers --> deterministic rules --> score + floor
        ^                                                    |
        |___ ask next-most-informative question (if needed) _|
                                                             v
                                         summary -> response LLM
"""
from __future__ import annotations

from dataclasses import dataclass, field

try:
    from .extractor import Extractor, interpret_followup, has_risk_cues
    from .risk_engine import (Answer, Answers, Assessment, Factor, FACTOR_BY_ID, Level, MAX_POINTS, assess,
                              is_resolved, next_question, normalize_answers)
except ImportError:
    from extractor import Extractor, interpret_followup, has_risk_cues
    from risk_engine import (Answer, Answers, Assessment, Factor, FACTOR_BY_ID, Level, MAX_POINTS, assess,
                             is_resolved, next_question, normalize_answers)

EMERGENCY_MESSAGE = (
    "If you're in danger right now, please call 911 if you can. "
    "The National Domestic Violence Hotline is 1-800-799-7233, or text START to 88788."
)


@dataclass
class Turn:
    question: Factor | None = None        # ask this next, or
    assessment: Assessment | None = None  # we're done
    emergency: bool = False               # show EMERGENCY_MESSAGE immediately

    @property
    def done(self) -> bool:
        return self.assessment is not None


@dataclass
class RiskSession:
    extractor: Extractor | None
    max_questions: int = 12
    stop_at: Level = Level.HIGH          # stop once confirmed >= this
    answers: Answers = field(default_factory=dict)
    asked: set[str] = field(default_factory=set)
    _pending: Factor | None = None

    def start(self, narrative: str) -> Turn:
        if self.extractor:
            self._merge(self.extractor.extract(narrative))
        return self._step()

    def reply(self, text: str) -> Turn:
        if self._pending is None:
            raise RuntimeError("No question pending")
        self._merge(interpret_followup(text, self._pending.id, self.extractor))
        self._pending = None
        return self._step()

    def process_message(self, text: str) -> Turn:
        """
        Unified conversational entrypoint for Pia:
        - If a follow-up question was pending, interpret the user's reply (and any extra facts).
        - Otherwise, extract risk factors from the narrative if risk cues are present or factors already exist.
        - Only trigger adaptive follow-up questions once at least 1 risk factor is reported or risk cues exist.
        """
        if self._pending is not None:
            self._merge(interpret_followup(text, self._pending.id, self.extractor))
            self._pending = None
        elif self.extractor and (has_risk_cues(text) or any(v == Answer.YES for v in self.answers.values())):
            self._merge(self.extractor.extract(text))

        has_any_yes = any(v == Answer.YES for v in self.answers.values())
        if not has_any_yes:
            return Turn(assessment=assess(self.answers, len(self.asked)), emergency=False)

        return self._step()

    def get_current_assessment(self) -> Assessment:
        return assess(self.answers, len(self.asked))

    @classmethod
    def from_persisted(cls, data: dict, extractor: Extractor | None) -> "RiskSession":
        session = cls(extractor=extractor)
        raw_answers = data.get("answers", {})
        for k, v in raw_answers.items():
            try:
                session.answers[k] = Answer(v)
            except Exception:
                pass
        session.answers = normalize_answers(session.answers)
        session.asked = set(data.get("asked", []))
        pending_id = data.get("pending_id")
        if pending_id and pending_id in FACTOR_BY_ID:
            session._pending = FACTOR_BY_ID[pending_id]
        return session

    def to_persisted(self) -> dict:
        return {
            "answers": {k: v.value for k, v in self.answers.items() if v != Answer.UNKNOWN},
            "asked": list(self.asked),
            "pending_id": self._pending.id if self._pending else None,
        }

    def to_payload(self, turn: Turn | None = None) -> dict:
        """Serialize current session assessment & next follow-up question for frontend UI and API."""
        assessment = (turn.assessment if (turn and turn.assessment) else self.get_current_assessment())
        next_q = turn.question if turn else self._pending
        raw_norm = round(assessment.normalized_score, 1)

        # Effective risk index (0-100) aligned with the final level (max of point score and Tier-1 safety floor)
        # so when a Tier-1 floor triggers High or Critical, the displayed 0-100 scale reflects that severity.
        floor_min_score = {
            Level.LOW: 0,
            Level.MODERATE: 25,
            Level.HIGH: 65,
            Level.CRITICAL: 90,
        }[assessment.final_level]

        if assessment.immediate_danger:
            display_score = 100
        elif assessment.final_level == Level.CRITICAL:
            # Scale between 90 and 100 based on additional points
            display_score = min(100, max(floor_min_score, round(85 + raw_norm * 0.4)))
        elif assessment.final_level == Level.HIGH:
            # Scale between 65 and 88 based on additional points
            display_score = min(89, max(floor_min_score, round(60 + raw_norm * 0.8)))
        elif assessment.final_level == Level.MODERATE:
            display_score = max(floor_min_score, round(raw_norm * 2.0))
        else:
            display_score = round(raw_norm * 2.0)

        return {
            "active": bool(assessment.yes_factors) or len(self.asked) > 0,
            "points": assessment.points,
            "max_points": MAX_POINTS,
            "normalized_score": raw_norm,
            "display_score": display_score,
            "level": assessment.final_level.name,
            "level_label": assessment.final_level.label,
            "score_level_label": assessment.score_level.label,
            "floor_level_label": assessment.floor_level.label,
            "worst_case_level": assessment.worst_case_level.name,
            "worst_case_label": assessment.worst_case_level.label,
            "range_label": assessment.range_label,
            "yes_factors": [
                {
                    "id": fid,
                    "tier": FACTOR_BY_ID[fid].tier,
                    "points": FACTOR_BY_ID[fid].points,
                    "description": FACTOR_BY_ID[fid].description,
                }
                for fid in assessment.yes_factors
            ],
            "unanswered_critical_count": len(assessment.unanswered_critical),
            "may_understate_risk": assessment.may_understate_risk,
            "immediate_danger": assessment.immediate_danger,
            "questions_asked": len(self.asked),
            "next_question": {
                "id": next_q.id,
                "tier": next_q.tier,
                "question": next_q.question,
            } if next_q else None,
            "summary_for_llm": assessment.summary_for_llm(),
        }

    # -- internals -----------------------------------------------------------

    def _merge(self, new: Answers) -> None:
        for fid, val in new.items():
            # A skip never erases a known answer; otherwise the latest
            # explicit answer wins (lets the user correct themselves).
            if val != Answer.UNKNOWN:
                self.answers[fid] = val
        self.answers = normalize_answers(self.answers)

    def _step(self) -> Turn:
        emergency = self.answers.get("present_now") == Answer.YES
        if emergency or is_resolved(self.answers, self.stop_at) or len(self.asked) >= self.max_questions:
            return Turn(assessment=assess(self.answers, len(self.asked)), emergency=emergency)

        q = next_question(self.answers, self.asked, self.stop_at)
        if q is None:
            return Turn(assessment=assess(self.answers, len(self.asked)))
        self.asked.add(q.id)
        self._pending = q
        return Turn(question=q)
