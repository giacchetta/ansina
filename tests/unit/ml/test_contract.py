from __future__ import annotations

import json
from pathlib import Path

from ansina.ml.contract import (
    SCHEMA_PATH,
    SCHEMA_VERSION,
    contract_key,
    publish_contract_schema,
)


class _FakeStorage:
    """Mirrors `tests/unit/heart/eval/test_publish.py`'s own `_FakeStorage` double,
    narrowed to just `upload` — `publish_contract_schema` never lists anything.
    """

    def __init__(self) -> None:
        self.uploads: list[tuple[Path, str]] = []

    def upload(self, local_path: Path, key: str) -> None:
        self.uploads.append((local_path, key))

    def existing_keys(self, prefix: str) -> frozenset[str]:
        raise AssertionError(
            "publish_contract_schema must never list existing keys — unlike a "
            "bench/soak item, the contract schema is always re-uploaded"
        )


def test_contract_key_uses_the_default_schema_version() -> None:
    assert contract_key() == f"_contract/corpus-schema-v{SCHEMA_VERSION}.json"


def test_contract_key_accepts_an_explicit_version() -> None:
    assert contract_key(2) == "_contract/corpus-schema-v2.json"


def test_publish_contract_schema_uploads_the_default_path_and_key() -> None:
    storage = _FakeStorage()

    publish_contract_schema(storage)

    assert storage.uploads == [(SCHEMA_PATH, contract_key())]


def test_publish_contract_schema_accepts_overrides(tmp_path: Path) -> None:
    storage = _FakeStorage()
    custom_path = tmp_path / "custom-schema.json"

    publish_contract_schema(storage, schema_path=custom_path, schema_version=2)

    assert storage.uploads == [(custom_path, "_contract/corpus-schema-v2.json")]


# --- the markdown and its JSON mirror are one contract -----------------------------

_REPO = Path(__file__).resolve().parents[3]


def test_the_committed_mirror_is_the_current_schema_version() -> None:
    mirror = json.loads((_REPO / SCHEMA_PATH).read_text())

    assert mirror["schema_version"] == SCHEMA_VERSION
    assert SCHEMA_PATH.name == f"corpus-schema-v{SCHEMA_VERSION}.json"
    assert str(SCHEMA_VERSION) in mirror["changelog"]


def test_the_markdown_contract_names_the_same_version_and_mirror() -> None:
    markdown = (_REPO / "docs/ml/corpus-contract.md").read_text()

    assert markdown.startswith(
        f"# Heart corpus contract — `schema_version: {SCHEMA_VERSION}`"
    )
    assert f"`{SCHEMA_PATH.name}`" in markdown


def test_both_documents_describe_the_same_opencode_events() -> None:
    """The fields #101 added are in the markdown and the JSON, so neither can
    be updated without the other.
    """
    markdown = (_REPO / "docs/ml/corpus-contract.md").read_text()
    family = json.loads((_REPO / SCHEMA_PATH).read_text())["families"]["opencode_event"]

    day_close = family["event_specific_fields"]["day_close"]
    assert set(day_close) == {
        "day",
        "outcome",
        "detail",
        "handoff_run_id",
        "compact_seconds",
    }
    for field in day_close:
        assert f"`{field}`" in markdown
    assert "origin" in family["event_specific_fields"]["submitted"]
    assert "`origin`" in markdown
    assert "day_close" in family["fields"]["event"]
    assert '`"day_close"`' in markdown
