"""Stacks as the CDK wrote them for CloudFormation, read back for the tests."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aws_cdk.cx_api import CloudFormationStackArtifact

ALERT_EMAIL = "alerts@example.com"

# What the CDK adds to every template, to refuse an account that is not prepared for it.
_ADDED_BY_THE_CDK = {"Parameters": {"BootstrapVersion"}, "Rules": {"CheckBootstrapVersion"}}


class SynthesizedStacks:
    """The templates of some stacks, and what their resources have to do with each other.

    `template` holds the resources and the outputs of all of them, as if they were one stack.
    `artifacts` gives each stack, and `stacks` the logical IDs in it, by the name of the stack.

    `split_files`, `record_events` and `post_parts` are found by the name of their handler. Queues
    are found through the function they feed, so that swapped queues do not go unnoticed.
    """

    def __init__(self, artifacts: Iterable[CloudFormationStackArtifact]) -> None:
        self.artifacts = {artifact.stack_name: artifact for artifact in artifacts}
        [directory] = {artifact.assembly.directory for artifact in self.artifacts.values()}
        self.directory = Path(directory)
        templates = {name: artifact.template for name, artifact in self.artifacts.items()}
        self.template = _joined(templates)
        self.stacks = {name: set(template["Resources"]) for name, template in templates.items()}

    def resources(self, type: str) -> dict[str, Any]:
        """The properties of every resource of a type, by logical ID. There has to be one."""
        found = {
            id: resource.get("Properties", {})
            for id, resource in self.template["Resources"].items()
            if resource["Type"] == type
        }
        assert found, f"the stack has no {type}"
        return found

    def only(self, type: str) -> tuple[str, Any]:
        """The logical ID and the properties of the only resource of a type."""
        [resource] = self.resources(type).items()
        return resource

    def functions(self) -> dict[str, tuple[str, Any]]:
        """Our functions by the name of their handler. The CDK's helpers are not in Python."""
        return {
            properties["Handler"].rpartition(".")[2]: (id, properties)
            for id, properties in self.resources("AWS::Lambda::Function").items()
            if properties["Runtime"].startswith("python")
        }

    def event_source(self, function: str) -> Any:
        """The one event source that feeds a function."""
        id, _ = self.functions()[function]
        [source] = [
            source
            for source in self.resources("AWS::Lambda::EventSourceMapping").values()
            if source["FunctionName"] == ref(id)
        ]
        return source

    def queue(self, function: str) -> str:
        """The logical ID of the queue that feeds a function."""
        return _id_in(self.event_source(function)["EventSourceArn"])

    def dead_letters(self, function: str) -> str:
        """The logical ID of the dead-letter queue behind the queue that feeds a function."""
        queue = self.resources("AWS::SQS::Queue")[self.queue(function)]
        return _id_in(queue["RedrivePolicy"]["deadLetterTargetArn"])

    def role(self, function: str) -> str:
        """The logical ID of the role of a function."""
        _, properties = self.functions()[function]
        return _id_in(properties["Role"])

    def statements(self, role: str) -> list[Any]:
        """Everything that a role says, in the role itself or attached to it."""
        policies = list(self.resources("AWS::IAM::Role")[role].get("Policies", []))
        policies += [
            resource["Properties"]
            for resource in self.template["Resources"].values()
            if resource["Type"] in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy")
            and ref(role) in resource["Properties"].get("Roles", [])
        ]
        return [s for policy in policies for s in policy["PolicyDocument"]["Statement"]]

    def allowed(self, role: str) -> dict[str, set[str]]:
        """The actions that a role allows, by resource. `right_on` gives the keys."""
        allowed = defaultdict(set)
        for statement in self.statements(role):
            assert statement["Effect"] == "Allow"
            for resource in as_list(statement["Resource"]):
                allowed[right_on(resource, statement.get("Condition"))].update(
                    as_list(statement["Action"])
                )
        return dict(allowed)

    def dependencies(self) -> dict[str, set[str]]:
        """The resources that each resource needs. CloudFormation deletes them after it."""
        resources = self.template["Resources"]
        return {id: _needed_by(resource) & set(resources) for id, resource in resources.items()}


def ref(id: str) -> dict[str, str]:
    return {"Ref": id}


def arn(id: str) -> dict[str, list[str]]:
    return {"Fn::GetAtt": [id, "Arn"]}


def key(value: object) -> str:
    """A reference in a template as the key of a dict."""
    return json.dumps(value, sort_keys=True)


def right_on(resource: object, condition: object = None) -> str:
    """The key of what a role may do there. A right with a condition is not one without it."""
    return key(resource) if condition is None else key([resource, condition])


def as_list(value: Any) -> list[Any]:
    """IAM takes one text in place of a list of one."""
    return value if isinstance(value, list) else [value]


def names_in(value: object) -> Iterator[str]:
    """The name of every property in a part of a template, at any depth."""
    if isinstance(value, Mapping):
        for name, inner in value.items():
            yield name
            yield from names_in(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from names_in(inner)


def _joined(templates: Mapping[str, Any]) -> Any:
    """One template with the resources and outputs of several stacks, given by name.

    A stack exports what others need, and they import it by name. Where something is imported, the
    result has what it stands for. Fails if anything would be left out.
    """
    outputs = [output for t in templates.values() for output in t.get("Outputs", {}).items()]
    exports = {o["Export"]["Name"]: o["Value"] for _, o in outputs if "Export" in o}

    def imported(reference: Any) -> Any:
        match reference:
            case {"Fn::ImportValue": str(name)}:
                assert name in exports, f"no stack exports {name}"
                return _with_references(exports[name], imported)
        return reference

    resources: dict[str, Any] = {}
    for name, template in templates.items():
        for section in set(template) - {"Resources", "Outputs"}:
            ignored = set(template[section]) - _ADDED_BY_THE_CDK.get(section, set())
            assert not ignored, f"{name} has {section} {sorted(ignored)}, which would be left out"
        twice = template["Resources"].keys() & resources.keys()
        assert not twice, f"{sorted(twice)} of {name} are in another stack as well"
        resources |= _with_references(template["Resources"], imported)

    own = [(id, output) for id, output in outputs if "Export" not in output]
    assert len(dict(own)) == len(own), "two stacks have an output of the same name"
    joined = {"Resources": resources, "Outputs": _with_references(dict(own), imported)}
    used = set(_referred_to(joined["Outputs"])).union(*map(_needed_by, resources.values()))
    unknown = {id for id in used - set(resources) if not id.startswith("AWS::")}
    assert not unknown, f"{sorted(unknown)} are used and are no resources"
    return joined


def _with_references(value: Any, replace: Callable[[Any], Any]) -> Any:
    """A copy of a part of a template, with `replace` applied to every reference in it."""
    match value:
        case {"Ref": _} | {"Fn::GetAtt": _} | {"Fn::ImportValue": _}:
            return replace(value)
        case Mapping():
            return {name: _with_references(inner, replace) for name, inner in value.items()}
        case list():
            return [_with_references(inner, replace) for inner in value]
    return value


def _needed_by(resource: Any) -> set[str]:
    """The logical ID of everything that a resource refers to or waits for."""
    return {*as_list(resource.get("DependsOn", [])), *_referred_to(resource)}


def _referred_to(value: object) -> Iterator[str]:
    """The logical ID in every reference in a part of a template, at any depth."""
    match value:
        case {"Ref": str(id)} | {"Fn::GetAtt": [str(id), *_]}:
            yield id
        case Mapping():
            for inner in value.values():
                yield from _referred_to(inner)
        case list():
            for inner in value:
                yield from _referred_to(inner)


def _id_in(reference: Any) -> str:
    """The resource whose ARN this is."""
    id, attribute = reference["Fn::GetAtt"]
    assert attribute == "Arn"
    return str(id)
