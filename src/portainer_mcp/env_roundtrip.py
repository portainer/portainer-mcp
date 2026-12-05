"""Make stack env writes survive the redaction that hides them on reads.

`redaction.py` replaces every env value with `[REDACTED]` on the way *out*.
Portainer's stack update handlers replace the whole env list on the way *in*:

    stack.Env = payload.Env        # api/http/handler/stacks/stack_update.go
    stack.Env = payload.Env        # .../stack_update_git.go

so a caller that has only ever seen the sentinel has no safe payload:

* omit `Env`      -> Go decodes nil -> the env list is cleared, and any
                     `${VAR}` in the compose file deploys as an empty string;
* echo `Env` back -> the literal string `[REDACTED]` is stored and deployed,
                     which looks like success and is worse.

Neither is the caller's fault: the real values never left this server. So the
server closes the loop on the request side. Before a stack write is forwarded
it reads the stack's current env upstream (where redaction does not apply,
because this is not a tool response) and rewrites the payload:

* `Env` omitted (or null)  -> send the current env back, i.e. preserve;
* value == `[REDACTED]`    -> substitute the current value for that name;
* sentinel for a name the stack does not have -> fail closed, naming the
  variable: there is no stored value to restore, and sending the sentinel
  would poison the deployment;
* `Env: []`                -> pass through; an explicit clear stays possible;
* real values              -> pass through untouched.

Replacement semantics are otherwise unchanged, so dropping a name from the
list still deletes that variable. Values are held in memory only: never
logged, never echoed in an error, never returned to the caller.

Edge stacks carry the same hazard under a different key: `EdgeStackUpdate`
takes `EnvVars` (`[]portainer.Pair`), `EdgeStackInspect` returns it, and
`redaction.py` redacts `envvars` as well — so an echoed payload stores the
sentinel on the edge stack just the same. It gets the same treatment, reading
`GET /edge_stacks/{id}`.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from portainer_mcp import redaction

logger = logging.getLogger("portainer_mcp")

# Tools whose payload carries an env list, mapped to the key that list uses in
# both the request body and the inspect response. StackUpdate and StackUpdateGit
# assign it unconditionally (`stack.Env = payload.Env`), so a missing list
# clears the env; StackGitRedeploy guards with `if payload.Env != nil`, so there
# omitting the list already preserves it. EdgeStackUpdate carries the same
# hazard under `EnvVars`, which `redaction.py` redacts too (`_ENV_KEYS` matches
# `envvars`).
ENV_KEY_BY_TOOL = {
    "StackUpdate": "Env",
    "StackUpdateGit": "Env",
    "StackGitRedeploy": "Env",
    "EdgeStackUpdate": "EnvVars",
    "edgeStackUpdateFromGit": "EnvVars",
}

STACK_ENV_TOOLS = frozenset(ENV_KEY_BY_TOOL)

# Where each tool's resource is read from before the write is forwarded.
_READ_PATH = {
    "StackUpdate": "/stacks/{id}",
    "StackUpdateGit": "/stacks/{id}",
    "StackGitRedeploy": "/stacks/{id}",
    "EdgeStackUpdate": "/edge_stacks/{id}",
    "edgeStackUpdateFromGit": "/edge_stacks/{id}",
}

# The subset where an omitted env list can mean "clear" upstream.
#
# EdgeStackUpdate is included deliberately. Its handler is not documented as
# guarding on nil the way StackGitRedeploy's is, and sending the current list
# back is a no-op where upstream already keeps it, so preserving is correct
# either way — it only costs the read.
_OMITTED_ENV_CLEARS = frozenset(
    {"StackUpdate", "StackUpdateGit", "EdgeStackUpdate", "edgeStackUpdateFromGit"}
)

_MISSING = object()


def _is_sentinel_item(item: Any) -> bool:
    """True when an env entry still carries the redaction sentinel.

    Handles both shapes `redaction.py` produces: `{name, value}` pairs and
    Docker-native `KEY=VAL` strings.
    """
    if isinstance(item, dict):
        return item.get("value") == redaction.SENTINEL
    if isinstance(item, str):
        return item.endswith(f"={redaction.SENTINEL}")
    return False


def _as_env_list(value: Any) -> list | None:
    """Coerce an `Env` argument to a list, or None if it is not one.

    Middleware sees the raw arguments, before FastMCP validates them against
    the tool schema, so a client that stringified the array arrives as JSON
    text. Parse it rather than silently skipping the fix.
    """
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, list):
            return parsed
    return None


def _current_by_name(current: Any) -> dict[str, Any]:
    """Index a stack's current env by variable name, keeping real values."""
    out: dict[str, Any] = {}
    if not isinstance(current, list):
        return out
    for item in current:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            out[item["name"]] = item.get("value")
    return out


def _no_stored_value(name: Any, tool: str, key: str) -> ToolError:
    return ToolError(
        f"{tool}: cannot restore {name!r} — the stack has no env "
        f"variable by that name, so {redaction.SENTINEL} has no "
        f"stored value behind it. Supply a real value, or omit "
        f"`{key}` to keep the stack's current variables."
    )


def _resolve(env: list, by_name: dict[str, Any], tool: str, key: str) -> list:
    """Replace sentinels with the stored values, failing closed on unknowns."""
    resolved: list = []
    for item in env:
        if isinstance(item, dict) and item.get("value") == redaction.SENTINEL:
            name = item.get("name")
            if not isinstance(name, str) or name not in by_name:
                raise _no_stored_value(name, tool, key)
            resolved.append({**item, "value": by_name[name]})
            continue
        if isinstance(item, str) and item.endswith(f"={redaction.SENTINEL}"):
            name = item[: -len(f"={redaction.SENTINEL}")]
            if name not in by_name:
                raise _no_stored_value(name, tool, key)
            resolved.append(f"{name}={by_name[name]}")
            continue
        resolved.append(item)
    return resolved


class StackEnvRoundTripMiddleware(Middleware):
    """Rewrite stack env payloads so a redacted read can be written back.

    Runs before the tool executes; a failed lookup raises `ToolError` and the
    write is never forwarded, so the failure mode is a clear error rather than
    a silent wipe or a poisoned deploy.
    """

    def __init__(self, client: httpx.AsyncClient) -> None:
        super().__init__()
        self._client = client

    async def _fetch_env(self, stack_id: Any, tool: str, key: str) -> Any:
        try:
            ident = int(stack_id)
        except (TypeError, ValueError):
            raise ToolError(
                f"{tool}: `id` is required to resolve {redaction.SENTINEL} env "
                "values against the stack's current state"
            ) from None
        try:
            response = await self._client.get(_READ_PATH[tool].format(id=ident))
        except httpx.HTTPError as exc:
            raise ToolError(
                f"{tool}: could not read the stack's current env to resolve "
                f"{redaction.SENTINEL} values ({type(exc).__name__}); the "
                "update was not sent"
            ) from exc
        if response.status_code != 200:
            raise ToolError(
                f"{tool}: could not read the stack's current env to resolve "
                f"{redaction.SENTINEL} values (HTTP {response.status_code}); "
                "the update was not sent"
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise ToolError(
                f"{tool}: the stack read returned non-JSON while resolving "
                f"{redaction.SENTINEL} env values; the update was not sent"
            ) from exc
        # The forwarded list replaces the stored one wholesale, so only a
        # confirmed list may stand in for it. `null` is how Go encodes a nil
        # slice (a stack with no env); a missing key or any other type means
        # the response isn't the shape we expect, and guessing `[]` would
        # clear every variable.
        current = body.get(key, _MISSING) if isinstance(body, dict) else _MISSING
        if current is None:
            return []
        if not isinstance(current, list):
            raise ToolError(
                f"{tool}: the stack read did not return a `{key}` list, so "
                "its current env could not be confirmed; the update was not "
                f"sent. Pass `{key}` explicitly (`[]` to clear)."
            )
        return current

    async def on_call_tool(
        self,
        context: MiddlewareContext,
        call_next: CallNext,
    ):
        tool = context.message.name
        arguments = context.message.arguments
        key = ENV_KEY_BY_TOOL.get(tool)
        if key is None or not isinstance(arguments, dict):
            return await call_next(context)

        raw = arguments.get(key, _MISSING)
        if raw is None:
            raw = _MISSING

        if raw is _MISSING:
            if tool not in _OMITTED_ENV_CLEARS:
                # Upstream already treats nil as "keep"; nothing to fix.
                return await call_next(context)
            arguments[key] = await self._fetch_env(arguments.get("id"), tool, key)
            logger.info(
                "stack env preserved on %s (%s omitted; %d variable(s) restored)",
                tool,
                key,
                len(arguments[key]),
            )
            return await call_next(context)

        env = _as_env_list(raw)
        if env is None:
            # Not a list and not JSON: let FastMCP's validation report it.
            return await call_next(context)
        if isinstance(raw, str):
            # Normalize so the schema sees the array it asked for.
            arguments[key] = env

        if not any(_is_sentinel_item(item) for item in env):
            return await call_next(context)

        current = await self._fetch_env(arguments.get("id"), tool, key)
        resolved = _resolve(env, _current_by_name(current), tool, key)
        arguments[key] = resolved
        logger.info(
            "stack env resolved on %s (%d sentinel value(s) restored)",
            tool,
            sum(1 for item in env if _is_sentinel_item(item)),
        )
        return await call_next(context)
