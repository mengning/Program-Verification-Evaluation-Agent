"""ProgramBench subprocess. Its environment excludes model and DevStar credentials."""
import json
from pathlib import Path
import sys

from .catalog import ROOT
from .docker_io import docker, isolated_fixture
from .network import job_egress
from .official import evaluate


def main():
    out = Path(sys.argv[1])
    job = json.loads((out / 'job.json').read_text())
    lines = (ROOT / 'requirements-eval.lock.txt').read_text().splitlines()
    constraints = '\n'.join(line.split()[0] for line in lines if line.strip() and not line.lstrip().startswith('#')) + '\n'
    with job_egress(docker, constraints=constraints, go_cache_tasks=('kisielk__errcheck.dacab89',)) as egress:
        fixture = None if egress else isolated_fixture(job['data'], job['task'])
        evaluate(job['task'], job['archive'], job['data'], out, reference=job['source'], fixture=fixture, egress=egress,
                 candidate_image=job.get('task_image'))


if __name__ == '__main__':
    main()
