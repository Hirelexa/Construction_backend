"""The API documentation has to build: a route registered twice breaks /openapi.json for everyone."""

from collections import Counter

from app.main import create_app


def test_every_operation_in_the_api_docs_has_its_own_id() -> None:
    schema = create_app().openapi()  # a duplicated operation id is a warning, and warnings fail
    ids = [
        operation["operationId"]
        for path in schema["paths"].values()
        for operation in path.values()
        if isinstance(operation, dict) and "operationId" in operation
    ]
    assert ids
    assert [i for i, count in Counter(ids).items() if count > 1] == []
