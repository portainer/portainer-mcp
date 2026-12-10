"""`JsonBodyDirector`: a declared JSON body goes out as `{}` when no body
arguments are supplied; routes without a body, and operations in
`NO_EMPTY_BODY_OPERATIONS`, keep sending nothing."""

from __future__ import annotations

import asyncio
import json
import logging
import os

import httpx
import pytest
import yaml
from fastmcp import FastMCP
from fastmcp.server.providers.openapi import (
    MCPType,
    OpenAPIProvider,
    OpenAPITool,
    RouteMap,
)

from portainer_mcp import json_body
from portainer_mcp.server import SPEC_PATH, build_server

_ID = {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}

_SPEC = {
    "openapi": "3.0.0",
    "info": {"title": "t", "version": "1"},
    "servers": [{"url": "http://test"}],
    "paths": {
        "/stacks/{id}/git/redeploy": {
            "put": {
                "operationId": "redeploy",
                "parameters": [_ID],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {"Prune": {"type": "boolean"}},
                            }
                        }
                    },
                },
                "responses": {"200": {"description": "ok"}},
            },
        },
        "/stacks/{id}/git": {
            "post": {
                "operationId": "update_git",
                "parameters": [_ID],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/GitPayload"}
                        }
                    },
                },
                "responses": {"200": {"description": "ok"}},
            },
        },
        "/stacks/{id}/update": {
            "put": {
                # Excluded: its handler replaces stored settings with the body.
                "operationId": "StackUpdateGit",
                "parameters": [_ID],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {"Prune": {"type": "boolean"}},
                            }
                        }
                    },
                },
                "responses": {"200": {"description": "ok"}},
            },
        },
        "/stacks/{id}/start": {
            "post": {
                "operationId": "start",
                "parameters": [_ID],
                "responses": {"200": {"description": "ok"}},
            },
        },
    },
    "components": {
        "schemas": {
            "GitPayload": {
                "type": "object",
                "properties": {
                    "AutoUpdate": {"$ref": "#/components/schemas/AutoUpdate"}
                },
            },
            "AutoUpdate": {
                "type": "object",
                "properties": {"Interval": {"type": "string"}},
            },
        }
    },
}


async def _call(name: str, args: dict) -> httpx.Request:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    client = httpx.AsyncClient(
        base_url="http://test", transport=httpx.MockTransport(handler)
    )
    mcp = FastMCP.from_openapi(
        openapi_spec=_SPEC,
        client=client,
        route_maps=[RouteMap(methods="*", mcp_type=MCPType.TOOL)],
        validate_output=False,
    )
    assert await json_body.install(mcp) == 2  # redeploy, update_git
    await mcp.call_tool(name, args)
    (request,) = seen
    return request


async def test_no_body_args_sends_empty_json_object():
    request = await _call("redeploy", {"id": 1})
    assert request.content == b"{}"
    assert request.headers["content-type"] == "application/json"


async def test_supplied_body_args_are_sent_unchanged():
    request = await _call("redeploy", {"id": 1, "Prune": False})
    assert json.loads(request.content) == {"Prune": False}


async def test_route_without_request_body_still_sends_nothing():
    request = await _call("start", {"id": 1})
    assert request.content == b""
    assert "content-type" not in request.headers


async def test_excluded_operation_sends_no_body():
    request = await _call("StackUpdateGit", {"id": 1})
    assert request.content == b""
    assert "content-type" not in request.headers


async def test_ref_body_schema_sends_empty_json_object():
    # A `$ref` body schema makes the tool's input schema carry `$defs`, so
    # FastMCP's DereferenceRefsMiddleware hands `mcp.list_tools()` a copy.
    # The tool `call_tool` runs must still be the patched one.
    request = await _call("update_git", {"id": 1})
    assert request.content == b"{}"
    assert request.headers["content-type"] == "application/json"


_SERVER_LOGGERS = (
    "portainer_mcp",
    "fastmcp",
    "httpx",
    "uvicorn",
    "uvicorn.access",
    "uvicorn.error",
)


@pytest.fixture
def real_server_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("PORTAINER_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("PORTAINER_URL", "http://localhost")
    monkeypatch.setenv("PORTAINER_API_KEY", "dummy")
    # build_server() rewires these loggers; put them back for later tests.
    saved = {
        name: (log.handlers[:], log.level, log.propagate)
        for name in _SERVER_LOGGERS
        for log in [logging.getLogger(name)]
    }
    yield
    for name, (handlers, level, propagate) in saved.items():
        log = logging.getLogger(name)
        log.handlers[:] = handlers
        log.setLevel(level)
        log.propagate = propagate


async def _provider_tools(mcp: FastMCP) -> list[OpenAPITool]:
    return [
        tool
        for provider in mcp.providers
        if isinstance(provider, OpenAPIProvider)
        for tool in await provider.list_tools()
    ]


def test_excluded_operations_snapshot():
    # Changing this set needs a handler audit; see NO_EMPTY_BODY_OPERATIONS.
    assert json_body.NO_EMPTY_BODY_OPERATIONS == {
        "AddonConfigUpdate",
        "AddonStoreConfigUpdate",
        "AllowListUpdate",
        "DefaultRegistryUpdate",
        "EdgeGroupUpdate",
        "EdgeJobUpdate",
        "EndpointSettingsUpdate",
        "EndpointUpdate",
        "GitOpsSourcesUpdateAccess",
        "KubernetesNamespacesToggleSystem",
        "SetDebugLogStatus",
        "StackUpdate",
        "StackUpdateGit",
        "UpdateAlertRuleGroups",
        "UpdateAlertingSettings",
        "UpdateAzureBlobSettings",
        "UpdateKubernetesServiceAccountImagePullSecrets",
        "UpdateLocalBackupSettings",
        "UpdateS3Settings",
        "WebhookUpdate",
        "edgeStackUpdateFromGit",
        "endpointRegistryAccess",
    }


def test_excluded_operations_are_json_body_operations_in_the_spec():
    spec = yaml.safe_load(SPEC_PATH.read_text())
    shared = spec["components"].get("requestBodies", {})

    def body(op: dict) -> dict:
        body = op.get("requestBody", {})
        ref = body.get("$ref", "")
        return shared[ref.rsplit("/", 1)[-1]] if ref else body

    json_body_ops = {
        op["operationId"]
        for item in spec["paths"].values()
        for op in item.values()
        if isinstance(op, dict) and "application/json" in body(op).get("content", {})
    }
    assert sorted(json_body.NO_EMPTY_BODY_OPERATIONS - json_body_ops) == []


def _check_real_server(must_patch: tuple[str, ...]) -> set[str]:
    """Return the names of the JSON-body tools."""
    mcp = build_server()
    tools = asyncio.run(_provider_tools(mcp))
    with_body = {t.name: t for t in tools if json_body._declares_json_body(t._route)}
    assert set(must_patch) <= with_body.keys()
    patched = {
        name
        for name, t in with_body.items()
        if isinstance(t._director, json_body.JsonBodyDirector)
    }
    assert patched == with_body.keys() - json_body.NO_EMPTY_BODY_OPERATIONS
    # `call_tool` runs the `select` wrapper's parent: it must be the patched
    # provider tool, not a copy.
    for name in must_patch:
        resolved = asyncio.run(mcp.get_tool(name))
        assert resolved.parent_tool is with_body[name]
    return set(with_body)


def test_real_server_patches_every_json_body_tool(real_server_env):
    _check_real_server(("StackGitRedeploy", "SettingsUpdate"))


def test_all_profiles_server_skips_only_excluded_tools(real_server_env, monkeypatch):
    monkeypatch.setenv("PORTAINER_PROFILES", "ALL")
    with_body = _check_real_server(("StackGitRedeploy", "SettingsUpdate"))
    # ALL exposes every excluded operation, so the skip is exercised in full.
    assert json_body.NO_EMPTY_BODY_OPERATIONS <= with_body


def _recording_install(monkeypatch) -> list[int]:
    results: list[int] = []
    original = json_body.install

    async def recording(mcp: FastMCP) -> int:
        results.append(await original(mcp))
        return results[-1]

    monkeypatch.setattr(json_body, "install", recording)
    return results


def test_read_only_server_boots_with_no_json_body_tools(real_server_env, monkeypatch):
    monkeypatch.setenv("PORTAINER_READ_ONLY", "1")
    results = _recording_install(monkeypatch)
    build_server()
    assert results == [0]


def test_read_write_server_refuses_to_start_if_nothing_is_patched(
    real_server_env, monkeypatch
):
    async def patch_nothing(mcp: FastMCP) -> int:
        return 0

    monkeypatch.setattr(json_body, "install", patch_nothing)
    with pytest.raises(RuntimeError, match="reached no tools"):
        build_server()
