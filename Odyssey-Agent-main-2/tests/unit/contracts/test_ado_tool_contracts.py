import pytest
from pydantic import ValidationError
from urmp_contracts.tools.ado import ProjectArgs, RepositoryArgs

pytestmark = pytest.mark.unit


def test_names_are_accepted() -> None:
    args = RepositoryArgs(project="Contoso Project", repository="payments-api")
    assert (args.project, args.repository) == ("Contoso Project", "payments-api")


@pytest.mark.parametrize("value", ["", "e17e4084-f707-4a0e-b56c-bf1ad5b00b39", "a/b", "x" * 257])
def test_project_must_be_a_name_not_an_id_or_path(value: str) -> None:
    with pytest.raises(ValidationError, match="project"):
        ProjectArgs(project=value)


def test_repository_id_is_refused() -> None:
    with pytest.raises(ValidationError, match="name, not an id"):
        RepositoryArgs(project="Payments", repository="E17E4084-F707-4A0E-B56C-BF1AD5B00B39")
