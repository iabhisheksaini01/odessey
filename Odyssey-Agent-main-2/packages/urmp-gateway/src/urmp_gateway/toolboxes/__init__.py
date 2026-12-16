from urmp_gateway.registry import ToolSpec
from urmp_gateway.toolboxes.ado import ADO_TOOLS
from urmp_gateway.toolboxes.bulk import BULK_TOOLS
from urmp_gateway.toolboxes.github import GITHUB_TOOLS
from urmp_gateway.toolboxes.github.gei import GEI_TOOLS
from urmp_gateway.toolboxes.github.lfs import LFS_TOOLS
from urmp_gateway.toolboxes.github.mannequins import MANNEQUIN_TOOLS
from urmp_gateway.toolboxes.policy import POLICY_TOOLS

# Every tool the gateway serves (doc 10, Appendix A).
GATEWAY_TOOLS: tuple[ToolSpec, ...] = (
    *ADO_TOOLS,
    *GITHUB_TOOLS,
    *BULK_TOOLS,
    *GEI_TOOLS,
    *LFS_TOOLS,
    *MANNEQUIN_TOOLS,
    *POLICY_TOOLS,
)
