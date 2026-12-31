"""What the daemon tells a worker about its attempt: the ``AttemptContext`` of a task.

The prompt holds only paths. The author of the merge request wrote its title, description and diff,
so the harness reads them from the files, as data, and none of that text is put in the prompt.
"""

import hashlib
from pathlib import Path
from string import Template

from evalwright.adapters.base import Harness, RunSpec
from evalwright.adapters.claude_settings import needs_sandbox
from evalwright.adapters.replay import ReplayHarness
from evalwright.classes.loader import class_spec
from evalwright.config.load import Config
from evalwright.core.types import Attempt, Task
from evalwright.daemon.replays import REPLAY, REPLAY_DIR, fixture_name, recording_of
from evalwright.daemon.selftests import endpoint_sha256
from evalwright.drivers.registry import EVALS_DIR
from evalwright.security.endpoints import Endpoint, endpoints
from evalwright.worker.runner import AttemptContext

# The files of artifacts/ that become evidence and that a gate shows, by class.
_CLASS_OUTPUTS = {"mr_review": ("review.md", "review.json")}

# What a prompt template may name, relative to the task folder.
_PROMPT_PATHS = {
    "meta_path": "work/meta.json",
    "diff_path": "work/diff.patch",
    "files_path": "work/files",
    "about_path": "spec.md",
    "earlier_path": "work/earlier_review.json",
    "review_json_path": "artifacts/review.json",
}

# What stands in for the endpoint of an attempt that replays a recording, which has none.
_NO_ENDPOINT = Endpoint(id=REPLAY, harness=REPLAY, auth="none", labels=(), classes=(), env={})


def build_context(
    task: Task,
    attempt: Attempt,
    runner_token: str,
    bridge_token: str,
    *,
    config: Config,
    harness: Harness,
    evals_dir: Path = EVALS_DIR,
    replay_dir: Path = REPLAY_DIR,
) -> AttemptContext:
    """The context of ``attempt``, from its row, its task's class and the config.

    For a task of an eval run, it has the paths of the fixture and the graders in ``evals_dir``.
    The worker checks whether they exist.

    An attempt with the harness ``replay`` gets the folder of its recording in ``replay_dir``. It
    has no endpoint, so none is looked up in the config, and its policy hash is the replay's own.

    It reads and writes no file of the task. Raises ``ValueError`` for a class without an entry in
    the output table, for an endpoint that isn't in the config, for a task of an eval run whose
    source is no fixture, and for a replay of any other task. Raises ``ValueError`` or ``KeyError``
    for a broken prompt template.
    """
    # Not by the source: a fixture:// task that a user added is a real task and gets a gate.
    fixture = task.eval_run_id is not None
    class_outputs = _class_outputs(task.class_)
    recording = None
    if attempt.harness == REPLAY:
        if not fixture:
            raise ValueError("only a task of an eval run can replay a recording")
        recording = recording_of(task.source, replay_dir)
        harness, endpoint = ReplayHarness(recording), _NO_ENDPOINT
    else:
        endpoint = _endpoint(config, attempt.endpoint)
    bounds, scheduler = config.data["bounds"], config.data["scheduler"]
    spec = class_spec(
        task.class_,
        turn_cap=bounds["turn_cap"],
        wall_clock_minutes=bounds["wall_clock_minutes"],
    )
    sandbox = needs_sandbox(spec.allowed_tools)
    task_dir = config.home / "tasks" / str(task.id)
    return AttemptContext(
        attempt_id=attempt.id,
        attempt_uid=attempt.uid,
        n=attempt.n,
        home=config.home,
        run_spec=RunSpec(
            task_dir=task_dir,
            prompt=_prompt(spec.prompt_template, task_dir),
            turn_cap=spec.turn_cap,
            allowed_tools=spec.allowed_tools,
            endpoint_env=dict(endpoint.env),
            mcp_config=task_dir / "run/mcp.json",
            sandbox=sandbox,
            evidence_dir=Path(attempt.evidence_dir),
        ),
        fixture=fixture,
        class_outputs=class_outputs,
        endpoint=attempt.endpoint,
        auth_path=endpoint.auth,
        endpoint_sha256=endpoint_sha256(endpoint.harness, endpoint.env),
        policy_hash=harness.policy_hash(spec.allowed_tools, sandbox),
        # Not of the filled-in prompt: that has the task's paths, so it differs for each task.
        prompt_sha256=hashlib.sha256(spec.prompt_template.encode("utf-8")).hexdigest(),
        harness_version=attempt.harness_version,
        runner_token=runner_token,
        bridge_token=bridge_token,
        wall_clock_s=spec.wall_clock_minutes * 60,
        lease_ttl_s=scheduler["lease_ttl_minutes"] * 60,
        heartbeat_s=scheduler["lease_heartbeat_minutes"] * 60,
        fixture_dir=evals_dir / "fixtures" / fixture_name(task.source) if fixture else None,
        graders_file=evals_dir / "graders.py" if fixture else None,
        recording=recording,
    )


def _class_outputs(class_: str) -> tuple[str, ...]:
    outputs = _CLASS_OUTPUTS.get(class_)
    if outputs is None:
        raise ValueError(f"class {class_!r} has no entry in the output table")
    return outputs


def _endpoint(config: Config, id_: str) -> Endpoint:
    for endpoint in endpoints(config):
        if endpoint.id == id_:
            return endpoint
    raise ValueError(f"endpoint {id_!r} is not in the config")


def _prompt(template: str, task_dir: Path) -> str:
    # Not safe_substitute(): a broken template must never reach a model.
    paths = {name: str(task_dir / path) for name, path in _PROMPT_PATHS.items()}
    return Template(template).substitute(paths)
