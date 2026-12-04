import json

import httpx

PREFIX = "/private/api/v2"
DEFAULT_URL = "http://127.0.0.1:8000"
REQUEST_TIMEOUT = 10
SSE_TYPE = "text/event-stream"
FINAL_STAGES = {"completed", "exception"}

HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
}


def instruction_params(input_path, actor, description, tags):
    params = {
        "input": input_path,
        "actor": actor,
        "description": description,
        "tags": tags,
    }
    return {key: value for key, value in params.items() if value is not None}


async def wait_for_stage(session, uid, on_stage):
    path = f"/show/instruction/{uid}/events"
    timeout = httpx.Timeout(REQUEST_TIMEOUT, read=None)
    async with session.stream(
        "GET", path, headers={"Accept": SSE_TYPE}, timeout=timeout,
    ) as response:
        response.raise_for_status()
        content_type = response.headers.get("content-type", "")
        if content_type.split(";", 1)[0] != SSE_TYPE:
            raise RuntimeError("Expected a text/event-stream response")

        async for line in response.aiter_lines():
            if not line.startswith("data: "):
                continue
            event = json.loads(line.removeprefix("data: "))
            if "error" in event:
                return event
            stage = event["stage"]
            if on_stage is not None:
                on_stage(stage)
            if stage in FINAL_STAGES:
                return event

    raise RuntimeError("Event stream ended before conversion finished")


class ApiClient:
    def __init__(self, base_url=DEFAULT_URL, session=None):
        self.base_url = base_url.rstrip("/")
        if session is None:
            session = httpx.Client(
                timeout=REQUEST_TIMEOUT,
                trust_env=False,
            )
        self.session = session

    def close(self):
        self.session.close()

    def request(
            self,
            method,
            path,
            params=None,
            json=None,
            headers=None,
    ):
        params = {
            key: value for key, value in (params or {}).items()
            if value is not None
        }

        return self.session.request(
            method,
            self.base_url + PREFIX + path,
            params=params,
            json=json,
            headers=HEADERS if headers is None else headers,
        )

    def _call(self, method, path, params=None, json=None):
        response = self.request(
            method,
            path,
            params=params,
            json=json,
        )

        response.raise_for_status()

        return response.json()

    def put_actor_submit(self, uid, platform, user_agent):
        return self._call(
            "PUT",
            f"/submit/actor/{uid}",
            params={
                "platform": platform,
                "user_agent": user_agent,
            },
        )

    def delete_actor_pop(self, uid):
        return self._call(
            "DELETE",
            f"/pop/actor/{uid}",
        )

    def get_actor_show(self, **filters):
        return self._call(
            "GET",
            "/show/actor",
            params=filters,
        )

    def post_actor_revise(self, uid, platform, user_agent):
        return self._call(
            "POST",
            "/revise/actor",
            json={
                "uid": uid,
                "platform": platform,
                "user_agent": user_agent,
            },
        )

    def put_instruction_submit(
            self,
            uid,
            input_path,
            actor,
            description="PNG to JPEG",
            tags="png,jpeg",
    ):
        return self._call(
            "PUT",
            f"/submit/instruction/{uid}",
            params=instruction_params(input_path, actor, description, tags),
        )

    async def convert_async(
            self,
            uid,
            input_path,
            actor,
            description="PNG to JPEG",
            tags="png,jpeg",
            on_stage=None,
    ):
        params = instruction_params(input_path, actor, description, tags)
        async with httpx.AsyncClient(
            base_url=self.base_url + PREFIX,
            headers=HEADERS,
            timeout=REQUEST_TIMEOUT,
            trust_env=False,
        ) as session:
            response = await session.put(
                f"/submit/instruction/{uid}", params=params,
            )
            response.raise_for_status()
            instruction = response.json()
            if "error" in instruction:
                return instruction

            event = await wait_for_stage(session, uid, on_stage)
            if "error" in event:
                return event

            response = await session.get(f"/show/response/{uid}")
            response.raise_for_status()
            results = response.json()
            if not results:
                return {"error": "Response not found"}
            return results[0]

    def delete_instruction_pop(self, uid):
        return self._call(
            "DELETE",
            f"/pop/instruction/{uid}",
        )

    def get_instruction_show(self, actor, **filters):
        return self._call(
            "GET",
            f"/show/instruction/{actor}",
            params=filters,
        )

    def post_instruction_revise(self, uid, description, tags):
        return self._call(
            "POST",
            "/revise/instruction",
            json={
                "uid": uid,
                "description": description,
                "tags": tags,
            },
        )

    def get_response_show(self, instruction, **filters):
        return self._call(
            "GET",
            f"/show/response/{instruction}",
            params=filters,
        )

    def get_report_show(self):
        return self._call(
            "GET",
            "/show/report",
        )
