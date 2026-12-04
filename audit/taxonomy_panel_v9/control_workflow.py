"""Load the v9 controller explicitly; legacy infrastructure prepends its own module path."""

import importlib.util

from bootstrap import CODE

_SPEC = importlib.util.spec_from_file_location("frozen_v9_execution_workflow", CODE / "workflow.py")
_WORKFLOW = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_WORKFLOW)
execute = _WORKFLOW.execute
launch_gate = _WORKFLOW.launch_gate
routes = _WORKFLOW.routes
freeze = _WORKFLOW.freeze
verify = _WORKFLOW.verify
