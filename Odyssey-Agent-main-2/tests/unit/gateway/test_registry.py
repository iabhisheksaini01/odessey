from dataclasses import replace

import pytest
from gateway_fakes import (
    SPECS,
    RenameIn,
    RepoIn,
    RepoOut,
    ado_scope,
    find_by_name,
    find_repo,
    get_repo,
    get_repo_fn,
    rename_repo,
)
from pydantic import BaseModel, Field
from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import ItemList, Role
from urmp_contracts.errors import ConfigError
from urmp_contracts.skill_pack import ToolInfo
from urmp_gateway.registry import ToolRegistry, ToolSpec, tool
from urmp_gateway.toolboxes.ado import ADO_TOOLS

pytestmark = pytest.mark.unit


def test_registry_finds_tools_by_name() -> None:
    registry = ToolRegistry.from_specs(SPECS)
    assert registry.get("ado.git.get_repository") is get_repo
    assert registry.get("ado.git.missing") is None


def test_registry_lists_tools_in_name_order() -> None:
    names = [spec.name for spec in ToolRegistry.from_specs(SPECS).all()]
    assert names == sorted(names)


def test_duplicate_tool_names_are_refused() -> None:
    with pytest.raises(ConfigError, match=r"ado\.git\.get_repository"):
        ToolRegistry.from_specs((get_repo, get_repo))


@pytest.mark.parametrize("name", ["Ado.git.get", "ado", "ado.git.get-repo", "ado..git"])
def test_tool_names_must_be_dotted_lower_case(name: str) -> None:
    with pytest.raises(ConfigError, match="name"):
        ToolRegistry.from_specs((replace(get_repo, name=name),))


def test_read_back_must_return_the_write_output_model() -> None:
    other = replace(find_by_name, output_model=RenameIn)
    with pytest.raises(ConfigError, match="output model"):
        ToolRegistry.from_specs((other, rename_repo))


@pytest.mark.parametrize(
    ("field", "spec"),
    [
        ("natural_key", replace(rename_repo, natural_key=None)),
        ("read_back", replace(rename_repo, read_back=None)),
        ("dry_run", replace(rename_repo, dry_run=None)),
    ],
)
def test_execute_tool_needs_key_read_back_and_dry_run(field: str, spec: ToolSpec) -> None:
    with pytest.raises(ConfigError, match=field):
        ToolRegistry.from_specs((find_repo, spec))


def test_read_back_must_name_a_registered_tool() -> None:
    with pytest.raises(ConfigError, match="read_back"):
        ToolRegistry.from_specs((rename_repo,))


def test_read_back_must_be_a_read_tool() -> None:
    writer = replace(rename_repo, read_back="github.repos.update")
    with pytest.raises(ConfigError, match="read_back"):
        ToolRegistry.from_specs((find_by_name, writer))


@pytest.mark.parametrize(
    ("field", "spec"),
    [
        ("natural_key", replace(get_repo, natural_key=rename_repo.natural_key)),
        ("read_back", replace(get_repo, read_back=rename_repo.read_back)),
        ("dry_run", replace(get_repo, dry_run=rename_repo.dry_run)),
    ],
)
def test_read_tool_cannot_declare_write_hooks(field: str, spec: ToolSpec) -> None:
    with pytest.raises(ConfigError, match=field):
        ToolRegistry.from_specs((spec,))


def test_read_tool_cannot_be_destructive() -> None:
    with pytest.raises(ConfigError, match="destructive"):
        ToolRegistry.from_specs((replace(get_repo, destructive=True),))


def test_admin_tools_are_refused() -> None:
    with pytest.raises(ConfigError, match="admin"):
        ToolRegistry.from_specs((replace(get_repo, role=Role.ADMIN),))


def test_open_input_models_are_refused() -> None:
    class LooseIn(BaseModel):
        project: str
        repository: str

    with pytest.raises(ConfigError, match="input_model"):
        ToolRegistry.from_specs((replace(get_repo, input_model=LooseIn),))  # type: ignore[arg-type]


def test_endpoint_class_must_be_dotted() -> None:
    with pytest.raises(ConfigError, match="endpoint_class"):
        ToolRegistry.from_specs((replace(get_repo, endpoint_class="fast"),))


def test_annotations_follow_the_role() -> None:
    assert get_repo.annotations == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
    }
    assert rename_repo.annotations == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
    }


def test_decorator_keeps_the_declared_fields() -> None:
    spec = tool(
        name="ado.git.get_item",
        description="Test tool.",
        domain=Domain.CODE,
        role=Role.READ,
        input_model=RepoIn,
        output_model=get_repo.output_model,
        endpoint_class="ado.rest.read",
        scope=ado_scope,
    )(get_repo_fn)
    assert (spec.name, spec.domain, spec.role) == ("ado.git.get_item", Domain.CODE, Role.READ)
    assert spec.input_model is RepoIn


class Repos(ItemList[RepoOut]):
    pass


class ReposWithTotal(ItemList[RepoOut]):
    total: int


def test_list_output_may_carry_only_its_items() -> None:
    with pytest.raises(ConfigError, match="only items"):
        ToolRegistry.from_specs((replace(get_repo, output_model=ReposWithTotal),))


def test_list_output_with_only_items_is_accepted() -> None:
    spec = replace(get_repo, output_model=Repos)
    assert ToolRegistry.from_specs((spec,)).get(spec.name) is spec


class AliasedIn(ContractModel):
    project: str
    from_: str = Field(alias="from")


def test_tool_info_names_arguments_as_callers_send_them() -> None:
    aliased = replace(get_repo, name="ado.git.aliased", input_model=AliasedIn)
    infos = ToolRegistry.from_specs((get_repo, aliased)).infos()
    assert infos["ado.git.aliased"].arguments == frozenset({"project", "from"})
    assert infos["ado.git.get_repository"] == ToolInfo(
        "ado.git.get_repository", Role.READ, frozenset({"project", "repository"})
    )


@pytest.mark.parametrize("description", ["", "   "])
def test_tool_needs_a_description(description: str) -> None:
    with pytest.raises(ConfigError, match="description"):
        ToolRegistry.from_specs((replace(get_repo, description=description),))


@pytest.mark.parametrize("spec", ADO_TOOLS, ids=lambda s: s.name)
def test_every_ado_tool_has_a_description(spec: ToolSpec) -> None:
    assert spec.description.strip()
