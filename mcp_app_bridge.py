"""Expose the Antigravity monitor through the FastMCP 1.2 request handlers."""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any

import anyio
import mcp.types as types

from codex_runner import file_signature

APP_RESOURCE_URI = "ui://codex-subagent/monitor.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"
APP_HTML_PATH = Path(__file__).resolve().parent / "ui" / "dist" / "monitor.html"
APP_HTML_ENV_VAR = "CODEX_SUBAGENT_UI_HTML"

MONITOR_ENTRYPOINT_META = {
    "ui": {"resourceUri": APP_RESOURCE_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Codex Subagents"},
            {"type": "global", "title": "Codex Subagents"},
        ],
    },
}
APP_ONLY_META = {"ui": {"visibility": ["app"]}}
MODEL_AND_APP_META = {"ui": {"visibility": ["model", "app"]}}
RESOURCE_META = {"ui": {"prefersBorder": False}}

_MAX_HTML_BYTES = 10 * 1024 * 1024
_MAX_STRUCTURED_RESULT_BYTES = 900 * 1024
_FALLBACK_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Codex Subagents Monitor</title>
</head>
<body>
  <p>Build <code>ui/dist/monitor.html</code> and reopen the monitor.</p>
</body>
</html>
"""


def _read_html(path: Any) -> str:
    with path.open("rb") as stream:
        data = stream.read(_MAX_HTML_BYTES + 1)
    if len(data) > _MAX_HTML_BYTES:
        raise ValueError(f"MCP App HTML at {path} exceeds the 10 MiB limit.")
    html = data.decode("utf-8")
    return html if html.strip() else _FALLBACK_HTML


@lru_cache(maxsize=4)
def _cached_html(path: Path, mtime_ns: int, size: int) -> str:
    return _read_html(path)


def load_monitor_html() -> str:
    """Prefer the development override, then the checkout or installed wheel resource."""
    override = os.environ.get(APP_HTML_ENV_VAR)
    paths = (Path(override), APP_HTML_PATH) if override else (APP_HTML_PATH,)
    for path in paths:
        try:
            signature = file_signature(path.absolute())
            if signature[2] >= 0 and path.is_file():
                return _cached_html(*signature)
        except FileNotFoundError:
            continue
    try:
        bundle = resources.files("codex_subagent_mcp.ui.dist").joinpath("monitor.html")
        if isinstance(bundle, Path):
            return _cached_html(*file_signature(bundle))
        return _read_html(bundle)
    except (FileNotFoundError, ModuleNotFoundError):
        return _FALLBACK_HTML


def _parse_finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("The JSON number cannot be represented as a finite float.")
    return number


def _with_structured_content(response: types.ServerResult, *, compact: bool = False) -> types.ServerResult:
    result = response.root
    if not isinstance(result, types.CallToolResult) or result.isError or len(result.content) != 1:
        return response
    block = result.content[0]
    if not isinstance(block, types.TextContent):
        return response
    data = getattr(result, "structuredContent", None)
    if data is None and not compact and len(block.text.encode("utf-8")) > _MAX_STRUCTURED_RESULT_BYTES:
        return response

    try:
        if data is None:
            data = json.loads(block.text, parse_float=_parse_finite_float, parse_constant=_parse_finite_float)
        if not isinstance(data, dict):
            return response

        # Older SDKs ASCII-escape all Chinese characters. Normalize the text for both client types.
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        blocks = [block.model_copy(update={"text": text})]
        upgraded = types.ServerResult(result.model_copy(update={"content": blocks, "structuredContent": data}))
        # The trajectory stores the entire result, including both representations.
        wire_json = upgraded.model_dump_json(by_alias=True, exclude_none=True)
        if len(wire_json.encode("utf-8")) <= _MAX_STRUCTURED_RESULT_BYTES:
            return upgraded
        return types.ServerResult(result.model_copy(update={"content": blocks, "structuredContent": None}))
    except (ValueError, RecursionError):
        # The original text is still usable when parsing or serialization fails.
        pass
    return response


def install_mcp_app_support(
    fastmcp: Any,
    *,
    tool_meta: dict[str, dict[str, Any]],
    resource_uri: str = APP_RESOURCE_URI,
    resource_name: str = "Codex Subagents Monitor",
    resource_description: str = "Interactive monitor for Codex subagents and runs.",
    html_loader: Callable[[], str] = load_monitor_html,
) -> None:
    """Wrap the existing handlers with MCP App metadata, HTML and structured results."""
    handlers = fastmcp._mcp_server.request_handlers
    original_list_tools = handlers[types.ListToolsRequest]
    original_call_tool = handlers[types.CallToolRequest]
    original_list_resources = handlers[types.ListResourcesRequest]
    original_read_resource = handlers[types.ReadResourceRequest]

    app_resource = types.Resource(
        uri=resource_uri,
        name=resource_name,
        description=resource_description,
        mimeType=APP_MIME_TYPE,
        **{"_meta": RESOURCE_META},
    )
    app_uri = str(app_resource.uri)

    async def list_tools(req: types.ListToolsRequest) -> types.ServerResult:
        response = await original_list_tools(req)
        result = response.root
        tools = []
        for tool in result.tools:
            meta = tool_meta.get(tool.name)
            if meta is not None:
                fields = type(tool).model_fields
                updates = {"meta" if "meta" in fields else "_meta": meta}
                if "outputSchema" in fields:
                    # Large results may only have the legacy text representation on the wire.
                    updates["outputSchema"] = None
                tool = tool.model_copy(update=updates)
            tools.append(tool)
        return types.ServerResult(result.model_copy(update={"tools": tools}))

    async def call_tool(req: types.CallToolRequest) -> types.ServerResult:
        return _with_structured_content(await original_call_tool(req), compact=req.params.name.startswith("codex_ui_"))

    async def list_resources(req: types.ListResourcesRequest) -> types.ServerResult:
        response = await original_list_resources(req)
        result = response.root
        resources = [resource for resource in result.resources if str(resource.uri) != app_uri]
        resources.append(app_resource)
        return types.ServerResult(result.model_copy(update={"resources": resources}))

    async def read_resource(req: types.ReadResourceRequest) -> types.ServerResult:
        if str(req.params.uri) != app_uri:
            return await original_read_resource(req)

        html = await anyio.to_thread.run_sync(html_loader)
        if len(html.encode("utf-8")) > _MAX_HTML_BYTES:
            raise ValueError("MCP App HTML exceeds the 10 MiB limit.")
        content = types.TextResourceContents(
            uri=req.params.uri,
            mimeType=APP_MIME_TYPE,
            text=html if html.strip() else _FALLBACK_HTML,
            **{"_meta": RESOURCE_META},
        )
        return types.ServerResult(types.ReadResourceResult(contents=[content]))

    handlers.update(
        {
            types.ListToolsRequest: list_tools,
            types.CallToolRequest: call_tool,
            types.ListResourcesRequest: list_resources,
            types.ReadResourceRequest: read_resource,
        }
    )
