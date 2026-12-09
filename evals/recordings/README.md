# Live recordings

This directory is empty on purpose.

`python evals/run_eval.py --mode live` writes one JSON file per question after a real provider call. `--mode replay` scores those files by opening the pinned checkout and checking the cited line ranges. A `passed` field inside a recording is ignored.

Do not commit a recording that was hand-written to look like a model answer. A missing key means the agent number stays "not measured".
