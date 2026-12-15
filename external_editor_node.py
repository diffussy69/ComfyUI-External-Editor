"""ExternalEditorNode - pauses a ComfyUI workflow while the user edits an
image in an external program (GIMP / Krita / arbitrary executable).

Architecture
------------
- Node `open_in_editor` runs in ComfyUI's worker thread.
- It writes the input tensor to a stable PNG path and launches the editor
  with `subprocess.Popen` (fire and forget, no `.wait()`).
- It then polls a module-level `threading.Event` keyed by the running
  node's execution ID. The blocking loop sleeps 0.5s per iteration.
- The frontend (`js/external_editor.js`) calls
  `POST /external_editor/finalize` with the node ID; the route handler
  sets the Event, unblocking the worker thread.
- Reads each file back from disk (which the user has hopefully overwritten
  via "Export As" in their editor), converts to tensor, returns the batch.

Edge cases handled
------------------
- Per-node-ID flag so parallel queued runs do not cross-signal.
- Timeout (default 600s) raises a clear error.
- If the temp file mtime is unchanged after finalize, we log a warning and
  return the original input image (user closed without exporting).
- If the server restarted mid-edit, stale state is cleared on each new run.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Dict, List, Optional, Tuple

import numpy as np
import torch
from PIL import Image

try:
    import comfy.model_management as model_management
except Exception:  # pragma: no cover - only fails outside ComfyUI runtime
    model_management = None  # type: ignore

try:
    from aiohttp import web
    from server import PromptServer  # type: ignore
except Exception:  # pragma: no cover - only fails outside ComfyUI runtime
    PromptServer = None  # type: ignore
    web = None  # type: ignore


logger = logging.getLogger("ComfyUI-ExternalEditor")
if not logger.handlers:
    # ComfyUI configures the root logger; this just makes sure messages
    # are visible even when run standalone.
    logger.setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# Per-execution finalize state
# ---------------------------------------------------------------------------

# Maps node_id (str) -> threading.Event. The Event is set by the HTTP
# finalize handler and waited on by the worker thread in `open_in_editor`.
_FINALIZE_EVENTS: Dict[str, threading.Event] = {}
_FINALIZE_LOCK = threading.Lock()


def _get_event(node_id: str) -> threading.Event:
    """Return (creating if needed) the finalize Event for a node id."""
    with _FINALIZE_LOCK:
        ev = _FINALIZE_EVENTS.get(node_id)
        if ev is None:
            ev = threading.Event()
            _FINALIZE_EVENTS[node_id] = ev
        return ev


def _reset_event(node_id: str) -> threading.Event:
    """Replace any existing Event for this node id with a fresh, unset one.

    Called at the start of each execute() so that a stale 'set' state from a
    previous run (or from a server restart with leftover entries) cannot
    immediately unblock the new run.
    """
    with _FINALIZE_LOCK:
        ev = threading.Event()
        _FINALIZE_EVENTS[node_id] = ev
        return ev


def _drop_event(node_id: str) -> None:
    with _FINALIZE_LOCK:
        _FINALIZE_EVENTS.pop(node_id, None)


# ---------------------------------------------------------------------------
# Editor selection
# ---------------------------------------------------------------------------

EDITOR_CHOICES = [
    "GIMP (Windows)",
    "GIMP (Linux)",
    "Krita (Windows)",
    "Krita (Linux)",
    "Custom path",
]

# Common default install locations. The node will try each in order and use
# the first that exists. Users can always select "Custom path".
def _gimp_windows_candidates() -> Tuple[str, ...]:
    candidates = [
        r"C:\Program Files\GIMP 2\bin\gimp-2.10.exe",
        r"C:\Program Files\GIMP 3\bin\gimp-3.0.exe",
        r"C:\Program Files\GIMP 3\bin\gimp-3.exe",
        r"C:\Program Files (x86)\GIMP 2\bin\gimp-2.10.exe",
    ]
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        gimp_user = os.path.join(local_app, "Programs", "GIMP 3", "bin")
        candidates.extend(
            [
                os.path.join(gimp_user, "gimp-3.exe"),
                os.path.join(gimp_user, "gimp-3.0.exe"),
                os.path.join(local_app, "Programs", "GIMP 2", "bin", "gimp-2.10.exe"),
            ]
        )
    return tuple(candidates)


_EDITOR_CANDIDATES: Dict[str, Tuple[str, ...]] = {
    "GIMP (Windows)": _gimp_windows_candidates(),
    "GIMP (Linux)": (
        "/usr/bin/gimp",
        "/usr/local/bin/gimp",
        "/snap/bin/gimp",
    ),
    "Krita (Windows)": (
        r"C:\Program Files\Krita (x64)\bin\krita.exe",
        r"C:\Program Files\Krita\bin\krita.exe",
    ),
    "Krita (Linux)": (
        "/usr/bin/krita",
        "/usr/local/bin/krita",
        "/snap/bin/krita",
    ),
}


def _normalize_editor_path(path: str) -> str:
    """Clean up a user-supplied or resolved executable path.

    Strips whitespace and surrounding quotes (a common copy/paste mistake),
    then expands environment variables and ``~``.
    """
    path = (path or "").strip()
    if len(path) >= 2 and path[0] == path[-1] and path[0] in ('"', "'"):
        path = path[1:-1].strip()
    path = os.path.expandvars(path)
    path = os.path.expanduser(path)
    return path


def _resolve_editor(choice: str, custom_path: str) -> str:
    """Return an executable path for the requested editor or raise."""
    if choice == "Custom path":
        path = _normalize_editor_path(custom_path)
        if not path:
            raise RuntimeError(
                "Editor set to 'Custom path' but no custom_editor_path provided."
            )
        if os.path.isfile(path):
            return path
        raise RuntimeError(
            f"Custom editor path does not exist or is not a file: {path}"
        )

    candidates = _EDITOR_CANDIDATES.get(choice, ())
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate

    # Fall back to bare command name; let the OS resolve it via PATH.
    fallback = {
        "GIMP (Windows)": "gimp",
        "GIMP (Linux)": "gimp",
        "Krita (Windows)": "krita",
        "Krita (Linux)": "krita",
    }.get(choice)

    if fallback:
        logger.warning(
            "No default install of %s found, falling back to '%s' on PATH",
            choice,
            fallback,
        )
        return fallback

    raise RuntimeError(f"Unknown editor choice: {choice}")


def _check_processing_interrupted() -> None:
    """Raise ComfyUI's interrupt exception if the user clicked Stop."""
    if model_management is None:
        return
    model_management.throw_exception_if_processing_interrupted()


def _launch_editor(editor_path: str, file_paths: List[str]) -> None:
    """Start the external editor without blocking (fire and forget).

    GUI apps on Windows must not use ``DETACHED_PROCESS`` — that flag is for
    console processes and commonly yields WinError 5 for programs like GIMP.
    """
    popen_kwargs: Dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform.startswith("win"):
        # Keep GIMP/Krita in their own process group; do not detach the console
        # (there isn't one) or Windows may refuse to start the executable.
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    subprocess.Popen(  # noqa: S603 - user-selected editor path
        [editor_path, *file_paths],
        **popen_kwargs,
    )


# ---------------------------------------------------------------------------
# Tensor <-> PIL helpers
# ---------------------------------------------------------------------------

def _batch_size(image_tensor: torch.Tensor) -> int:
    """Return the number of frames in a ComfyUI IMAGE tensor."""
    if image_tensor.ndim == 4:
        return int(image_tensor.shape[0])
    return 1


def _tensor_frame_to_pil(frame: torch.Tensor) -> Image.Image:
    """Convert a single (H, W, C) frame to PIL."""
    arr = frame.detach().cpu().numpy()
    arr = np.clip(arr * 255.0, 0, 255).astype(np.uint8)
    if arr.ndim == 2:
        return Image.fromarray(arr, mode="L").convert("RGB")
    if arr.shape[-1] == 4:
        return Image.fromarray(arr, mode="RGBA")
    return Image.fromarray(arr, mode="RGB")


def _tensor_to_pil_list(image_tensor: torch.Tensor) -> List[Image.Image]:
    """Convert a ComfyUI IMAGE tensor (B, H, W, C) into one PIL image per frame."""
    if image_tensor.ndim == 4:
        return [_tensor_frame_to_pil(image_tensor[i]) for i in range(image_tensor.shape[0])]
    return [_tensor_frame_to_pil(image_tensor)]


def _pil_to_tensor(img: Image.Image) -> torch.Tensor:
    """Return a (1, H, W, C) float tensor in [0,1]."""
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
    arr = np.asarray(img).astype(np.float32) / 255.0
    if arr.ndim == 2:
        arr = np.stack([arr] * 3, axis=-1)
    return torch.from_numpy(arr).unsqueeze(0)


# ---------------------------------------------------------------------------
# Temp file path
# ---------------------------------------------------------------------------

def _temp_path_for_node(node_id: str, index: Optional[int] = None) -> str:
    """Stable, predictable path so the user always knows where to export.

    Single-image batches keep the legacy path (no index suffix). Multi-image
    batches use ``_<index>.png`` so each tab maps to one file.
    """
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(node_id))[:64] or "default"
    base = os.path.join(tempfile.gettempdir(), f"comfyui_ext_edit_{safe_id}")
    if index is None:
        return f"{base}.png"
    return f"{base}_{index}.png"


def _temp_paths_for_batch(node_id: str, batch_size: int) -> List[str]:
    """Return one temp path per batch frame."""
    if batch_size <= 1:
        return [_temp_path_for_node(node_id)]
    return [_temp_path_for_node(node_id, i) for i in range(batch_size)]


# ---------------------------------------------------------------------------
# Active editor session bookkeeping (for status / progress)
# ---------------------------------------------------------------------------

# Maps node_id -> dict with keys: started_at, temp_paths
_ACTIVE_SESSIONS: Dict[str, Dict[str, object]] = {}
_ACTIVE_LOCK = threading.Lock()


def _set_active(node_id: str, temp_paths: List[str]) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_SESSIONS[node_id] = {
            "started_at": time.time(),
            "temp_paths": list(temp_paths),
        }


def _clear_active(node_id: str) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_SESSIONS.pop(node_id, None)


def _is_active(node_id: str) -> bool:
    with _ACTIVE_LOCK:
        return node_id in _ACTIVE_SESSIONS


# ---------------------------------------------------------------------------
# The node
# ---------------------------------------------------------------------------

class ExternalEditorNode:
    """Pause workflow execution while the user edits an image externally."""

    CATEGORY = "image/editing"
    FUNCTION = "open_in_editor"
    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("image",)
    # Explicitly NOT an OUTPUT_NODE.

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "editor": (EDITOR_CHOICES, {"default": "GIMP (Windows)"}),
                "timeout_seconds": (
                    "INT",
                    {"default": 600, "min": 10, "max": 24 * 60 * 60, "step": 10},
                ),
            },
            "optional": {
                "custom_editor_path": ("STRING", {"default": "", "multiline": False}),
            },
            "hidden": {
                # ComfyUI injects the running node's unique id when declared.
                "unique_id": "UNIQUE_ID",
            },
        }

    # ---- main entry point ----------------------------------------------------

    def open_in_editor(
        self,
        image: torch.Tensor,
        editor: str,
        timeout_seconds: int,
        custom_editor_path: str = "",
        unique_id: Optional[str] = None,
    ):
        node_id = str(unique_id) if unique_id is not None else "default"
        batch_size = _batch_size(image)
        temp_paths = _temp_paths_for_batch(node_id, batch_size)

        # Reset any stale flag (e.g. from a previous run or server restart with
        # leftover dict entries somehow). Each execute() gets a fresh Event.
        event = _reset_event(node_id)

        # Write every batch frame out as PNG.
        original_mtimes: List[float] = []
        try:
            frames = _tensor_to_pil_list(image)
            if len(frames) != len(temp_paths):
                raise RuntimeError(
                    f"Internal error: {len(frames)} frames but {len(temp_paths)} paths"
                )
            for pil_in, temp_path in zip(frames, temp_paths):
                pil_in.save(temp_path, format="PNG")
                original_mtimes.append(os.path.getmtime(temp_path))
        except Exception as exc:  # pragma: no cover
            _drop_event(node_id)
            raise RuntimeError(f"Failed to write temp images for node {node_id}: {exc}")

        # Resolve and launch the editor once with all paths (GIMP opens tabs).
        editor_path = _resolve_editor(editor, custom_editor_path)
        logger.info(
            "[ExternalEditor] Node %s: opening %d image(s) in '%s'",
            node_id,
            batch_size,
            editor_path,
        )
        path_lines = "\n".join(f"  >>> [{i}] {path}" for i, path in enumerate(temp_paths))

        try:
            _launch_editor(editor_path, temp_paths)
        except FileNotFoundError:
            _drop_event(node_id)
            raise RuntimeError(
                f"Could not launch editor '{editor_path}'. "
                f"Check the path or select a different editor."
            )
        except PermissionError as exc:
            _drop_event(node_id)
            raise RuntimeError(
                f"Permission denied launching editor '{editor_path}'. "
                f"Check that the path is correct (no surrounding quotes) and "
                f"that ComfyUI can execute it. ({exc})"
            )
        except Exception as exc:
            _drop_event(node_id)
            raise RuntimeError(f"Failed to launch editor '{editor_path}': {exc}")

        print(
            f"[ExternalEditor] Node {node_id}: editor opened with {batch_size} tab(s).\n"
            f"  >>> Export each tab BACK to its matching file, then click 'Finalize Edit':\n"
            f"{path_lines}",
            flush=True,
        )

        # Mark this node as actively waiting; frontend can use this to enable
        # the Finalize button (we also broadcast via PromptServer below).
        _set_active(node_id, temp_paths)
        self._broadcast_state(node_id, "waiting", temp_paths)

        # Block (in this worker thread) until the user clicks Finalize, clicks
        # Stop (ComfyUI interrupt), or we hit the timeout.
        deadline = time.time() + max(10, int(timeout_seconds))
        finalized = False
        try:
            poll_interval = 0.5
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise RuntimeError(
                        f"ExternalEditor: timed out after {timeout_seconds}s "
                        f"waiting for finalize on node {node_id}."
                    )
                if event.wait(timeout=min(poll_interval, remaining)):
                    finalized = True
                    break
                _check_processing_interrupted()
        finally:
            _clear_active(node_id)
            if finalized:
                self._broadcast_state(node_id, "resuming", temp_paths)
            else:
                self._broadcast_state(node_id, "idle", temp_paths)
                _drop_event(node_id)

        out_frames: List[torch.Tensor] = []
        any_modified = False
        for index, temp_path in enumerate(temp_paths):
            original_mtime = original_mtimes[index]
            original_frame = (
                image[index : index + 1] if image.ndim == 4 else image.unsqueeze(0)
            )

            try:
                new_mtime = os.path.getmtime(temp_path)
            except OSError:
                new_mtime = original_mtime

            if new_mtime <= original_mtime:
                logger.warning(
                    "[ExternalEditor] Node %s tab %d: temp file was not modified "
                    "(%s). Returning original frame unchanged.",
                    node_id,
                    index,
                    temp_path,
                )
                out_frames.append(original_frame)
                continue

            any_modified = True
            try:
                with Image.open(temp_path) as edited:
                    edited.load()
                    orig_h, orig_w = original_frame.shape[1], original_frame.shape[2]
                    if edited.size != (orig_w, orig_h):
                        logger.warning(
                            "[ExternalEditor] Node %s tab %d: edited size %s "
                            "differs from original (%dx%d); resizing back.",
                            node_id,
                            index,
                            edited.size,
                            orig_w,
                            orig_h,
                        )
                        edited = edited.resize((orig_w, orig_h), Image.Resampling.LANCZOS)
                    out_frames.append(_pil_to_tensor(edited))
            except Exception as exc:
                logger.warning(
                    "[ExternalEditor] Node %s tab %d: failed to read edited file "
                    "(%s); returning original. Error: %s",
                    node_id,
                    index,
                    temp_path,
                    exc,
                )
                out_frames.append(original_frame)

        if not any_modified:
            logger.warning(
                "[ExternalEditor] Node %s: no temp files were modified. "
                "Returning original batch unchanged.",
                node_id,
            )
            self._broadcast_state(node_id, "idle", temp_paths)
            _drop_event(node_id)
            return (image,)

        out_tensor = torch.cat(out_frames, dim=0)
        self._broadcast_state(node_id, "idle", temp_paths)
        _drop_event(node_id)
        return (out_tensor,)

    # ---- helpers -------------------------------------------------------------

    @staticmethod
    def _broadcast_state(node_id: str, state: str, temp_paths: List[str]) -> None:
        """Push a small event to the frontend so the button can switch on/off.

        Uses PromptServer's send_sync, which goes over the existing websocket
        and is picked up by `api.addEventListener("external_editor_state")`
        in the JS extension. Silent failure if running outside ComfyUI.
        """
        if PromptServer is None:
            return
        try:
            PromptServer.instance.send_sync(
                "external_editor_state",
                {
                    "node_id": str(node_id),
                    "state": state,
                    "temp_path": temp_paths[0] if temp_paths else "",
                    "temp_paths": temp_paths,
                    "batch_size": len(temp_paths),
                },
            )
        except Exception as exc:  # pragma: no cover
            logger.debug("send_sync failed: %s", exc)


# ---------------------------------------------------------------------------
# HTTP route: /external_editor/finalize
# ---------------------------------------------------------------------------

if PromptServer is not None and web is not None:

    @PromptServer.instance.routes.post("/external_editor/finalize")
    async def _finalize_route(request: "web.Request"):
        """Set the finalize Event for a given node id.

        Body may be JSON `{"node_id": "..."}` or form-encoded / plain text.
        Returns 200 if the event was set, 404 if no edit session is active
        for that id (so a stray click from a not-running graph is a no-op).
        """
        node_id: Optional[str] = None
        try:
            if request.content_type and "json" in request.content_type:
                data = await request.json()
                if isinstance(data, dict):
                    node_id = (
                        data.get("node_id")
                        or data.get("nodeId")
                        or data.get("id")
                    )
                    if node_id is not None:
                        node_id = str(node_id)
            if node_id is None:
                # Try form / raw fallbacks.
                try:
                    post = await request.post()
                    node_id = post.get("node_id") or post.get("id")  # type: ignore[assignment]
                    if node_id is not None:
                        node_id = str(node_id)
                except Exception:
                    node_id = None
            if node_id is None:
                raw = (await request.text()).strip()
                if raw:
                    node_id = raw
        except Exception as exc:
            return web.json_response(
                {"ok": False, "error": f"bad request body: {exc}"}, status=400
            )

        if not node_id:
            return web.json_response(
                {"ok": False, "error": "node_id is required"}, status=400
            )

        if not _is_active(node_id):
            # No edit session currently waiting for this node -> no-op.
            return web.json_response(
                {"ok": False, "error": "no active edit session for that node_id"},
                status=404,
            )

        event = _get_event(node_id)
        event.set()
        return web.json_response({"ok": True, "node_id": node_id})

    @PromptServer.instance.routes.get("/external_editor/state")
    async def _state_route(request: "web.Request"):
        """Return the set of node ids currently waiting on finalize.

        Lets the frontend recover after a page reload by re-enabling buttons
        for any node that was already in 'waiting' state.
        """
        with _ACTIVE_LOCK:
            active = {
                nid: {
                    "temp_paths": info.get("temp_paths", []),
                    "temp_path": (info.get("temp_paths") or [None])[0],
                    "started_at": info["started_at"],
                }
                for nid, info in _ACTIVE_SESSIONS.items()
            }
        return web.json_response({"active": active})


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

NODE_CLASS_MAPPINGS = {
    "ExternalEditorNode": ExternalEditorNode,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "ExternalEditorNode": "External Editor (Pause & Edit)",
}
