import re
from pathlib import Path

import pytest
from repo_layout import ADR_DIR

pytestmark = pytest.mark.unit

ADR_FILE = re.compile(r"^adr-(\d{3})-[a-z0-9]+(?:-[a-z0-9]+)*\.md$")
REQUIRED_SECTIONS = ("## Status", "## Context", "## Decision", "## Consequences")
STATUS = re.compile(r"^(Proposed|Accepted|Deprecated|Superseded by ADR-\d{3})$")


def adr_files() -> list[Path]:
    return sorted(p for p in ADR_DIR.glob("adr-*.md"))


def adr_number(path: Path) -> int:
    match = ADR_FILE.match(path.name)
    assert match, f"bad adr file name: {path.name}"
    return int(match.group(1))


def status_of(text: str) -> str:
    after = text.split("## Status", 1)[1].strip()
    return after.splitlines()[0].strip()


def test_planned_first_five_adrs_exist() -> None:
    assert {adr_number(p) for p in adr_files()} >= {1, 2, 3, 4, 5}


def test_adr_numbers_are_unique_and_have_no_gaps() -> None:
    numbers = [adr_number(p) for p in adr_files()]
    assert numbers == list(range(1, len(numbers) + 1))


@pytest.mark.parametrize("adr", adr_files(), ids=lambda p: p.name)
def test_adr_title_carries_its_number(adr: Path) -> None:
    first_line = adr.read_text(encoding="utf-8").splitlines()[0]
    assert first_line.startswith(f"# ADR-{adr_number(adr):03d}: ")


@pytest.mark.parametrize("adr", adr_files(), ids=lambda p: p.name)
def test_adr_has_required_sections_in_order(adr: Path) -> None:
    text = adr.read_text(encoding="utf-8")
    positions = [text.find(section) for section in REQUIRED_SECTIONS]
    assert -1 not in positions, f"missing sections in {adr.name}"
    assert positions == sorted(positions)


@pytest.mark.parametrize("adr", adr_files(), ids=lambda p: p.name)
def test_adr_status_is_a_known_value(adr: Path) -> None:
    assert STATUS.match(status_of(adr.read_text(encoding="utf-8")))


def test_adr_index_links_every_adr() -> None:
    index = (ADR_DIR / "README.md").read_text(encoding="utf-8")
    missing = [p.name for p in adr_files() if f"({p.name})" not in index]
    assert missing == []
