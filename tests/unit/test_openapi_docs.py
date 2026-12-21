"""/docs is the demo's second front door: its guide and examples must work.

Walks the generated OpenAPI schema, so an endpoint added later without an
example fails here. Needs no database or Redis.
"""

import json
from typing import Any

import pytest
from pydantic import SecretStr

from ledger.api.docs import EXAMPLES_BY_MODEL
from ledger.config import Settings
from ledger.main import create_app

DEMO_KEY = "sk_demo_" + "x" * 32


def openapi(demo_api_key: str | None = DEMO_KEY) -> dict[str, Any]:
    settings = Settings(
        database_url="postgresql+psycopg://u:p@unused/db",
        rate_limit_enabled=False,
        demo_api_key=None if demo_api_key is None else SecretStr(demo_api_key),
    )
    schema: dict[str, Any] = create_app(settings).openapi()
    return schema


def operations(schema: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (method.upper(), path, op)
        for path, ops in schema["paths"].items()
        for method, op in ops.items()
    ]


def test_every_request_body_has_a_pre_filled_example() -> None:
    with_body = [
        (method, path, op["requestBody"])
        for method, path, op in operations(openapi())
        if "requestBody" in op
    ]
    assert len(with_body) == 5, with_body  # accounts, authorize, capture, refund, void
    for method, path, body in with_body:
        examples = body["content"]["application/json"].get("examples")
        assert examples, f"{method} {path} has no example body"


@pytest.mark.parametrize(
    ("model", "examples"), EXAMPLES_BY_MODEL, ids=[m.__name__ for m, _ in EXAMPLES_BY_MODEL]
)
def test_every_example_is_accepted_by_its_model(model: Any, examples: dict[str, Any]) -> None:
    """A pre-filled body that the API itself would refuse is worse than none.
    Validated from JSON, as a request is (strict ints: 50000, never 50000.0)."""
    for example in examples.values():
        model.model_validate_json(json.dumps(example["value"]))  # raises if refused


def test_the_idempotency_key_is_never_pre_filled() -> None:
    """Every visitor shares the demo merchant: a fixed example key would make
    strangers replay each other's stored responses (see ledger/api/docs.py)."""
    seen = 0
    for _, _, op in operations(openapi()):
        for param in op.get("parameters", []):
            if param["name"] == "Idempotency-Key":
                seen += 1
                assert "example" not in param and "examples" not in param
                assert "example" not in param["schema"] and "examples" not in param["schema"]
                assert "new UUID" in param["description"]
    assert seen == 4  # authorize, capture, refund, void


def test_every_path_id_says_where_it_comes_from() -> None:
    for method, path, op in operations(openapi()):
        for param in op.get("parameters", []):
            if param["in"] == "path":
                assert param.get("description"), f"{method} {path}: {param['name']}"


def test_the_guide_is_at_the_top_of_the_docs() -> None:
    text = openapi()["info"]["description"]
    assert "## Start here: steps 1-6" in text
    for step in range(1, 7):
        assert f"\n{step}. **" in text, f"step {step} missing"
    assert "(/playground)" in text
    assert "github.com" in text


def test_the_guide_names_the_demo_key_only_when_one_is_configured() -> None:
    assert f"`{DEMO_KEY}`" in openapi(DEMO_KEY)["info"]["description"]
    without = openapi(None)["info"]["description"]
    assert "sk_" not in without
    assert "paste a merchant API key" in without
