"""ComfyUI External Editor custom node package.

Exposes a single node (`ExternalEditorNode`) that pauses workflow execution
while the user edits an image in an external editor (GIMP, Krita, or any
custom executable), and resumes only when the user clicks the "Finalize Edit"
button rendered on the node in the ComfyUI graph.

The frontend assets are served from the `js/` subfolder via the
`WEB_DIRECTORY` export, which ComfyUI picks up automatically.
"""

from .external_editor_node import NODE_CLASS_MAPPINGS, NODE_DISPLAY_NAME_MAPPINGS

WEB_DIRECTORY = "./js"

__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]
