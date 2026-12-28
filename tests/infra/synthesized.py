"""A stack as the CDK wrote it for CloudFormation, read back for the tests."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aws_cdk.cx_api import CloudFormationStackArtifact

ALERT_EMAIL = "alerts@example.com"


class SynthesizedStack:
    """The template of a stack, and what its resources have to do with each other.

    `split_files`, `record_events` and `post_parts` are found by the name of their handler. Queues
    are found through the function they feed, so that swapped queues do not go unnoticed.
    """

    def __init__(self, artifact: CloudFormationStackArtifact) -> None:
        self.artifact = artifact
        self.template: Any = artifact.template
        self.directory = Path(artifact.assembly.directory)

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
        """The actions that a role allows, by resource. `key` gives the keys."""
        allowed = defaultdict(set)
        for statement in self.statements(role):
            assert statement["Effect"] == "Allow"
            for resource in as_list(statement["Resource"]):
                allowed[key(resource)].update(as_list(statement["Action"]))
        return dict(allowed)

    def dependencies(self) -> dict[str, set[str]]:
        """The resources that each resource needs. CloudFormation deletes them after it."""
        resources = self.template["Resources"]
        return {
            id: {*as_list(resource.get("DependsOn", [])), *_referred_to(resource)} & set(resources)
            for id, resource in resources.items()
        }


def ref(id: str) -> dict[str, str]:
    return {"Ref": id}


def arn(id: str) -> dict[str, list[str]]:
    return {"Fn::GetAtt": [id, "Arn"]}


def key(value: object) -> str:
    """A reference in a template as the key of a dict."""
    return json.dumps(value, sort_keys=True)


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
