"""ProgramBench subprocess. Its environment excludes model and DevStar credentials."""
import json
from pathlib import Path
import sys

from .official import evaluate


def main():
    out = Path(sys.argv[1])
    job = json.loads((out / 'job.json').read_text())
    evaluate(job['task'], job['archive'], job['data'], out, reference=job['source'])


if __name__ == '__main__':
    main()
