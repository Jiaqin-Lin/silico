"""The registry: what is registered, and what a name resolves to."""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from app.core.tools import Tool, ToolContext, ToolRegistry, tool


class AddArgs(BaseModel):
    a: int
    b: int


def make_add_tool() -> Tool:
    @tool(AddArgs, name="add", description="Add two numbers", timeout_s=1.0)
    def add(args: AddArgs, ctx: ToolContext) -> int:
        return args.a + args.b

    return add


def make_subtract_tool() -> Tool:
    @tool(AddArgs, name="subtract", description="Subtract two numbers", timeout_s=1.0)
    def subtract(args: AddArgs, ctx: ToolContext) -> int:
        return args.a - args.b

    return subtract


def test_duplicate_tool_names_are_rejected() -> None:
    with pytest.raises(ValueError):
        ToolRegistry([make_add_tool(), make_add_tool()])


def test_select_returns_the_named_tools_once_in_the_order_asked_for() -> None:
    registry = ToolRegistry([make_add_tool(), make_subtract_tool()])

    selected = registry.select(["subtract", "add", "subtract"])

    assert [item.name for item in selected] == ["subtract", "add"]


def test_select_rejects_an_unknown_name_and_lists_what_is_registered() -> None:
    registry = ToolRegistry([make_add_tool()])

    with pytest.raises(KeyError, match=r"unknown tool\(s\): subtrac"):
        registry.select(["subtract"])
