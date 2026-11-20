import json

from pydantic import BaseModel, Field

from .base import ToolContext, tool


class GetCurrentWeatherArgs(BaseModel):
    location: str = Field(description="The city and state, e.g. San Francisco, CA")
    unit: str = Field(
        default="fahrenheit",
        description="Temperature unit",
        pattern="^(celsius|fahrenheit)$",
    )


@tool(
    GetCurrentWeatherArgs,
    name="get_current_weather",
    description="Get the current weather in a given location",
    timeout_s=10.0,
)
def get_current_weather(
    args: GetCurrentWeatherArgs,
    ctx: ToolContext,
) -> str:
    location = args.location

    if "tokyo" in location.lower():
        result = {
            "location": "Tokyo",
            "temperature": "10",
            "unit": "celsius",
        }
    elif "san francisco" in location.lower():
        result = {
            "location": "San Francisco",
            "temperature": "72",
            "unit": "fahrenheit",
        }
    elif "paris" in location.lower():
        result = {
            "location": "Paris",
            "temperature": "22",
            "unit": "celsius",
        }
    else:
        result = {
            "location": location,
            "temperature": "unknown",
        }

    return json.dumps(result, ensure_ascii=False)
