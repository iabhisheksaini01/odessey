import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

# git and git-lfs at the process boundary, for the rig (ADR-070): a mirror clone makes the
# directory, an LFS fetch writes the objects its remote holds, an LFS push copies the source's
# objects to the target remote. Real git runs in test_lfs.py; the rig cannot reach ADO or GitHub.


@dataclass
class FakeGit:
    # remote URL -> LFS object id -> size
    remotes: dict[str, dict[str, int]] = field(default_factory=dict)
    commands: list[list[str]] = field(default_factory=list)
    origins: dict[Path, str] = field(default_factory=dict)

    def lfs(self, url: str, *sizes: int) -> None:
        self.remotes[url] = {hashlib.sha256(f"{url}:{n}".encode()).hexdigest(): size
                             for n, size in enumerate(sizes)}  # fmt: skip

    async def __call__(self, command: list[str], cwd: Path, env: Mapping[str, str]) -> None:
        self.commands.append(command)
        if command[:2] == ["clone", "--mirror"]:
            url, name = command[-2], command[-1]
            (cwd / name).mkdir()
            self.origins[cwd / name] = url
        elif command[:2] == ["lfs", "fetch"]:
            for oid, size in self.remotes.get(self.origins[cwd], {}).items():
                path = cwd / "lfs" / "objects" / oid[:2] / oid[2:4] / oid
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x" * size)
        elif command[:2] == ["lfs", "push"]:
            source = self.remotes.get(self.origins[cwd], {})
            self.remotes.setdefault(command[-1], {}).update(source)
