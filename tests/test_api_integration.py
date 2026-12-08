import asyncio
from contextlib import contextmanager
from pathlib import Path
import runpy
import socket
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import patch

from filelock import FileLock
import httpx
from PIL import Image
import uvicorn

from api import STATUS_INTERVAL, create_app
from api_client import ApiClient, SSE_TYPE
from tinydb_store import open_store
import worker

TEST_TIMEOUT = 10
SOURCE = "input.png"
INSTRUCTION_ID = 1
ACTOR_ID = 0


@contextmanager
def running_server(db_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        config = uvicorn.Config(
            create_app(db_path), log_level="error", ws="none",
        )
        server = uvicorn.Server(config)
        thread = Thread(
            target=server.run, kwargs={"sockets": [listener]}, daemon=True,
        )
        thread.start()
        try:
            deadline = time.monotonic() + TEST_TIMEOUT
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("The test HTTP server did not start")
                time.sleep(0.01)
            client = ApiClient(f"http://127.0.0.1:{port}")
            try:
                yield client
            finally:
                client.close()
        finally:
            server.should_exit = True
            thread.join(timeout=TEST_TIMEOUT)
            if thread.is_alive():
                raise RuntimeError("The test HTTP server did not stop")


class TestApiIntegration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.db_path = self.folder / "test_api.json"
        self.client = self.enterContext(running_server(self.db_path))

    def create_actor(self):
        actor = self.client.put_actor_submit(ACTOR_ID, "Windows", "tests")
        self.assertEqual(actor["uid"], ACTOR_ID)
        return actor

    async def finish_conversion(self, path):
        stages = []
        waiting = asyncio.Event()

        def record_stage(stage):
            stages.append(stage)
            if stage == "waiting":
                waiting.set()

        async with asyncio.timeout(TEST_TIMEOUT), asyncio.TaskGroup() as group:
            task = group.create_task(self.client.convert_async(
                INSTRUCTION_ID, str(path), ACTOR_ID, tags=None,
                on_stage=record_stage,
            ))
            await waiting.wait()
            self.assertEqual(self.client.get_response_show(INSTRUCTION_ID), [])
            await asyncio.sleep(STATUS_INTERVAL * 2)
            self.assertTrue(await asyncio.to_thread(
                worker.process_pending, self.db_path,
            ))
        return task.result(), stages

    async def test_conversion_updates_arrive_through_sse(self):
        self.create_actor()
        path = self.folder / "пример изображения.png"
        size = (12, 8)
        Image.new("RGBA", size, "red").save(path)
        result, stages = await self.finish_conversion(path)
        self.assertIn(stages, (
            ["waiting", "completed"],
            ["waiting", "processing", "completed"],
        ))
        self.assertEqual(result["stage"], "done")
        self.assertEqual(result["failure"], "")
        self.assertEqual(result["instruction"], INSTRUCTION_ID)
        output = path.resolve().with_suffix(".jpg")
        self.assertEqual(result["output"], str(output))
        with Image.open(result["output"]) as image:
            self.assertEqual((image.format, image.size), ("JPEG", size))
            image.verify()

    async def test_conversion_error_is_returned(self):
        self.create_actor()
        path = self.folder / "missing.png"
        with patch.object(worker, "print", create=True):
            result, stages = await self.finish_conversion(path)
        self.assertEqual(stages[0], "waiting")
        self.assertEqual(stages[-1], "exception")
        self.assertEqual(result["stage"], "failed")
        self.assertIn("FileNotFoundError", result["failure"])
        self.assertEqual(result["output"], "")

    async def test_async_submit_requires_existing_actor(self):
        result = await self.client.convert_async(
            INSTRUCTION_ID, SOURCE, ACTOR_ID,
        )
        self.assertEqual(result, {"error": "Actor not found"})

    def test_events_for_missing_instruction(self):
        response = self.client.request(
            "GET", f"/show/instruction/{INSTRUCTION_ID}/events",
            headers={"Accept": SSE_TYPE},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["Content-Type"].startswith(SSE_TYPE))
        self.assertEqual(
            response.text, 'data: {"error": "Instruction not found"}\n\n',
        )

    def test_request_validation_and_headers(self):
        events_path = f"/show/instruction/{INSTRUCTION_ID}/events"
        without_sse = self.client.request("GET", events_path)
        self.assertEqual(without_sse.status_code, 406)
        self.assertEqual(
            without_sse.json(), {"error": "Accept must be text/event-stream"},
        )

        unexpected_sse = self.client.request(
            "GET", "/show/actor", headers={"Accept": SSE_TYPE},
        )
        self.assertEqual(unexpected_sse.status_code, 406)
        without_json = self.client.request(
            "PUT", f"/submit/actor/{ACTOR_ID}",
            headers={"Accept": "application/json"},
        )
        self.assertEqual(without_json.status_code, 415)
        invalid = self.client.request("PUT", "/submit/instruction/invalid")
        self.assertEqual(
            invalid.json(), {"error": "Invalid request parameters"},
        )
        invalid_path = self.client.put_instruction_submit(
            INSTRUCTION_ID, "bad\npath.png", ACTOR_ID,
        )
        self.assertEqual(
            invalid_path, {"error": "Input path must not contain line breaks"},
        )


class TestSseProtocol(unittest.IsolatedAsyncioTestCase):
    async def convert_with_stream(self, content_type, body):
        def handle_request(request):
            if request.method == "PUT":
                return httpx.Response(200, json={"stage": "waiting"})
            if request.url.path.endswith("/events"):
                return httpx.Response(
                    200, headers={"Content-Type": content_type}, text=body,
                )
            return httpx.Response(200, json=[])

        session = httpx.AsyncClient(
            base_url="http://testserver",
            transport=httpx.MockTransport(handle_request),
        )
        client = ApiClient()
        self.addCleanup(client.close)
        with patch("api_client.httpx.AsyncClient", return_value=session):
            return await client.convert_async(
                INSTRUCTION_ID, SOURCE, ACTOR_ID,
            )

    async def test_conversion_returns_stream_error(self):
        result = await self.convert_with_stream(
            SSE_TYPE, 'data: {"error": "Instruction not found"}\n\n',
        )
        self.assertEqual(result, {"error": "Instruction not found"})

    async def test_conversion_reports_missing_result(self):
        result = await self.convert_with_stream(
            SSE_TYPE, 'data: {"stage": "completed"}\n\n',
        )
        self.assertEqual(result, {"error": "Response not found"})

    async def test_rejects_non_sse_and_unfinished_streams(self):
        cases = [
            ("application/json", "{}", "Expected a text/event-stream response"),
            (
                SSE_TYPE, 'data: {"stage": "waiting"}\n\n',
                "ended before conversion",
            ),
        ]
        for content_type, body, message in cases:
            with self.subTest(content_type=content_type):
                with self.assertRaisesRegex(RuntimeError, message):
                    await self.convert_with_stream(content_type, body)


class TestWorkerIntegration(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.db_path = self.folder / "test_api.json"
        self.config_path = self.folder / "config.ini"
        self.config_path.write_text(
            "[worker]\npoll_minutes = 1\n", encoding="utf-8",
        )

    def test_worker_recovers_and_waits_when_queue_is_empty(self):
        with open_store(self.db_path) as store:
            store.create(
                "Instruction", INSTRUCTION_ID,
                stage="processing", input=SOURCE,
            )
            store.create(
                "Response", INSTRUCTION_ID, instruction=INSTRUCTION_ID,
                stage="done", output="old.jpg", failure="",
            )
        with (
            patch("tinydb_store.DB_PATH", self.db_path),
            patch.dict("os.environ", {"API_TEST_MODE": "1"}),
            patch("time.sleep", side_effect=KeyboardInterrupt) as pause,
            patch("builtins.print") as log,
        ):
            runpy.run_module("worker", run_name="__main__")
        pause.assert_called_once_with(60)
        log.assert_any_call("Worker stopped", flush=True)
        with open_store(self.db_path) as store:
            instruction = store.get("Instruction", INSTRUCTION_ID)
            responses = store.find("Response", instruction=INSTRUCTION_ID)
        self.assertEqual(instruction["stage"], "completed")
        self.assertEqual(len(responses), 1)
        output = Path(SOURCE).resolve().with_suffix(".jpg")
        self.assertEqual(responses[0]["output"], str(output))

    def test_worker_rejects_invalid_interval_and_second_instance(self):
        with (
            patch.object(worker, "CONFIG_PATH", self.config_path),
            patch.object(worker, "DB_PATH", self.db_path),
            FileLock(f"{self.db_path}.worker.lock"),
            patch("builtins.print") as log,
        ):
            worker.main()
            log.assert_called_once_with(
                "The worker is already running", flush=True,
            )
            self.config_path.write_text(
                "[worker]\npoll_minutes = 0\n", encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "must be positive"):
                worker.main()
