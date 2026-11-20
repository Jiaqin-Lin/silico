"""One-off LiteLLM probe: call a tool, then send its result back.

    uv run python -m scripts.probes.probe_llm

Kept as a reference for what the raw LiteLLM call looks like; the app itself
uses `app.infra.llm`.
"""

import json

import litellm

from app.config import Settings


def get_current_weather(location, unit="fahrenheit"):
    """Get the current weather in a given location"""
    if "tokyo" in location.lower():
        return json.dumps({"location": "Tokyo", "temperature": "10", "unit": "celsius"})
    elif "san francisco" in location.lower():
        return json.dumps(
            {"location": "San Francisco", "temperature": "72", "unit": "fahrenheit"}
        )
    elif "paris" in location.lower():
        return json.dumps({"location": "Paris", "temperature": "22", "unit": "celsius"})
    else:
        return json.dumps({"location": location, "temperature": "unknown"})


def run_probe() -> None:
    settings = Settings.from_env()
    model = settings.require_model()
    try:
        # Step 1: send the conversation and available functions to the model
        messages = [
            {
                "role": "user",
                "content": "What's the weather in San Francisco, Tokyo, and Paris?",
            }
        ]
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "get_current_weather",
                    "description": "Get the current weather in a given location",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "location": {
                                "type": "string",
                                "description": "The city and state, e.g. SF, CA",
                            },
                            "unit": {
                                "type": "string",
                                "enum": ["celsius", "fahrenheit"],
                            },
                        },
                        "required": ["location"],
                    },
                },
            }
        ]
        response = litellm.completion(
            model=model,
            api_key=settings.api_key,
            messages=messages,
            tools=tools,
            tool_choice="auto",  # auto is default, but we'll be explicit
        )
        print(
            "\nFirst LLM Response:\n",
            json.dumps(
                response.model_dump(), ensure_ascii=False, indent=2, default=str
            ),
        )
        response_message = response.choices[0].message
        messages.append(response_message)  # extend conversation with assistant's reply
        tool_calls = response_message.tool_calls

        # Step 2: check if the model wanted to call a function
        if tool_calls:
            # Step 3: call the function
            # Note: the JSON response may not always be valid; be sure to handle errors
            available_functions = {
                "get_current_weather": get_current_weather,
            }  # only one function in this example, but you can have multiple

            # Step 4: send each function call and its result back to the model
            for tool_call in tool_calls:
                function_name = tool_call.function.name
                function_to_call = available_functions[function_name]
                function_args = json.loads(tool_call.function.arguments)
                function_response = function_to_call(
                    location=function_args.get("location"),
                    unit=function_args.get("unit"),
                )
                messages.append(
                    {
                        "tool_call_id": tool_call.id,
                        "role": "tool",
                        "name": function_name,
                        "content": function_response,
                    }
                )  # extend conversation with function response
            # get a new response, now that the model can see the function result
            second_response = litellm.completion(
                model=model,
                api_key=settings.api_key,
                messages=messages,
            )
            print(
                "\nSecond LLM response:\n",
                json.dumps(
                    second_response.model_dump(),
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                ),
            )
            return second_response
    except Exception as e:
        print(f"Error occurred: {e}")


if __name__ == "__main__":
    run_probe()
