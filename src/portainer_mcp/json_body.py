"""Send `{}` instead of no body when a route declares a JSON request body.

FastMCP's `RequestDirector` builds the request body only from body-located
tool arguments, so a write tool whose body fields are all optional sends *no*
request body when the model supplies none. Portainer decodes payloads with a
bare `json.Decoder`, which rejects an empty body with `400 Invalid request
payload: EOF` — so a "redeploy as configured" `StackGitRedeploy` could never
succeed without a decoy field. Routes without a declared body are untouched,
and so are the operations in `NO_EMPTY_BODY_OPERATIONS`.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP
from fastmcp.server.providers.openapi import OpenAPIProvider, OpenAPITool
from fastmcp.utilities.openapi.director import RequestDirector
from fastmcp.utilities.openapi.models import HTTPRoute

# These handlers replace stored settings with the body, so `{}` wipes them
# (e.g. StackUpdateGit clears the branch, env vars, auto-update and Git
# credentials). They keep the stock director: a bare call sends no body and
# fails with 400 instead. Source: audit of Portainer EE 2.45.5 handlers.
# Re-audit when the spec adds JSON-body operations. A test fails if a name
# here is renamed or removed from the spec. AddonInstall is not listed: its
# handler skips decoding an empty body, so a bare call already acts as `{}`.
NO_EMPTY_BODY_OPERATIONS: frozenset[str] = frozenset(
    {
        # Stacks and environments (DOCKER, KUBERNETES)
        "StackUpdate",
        "StackUpdateGit",
        "EndpointUpdate",
        "EndpointSettingsUpdate",
        "endpointRegistryAccess",
        # GitOps and Kubernetes
        "GitOpsSourcesUpdateAccess",
        "UpdateKubernetesServiceAccountImagePullSecrets",
        "KubernetesNamespacesToggleSystem",  # demotes a system namespace
        # Settings (BASE)
        "DefaultRegistryUpdate",
        # Edge (EDGE)
        "edgeStackUpdateFromGit",
        "EdgeGroupUpdate",
        "EdgeJobUpdate",
        # Backups (ADMIN)
        "UpdateAzureBlobSettings",
        "UpdateLocalBackupSettings",
        "UpdateS3Settings",
        # Add-ons, alerting, webhooks, support (ALL only)
        "AddonConfigUpdate",
        "AddonStoreConfigUpdate",
        "AllowListUpdate",
        "UpdateAlertRuleGroups",
        "UpdateAlertingSettings",  # borderline: writes a blank record
        "SetDebugLogStatus",
        "WebhookUpdate",
    }
)


class JsonBodyDirector(RequestDirector):
    def _unflatten_arguments(
        self, route: HTTPRoute, flat_args: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], Any]:
        path, query, headers, cookies, body = super()._unflatten_arguments(
            route, flat_args
        )
        if body is None and _declares_json_body(route):
            body = {}
        return path, query, headers, cookies, body


def _declares_json_body(route: HTTPRoute) -> bool:
    content = route.request_body.content_schema if route.request_body else {}
    return any(
        media.split(";")[0].strip().lower() == "application/json"
        for media in content
    )


async def install(mcp: FastMCP) -> int:
    """Point every OpenAPI tool that declares a JSON body, except those in
    `NO_EMPTY_BODY_OPERATIONS`, at a `JsonBodyDirector`; returns how many.

    FastMCP creates the tools eagerly inside `from_openapi` and hands each one
    the provider's director at construction, so there is no hook to supply a
    director up front — swap it on the tools afterwards. Read the tools from
    the `OpenAPIProvider`, not `mcp.list_tools()`: the server's list path runs
    middleware and transforms that return copies (DereferenceRefsMiddleware
    copies every tool whose schema has `$ref`s), and a swap on a copy never
    reaches the tool that `call_tool` runs.
    """
    tools = [
        tool
        for provider in mcp.providers
        if isinstance(provider, OpenAPIProvider)
        for tool in await provider.list_tools()
        if isinstance(tool, OpenAPITool)
        and _declares_json_body(tool._route)
        and tool._route.operation_id not in NO_EMPTY_BODY_OPERATIONS
    ]
    for tool in tools:
        tool._director = JsonBodyDirector(tool._director._spec)
    return len(tools)
