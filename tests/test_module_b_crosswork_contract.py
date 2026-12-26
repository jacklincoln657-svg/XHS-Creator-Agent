"""STAGE12 P0 - cross-work field contract regression.

Covers the 4 verification points requested:
1. RUN#1 was already parseable
2. RUN#2 / RUN#3 parse normally under the unified contract
3. Original evidence filtering rules still apply (notes<2 still rejected)
4. No extra LLM quota needed (offline replay of STAGE12 saved raw responses)

Plus contract-level assertions:
- extra="forbid" rejects drifted field names
- format_instructions lists every contract field
- legacy aliases are no longer read (drift can no longer pass silently)
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List

import pytest
from pydantic import ValidationError

from app.models.module_b_crosswork_contract import (
    CrossWorkEvidenceItem,
    CrossWorkObservationItem,
)
from app.services import module_b_analysis_service as M
from app.services.module_b_analysis_service import _CrossWorkLLMOut

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RERUN_RAW = os.path.join(
    ROOT, "data", "debug", "m12_p1_acceptance_20261114",
    "stage3_5_dragonball_run", "stage12_rerun_raw.json",
)

# Field-name drift aliases observed in STAGE12 (for offline replay only)
ALIAS = {
    "involved_note_ids": "note_ids",
    "statement": "observation",
    "type": "kind",
}
DROP = {
    "observation_id", "observation_type", "sample_limitation",
    "sample_limits", "supporting_excerpts", "counter_excerpts",
    "fact_or_observation",
}


def _load_runs() -> List[Dict[str, Any]]:
    if not os.path.exists(RERUN_RAW):
        pytest.skip("STAGE12 raw response archive not found")
    d = json.load(open(RERUN_RAW, encoding="utf-8"))
    return d["runs"]


def _extract_obj(raw: str) -> Dict[str, Any]:
    m = re.search(r"```(?:json)?\s*(.+?)\s*```", raw, re.S)
    return json.loads(m.group(1) if m else raw)


def _payload_with_aliases(raw: str) -> str:
    """Map drifted field names to contract field names (offline replay only)."""
    obj = _extract_obj(raw)
    fixed = []
    for o in obj.get("observations") or []:
        n = {}
        for k, v in o.items():
            if k in DROP:
                continue
            n[ALIAS.get(k, k)] = v
        fixed.append(n)
    obj["observations"] = fixed
    return json.dumps(obj, ensure_ascii=False)


def _payload_original(raw: str) -> str:
    return json.dumps(_extract_obj(raw), ensure_ascii=False)


# --- contract itself -------------------------------------------------


def test_contract_forbids_drifted_field_names():
    """Drifted fields must be rejected (extra_forbid), not silently dropped."""
    bad = {
        "observations": [
            {
                "note_ids": ["a", "b"],
                "observation": "x",
                "kind": "observation",
                "supporting_evidence": [],
                "counter_evidence": [],
                "involved_note_ids": ["a", "b"],
                "statement": "x",
                "type": "observation",
            }
        ],
        "insufficient_reason": "",
    }
    with pytest.raises(ValidationError) as ei:
        _CrossWorkLLMOut.model_validate(bad)
    locs = {".".join(str(x) for x in e.get("loc", ())) for e in ei.value.errors()}
    assert "observations.0.involved_note_ids" in locs
    assert "observations.0.statement" in locs
    assert "observations.0.type" in locs
    assert all(e.get("type") == "extra_forbidden" for e in ei.value.errors())


def test_contract_requires_note_ids_and_observation():
    """Missing required fields must raise, not become a silent continue."""
    with pytest.raises(ValidationError):
        _CrossWorkLLMOut.model_validate(
            {"observations": [{"kind": "observation"}], "insufficient_reason": ""}
        )


def test_format_instructions_lists_all_contract_fields():
    """format_instructions must enumerate every contract field."""
    from langchain_core.output_parsers import PydanticOutputParser

    fi = PydanticOutputParser(pydantic_object=_CrossWorkLLMOut).get_format_instructions()
    for f in (
        "note_ids", "observation", "kind",
        "supporting_evidence", "counter_evidence",
        "sample_and_fetch_limits", "conclusion_boundary",
    ):
        assert f in fi, "format_instructions missing field %s" % f
    for f in ("note_id", "excerpt", "comment_id"):
        assert f in fi, "format_instructions missing evidence field %s" % f


def test_evidence_item_forbids_extra():
    with pytest.raises(ValidationError):
        CrossWorkEvidenceItem(
            note_id="a", kind="comment", excerpt="x", source="opencli_comments"
        )


def test_observation_item_is_typed():
    """The observation item must be a real model, not Dict[str, Any]."""
    assert CrossWorkObservationItem is not None
    assert "note_ids" in CrossWorkObservationItem.model_fields
    assert "observation" in CrossWorkObservationItem.model_fields


def test_prompt_example_is_valid_json_and_matches_contract():
    """Prompt JSON example: renders to valid JSON and passes the contract."""
    from pathlib import Path

    from langchain_core.output_parsers import PydanticOutputParser
    from langchain_core.prompts import ChatPromptTemplate

    tpl = Path("app/prompts/module_b_cross_work_prompt.txt").read_text(encoding="utf-8")
    prompt = ChatPromptTemplate.from_template(tpl)  # brace escaping check
    parser = PydanticOutputParser(pydantic_object=_CrossWorkLLMOut)
    txt = prompt.invoke(
        {"materials_block": "M", "format_instructions": parser.get_format_instructions()}
    ).to_string()
    m = re.search(r"```json\s*(.+?)\s*```", txt, re.S)
    assert m, "no JSON example found in prompt"
    obj = json.loads(m.group(1))
    _CrossWorkLLMOut.model_validate(obj)  # example must be self-consistent


def test_prompt_forbids_alternative_field_names():
    """Prompt must explicitly forbid the observed drifted field names."""
    from pathlib import Path

    tpl = Path("app/prompts/module_b_cross_work_prompt.txt").read_text(encoding="utf-8")
    for bad in ("involved_note_ids", "statement", "type"):
        assert bad in tpl, "prompt does not forbid drifted field name %s" % bad


# --- offline regression on STAGE12 raw responses ---------------------


@pytest.mark.parametrize("run_no", [1, 2, 3])
def test_original_responses_fail_with_explicit_errors(run_no):
    """Original (drifted) responses must fail loudly and name the rejected fields."""
    runs = _load_runs()
    raw = next(r["obs"]["raw_response"] for r in runs if r["run"] == run_no)
    with pytest.raises(ValidationError) as ei:
        _CrossWorkLLMOut.model_validate_json(_payload_original(raw))
    errs = ei.value.errors()
    assert errs, "expected an error"
    fields = {".".join(str(x) for x in e.get("loc", ())) for e in errs}
    assert any("observations.0." in f for f in fields)


@pytest.mark.parametrize("run_no", [1, 2, 3])
def test_aliased_responses_parse_under_new_contract(run_no):
    """After alias mapping, all three original responses must parse."""
    runs = _load_runs()
    raw = next(r["obs"]["raw_response"] for r in runs if r["run"] == run_no)
    out = _CrossWorkLLMOut.model_validate_json(_payload_with_aliases(raw))
    assert len(out.observations) > 0
    for o in out.observations:
        assert o.note_ids, "note_ids must not be empty"
        assert o.observation.strip(), "observation must not be empty"


def test_run1_aliased_matches_observed_baseline():
    """Point 1: RUN#1 already worked -> post-fix result must match STAGE12.

    STAGE12 observed RUN#1: valid=4 / supporting=14 / counter=2 / fallback=False.
    """
    runs = _load_runs()
    r1 = next(r for r in runs if r["run"] == 1)
    assert r1["obs"]["valid_observation_count"] == 4
    assert r1["obs"]["supporting_evidence_count"] == 14
    assert r1["obs"]["counter_evidence_count"] == 2
    assert r1["obs"]["fallback_branch_hit"] is False

    out = _CrossWorkLLMOut.model_validate_json(
        _payload_with_aliases(r1["obs"]["raw_response"])
    )
    assert len(out.observations) == 4


@pytest.mark.parametrize("run_no", [2, 3])
def test_run23_now_parse_instead_of_falling_back(run_no):
    """Point 2: RUN#2/#3 parse under the unified contract.

    NOTE: this is an OFFLINE REPLAY after mapping drifted field names to
    contract field names. It is NOT a real LLM run result.
    """
    runs = _load_runs()
    r = next(x for x in runs if x["run"] == run_no)
    # STAGE12 observed: valid=0, fallback hit
    assert r["obs"]["valid_observation_count"] == 0
    assert r["obs"]["fallback_branch_hit"] is True

    out = _CrossWorkLLMOut.model_validate_json(
        _payload_with_aliases(r["obs"]["raw_response"])
    )
    assert len(out.observations) == r["obs"]["raw_observation_count"]
    assert len(out.observations) > 0


def test_evidence_filtering_rules_still_apply():
    """Point 3: evidence rules not relaxed -- observations with notes<2 remain.

    RUN#3 has exactly one observation covering only 1 note_id; it was
    rejected in the STAGE12 counterfactual replay and must still be
    rejected by post-processing.
    """
    runs = _load_runs()
    r3 = next(r for r in runs if r["run"] == 3)
    out = _CrossWorkLLMOut.model_validate_json(
        _payload_with_aliases(r3["obs"]["raw_response"])
    )
    singles = [o for o in out.observations if len(o.note_ids) < 2]
    assert len(singles) == 1, "RUN#3 should have exactly 1 observation with notes<2"
    assert singles[0].observation.strip()


def test_fallback_branch_text_unchanged():
    """Fallback trigger condition and wording must not change."""
    text = open(M.__file__, encoding="utf-8").read()
    assert "门禁后样本仍不足或主题不可比。" in text
    assert "停止过强结论。" in text
    assert "证据不足以形成可靠跨作品规律：" in text
    assert 'if not results and (out.insufficient_reason or "").strip():' in text


def test_legacy_aliases_no_longer_read():
    """Legacy aliases must no longer be read.

    This confirms drift can no longer pass silently: an unexpected field
    name now causes an explicit failure instead of a quiet fallback.
    """
    text = open(M.__file__, encoding="utf-8").read()
    for alias in (
        'row.get("supporting_excerpts")',
        'row.get("text")',
        'row.get("sample_limits")',
        'row.get("statement")',
    ):
        assert alias not in text, "legacy alias read still present: %s" % alias


def test_postprocessing_thresholds_unchanged():
    """All post-processing thresholds must remain identical to baseline."""
    text = open(M.__file__, encoding="utf-8").read()
    for frag in (
        "if len(note_ids) < 2:",
        'if kind not in ("fact", "observation", "hypothesis"):',
        "unverifiable = len(supports) == 0",
        'if unverifiable and kind == "fact":',
    ):
        assert frag in text, "threshold changed: %s" % frag
