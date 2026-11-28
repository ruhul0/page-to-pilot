"""Send files/text to the review chat. Usage: tg_send.py text "msg" | audio path caption | video path caption"""
import sys
from pathlib import Path
from autopipeline.config import Config
from autopipeline.queue import Queue
from autopipeline.telegram import Telegram
root = Path.home() / "page-to-pilot"
cfg = Config.load(root)
tg = Telegram(cfg, queue=Queue(cfg))
kind = sys.argv[1]
if kind == "text":
    tg.message(sys.argv[2])
else:
    p = Path(sys.argv[2]); cap = sys.argv[3] if len(sys.argv) > 3 else ""
    method, field = {"audio": ("sendAudio", "audio"), "video": ("sendVideo", "video")}[kind]
    with p.open("rb") as fh:
        data = {"chat_id": tg.chat_id, "caption": cap[:1000]}
        if kind == "video":
            data["supports_streaming"] = "true"
        print(tg.call(method, data, files={field: (p.name, fh)}).get("message_id"))
