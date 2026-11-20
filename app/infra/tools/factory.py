from .registry import ToolRegistry
from .weather import get_current_weather


def create_tool_registry() -> ToolRegistry:
    return ToolRegistry(
        tools=[
            get_current_weather,
        ]
    )
