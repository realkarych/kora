from kora.api.exchange import ApiExchange
from kora.db.connection import Database
from kora.ir.json import JsonObject, parse_json_object
from tests.api.support import client_for
from tests.plugins.authentication.support import seed_case


async def openapi_document(database: Database, app: ApiExchange) -> JsonObject:
    personal = await seed_case(database, "schema")
    authorization = personal.request.authorization
    assert authorization is not None

    async with client_for(app) as client:
        response = await client.get(
            "/api/v1/openapi.json", headers={"Authorization": authorization}
        )

    assert response.status_code == 200
    return parse_json_object(response.json())


async def openapi_paths(database: Database, app: ApiExchange) -> JsonObject:
    schema = await openapi_document(database, app)
    paths = schema["paths"]
    assert isinstance(paths, dict)
    return paths
