from configparser import ConfigParser
import os
from pathlib import Path
import subprocess
import sys
import time

from filelock import FileLock, Timeout

from tinydb_store import DB_PATH, open_store

CONFIG_PATH = DB_PATH.with_name("config.ini")
CONVERTER = Path(__file__).with_name("converter.py")
CONVERSION_TIMEOUT = 60
SECONDS_PER_MINUTE = 60


def load_poll_seconds():
    config = ConfigParser()
    with CONFIG_PATH.open(encoding="utf-8") as file:
        config.read_file(file)
    minutes = config.getint("worker", "poll_minutes")
    if minutes <= 0:
        raise ValueError("poll_minutes must be positive")
    return minutes * SECONDS_PER_MINUTE


def run_converter(input_path, output_path):
    subprocess.run(
        [sys.executable, "-X", "utf8", str(CONVERTER)],
        input=f"{input_path}\n{output_path}\n",
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=True,
        timeout=CONVERSION_TIMEOUT,
    )


def convert(instruction, test_mode):
    try:
        source = Path(instruction["input"]).resolve()
        target = source.with_suffix(".jpg")
        if not test_mode:
            run_converter(str(source), str(target))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        failure = str(getattr(error, "stderr", None) or error).strip()
        return {"stage": "failed", "output": "", "failure": failure}
    return {"stage": "done", "output": str(target), "failure": ""}


def process_instruction(db_path, uid, test_mode):
    with open_store(db_path) as store:
        instruction = store.update("Instruction", uid, stage="processing")
    print(f"Instruction {uid}: processing", flush=True)

    result = convert(instruction, test_mode)
    stage = "completed" if result["stage"] == "done" else "exception"
    with open_store(db_path) as store:
        if store.find("Response", uid=uid):
            store.update("Response", uid, **result)
        else:
            store.create("Response", uid, instruction=uid, **result)
        store.update("Instruction", uid, stage=stage)

    detail = result["failure"] or result["output"]
    print(f"Instruction {uid}: {stage} ({detail})", flush=True)


def process_pending(db_path, test_mode=False):
    with open_store(db_path) as store:
        instructions = store.pending_instructions()
    for instruction in instructions:
        process_instruction(db_path, instruction["uid"], test_mode)
    return bool(instructions)


def main():
    poll_seconds = load_poll_seconds()
    test_mode = os.environ.get("API_TEST_MODE") == "1"
    try:
        with FileLock(f"{DB_PATH}.worker.lock", timeout=0):
            while True:
                if not process_pending(DB_PATH, test_mode):
                    print(f"Queue empty. Waiting {poll_seconds}s", flush=True)
                    time.sleep(poll_seconds)
    except Timeout:
        print("The worker is already running", flush=True)
    except KeyboardInterrupt:
        print("Worker stopped", flush=True)


if __name__ == "__main__":
    main()
