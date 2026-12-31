import itertools
import random

try:
    from .extractor import has_risk_cues, parse_llm_json, interpret_followup
    from .risk_engine import (FACTORS, MAX_POINTS, Answer, Level, assess, is_resolved,
                              level_bounds, next_question)
    from .session import RiskSession
except ImportError:
    from extractor import has_risk_cues, parse_llm_json, interpret_followup
    from risk_engine import (FACTORS, MAX_POINTS, Answer, Level, assess, is_resolved,
                             level_bounds, next_question)
    from session import RiskSession

Y, N, U = Answer.YES, Answer.NO, Answer.UNKNOWN


def test_max_points():
    assert MAX_POINTS == 131


def test_pdf_worked_example():
    ans = {"physical_violence": Y, "threat_to_kill": Y, "digital_monitoring": Y,
           "financial_control": Y, "children_in_home": Y}
    a = assess(ans)
    assert a.points == 21
    assert round(a.normalized_score) == 16
    assert a.score_level == Level.MODERATE
    assert a.floor_level == Level.HIGH
    assert a.final_level == Level.HIGH
    assert a.worst_case_level == Level.CRITICAL
    assert a.upgrades_if_yes["strangulation"] == Level.CRITICAL   # "if yes -> Critical"
    assert "High Risk (could be Critical" in a.range_label


def test_floor_rules():
    assert assess({"strangulation": Y}).final_level == Level.HIGH
    assert assess({"strangulation": Y, "threat_to_kill": Y}).final_level == Level.CRITICAL
    assert assess({"present_now": Y}).final_level == Level.CRITICAL
    assert assess({"murder_suicide_threat": Y}).final_level == Level.CRITICAL


def test_weapon_not_double_counted():
    a = assess({"weapon_threat": Y})
    assert a.points == 9 and a.final_level == Level.HIGH


def test_skip_is_not_no():
    a = assess({"emotional_abuse": Y})
    assert a.final_level == Level.LOW
    assert a.may_understate_risk          # critical questions unanswered
    b = assess({"emotional_abuse": Y, **{f.id: N for f in FACTORS if f.tier == 1}})
    assert not b.may_understate_risk


def test_cutoffs():
    # all tier 2 + tier 3 = 41 pts -> 31/100 -> High by score alone
    ans = {f.id: (Y if f.tier > 1 else N) for f in FACTORS}
    a = assess(ans)
    assert a.points == 41 and a.score_level == Level.HIGH and a.floor_level == Level.LOW


def test_question_selection_asks_critical_first():
    q = next_question({})
    assert q.tier == 1


def test_selection_terminates_and_is_safe_randomized():
    """Simulate random ground truths. The session must never report a lower
    confirmed level than the truth when it stops on 'resolved'."""
    rng = random.Random(0)
    for _ in range(400):
        truth = {f.id: (Y if rng.random() < 0.15 else N) for f in FACTORS}
        known = {f.id: truth[f.id] for f in FACTORS if rng.random() < 0.3}
        asked = set()
        while (q := next_question(known, asked)) is not None:
            asked.add(q.id)
            known[q.id] = truth[q.id]
        true_level = assess(truth).final_level
        got = assess(known)
        assert is_resolved(known)
        if got.final_level < Level.HIGH:
            assert got.final_level == true_level          # pinned exactly
        else:
            assert got.final_level <= true_level <= got.worst_case_level


class FakeExtractor:
    def __init__(self, mapping): self.mapping = mapping
    def extract(self, text, factor_ids=None): return dict(self.mapping.get(text, {}))


def test_session_stops_immediately_on_high():
    ex = FakeExtractor({"he choked me": {"strangulation": Y}})
    t = RiskSession(ex).start("he choked me")
    assert t.done and t.assessment.final_level == Level.HIGH and t.assessment.questions_asked == 0


def test_session_emergency():
    ex = FakeExtractor({"he's outside banging on the door": {"present_now": Y}})
    t = RiskSession(ex).start("he's outside banging on the door")
    assert t.done and t.emergency and t.assessment.final_level == Level.CRITICAL


def test_session_low_risk_full_flow():
    ex = FakeExtractor({"he insults me": {"emotional_abuse": Y}})
    s = RiskSession(ex, max_questions=30)
    t = s.start("he insults me")
    n = 0
    while not t.done:
        t = s.reply("no"); n += 1
    assert t.assessment.final_level == Level.LOW
    assert t.assessment.worst_case_level == Level.LOW


def test_skipped_question_not_reasked():
    s = RiskSession(FakeExtractor({}))
    t = s.start("")
    first = t.question.id
    t = s.reply("I'd rather not say")
    assert t.question.id != first
    assert s.answers[first] == U


def test_parse_llm_json():
    raw = '```json\n{"strangulation": {"answer": "YES", "evidence": "x"}, "bogus": 1}\n```'
    out = parse_llm_json(raw, ["strangulation", "isolation"])
    assert out == {"strangulation": Y, "isolation": U}


def test_interpret_followup():
    assert interpret_followup("yes", "isolation", None) == {"isolation": Y}
    assert interpret_followup("nope", "isolation", None) == {"isolation": N}
    assert interpret_followup("I'm not sure", "isolation", None) == {"isolation": U}


def test_risk_cues_match_inflected_words():
    for msg in ["I was strangled last night", "I was choked", "I got punched and kicked",
                "I was threatened", "I'm being stalked", "I was raped", "I was beaten",
                "I was stabbed", "I got thrown down the stairs", "I passed out",
                "I'm being followed", "My ex-husband came back", "She attacked me"]:
        assert has_risk_cues(msg), msg


def test_risk_cues_skip_plain_finance_questions():
    for msg in ["What is a 401k?", "How do I open a Roth IRA?", "Best wallet app for budgeting?",
                "What is the standard tax deduction for 2025?", "How does compound interest work?"]:
        assert not has_risk_cues(msg), msg


def test_strangulation_disclosure_reaches_high():
    msg = "I was strangled last night"
    t = RiskSession(FakeExtractor({msg: {"strangulation": Y}})).process_message(msg)
    assert t.assessment.final_level == Level.HIGH


def test_disclosure_in_followup_is_not_lost():
    # short reply that isn't yes/no
    ex = FakeExtractor({"he strangled me": {"strangulation": Y}})
    assert interpret_followup("he strangled me", "isolation", ex) == {"strangulation": Y}
    # opens like a skip / a no, then discloses
    for msg in ["not sure if it counts but he grabbed my throat", "no, well, he choked me once"]:
        ex = FakeExtractor({msg: {"strangulation": Y}})
        assert interpret_followup(msg, "strangulation", ex) == {"strangulation": Y}
    # a plain no stays a no
    assert interpret_followup("no he never did that", "strangulation", FakeExtractor({})) == {"strangulation": N}


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS: {name}")
    print("All risk engine tests passed!")
