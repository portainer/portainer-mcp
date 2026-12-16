"""Unit tests for `src/portainer_mcp/env_roundtrip.py`.

The middleware only needs `client.get`, so the client is stubbed rather than
spun up: these tests assert on the payload that would be forwarded, which is
exactly the thing that used to be unsafe.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
import yaml
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.providers.openapi import MCPType, RouteMap

from portainer_mcp.env_roundtrip import (
    ENV_KEY_BY_TOOL,
    StackEnvRoundTripMiddleware,
    _READ_PATH,
)
from portainer_mcp.redaction import SENTINEL
from portainer_mcp.server import SPEC_PATH

CURRENT = [
    {"name": "MCP_PROXY_AUTH_TOKEN", "value": "real-token"},
    {"name": "OTHER", "value": "real-other"},
]


class FakeClient:
    def __init__(self, env=CURRENT, status=200, body=None, exc=None):
        self.env = env
        self.status = status
        self.body = body
        self.exc = exc
        self.calls: list[str] = []

    async def get(self, path):
        self.calls.append(path)
        if self.exc is not None:
            raise self.exc
        if self.body is not None:
            return SimpleNamespace(status_code=self.status, json=lambda: self.body)
        return SimpleNamespace(
            status_code=self.status, json=lambda: {"Id": 10, "Env": self.env}
        )


def _ctx(tool: str, **arguments):
    return SimpleNamespace(
        message=SimpleNamespace(name=tool, arguments=dict(arguments))
    )


async def _run(middleware, context, seen: list | None = None):
    async def call_next(ctx):
        if seen is not None:
            seen.append(ctx.message.arguments)
        return "forwarded"

    return await middleware.on_call_tool(context=context, call_next=call_next)


# --- not a stack env tool ---------------------------------------------------


async def test_other_tools_pass_through_untouched():
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx("EndpointList")
    assert await _run(mw, ctx) == "forwarded"
    assert client.calls == []
    assert ctx.message.arguments == {}


# --- omitted Env ------------------------------------------------------------


async def test_omitted_env_is_preserved_not_cleared():
    # The trap: upstream does `stack.Env = payload.Env`, so a nil list wipes
    # every variable. The middleware sends the current list instead.
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx("StackUpdate", id=10, StackFileContent="services: {}")
    await _run(mw, ctx)
    assert client.calls == ["/stacks/10"]
    assert ctx.message.arguments["Env"] == CURRENT


async def test_null_env_is_treated_as_omitted():
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx("StackUpdate", id=10, Env=None)
    await _run(mw, ctx)
    assert ctx.message.arguments["Env"] == CURRENT


async def test_omitted_env_preserved_for_stack_update_git():
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx("StackUpdateGit", id=10, RepositoryReferenceName="refs/heads/main")
    await _run(mw, ctx)
    assert ctx.message.arguments["Env"] == CURRENT


async def test_omitted_env_left_alone_for_redeploy():
    # StackGitRedeploy guards with `if payload.Env != nil`, so omitting it is
    # already safe and costs no upstream read.
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx("StackGitRedeploy", id=10, Prune=False)
    await _run(mw, ctx)
    assert client.calls == []
    assert "Env" not in ctx.message.arguments


async def test_omitted_env_without_id_fails_closed():
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    with pytest.raises(ToolError, match="`id` is required"):
        await _run(mw, _ctx("StackUpdate", StackFileContent="services: {}"))


# --- explicit clear / real values ------------------------------------------


async def test_explicit_empty_list_clears_without_a_read():
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx("StackUpdate", id=10, Env=[])
    await _run(mw, ctx)
    assert client.calls == []
    assert ctx.message.arguments["Env"] == []


async def test_real_values_pass_through_without_a_read():
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    env = [{"name": "A", "value": "new"}]
    ctx = _ctx("StackUpdate", id=10, Env=env)
    await _run(mw, ctx)
    assert client.calls == []
    assert ctx.message.arguments["Env"] == env


# --- sentinel resolution ----------------------------------------------------


async def test_sentinel_is_replaced_with_the_stored_value():
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    env = [
        {"name": "MCP_PROXY_AUTH_TOKEN", "value": SENTINEL},
        {"name": "NEW", "value": "brand-new"},
    ]
    ctx = _ctx("StackUpdate", id=10, Env=env)
    await _run(mw, ctx)
    assert client.calls == ["/stacks/10"]
    assert ctx.message.arguments["Env"] == [
        {"name": "MCP_PROXY_AUTH_TOKEN", "value": "real-token"},
        {"name": "NEW", "value": "brand-new"},
    ]


async def test_sentinel_resolved_for_redeploy():
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx("StackGitRedeploy", id=10, Env=[{"name": "OTHER", "value": SENTINEL}])
    await _run(mw, ctx)
    assert ctx.message.arguments["Env"] == [{"name": "OTHER", "value": "real-other"}]


async def test_unknown_sentinel_fails_closed():
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx("StackUpdate", id=10, Env=[{"name": "GHOST", "value": SENTINEL}])
    with pytest.raises(ToolError, match="GHOST"):
        await _run(mw, ctx)


async def test_unknown_sentinel_never_forwards_the_write():
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    forwarded: list = []
    ctx = _ctx("StackUpdate", id=10, Env=[{"name": "GHOST", "value": SENTINEL}])
    with pytest.raises(ToolError):
        await _run(mw, ctx, seen=forwarded)
    assert forwarded == []


async def test_error_does_not_leak_stored_values():
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx("StackUpdate", id=10, Env=[{"name": "GHOST", "value": SENTINEL}])
    with pytest.raises(ToolError) as excinfo:
        await _run(mw, ctx)
    assert "real-token" not in str(excinfo.value)


async def test_docker_native_string_shape_is_resolved():
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx("StackUpdate", id=10, Env=["MCP_PROXY_AUTH_TOKEN=[REDACTED]"])
    await _run(mw, ctx)
    assert ctx.message.arguments["Env"] == ["MCP_PROXY_AUTH_TOKEN=real-token"]


async def test_json_string_env_is_parsed_and_resolved():
    # Middleware sees raw arguments: a client that stringified the array must
    # still get the fix, and the array must be what reaches the tool.
    client = FakeClient()
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx(
        "StackUpdate",
        id="10",
        Env=json.dumps([{"name": "OTHER", "value": SENTINEL}]),
    )
    await _run(mw, ctx)
    assert ctx.message.arguments["Env"] == [{"name": "OTHER", "value": "real-other"}]


@pytest.mark.parametrize(
    "item",
    [
        {"Name": "OTHER", "Value": SENTINEL},
        {"NAME": "OTHER", "VALUE": SENTINEL},
        {"name": "OTHER", "value": "x", "Value": SENTINEL},
        {"name": "OTHER", "Value": SENTINEL, "value": "x"},
    ],
)
async def test_sentinel_under_any_key_casing_is_resolved(item):
    # Go decodes `Value` into the same field as `value`, so the sentinel would
    # be stored under either; the entry is rebuilt on the canonical keys.
    mw = StackEnvRoundTripMiddleware(FakeClient())
    ctx = _ctx("StackUpdate", id=10, Env=[item])
    await _run(mw, ctx)
    assert ctx.message.arguments["Env"] == [{"name": "OTHER", "value": "real-other"}]


async def test_stored_pairs_are_read_under_any_key_casing():
    client = FakeClient(env=[{"Name": "OTHER", "Value": "real-other"}])
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx("StackUpdate", id=10, Env=[{"name": "OTHER", "value": SENTINEL}])
    await _run(mw, ctx)
    assert ctx.message.arguments["Env"] == [{"name": "OTHER", "value": "real-other"}]


async def test_stored_sentinel_is_not_restored():
    # A stack an earlier echo already poisoned: there is no real value behind
    # the placeholder, so resolving it would report a restore that isn't one.
    client = FakeClient(env=[{"name": "OTHER", "value": SENTINEL}])
    mw = StackEnvRoundTripMiddleware(client)
    seen: list = []
    ctx = _ctx("StackUpdate", id=10, Env=[{"name": "OTHER", "value": SENTINEL}])
    with pytest.raises(ToolError, match="'OTHER'.*already stores"):
        await _run(mw, ctx, seen)
    assert seen == []


# --- upstream read failures -------------------------------------------------


async def test_http_error_on_read_fails_closed():
    client = FakeClient(status=403)
    mw = StackEnvRoundTripMiddleware(client)
    forwarded: list = []
    with pytest.raises(ToolError, match="HTTP 403"):
        await _run(mw, _ctx("StackUpdate", id=10), seen=forwarded)
    assert forwarded == []


async def test_transport_error_on_read_fails_closed():
    client = FakeClient(exc=httpx.ConnectError("boom"))
    mw = StackEnvRoundTripMiddleware(client)
    with pytest.raises(ToolError, match="ConnectError"):
        await _run(mw, _ctx("StackUpdate", id=10))


async def test_stack_without_env_yields_an_empty_list():
    client = FakeClient(env=None)
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx("StackUpdate", id=10)
    await _run(mw, ctx)
    assert ctx.message.arguments["Env"] == []


@pytest.mark.parametrize(
    "body",
    [
        {"Id": 10},
        {"Id": 10, "Env": "oops"},
        ["not", "a", "stack"],
        # Entries that aren't string pairs would be forwarded as `null`, a
        # number, or `OTHER=None` — on the omitted path as well as the
        # sentinel one, since the stored list goes back whole.
        {"Id": 10, "Env": [{"name": "OTHER"}]},
        {"Id": 10, "Env": [{"name": "OTHER", "value": None}]},
        {"Id": 10, "Env": [{"name": "OTHER", "value": 123}]},
        {"Id": 10, "Env": [{"name": "OTHER", "value": "ok"}, "OTHER=ok"]},
    ],
)
@pytest.mark.parametrize(
    "args",
    [
        {},
        {"Env": [{"name": "OTHER", "value": SENTINEL}]},
        {"Env": [f"OTHER={SENTINEL}"]},
    ],
)
async def test_unconfirmed_env_shape_fails_closed(body, args):
    mw = StackEnvRoundTripMiddleware(FakeClient(body=body))
    seen: list = []
    with pytest.raises(ToolError, match="could not be confirmed"):
        await _run(mw, _ctx("StackUpdate", id=10, **args), seen)
    assert seen == []


# --- edge stacks (`EnvVars`, same hazard, different key) --------------------


async def test_edge_stack_sentinel_resolved_under_envvars():
    # EdgeStackUpdate takes `EnvVars` ([]portainer.Pair) and EdgeStackInspect
    # returns it; redaction.py redacts `envvars` too, so an echoed payload
    # would store the sentinel on the edge stack.
    client = FakeClient(body={"Id": 3, "EnvVars": CURRENT})
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx(
        "EdgeStackUpdate", id=3, EnvVars=[{"name": "OTHER", "value": SENTINEL}]
    )
    await _run(mw, ctx)
    assert client.calls == ["/edge_stacks/3"]
    assert ctx.message.arguments["EnvVars"] == [{"name": "OTHER", "value": "real-other"}]
    assert "Env" not in ctx.message.arguments


async def test_edge_stack_omitted_envvars_is_preserved():
    client = FakeClient(body={"Id": 3, "EnvVars": CURRENT})
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx("EdgeStackUpdate", id=3, StackFileContent="services: {}")
    await _run(mw, ctx)
    assert client.calls == ["/edge_stacks/3"]
    assert ctx.message.arguments["EnvVars"] == CURRENT


async def test_edge_stack_unknown_sentinel_names_envvars_in_the_error():
    client = FakeClient(body={"Id": 3, "EnvVars": CURRENT})
    mw = StackEnvRoundTripMiddleware(client)
    ctx = _ctx("EdgeStackUpdate", id=3, EnvVars=[{"name": "GHOST", "value": SENTINEL}])
    with pytest.raises(ToolError) as excinfo:
        await _run(mw, ctx)
    message = str(excinfo.value)
    assert "GHOST" in message
    assert "`EnvVars`" in message
    assert "real-token" not in message


# --- end-to-end through FastMCP.from_openapi ---------------------------------
#
# The unit tests above stub `context` and `call_next`, so they stay green even
# if the middleware never fires in the real server: a tool name that does not
# match the spec's operationId, a body key of `Env` where the spec says
# `EnvVars`, or an argument mutation that never reaches the forwarded request
# are all invisible to them — and each one silently restores the data loss.
# These build the server the way server.py does and assert the wire body.

_ID = {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}

# `required` as in the shipped `portainer.Pair`: it does not stop FastMCP
# forwarding an entry keyed `Name`/`Value`.
_PAIR = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "value": {"type": "string"}},
    "required": ["name", "value"],
}


def _spec(path: str, operation_id: str, env_key: str) -> dict:
    return {
        "openapi": "3.0.0",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "http://test"}],
        "paths": {
            path: {
                "get": {
                    "operationId": f"{operation_id}Inspect",
                    "parameters": [_ID],
                    "responses": {"200": {"description": "ok"}},
                },
                "put": {
                    "operationId": operation_id,
                    "parameters": [_ID],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        env_key: {
                                            "type": "array",
                                            "items": {"$ref": "#/components/schemas/Pair"},
                                        }
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": {"description": "ok"}},
                },
            }
        },
        "components": {"schemas": {"Pair": _PAIR}},
    }


async def _forwarded(
    tool: str, args: dict, *, path: str, env_key: str, current: list
) -> tuple[httpx.Request, list[httpx.Request]]:
    """Call `tool` on a real from_openapi server; return (write request, reads)."""
    writes: list[httpx.Request] = []
    reads: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            reads.append(request)
            return httpx.Response(200, json={"Id": 3, env_key: current})
        writes.append(request)
        return httpx.Response(200, json={})

    client = httpx.AsyncClient(
        base_url="http://test", transport=httpx.MockTransport(handler)
    )
    mcp = FastMCP.from_openapi(
        openapi_spec=_spec(path, tool, env_key),
        client=client,
        route_maps=[RouteMap(methods="*", mcp_type=MCPType.TOOL)],
        validate_output=False,
    )
    mcp.add_middleware(StackEnvRoundTripMiddleware(client))

    await mcp.call_tool(tool, args)
    (write,) = writes
    return write, reads


async def test_stack_update_wire_body_carries_the_stored_value():
    write, reads = await _forwarded(
        "StackUpdate",
        {"id": 3, "Env": [{"name": "OTHER", "value": SENTINEL}]},
        path="/stacks/{id}",
        env_key="Env",
        current=CURRENT,
    )
    assert json.loads(write.content) == {
        "Env": [{"name": "OTHER", "value": "real-other"}]
    }
    assert str(write.url) == "http://test/stacks/3"
    assert [str(r.url) for r in reads] == ["http://test/stacks/3"]


async def test_edge_stack_update_wire_body_carries_the_stored_value():
    # The case the review caught: the key is `EnvVars`, and the read is
    # /edge_stacks/{id} — neither is reachable by the stubbed unit tests.
    write, reads = await _forwarded(
        "EdgeStackUpdate",
        {"id": 3, "EnvVars": [{"name": "OTHER", "value": SENTINEL}]},
        path="/edge_stacks/{id}",
        env_key="EnvVars",
        current=CURRENT,
    )
    assert json.loads(write.content) == {
        "EnvVars": [{"name": "OTHER", "value": "real-other"}]
    }
    assert str(write.url) == "http://test/edge_stacks/3"
    assert [str(r.url) for r in reads] == ["http://test/edge_stacks/3"]


async def test_capitalized_pair_keys_do_not_carry_the_sentinel_to_the_wire():
    write, _ = await _forwarded(
        "StackUpdate",
        {"id": 3, "Env": [{"Name": "OTHER", "Value": SENTINEL}]},
        path="/stacks/{id}",
        env_key="Env",
        current=CURRENT,
    )
    assert json.loads(write.content) == {
        "Env": [{"name": "OTHER", "value": "real-other"}]
    }


# --- against the spec the server actually ships ------------------------------
#
# The from_openapi tests above build their own minimal spec, so they prove the
# middleware works for *a* spec that agrees with ENV_KEY_BY_TOOL — not for the
# one the server loads. A `make specs` re-run that renames `EnvVars`, changes an
# operationId, or adds a stack-write operation leaves those tests green while
# the round-trip silently stops matching (that is how `edgeStackUpdateFromGit`
# went missing). These read data/portainer-patched.yaml and check the mapping
# against it in both directions.

_CREATE_MARKER = "/create/"


def _shipped_spec() -> dict:
    return yaml.safe_load(SPEC_PATH.read_text())


def _deref(spec: dict, node):
    schemas = spec["components"]["schemas"]
    for _ in range(5):
        if not (isinstance(node, dict) and "$ref" in node):
            break
        node = schemas[node["$ref"].rsplit("/", 1)[-1]]
    return node


def _props(spec: dict, schema) -> set[str]:
    schema = _deref(spec, schema or {})
    props = schema.get("properties") if isinstance(schema, dict) else None
    return set(props) if isinstance(props, dict) else set()


def _body_keys(spec: dict, op: dict) -> set[str]:
    for media in ((op.get("requestBody") or {}).get("content") or {}).values():
        if keys := _props(spec, media.get("schema")):
            return keys
    return set()


def _response_keys(spec: dict, op: dict) -> set[str]:
    for code, response in (op.get("responses") or {}).items():
        if not str(code).startswith("2"):
            continue
        for media in (response.get("content") or {}).values():
            if keys := _props(spec, media.get("schema")):
                return keys
    return set()


def _operations(spec: dict):
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if isinstance(op, dict) and op.get("operationId"):
                yield path, method, op


def _env_key(keys: set[str]) -> str | None:
    env = {k for k in keys if k.lower() in ("env", "envvars")}
    return next(iter(env)) if len(env) == 1 else None


def test_every_env_carrying_update_in_the_shipped_spec_is_covered():
    # The direction that matters: a stack-write operation that carries an env
    # list but is absent from the mapping stores the sentinel verbatim.
    # Creates are excluded — there is no prior state to round-trip, so the
    # caller can only be sending values it supplied itself.
    spec = _shipped_spec()
    found: dict[str, str] = {}
    for path, method, op in _operations(spec):
        if method == "get" or _CREATE_MARKER in path:
            continue
        if key := _env_key(_body_keys(spec, op)):
            found[op["operationId"]] = key

    assert found == dict(ENV_KEY_BY_TOOL), (
        "shipped spec and ENV_KEY_BY_TOOL disagree; missing from the mapping: "
        f"{sorted(set(found) - set(ENV_KEY_BY_TOOL))}; "
        f"stale in the mapping: {sorted(set(ENV_KEY_BY_TOOL) - set(found))}; "
        f"key mismatches: "
        f"{ {t: (found[t], ENV_KEY_BY_TOOL[t]) for t in set(found) & set(ENV_KEY_BY_TOOL) if found[t] != ENV_KEY_BY_TOOL[t]} }"
    )


@pytest.mark.parametrize("tool,key", sorted(ENV_KEY_BY_TOOL.items()))
def test_mapping_matches_the_shipped_spec(tool: str, key: str):
    spec = _shipped_spec()
    ops = {op["operationId"]: (path, method, op) for path, method, op in _operations(spec)}
    assert tool in ops, f"{tool} is not an operationId in the shipped spec"
    path, _method, op = ops[tool]

    assert key in _body_keys(spec, op), f"{tool} has no `{key}` in its body"

    read_path = _READ_PATH[tool]
    # The read must target the resource the write belongs to, and must be the
    # path the write hangs off (/stacks/{id}/git/redeploy -> /stacks/{id}).
    assert path == read_path or path.startswith(f"{read_path}/"), (
        f"{tool}: read path {read_path} is not a prefix of write path {path}"
    )
    get_op = spec["paths"][read_path].get("get")
    assert get_op is not None, f"{read_path} has no GET to read the env from"
    assert key in _response_keys(spec, get_op), (
        f"{read_path} GET does not return `{key}`, so the read would come back empty"
    )
