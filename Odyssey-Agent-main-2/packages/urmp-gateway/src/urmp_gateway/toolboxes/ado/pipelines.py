import yaml
from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role, ToolErrorCode
from urmp_contracts.tools.ado import (
    BuildDefinition,
    BuildDefinitions,
    PipelineResources,
    PipelinesResources,
    ProjectArgs,
    RepositoryResource,
)

from urmp_gateway.errors import GatewayError
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import API_7_1, get_object, list_values, segment
from urmp_gateway.toolboxes.ado.git import file_params, project_scope
from urmp_gateway.toolboxes.records import provider_record, unreadable

# Build definitions carry the YAML file, its repository and the repository's default branch, so
# one listing finds every pipeline's YAML (process type 2; 1 is a classic designer pipeline).
DEFINITIONS_PARAMS = {**API_7_1, "includeAllProperties": "true"}
YAML_PROCESS = 2
AZURE_REPOS = "TfsGit"
# In YAML, type git is an Azure Repos repository of the same org, named project/repo, or repo
# for one in the pipeline's own project.
YAML_AZURE_REPOS = "git"
BRANCH_PREFIX = "refs/heads/"
# Pipeline YAML is a few KB; a file past this is reported, not parsed.
MAX_YAML_CHARS = 1_000_000


def _object(value: JsonValue) -> dict[str, JsonValue]:
    return value if isinstance(value, dict) else {}


def _text(value: JsonValue) -> str | None:
    return value if isinstance(value, str) and value else None


# The repository id, file path and branch of a YAML pipeline whose file is in Azure Repos.
def readable_yaml(definition: dict[str, JsonValue]) -> tuple[str, str, str | None] | None:
    process, repository = _object(definition.get("process")), _object(definition.get("repository"))
    if process.get("type") != YAML_PROCESS or repository.get("type") != AZURE_REPOS:
        return None
    file, repo_id = _text(process.get("yamlFilename")), _text(repository.get("id"))
    if file is None or repo_id is None:
        return None
    branch = _text(repository.get("defaultBranch"))
    return repo_id, "/" + file.lstrip("/"), branch.removeprefix(BRANCH_PREFIX) if branch else None


def _azure_repo(kind: str, name: str, project: str) -> tuple[str | None, str | None]:
    if kind != YAML_AZURE_REPOS:
        return None, None
    owner, _, repo = name.rpartition("/")
    if "/" in owner or not repo:
        return None, None
    return owner or project, repo


def _entry(raw: object, project: str) -> RepositoryResource | None:
    if not isinstance(raw, dict):
        return None
    alias, kind, name = raw.get("repository"), raw.get("type"), raw.get("name")
    if not (isinstance(alias, str) and isinstance(kind, str) and isinstance(name, str)):
        return None
    if not (alias and kind and name):
        return None
    ref, endpoint = raw.get("ref"), raw.get("endpoint")
    owner, repo = _azure_repo(kind, name, project)
    return RepositoryResource(
        alias=alias,
        type=kind,
        name=name,
        ref=ref if isinstance(ref, str) else None,
        endpoint=endpoint if isinstance(endpoint, str) else None,
        project=owner,
        repository=repo,
    )


# The repositories a pipeline's YAML declares, or the reason they cannot be read. Template
# expressions are left as written: resolving them needs a run.
def repository_resources(
    text: str, project: str
) -> tuple[tuple[RepositoryResource, ...], str | None]:
    if len(text) > MAX_YAML_CHARS:
        return (), f"the YAML is larger than {MAX_YAML_CHARS} characters"
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        return (), "the YAML does not parse"
    if document is None:
        return (), None
    if not isinstance(document, dict):
        return (), "the YAML is not a mapping"
    resources = document.get("resources")
    if resources is None:
        return (), None
    listed = resources.get("repositories") if isinstance(resources, dict) else None
    if listed is None and isinstance(resources, dict):
        return (), None
    if not isinstance(listed, list):
        return (), "resources.repositories is not a list"
    entries = [_entry(raw, project) for raw in listed]
    found = tuple(e for e in entries if e is not None)
    skipped = len(entries) - len(found)
    if skipped:
        return found, f"{skipped} resources.repositories entries lack a repository, type or name"
    return found, None


async def _resources(
    ctx: ToolContext, project: str, definition: dict[str, JsonValue]
) -> tuple[tuple[RepositoryResource, ...], str | None]:
    process, repository = _object(definition.get("process")), _object(definition.get("repository"))
    if process.get("type") != YAML_PROCESS:
        return (), None
    found = readable_yaml(definition)
    if found is None:
        kind = _text(repository.get("type"))
        if kind is not None and kind != AZURE_REPOS:
            return (), f"the YAML is in a {kind} repository, which the gateway does not read"
        return (), "the definition names no YAML file"
    repo_id, path, branch = found
    items = f"/{segment(project)}/_apis/git/repositories/{segment(repo_id)}/items"
    try:
        body = await get_object(ctx, items, file_params(path, branch))
    except GatewayError as error:
        if error.code is not ToolErrorCode.NOT_FOUND:
            raise
        return (), "the YAML file was not found on the pipeline's default branch"
    content = body.get("content")
    if not isinstance(content, str):
        raise unreadable(items, "the item has no content")
    return repository_resources(content, project)


async def list_resources_fn(ctx: ToolContext, args: ProjectArgs) -> PipelinesResources:
    path = f"/{segment(args.project)}/_apis/build/definitions"
    pipelines: list[PipelineResources] = []
    for definition in await list_values(ctx, path, DEFINITIONS_PARAMS):
        repositories, problem = await _resources(ctx, args.project, definition)
        process = _object(definition.get("process"))
        repository = _object(definition.get("repository"))
        yaml_path = process.get("yamlFilename") if process.get("type") == YAML_PROCESS else None
        pipelines.append(
            provider_record(
                PipelineResources,
                {
                    "id": definition.get("id"),
                    "name": definition.get("name"),
                    "folder": definition.get("path"),
                    "queue_status": definition.get("queueStatus"),
                    "repository": repository.get("name"),
                    "repository_type": repository.get("type"),
                    "yaml_path": yaml_path,
                    "repositories": [r.model_dump() for r in repositories],
                    "problem": problem,
                },
                path,
            )
        )
    return PipelinesResources(items=tuple(pipelines))


list_resources = tool(
    name="ado.pipelines.list_resources",
    description=(
        "Lists every build pipeline of a project with its repository and, for YAML pipelines in "
        "Azure Repos, the resources.repositories its YAML declares on the default branch."
    ),
    domain=Domain.CICD,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=PipelinesResources,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_resources_fn)


# Every build pipeline of the project by id and name, one paged list read (code.repo-policy).
async def list_definitions_fn(ctx: ToolContext, args: ProjectArgs) -> BuildDefinitions:
    path = f"/{segment(args.project)}/_apis/build/definitions"
    definitions = [
        provider_record(
            BuildDefinition,
            {
                "id": raw.get("id"),
                "name": raw.get("name"),
                "folder": raw.get("path"),
                "queue_status": raw.get("queueStatus"),
            },
            path,
        )
        for raw in await list_values(ctx, path, API_7_1)
    ]
    return BuildDefinitions(items=tuple(definitions))


list_definitions = tool(
    name="ado.build.list_definitions",
    description=(
        "Lists every build pipeline of a project with its id, name, folder and queue status,"
        " without reading its YAML."
    ),
    domain=Domain.CICD,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=BuildDefinitions,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_definitions_fn)
