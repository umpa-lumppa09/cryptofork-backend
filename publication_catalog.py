import json
from pathlib import Path
PUBLICATION_TITLES={m["id"]:m["title"] for m in json.loads(Path(__file__).with_name("publications.json").read_text())}
