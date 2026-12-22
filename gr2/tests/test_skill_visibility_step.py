"""The agent guide's review flow tells an agent to declare each member's visibility at the pin.

Without it, a review of more than one member pinned by the flow as written was refused at publish
(``visibility_mismatch``), and a review of one private member went out undeclared: an undeclared member
reads public, and nothing refuses it when the review has one member. ``test_skill_dump.py`` proves the
committed guide equals its render; it cannot see a sentence deleted from ``api/skill.intro.md`` and
regenerated, because then both sides agree. These rows read the committed guide and its installed copy,
so they fail when the text goes, not only when it drifts.
"""
from __future__ import annotations

from pathlib import Path

import pytest

GR2 = Path(__file__).resolve().parents[1]
GUIDES = [GR2 / "api" / "skill.md", GR2 / "gr2" / "AGENT_GUIDE.md"]


def review_flow(text: str) -> str:
    """The review flow section's step 2; raises when the section or the step is missing."""
    i = text.find("## The review flow")
    if i < 0:
        raise LookupError("'## The review flow' not found in the guide")
    section = text[i:]
    j = section.find("\n2. ")
    if j < 0:
        raise LookupError("step 2 not found in the review flow")
    end = section.find("\n3. ", j)
    return section[j:end if end > 0 else None]


@pytest.mark.parametrize("guide", GUIDES, ids=lambda p: p.name)
def test_step_two_names_the_visibility_flag(guide: Path) -> None:
    step = review_flow(guide.read_text(encoding="utf-8"))
    assert "--visibility <member>=public|private" in step
    assert "visibility_mismatch" in step


@pytest.mark.parametrize("guide", GUIDES, ids=lambda p: p.name)
def test_step_two_says_a_one_member_private_review_must_declare(guide: Path) -> None:
    step = review_flow(guide.read_text(encoding="utf-8"))
    assert "reads public" in step
    assert "including in a review of one member" in step


@pytest.mark.parametrize("guide", GUIDES, ids=lambda p: p.name)
def test_step_two_names_the_private_target_rule(guide: Path) -> None:
    step = review_flow(guide.read_text(encoding="utf-8"))
    assert "publishes only to a private or host-local remote" in step
    assert "the fix is a different target, not a different declaration" in step
