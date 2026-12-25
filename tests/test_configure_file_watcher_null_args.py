import asyncio

import pytest

from code_index_mcp.server import mcp

OPTIONAL_ARGS = [
    "enabled",
    "debounce_seconds",
    "additional_exclude_patterns",
    "observer_type",
]


@pytest.mark.parametrize("name", OPTIONAL_ARGS)
def test_configure_file_watcher_accepts_explicit_null(name):
    tool = mcp._tool_manager.get_tool("configure_file_watcher")

    args = tool.fn_metadata.arg_model.model_validate({name: None})

    assert getattr(args, name) is None


def test_configure_file_watcher_schema_allows_its_null_defaults():
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    properties = tools["configure_file_watcher"].inputSchema["properties"]

    for name in OPTIONAL_ARGS:
        assert properties[name]["default"] is None
        assert {"type": "null"} in properties[name]["anyOf"]
