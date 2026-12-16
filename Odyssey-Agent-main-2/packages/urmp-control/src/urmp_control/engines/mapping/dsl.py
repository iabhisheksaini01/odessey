import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import Field, JsonValue, ValidationError, model_validator
from urmp_contracts.base import ContractModel
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.ids import NonEmpty

from urmp_control.engines.mapping.functions import FUNCTIONS

# The mapping DSL (doc 10, 3.2; ADR-025). A map file turns one input object into one output
# object through ordered rules. Expressions are parsed by a small tokenizer into a fixed set of
# nodes (path, literal, call, in); nothing is ever passed to eval.

PATH = r"\$(?:\.[A-Za-z_][A-Za-z0-9_]*)+"
_TOKEN = re.compile(
    rf"\s*(?:(?P<path>{PATH})|(?P<string>'[^']*')|(?P<number>-?\d+)"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_]*)|(?P<punct>[(),]))"
)
_PATH_IN_TEXT = re.compile(PATH)
_CONTEXT_KEY = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z0-9_-]+)*$")
OPERATORS = frozenset({"eq", "in", "not_in", "regex", "exists", "empty", "contains", "gt"})
# Every input also carries the call's arguments and the run context under these names.
RESERVED = ("call", "context")
KEYWORDS: dict[str, JsonValue] = {"true": True, "false": False, "null": None}


class MappingError(Exception):
    pass


class DslLowering(StrEnum):
    NATIVE = "native"
    EMULATED = "emulated"
    KEPT = "kept"
    GAP = "gap"
    # A known input with no deterministic rule yet: the Mapping Agent proposes one (doc 10, 8.2).
    UNMAPPED = "unmapped"


# Later is worse; a result takes the worst lowering of the rules that matched.
LOWERING_ORDER = tuple(DslLowering)


@dataclass(frozen=True, slots=True)
class PathRef:
    parts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Const:
    value: JsonValue


@dataclass(frozen=True, slots=True)
class Call:
    name: str
    args: tuple["Node", ...]


@dataclass(frozen=True, slots=True)
class In:
    item: "Node"
    container: "Node"


@dataclass(frozen=True, slots=True)
class Template:
    text: str
    refs: tuple[PathRef, ...]


Node = PathRef | Const | Call | In | Template


def path_ref(text: str) -> PathRef:
    return PathRef(tuple(text.split(".")[1:]))


def _tokens(text: str) -> Iterator[tuple[str, str]]:
    position = 0
    while position < len(text):
        match = _TOKEN.match(text, position)
        if match is None or match.end() == position:
            if text[position:].strip():
                raise MappingError(f"cannot read {text!r} at {position}")
            return
        kind = match.lastgroup
        if kind is not None:
            yield kind, match[kind]
        position = match.end()


class _Parser:
    def __init__(self, text: str) -> None:
        self.tokens = list(_tokens(text))
        self.position = 0

    def peek(self) -> tuple[str, str] | None:
        return self.tokens[self.position] if self.position < len(self.tokens) else None

    def take(self) -> tuple[str, str]:
        token = self.peek()
        if token is None:
            raise MappingError("expression ends too early")
        self.position += 1
        return token

    def expression(self) -> Node:
        item = self.operand()
        if self.peek() == ("name", "in"):
            self.take()
            return In(item, self.operand())
        return item

    def operand(self) -> Node:
        kind, text = self.take()
        if kind == "path":
            return path_ref(text)
        if kind == "string":
            return Const(text[1:-1])
        if kind == "number":
            return Const(int(text))
        if kind == "name" and self.peek() == ("punct", "("):
            return self.call(text)
        if kind == "name" and text in KEYWORDS:
            return Const(KEYWORDS[text])
        raise MappingError(f"unexpected {text!r}")

    def call(self, name: str) -> Call:
        self.take()
        args: list[Node] = []
        if self.peek() == ("punct", ")"):
            self.take()
            return Call(name, ())
        while True:
            args.append(self.expression())
            _, separator = self.take()
            if separator == ")":
                return Call(name, tuple(args))
            if separator != ",":
                raise MappingError(f"expected , or ) after an argument of {name}")


def _check_calls(node: Node) -> None:
    if isinstance(node, In):
        _check_calls(node.item)
        _check_calls(node.container)
    if not isinstance(node, Call):
        return
    function = FUNCTIONS.get(node.name)
    if function is None:
        raise MappingError(f"unknown function {node.name}")
    count = len(node.args)
    if count < function.min_args or (function.max_args is not None and count > function.max_args):
        raise MappingError(f"{node.name} takes {function.arity} arguments, got {count}")
    for arg in node.args:
        _check_calls(arg)


# A string in emit, requires or notes is an expression when it parses as a path, a call or an
# `in` test; otherwise a template when it holds $. paths; otherwise plain text.
@cache
def compile_text(text: str) -> Node:
    try:
        parser = _Parser(text)
        node = parser.expression()
        complete = parser.peek() is None
    except MappingError:
        node, complete = Const(text), False
    if complete and isinstance(node, PathRef | Call | In):
        _check_calls(node)
        return node
    refs = tuple(path_ref(found) for found in _PATH_IN_TEXT.findall(text))
    return Template(text, refs) if refs else Const(text)


def _compile_all(value: JsonValue) -> None:
    if isinstance(value, str):
        compile_text(value)
    elif isinstance(value, list):
        for item in value:
            _compile_all(item)
    elif isinstance(value, dict):
        for item in value.values():
            _compile_all(item)


# A predicate is a value (equality) or a one-key mapping {operator: operand}.
def predicate(spec: JsonValue) -> tuple[str, JsonValue]:
    if isinstance(spec, dict) and len(spec) == 1:
        operator, operand = next(iter(spec.items()))
        if operator in OPERATORS:
            return operator, operand
    if isinstance(spec, dict):
        raise MappingError(f"a predicate is a value or one of {', '.join(sorted(OPERATORS))}")
    return "eq", spec


def check_predicates(predicates: Mapping[str, JsonValue], context: bool) -> None:
    for key, spec in predicates.items():
        if context and not _CONTEXT_KEY.match(key):
            raise MappingError(f"when key {key!r} is not a context path such as target.plan")
        if not context and key.startswith("$") and not re.fullmatch(PATH, key):
            raise MappingError(f"match key {key!r} is not a $. path")
        operator, operand = predicate(spec)
        if operator == "regex":
            if not isinstance(operand, str):
                raise MappingError(f"regex for {key} must be a string")
            try:
                re.compile(operand)
            except re.error as error:
                raise MappingError(f"regex for {key} does not compile: {error}") from None
        if operator in {"exists", "empty"} and not isinstance(operand, bool):
            raise MappingError(f"{operator} for {key} must be true or false")
        if operator in {"in", "not_in"} and not isinstance(operand, list):
            raise MappingError(f"{operator} for {key} must be a list")
        if operator == "gt" and (isinstance(operand, bool) or not isinstance(operand, int)):
            raise MappingError(f"gt for {key} must be an integer")


class RuleTest(ContractModel):
    input: dict[str, JsonValue]
    context: dict[str, JsonValue] = Field(default_factory=dict)
    tables: dict[str, dict[str, JsonValue]] = Field(default_factory=dict)
    matches: bool = True
    emit: dict[str, JsonValue] | None = None

    @model_validator(mode="after")
    def _expectation(self) -> Self:
        if self.matches == (self.emit is None):
            raise ValueError("a test expects emit when the rule matches, and nothing otherwise")
        return self


class MapRule(ContractModel):
    id: Annotated[str, Field(pattern=r"^[a-z0-9_-]+#[a-z0-9_]+$")]
    match: dict[str, JsonValue] = Field(default_factory=dict)
    when: dict[str, JsonValue] = Field(default_factory=dict)
    emit: dict[str, JsonValue] = Field(default_factory=dict)
    lowering: DslLowering | None = None
    requires: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    continue_: bool = Field(default=False, alias="continue")
    tests: tuple[RuleTest, ...] = ()

    @model_validator(mode="after")
    def _valid(self) -> Self:
        if not self.continue_ and self.lowering is None:
            raise ValueError("a rule that ends evaluation (continue: false) needs a lowering")
        try:
            check_predicates(self.match, context=False)
            check_predicates(self.when, context=True)
            for text in (*self.requires, *self.notes):
                compile_text(text)
            _compile_all(self.emit)
        except MappingError as error:
            raise ValueError(str(error)) from None
        return self


class Each(ContractModel):
    path: Annotated[str, Field(pattern=rf"^{PATH}$")]
    as_: Annotated[str, Field(alias="as", pattern=r"^[a-z][a-z0-9_]*$")]


class Join(ContractModel):
    table: NonEmpty
    key: Annotated[str, Field(pattern=rf"^{PATH}$")]
    # Optional: an input with no entry joins null. Otherwise a missing entry fails the input.
    optional: bool = False


class MapFile(ContractModel):
    # A gateway tool name for source maps (each input is one item of its output), or
    # "canonical" for target maps (each input is one canonical entity).
    from_: NonEmpty = Field(alias="from")
    to: Literal["canonical", "github"]
    each: Each | None = None
    join: dict[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")], Join] = Field(
        default_factory=dict
    )
    signature: NonEmpty
    rules: Annotated[tuple[MapRule, ...], Field(min_length=1)]
    # The canonical form of an input no rule maps, merged over what the rules emitted; it may
    # read $.signature (ADR-047). The result stays UNMAPPED for the Mapping Agent and can still
    # become a record that says it is unmapped.
    unmapped: dict[str, JsonValue] | None = None

    @model_validator(mode="after")
    def _valid(self) -> Self:
        ids = [rule.id for rule in self.rules]
        repeated = sorted({rule_id for rule_id in ids if ids.count(rule_id) > 1})
        if repeated:
            raise ValueError(f"rule ids used more than once: {', '.join(repeated)}")
        bound = [*([self.each.as_] if self.each else []), *self.join, *RESERVED]
        if len(bound) != len(set(bound)):
            raise ValueError("each, join, call and context must bind different names")
        try:
            compile_text(self.signature)
            if self.unmapped is not None:
                _compile_all(self.unmapped)
        except MappingError as error:
            raise ValueError(str(error)) from None
        return self


def load_map_file(path: Path) -> MapFile:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise ConfigError(f"{path.name}: not valid yaml ({error})") from None
    try:
        return MapFile.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"{path.name}: {describe_validation_error(error)}") from None
