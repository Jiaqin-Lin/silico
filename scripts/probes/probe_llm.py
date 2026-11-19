import litellm
import json
import asyncio
import os
from dotenv import load_dotenv

load_dotenv()

litellm.suppress_debug_info = True

async def main() -> None:
    resp = await litellm.acompletion(
        model=os.getenv("MODEL"),
        messages=[{"role": "user", "content": "introduce yourself"}],
        api_key=os.getenv("API_KEY"),
    )

    print(json.dumps(resp.model_dump(), ensure_ascii=False, indent=2, default=str))

if __name__ == "__main__":
    asyncio.run(main())