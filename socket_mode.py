"""
Socket Mode entry point — for local dev and the Docker container.
Needs no public URL, but the Slack app must have Socket Mode enabled.
"""
import os

from slack_bolt.adapter.socket_mode import SocketModeHandler

from bot import build_app, log

app = build_app()

if __name__ == "__main__":
    handler = SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"])
    log.info("TT Ranker is up (Socket Mode). Waiting for /tt…")
    handler.start()
