"""The endpoint for a label and a class."""

from collections.abc import Sequence

import pytest

from evalwright.config.load import load
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskLabel
from evalwright.security.endpoints import Endpoint, allows, choose, endpoints

PUBLIC, WORK, PRIVATE = TaskLabel.PUBLIC, TaskLabel.WORK_CONFIDENTIAL, TaskLabel.PRIVATE
ENV_VALUE = "fictitious-value"
NO_PUBLIC = (
    "no endpoint takes the label public: add it to the labels of one in config.local.yaml, "
    "restart the daemon, then add the task again"
)


def _endpoint(id_: str, *labels: TaskLabel, classes: tuple[str, ...] | None = None) -> Endpoint:
    return Endpoint(id_, "claude_code", "cloud_profile", labels, classes, {"REGION": ENV_VALUE})


class Passed:
    """Says that the endpoints with these IDs passed, and records which ones it was asked about."""

    def __init__(self, *ids: str) -> None:
        self.ids = ids
        self.asked: list[str] = []

    def __call__(self, endpoint: Endpoint) -> bool:
        self.asked.append(endpoint.id)
        return endpoint.id in self.ids


def _refusal(
    candidates: Sequence[Endpoint], label: TaskLabel, class_: str, passed: Passed
) -> EvalwrightError:
    """The error ``choose`` raises, whose text never holds a value of ``env``."""
    with pytest.raises(EvalwrightError) as caught:
        choose(candidates, label, class_, passed)
    assert ENV_VALUE not in str(caught.value)
    assert ENV_VALUE not in repr(caught.value)
    return caught.value


def _assert_blocked(
    candidates: Sequence[Endpoint],
    label: TaskLabel,
    class_: str = "mr_review",
    *,
    hint: str | None = None,
) -> None:
    """``choose`` refuses with ``hint``, by default the one that names the label and the class."""
    passed = Passed(*(endpoint.id for endpoint in candidates))
    error = _refusal(candidates, label, class_, passed)
    assert error.code is ErrorCode.LABEL_BLOCKED
    assert error.data == {
        "check": "endpoint_label",
        "hint": hint or f"no endpoint in the config allows {label.value} for {class_}",
    }
    assert passed.asked == []


def test_endpoints_keep_the_order_and_the_values_of_the_config(tmp_path):
    (tmp_path / "config.yaml").write_text(
        f"""
endpoints:
  - id: zeta
    harness: claude_code
    auth: cloud_profile
    labels: [public, work_confidential]
    classes: [research]
    env: {{CLAUDE_CODE_USE_BEDROCK: "1", REGION: {ENV_VALUE}}}
  - {{id: alpha, harness: claude_code, auth: subscription_login, labels: [public]}}
  - {{id: none, harness: claude_code, auth: subscription_login, labels: [], classes: []}}
""",
        encoding="utf-8",
    )
    found = endpoints(load(tmp_path))
    assert found == (
        Endpoint(
            "zeta",
            "claude_code",
            "cloud_profile",
            (PUBLIC, WORK),
            ("research",),
            {"CLAUDE_CODE_USE_BEDROCK": "1", "REGION": ENV_VALUE},
        ),
        Endpoint("alpha", "claude_code", "subscription_login", (PUBLIC,), None, {}),
        Endpoint("none", "claude_code", "subscription_login", (), (), {}),
    )
    assert all(isinstance(label, TaskLabel) for endpoint in found for label in endpoint.labels)
    assert ENV_VALUE not in repr(found)


def test_a_config_without_endpoints_gives_none(tmp_path):
    (tmp_path / "config.yaml").write_text("endpoints: []", encoding="utf-8")
    assert endpoints(load(tmp_path)) == ()


@pytest.mark.parametrize("listed", TaskLabel)
@pytest.mark.parametrize("label", TaskLabel)
def test_only_the_very_label_is_allowed(listed, label):
    assert allows(_endpoint("one", listed), label, "research") is (listed is label)


@pytest.mark.parametrize(
    ("classes", "allowed"),
    [
        (None, True),
        (("research", "mr_review"), True),
        (("research",), False),
        ((), False),
    ],
)
def test_only_a_missing_class_list_allows_every_class(classes, allowed):
    assert allows(_endpoint("one", PUBLIC, classes=classes), PUBLIC, "mr_review") is allowed


def test_the_first_endpoint_that_lists_the_label_is_chosen():
    first, second = candidates = [_endpoint("first", PUBLIC), _endpoint("second", PUBLIC, WORK)]
    passed = Passed("first", "second")
    assert choose(candidates, PUBLIC, "mr_review", passed) is first
    assert choose(candidates, WORK, "mr_review", passed) is second
    _assert_blocked(candidates, PRIVATE)


@pytest.mark.parametrize("classes", [("research",), ()])
def test_an_endpoint_for_other_classes_is_never_chosen(classes):
    other = _endpoint("other", PUBLIC, classes=classes)
    fits = _endpoint("fits", PUBLIC)
    assert choose([other, fits], PUBLIC, "mr_review", Passed("other", "fits")) is fits
    _assert_blocked([other], PUBLIC)


def test_the_label_and_the_class_must_be_allowed_by_the_same_endpoint():
    _assert_blocked(
        [_endpoint("label", WORK, classes=("research",)), _endpoint("class", PUBLIC)], WORK
    )


def test_no_endpoints_at_all_is_label_blocked():
    _assert_blocked([], PUBLIC, hint=NO_PUBLIC)


def test_only_a_public_task_that_no_endpoint_takes_gets_the_hint_to_add_the_label():
    work = _endpoint("work", WORK)
    _assert_blocked([work], PUBLIC, hint=NO_PUBLIC)
    _assert_blocked([work], PRIVATE)
    _assert_blocked([_endpoint("open", PUBLIC)], WORK)
    # One that has the label, but not the class, needs another change.
    _assert_blocked([work, _endpoint("research", PUBLIC, classes=("research",))], PUBLIC)


def test_a_public_task_runs_on_a_later_endpoint_that_lists_the_label():
    candidates = [_endpoint("work", WORK), _endpoint("open", PUBLIC)]
    assert choose(candidates, PUBLIC, "mr_review", Passed("work", "open")) is candidates[1]


def test_a_later_endpoint_is_chosen_when_the_first_has_not_passed():
    candidates = [
        _endpoint("work-only", WORK),
        _endpoint("untested", PUBLIC),
        _endpoint("research-only", PUBLIC, classes=("research",)),
        _endpoint("tested", PUBLIC),
        _endpoint("also-tested", PUBLIC),
    ]
    passed = Passed("work-only", "research-only", "tested", "also-tested")
    assert choose(candidates, PUBLIC, "mr_review", passed) is candidates[3]
    assert passed.asked == ["untested", "tested"]


def test_a_pass_of_an_endpoint_that_does_not_allow_the_task_does_not_count():
    candidates = [_endpoint("tested", WORK), _endpoint("one", PUBLIC), _endpoint("two", PUBLIC)]
    passed = Passed("tested")
    error = _refusal(candidates, PUBLIC, "mr_review", passed)
    assert error.code is ErrorCode.SELFTEST_REQUIRED
    assert error.data == {
        "check": "selftest_present",
        "hint": "run: evalwright doctor --live --endpoint one",
    }
    assert passed.asked == ["one", "two"]


def test_an_exception_from_passed_is_not_caught():
    def broken(endpoint: Endpoint) -> bool:
        raise OSError(endpoint.id)

    with pytest.raises(OSError, match="one"):
        choose([_endpoint("one", PUBLIC), _endpoint("two", PUBLIC)], PUBLIC, "research", broken)


def test_the_repr_of_an_endpoint_has_no_env_value():
    assert ENV_VALUE not in repr(_endpoint("one", PUBLIC))
