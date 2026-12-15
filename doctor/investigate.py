"""
Analyses one queued incident in its own process:

    python3 -m doctor.investigate data/queue/<id>.json

Exit code 0 when the report was made (or the GPU stayed busy and the logs
were saved, which is final too); anything else makes the watcher retry.
"""

import json
import sys

from doctor import rca


def main(path):
    with open(path) as file:
        incident = json.load(file)

    finished = rca.investigate(incident)
    return 0 if finished else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
