import asyncio
import json
import re

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from tinydb_store import ACTIVE_STAGES, DB_PATH, open_store

PREFIX = "/private/api/v2"
JSON_TYPE = "application/json"
SSE_TYPE = "text/event-stream"
STATUS_INTERVAL = 0.2
UNSUPPORTED_MEDIA_TYPE = 415
NOT_ACCEPTABLE = 406

router = APIRouter(prefix=PREFIX)


class ActorUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uid: int
    platform: str
    user_agent: str


class InstructionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uid: int
    description: str
    tags: str


async def check_headers(request, call_next):
    content_type = request.headers.get("content-type", "")
    content_type = content_type.split(";", 1)[0].strip().lower()

    if request.method in {"POST", "PUT", "PATCH"}:
        if content_type != JSON_TYPE:
            return JSONResponse(
                {"error": "Content-Type must be application/json"},
                status_code=UNSUPPORTED_MEDIA_TYPE,
            )

    accept = JSON_TYPE
    if request.method == "GET" and re.fullmatch(
        rf"{PREFIX}/show/instruction/[^/]+/events", request.url.path,
    ):
        accept = SSE_TYPE

    if request.headers.get("accept") != accept:
        return JSONResponse(
            {"error": f"Accept must be {accept}"},
            status_code=NOT_ACCEPTABLE,
        )

    return await call_next(request)


async def handle_value_error(request, error):
    return JSONResponse({"error": str(error)})


async def handle_validation_error(request, error):
    return JSONResponse({"error": "Invalid request parameters"})


@router.put("/submit/actor/{uid}")
async def put_actor_submit(
        request: Request,
        uid: int,
        platform: str,
        user_agent: str,
):
    with open_store(request.app.state.db_path) as store:
        return store.create(
            "Actor", uid, platform=platform, user_agent=user_agent,
        )


@router.delete("/pop/actor/{uid}")
async def delete_actor_pop(request: Request, uid: int):
    with open_store(request.app.state.db_path) as store:
        if store.find("Instruction", actor=uid):
            raise ValueError("Actor has instructions")

        if not store.delete("Actor", "uid", uid):
            raise ValueError("Actor not found")

    return {"deleted": uid}


@router.get("/show/actor")
async def get_actor_show(
        request: Request,
        uid: int | None = None,
        platform: str | None = None,
        user_agent: str | None = None,
):
    with open_store(request.app.state.db_path) as store:
        return store.find(
            "Actor", uid=uid, platform=platform, user_agent=user_agent,
        )


@router.post("/revise/actor")
async def post_actor_revise(request: Request, data: ActorUpdate):
    with open_store(request.app.state.db_path) as store:
        return store.update(
            "Actor",
            data.uid,
            platform=data.platform,
            user_agent=data.user_agent,
        )


@router.put("/submit/instruction/{uid}")
async def put_instruction_submit(
        request: Request,
        uid: int,
        input_text: str = Query(alias="input"),
        actor: int = Query(),
        description: str = "PNG to JPEG",
        tags: str = "png,jpeg",
):
    if "\n" in input_text or "\r" in input_text:
        raise ValueError("Input path must not contain line breaks")

    with open_store(request.app.state.db_path) as store:
        store.get("Actor", actor)
        instruction = store.create(
            "Instruction",
            uid,
            input=input_text,
            actor=actor,
            description=description,
            tags=tags,
            stage="waiting",
        )
        print(f"Instruction {uid}: waiting", flush=True)
        return instruction


@router.delete("/pop/instruction/{uid}")
async def delete_instruction_pop(request: Request, uid: int):
    with open_store(request.app.state.db_path) as store:
        instruction = store.get("Instruction", uid)

        if instruction["stage"] in ACTIVE_STAGES:
            raise ValueError("Instruction is still running")

        store.delete("Response", "instruction", uid)
        store.delete("Instruction", "uid", uid)

    return {"deleted": uid}


@router.get("/show/instruction/{actor}")
async def get_instruction_show(
        request: Request,
        actor: int,
        uid: int | None = None,
        stage: str | None = None,
):
    with open_store(request.app.state.db_path) as store:
        return store.find("Instruction", actor=actor, uid=uid, stage=stage)


def read_instruction_stage(db_path, uid):
    with open_store(db_path) as store:
        return store.get("Instruction", uid)["stage"]


async def instruction_events(db_path, uid):
    previous_stage = None
    while True:
        try:
            stage = await run_in_threadpool(
                read_instruction_stage, db_path, uid,
            )
        except ValueError as error:
            yield f"data: {json.dumps({'error': str(error)})}\n\n"
            return

        if stage != previous_stage:
            yield f"data: {json.dumps({'stage': stage})}\n\n"
            previous_stage = stage

        if stage not in ACTIVE_STAGES:
            return

        await asyncio.sleep(STATUS_INTERVAL)


@router.get("/show/instruction/{uid}/events")
async def get_instruction_events(request: Request, uid: int):
    return StreamingResponse(
        instruction_events(request.app.state.db_path, uid),
        media_type=SSE_TYPE,
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/revise/instruction")
async def post_instruction_revise(request: Request, data: InstructionUpdate):
    with open_store(request.app.state.db_path) as store:
        return store.update(
            "Instruction",
            data.uid,
            description=data.description,
            tags=data.tags,
        )


@router.get("/show/response/{instruction}")
async def get_response_show(
        request: Request,
        instruction: int,
        stage: str | None = None,
):
    with open_store(request.app.state.db_path) as store:
        return store.find("Response", instruction=instruction, stage=stage)


@router.get("/show/report")
async def get_report_show(request: Request):
    with open_store(request.app.state.db_path) as store:
        return store.get_recent_responses()


def create_app(db_path=DB_PATH):
    application = FastAPI(
        title="PNG to JPEG",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    application.state.db_path = db_path
    application.middleware("http")(check_headers)

    application.add_exception_handler(
        ValueError,
        handle_value_error,
    )

    application.add_exception_handler(
        RequestValidationError,
        handle_validation_error,
    )

    application.include_router(router)

    return application


app = create_app()
