"""
Visualization modules for DeltaCodeCube.

Generates HTML visualizations for code analysis:
- Timeline: Evolution of code over time
- Dependency Matrix: Interactive dependency grid
- Heat Map: Activity and hotspot visualization
- Architecture: Module architecture diagram
"""

from delta_cube.cube.visualizations.timeline import generate_timeline
from delta_cube.cube.visualizations.matrix import generate_dependency_matrix
from delta_cube.cube.visualizations.heatmap import generate_heatmap
from delta_cube.cube.visualizations.architecture import generate_architecture

__all__ = [
    "generate_timeline",
    "generate_dependency_matrix",
    "generate_heatmap",
    "generate_architecture",
]
