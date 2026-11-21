"""
Deterministic risk engine for the DV chatbot.

Implements the "Risk Assessment Framework" doc:
  * tiered point weights, normalized to 0-100
  * Tier 1 floor rules (any 1 -> High; 2+ or present-now / murder-suicide -> Critical)
  * final level = max(score level, floor level)
  * three answer states (YES / NO / UNKNOWN). A skip is never a "No".

Plus adaptive questioning: after the narrative is parsed, ask the fewest
follow-up questions needed to pin the level down (or confirm it is >= High).

The LLM never decides the score. It only (a) maps free text to factor answers
(see extractor.py) and (b) writes the reply from `Assessment.summary_for_llm()`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, IntEnum


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

class Answer(str, Enum):
    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"   # never asked, or skipped


class Level(IntEnum):
    LOW = 0
    MODERATE = 1
    HIGH = 2
    CRITICAL = 3

    @property
    def label(self) -> str:
        return {
            Level.LOW: "Low Risk / Concerning Behavior",
            Level.MODERATE: "Moderate Risk",
            Level.HIGH: "High Risk",
            Level.CRITICAL: "Critical / Immediate Danger",
        }[self]


@dataclass(frozen=True)
class Factor:
    id: str
    tier: int
    points: int
    description: str          # what the LLM extractor looks for
    question: str             # how the bot asks about it
    forces_critical: bool = False   # "present now" / "murder-suicide"


# Order within a tier = asking priority when everything else is tied.
FACTORS: list[Factor] = [
    # ---- Tier 1: critical (points + floor) --------------------------------
    Factor("present_now", 1, 10,
           "The abuser is physically present and threatening the user right now",
           "Is the person who hurt you with you or near you right now, and are you in danger at this moment?",
           forces_critical=True),
    Factor("threat_to_kill", 1, 9,
           "Abuser has threatened to kill the user",
           "Has this person ever threatened to kill you?"),
    Factor("strangulation", 1, 9,
           "Abuser has ever strangled or choked the user (hands, arm, object), even once",
           "Has this person ever choked or strangled you, or put pressure on your neck, even once?"),
    Factor("murder_suicide_threat", 1, 9,
           "Abuser has threatened to kill the user and then themselves, or threatened suicide in that context",
           "Has this person ever threatened to kill you and then themselves?",
           forces_critical=True),
    Factor("weapon_threat", 1, 9,
           "Abuser has threatened the user with a weapon (gun, knife, etc.)",
           "Has this person ever threatened you with a gun, knife, or other weapon?"),
    Factor("severe_injury", 1, 8,
           "User has had a severe physical injury from the abuser (broken bones, needed medical care, lost consciousness)",
           "Have you ever been hurt badly enough that you needed medical care, or had broken bones or lost consciousness?"),
    Factor("forced_sex", 1, 8,
           "Abuser has forced sex using violence or threats",
           "Has this person ever forced you to have sex using force or threats?"),
    Factor("threat_children", 1, 8,
           "Abuser has threatened to harm the user's children",
           "Has this person ever threatened to hurt your children?"),
    Factor("stalking_threats", 1, 7,
           "Abuser follows, watches, or shows up uninvited AND makes threats",
           "Does this person follow you, show up where you are, or watch you, along with making threats?"),
    Factor("escalation_after_separation", 1, 7,
           "Abuse got worse after the user left or tried to leave/separate",
           "Have things gotten worse since you left or tried to leave?"),
    Factor("weapon_access", 1, 6,
           "Abuser owns or has easy access to a gun or other weapon (no threat needed)",
           "Does this person own or have easy access to a gun or other weapon?"),

    # ---- Tier 2: high ------------------------------------------------------
    Factor("violence_increasing", 2, 4,
           "Physical violence is happening more often or getting more severe",
           "Has the violence been happening more often or getting worse over time?"),
    Factor("physical_violence", 2, 4,
           "Any physical violence (hitting, pushing, slapping, kicking, etc.)",
           "Has this person ever physically hurt you, like hitting, pushing, or slapping?"),
    Factor("substance_violence", 2, 4,
           "Abuser uses alcohol/drugs and is violent (especially when using)",
           "Does this person drink or use drugs, and get violent when they do?"),
    Factor("threatens_status", 2, 4,
           "Abuser threatens the user's immigration status, child custody, or reputation",
           "Has this person threatened your immigration status, custody of your kids, or to ruin your reputation?"),
    Factor("financial_control", 2, 3,
           "Abuser controls the finances or the user's access to money",
           "Does this person control the money or keep you from having your own?"),
    Factor("isolation", 2, 3,
           "Abuser isolates the user from family or friends",
           "Does this person keep you from seeing or talking to family or friends?"),
    Factor("digital_monitoring", 2, 3,
           "Abuser tracks the user's phone, location, or accounts",
           "Does this person track your location or get into your phone or accounts?"),
    Factor("extreme_jealousy", 2, 3,
           "Extreme jealousy or possessiveness",
           "Is this person extremely jealous or possessive of you?"),
    Factor("pregnant", 2, 3,
           "User is currently pregnant",
           "Are you currently pregnant?"),
    Factor("children_in_home", 2, 2,
           "Children live in the home",
           "Are there children living in the home?"),

    # ---- Tier 3: moderate --------------------------------------------------
    Factor("prevents_work_school", 3, 2,
           "Abuser prevents the user from working or going to school",
           "Does this person stop you from working or going to school?"),
    Factor("emotional_abuse", 3, 1,
           "Emotional or verbal abuse (insults, name-calling, humiliation)",
           "Does this person insult you, call you names, or put you down?"),
    Factor("intimidation", 3, 1,
           "Intimidation without violence (punching walls, breaking things, blocking exits)",
           "Does this person try to scare you, like breaking things or blocking the door, even without hitting you?"),
    Factor("controlling_behavior", 3, 1,
           "General controlling behavior (what to wear, where to go, who to see)",
           "Does this person try to control what you do, where you go, or what you wear?"),
    Factor("checks_phone", 3, 1,
           "Checks the user's phone or messages",
           "Does this person go through your phone or messages?"),
    Factor("gaslighting", 3, 1,
           "Gaslighting / denying reality ('that never happened', 'you're crazy')",
           "Does this person deny things happened or make you feel like you're imagining things?"),
    Factor("minor_money_restriction", 3, 1,
           "Minor restriction of money access",
           "Does this person limit how much money you can spend or access?"),
]

FACTOR_BY_ID: dict[str, Factor] = {f.id: f for f in FACTORS}

# Denominator per the doc: sum of ALL weights (= 131). The worked example
# (21 pts -> ~16/100) only works with this denominator.
MAX_POINTS: int = sum(f.points for f in FACTORS)

# Design decision (not in the doc): "weapon with explicit threat" and "weapon
# access" describe the same weapon. Without this, one weapon threat scores
# 9 + 6 and counts as TWO critical factors -> automatic Critical floor.
# If weapon_threat is YES, weapon_access is implied and not scored separately.
EXCLUSIVE_WITH: dict[str, str] = {"weapon_access": "weapon_threat"}

# Implications: answering YES to the key implies YES to the value(s).
# Saves questions ("were you choked?" yes -> no need to ask "any physical violence?").
IMPLIES: dict[str, list[str]] = {
    "strangulation": ["physical_violence"],
    "severe_injury": ["physical_violence"],
    "substance_violence": ["physical_violence"],
    "violence_increasing": ["physical_violence"],
    "weapon_threat": ["weapon_access"],
    # Deliberately NOT implying threat_children -> children_in_home:
    # the children may not live with the abuser.
}

# Cutoffs on the 0-100 normalized score.
def level_from_score(normalized: float) -> Level:
    s = round(normalized)
    if s >= 54:
        return Level.CRITICAL
    if s >= 31:
        return Level.HIGH
    if s >= 13:
        return Level.MODERATE
    return Level.LOW


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

Answers = dict[str, Answer]


def normalize_answers(answers: Answers) -> Answers:
    """Fill missing ids with UNKNOWN and apply YES implications."""
    out = {f.id: answers.get(f.id, Answer.UNKNOWN) for f in FACTORS}
    changed = True
    while changed:
        changed = False
        for src, targets in IMPLIES.items():
            if out[src] == Answer.YES:
                for t in targets:
                    if out[t] != Answer.YES:
                        out[t] = Answer.YES
                        changed = True
    return out


def _scored_yes_ids(answers: Answers) -> list[str]:
    yes = [fid for fid, a in answers.items() if a == Answer.YES]
    return [fid for fid in yes
            if not (fid in EXCLUSIVE_WITH and answers.get(EXCLUSIVE_WITH[fid]) == Answer.YES)]


def _floor(yes_ids: list[str]) -> Level:
    critical = [fid for fid in yes_ids if FACTOR_BY_ID[fid].tier == 1]
    if any(FACTOR_BY_ID[fid].forces_critical for fid in critical) or len(critical) >= 2:
        return Level.CRITICAL
    if len(critical) == 1:
        return Level.HIGH
    return Level.LOW


def _evaluate(answers: Answers) -> tuple[int, float, Level, Level, Level]:
    yes_ids = _scored_yes_ids(answers)
    points = sum(FACTOR_BY_ID[fid].points for fid in yes_ids)
    normalized = 100 * points / MAX_POINTS
    score_level = level_from_score(normalized)
    floor_level = _floor(yes_ids)
    return points, normalized, score_level, floor_level, max(score_level, floor_level)


def level_bounds(answers: Answers) -> tuple[Level, Level]:
    """(confirmed, worst_case): unknowns treated as NO vs. as YES."""
    a = normalize_answers(answers)
    best = {k: (Answer.NO if v == Answer.UNKNOWN else v) for k, v in a.items()}
    worst = normalize_answers({k: (Answer.YES if v == Answer.UNKNOWN else v) for k, v in a.items()})
    return _evaluate(best)[4], _evaluate(worst)[4]


@dataclass
class Assessment:
    points: int
    normalized_score: float
    score_level: Level
    floor_level: Level
    final_level: Level             # confirmed level (unknowns counted as no)
    worst_case_level: Level        # if every unanswered question were yes
    yes_factors: list[str]
    unanswered_critical: list[str]  # unanswered Tier 1 factors
    upgrades_if_yes: dict[str, Level]  # unanswered factor -> level if it were yes (only ones that raise it)
    may_understate_risk: bool
    immediate_danger: bool
    questions_asked: int = 0

    @property
    def range_label(self) -> str:
        if self.worst_case_level == self.final_level:
            return self.final_level.label
        return f"{self.final_level.label} (could be {self.worst_case_level.label})"

    def summary_for_llm(self) -> str:
        """Box 'give summary to LLM' in the diagram. Feed this to the response LLM."""
        lines = [
            f"RISK LEVEL (deterministic, do not change): {self.final_level.label}",
            f"Possible range given unanswered questions: {self.range_label}",
            f"Normalized score: {self.normalized_score:.0f}/100 "
            f"(score-based level {self.score_level.label}, floor {self.floor_level.label})",
            "Factors reported: " + (", ".join(FACTOR_BY_ID[f].description for f in self.yes_factors) or "none"),
        ]
        if self.immediate_danger:
            lines.append("IMMEDIATE DANGER: user may be with the abuser now. Lead with 911 / emergency options.")
        if self.may_understate_risk:
            lines.append("WARNING: result may understate risk. Do NOT reassure the user that they are safe.")
        if self.unanswered_critical:
            lines.append("Unanswered critical questions: "
                         + ", ".join(FACTOR_BY_ID[f].description for f in self.unanswered_critical))
        return "\n".join(lines)


def assess(answers: Answers, questions_asked: int = 0) -> Assessment:
    a = normalize_answers(answers)
    points, normalized, score_level, floor_level, final = _evaluate(
        {k: (Answer.NO if v == Answer.UNKNOWN else v) for k, v in a.items()})
    _, worst = level_bounds(a)

    unknown = [f.id for f in FACTORS if a[f.id] == Answer.UNKNOWN]
    unanswered_critical = [fid for fid in unknown if FACTOR_BY_ID[fid].tier == 1]
    upgrades = {}
    for fid in unknown:
        lvl = level_bounds({**a, fid: Answer.YES})[0]
        if lvl > final:
            upgrades[fid] = lvl

    return Assessment(
        points=points,
        normalized_score=normalized,
        score_level=score_level,
        floor_level=floor_level,
        final_level=final,
        worst_case_level=worst,
        yes_factors=_scored_yes_ids(a),
        unanswered_critical=unanswered_critical,
        upgrades_if_yes=upgrades,
        may_understate_risk=final <= Level.MODERATE and bool(unanswered_critical),
        immediate_danger=a["present_now"] == Answer.YES,
        questions_asked=questions_asked,
    )


# ---------------------------------------------------------------------------
# Adaptive questioning: ask as few questions as possible
# ---------------------------------------------------------------------------

def is_resolved(answers: Answers, stop_at: Level = Level.HIGH) -> bool:
    """Stop when the level is pinned down, or already confirmed >= stop_at."""
    best, worst = level_bounds(answers)
    return best == worst or best >= stop_at


def next_question(answers: Answers, already_asked: set[str] = frozenset(),
                  stop_at: Level = Level.HIGH) -> Factor | None:
    """
    Greedy minimax: pick the unanswered question whose worst-case outcome
    (yes or no) leaves the narrowest range of possible levels. Ties broken by
    tier (critical first) then points. Questions the user already skipped are
    not re-asked.

    Note the safety consequence: Critical can't be ruled out until every
    Tier 1 question is answered NO, so a low-risk user will see ~11 questions.
    That's intentional — the alternative is guessing "low" on missing data.
    """
    a = normalize_answers(answers)
    if is_resolved(a, stop_at):
        return None

    def width(ans: Answers) -> int:
        b, w = level_bounds(ans)
        return 0 if b >= stop_at else (w - b)

    candidates = [f for f in FACTORS if a[f.id] == Answer.UNKNOWN and f.id not in already_asked]
    if not candidates:
        return None

    def key(f: Factor):
        worst_width = max(width({**a, f.id: Answer.YES}), width({**a, f.id: Answer.NO}))
        return (worst_width, f.tier, -f.points, FACTORS.index(f))

    return min(candidates, key=key)
