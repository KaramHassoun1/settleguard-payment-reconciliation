"""A stack as the CDK wrote it for CloudFormation, read back for the tests."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aws_cdk.cx_api import CloudFormationStackArtifact

ALERT_EMAIL = "alerts@example.com"

# The type of a sub-stack in the template of its parent.
SUB_STACK = "AWS::CloudFormation::Stack"
# What the parent may say about a sub-stack as a whole. Anything else, such as a condition, would be
# lost when the templates become one. `DependsOn` is lost as well, but the test for sub-stacks that
# wait for each other reads it in `parent`.
_SUB_STACK_KEYS = {
    "Type",
    "Properties",
    "DeletionPolicy",
    "UpdateReplacePolicy",
    "DependsOn",
    "Metadata",
}


class SynthesizedStack:
    """The template of a stack, and what its resources have to do with each other.

    `template` holds the resources of the stack and of its sub-stacks, as if they were in one stack.
    `parent` is the template of the stack itself, as written. `sub_stacks` gives the logical IDs in
    each sub-stack, by the logical ID of the sub-stack.

    `split_files`, `record_events` and `post_parts` are found by the name of their handler. Queues
    are found through the function they feed, so that swapped queues do not go unnoticed.
    """

    def __init__(self, artifact: CloudFormationStackArtifact) -> None:
        self.artifact = artifact
        self.directory = Path(artifact.assembly.directory)
        self.parent: Any = artifact.template
        templates = self._sub_stack_templates()
        self.template = _flattened(self.parent, templates)
        self.sub_stacks = {id: set(template["Resources"]) for id, template in templates.items()}

    def _sub_stack_templates(self) -> dict[str, Any]:
        """The template of every sub-stack, by its logical ID. Fails if one is not there."""
        assets = json.loads((self.directory / f"{self.artifact.id}.assets.json").read_text())
        templates = {}
        for id, resource in sub_stacks_in(self.parent).items():
            # The CDK uploads the asset `<hash>` as the object `<hash>.json`.
            [*_, name] = resource["Properties"]["TemplateURL"]["Fn::Join"][1]
            asset = assets["files"][name.removeprefix("/").removesuffix(".json")]
            path = self.directory / asset["source"]["path"]
            templates[id] = json.loads(path.read_text())
        return templates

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
        return dependencies_in(self.template)


def dependencies_in(template: Any) -> dict[str, set[str]]:
    """The resources in a template that each of them needs."""
    resources = template["Resources"]
    return {id: _needed_by(resource) & set(resources) for id, resource in resources.items()}


def sub_stacks_in(template: Any) -> dict[str, Any]:
    """The sub-stacks as resources of a template, by logical ID."""
    return {
        id: resource
        for id, resource in template["Resources"].items()
        if resource["Type"] == SUB_STACK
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


def _flattened(parent: Any, sub_stacks: Mapping[str, Any]) -> Any:
    """One template with the resources of a stack and of its sub-stacks, given by logical ID.

    A sub-stack gets what it needs as parameters, and gives what others need as outputs. Where one
    of these is used, the result has what it stands for. Fails if anything would be left out.
    """

    def in_parent(reference: Any) -> Any:
        match reference:
            case {"Fn::GetAtt": [str(id), str(attribute)]} if id in sub_stacks:
                output = sub_stacks[id]["Outputs"][attribute.removeprefix("Outputs.")]
                return _with_references(output["Value"], partial(in_sub_stack, id))
        return reference

    def in_sub_stack(id: str, reference: Any) -> Any:
        match reference:
            case {"Ref": str(name)} if name in sub_stacks[id].get("Parameters", {}):
                value = parent["Resources"][id]["Properties"]["Parameters"][name]
                return _with_references(value, in_parent)
        return reference

    template = _with_references(parent, in_parent)
    resources = template["Resources"]
    for id in sub_stacks:
        lost = set(resources.pop(id)) - _SUB_STACK_KEYS
        assert not lost, f"the parent gives {id} {sorted(lost)}, which would be left out"
    for id, sub_stack in sub_stacks.items():
        ignored = set(sub_stack) - {"Resources", "Parameters", "Outputs"}
        assert not ignored, f"{id} has {sorted(ignored)}, which would be left out"
        inner = _with_references(sub_stack["Resources"], partial(in_sub_stack, id))
        twice = inner.keys() & resources.keys()
        assert not twice, f"{sorted(twice)} of {id} are in another stack as well"
        resources |= inner

    deeper = list(sub_stacks_in(template))
    assert not deeper, f"what is in {deeper} would be left out"
    used = set(_referred_to(template.get("Outputs", {}))).union(
        *map(_needed_by, resources.values())
    )
    unknown = {id for id in used - set(resources) if not id.startswith("AWS::")}
    assert not unknown, f"{sorted(unknown)} are used and are no resources"
    return template


def _with_references(value: Any, replace: Callable[[Any], Any]) -> Any:
    """A copy of a part of a template, with `replace` applied to every reference in it."""
    match value:
        case {"Ref": _} | {"Fn::GetAtt": _}:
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
