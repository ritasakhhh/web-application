import asyncio

from api_client import ApiClient
from worker import load_poll_seconds

WAIT_TIMEOUT = 70


def main():
    client = ApiClient()

    try:
        uid = int(input("New instruction ID: "))
        source = input("PNG file: ")

        actors = client.get_actor_show(uid=0)

        if not actors:
            print(client.put_actor_submit(0, "Windows", "api_demo"))

        def show_stage(stage):
            print(f"Instruction {uid}: {stage}", flush=True)

        timeout = WAIT_TIMEOUT + load_poll_seconds()
        conversion = client.convert_async(uid, source, 0, on_stage=show_stage)
        try:
            result = asyncio.run(asyncio.wait_for(conversion, timeout=timeout))
        except TimeoutError:
            print("Conversion did not finish in time")
            return

        print(result)
        if "error" not in result:
            print(client.get_report_show())

    finally:
        client.close()


if __name__ == "__main__":
    main()
