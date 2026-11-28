"""DeltaCodeCube MCP Tools.

Split into modules for better maintainability:
- core: Core indexing tools (index_file, index_directory, get_position, etc.)
- contracts: Contract/dependency tools
- deltas: Delta and tension tools
- search: Advanced search tools
- analysis: Analysis tools (smells, clustering, debt, etc.)
- review: One-call answers (cube_review_changes, cube_hotspots)
- visualizations: HTML visualization generators
"""

from delta_cube.tools.core import register_core_tools
from delta_cube.tools.contracts import register_contract_tools
from delta_cube.tools.deltas import register_delta_tools
from delta_cube.tools.search import register_search_tools
from delta_cube.tools.analysis import register_analysis_tools
from delta_cube.tools.review import register_review_tools
from delta_cube.tools.visualizations import register_visualization_tools


def register_all_tools(mcp):
    """Register all DeltaCodeCube tools with the MCP server."""
    register_core_tools(mcp)
    register_contract_tools(mcp)
    register_delta_tools(mcp)
    register_search_tools(mcp)
    register_analysis_tools(mcp)
    register_review_tools(mcp)
    register_visualization_tools(mcp)
