# ComfyUI External Editor

A ComfyUI node that pauses your workflow, opens the image in GIMP, Krita or any
executable, and continues when you click **Finalize Edit** on the node.

The node opens a temp copy of your image. Edit it and overwrite that file in
place (in GIMP, *File > Overwrite*), then click Finalize.

## Install

Clone this repo into `ComfyUI/custom_nodes/` and restart ComfyUI:

```text
custom_nodes/comfyui-external-editor/
  __init__.py
  external_editor_node.py
  js/external_editor.js
```

The node appears as **External Editor (Pause & Edit)** under `image/editing`.
No extra dependencies.
<img width="458" height="502" alt="image" src="https://github.com/user-attachments/assets/78d6d9e1-ad85-4739-8fd0-8ed62869ba0e" />


## Usage

1. Connect an `IMAGE` to the node and its output to the next node.
2. Queue the prompt. The node writes each frame to a temp PNG, opens your
   editor, and shows the file paths on the node and in the console.
3. Edit, then overwrite the opened file (GIMP: *File > Overwrite
   comfyui_ext_edit_...png*). No need to pick a path or format. Do this for
   every tab you changed.
4. Click the green **Finalize Edit** button. The workflow resumes with your
   edited image.

Click the red **Stop** button instead to abort the run.

Temp files live in your system temp folder:

- single image: `comfyui_ext_edit_<node_id>.png`
- batch: `comfyui_ext_edit_<node_id>_0.png`, `_1.png`, ...

A batch opens in one editor launch, one tab per frame in GIMP.

## Inputs

| Input                | Default          | Notes                                              |
| -------------------- | ---------------- | -------------------------------------------------- |
| `image`              | -                | Image or batch to edit.                            |
| `editor`             | `GIMP (Windows)` | GIMP or Krita for Windows/Linux, or `Custom path`. |
| `timeout_seconds`    | `600`            | The run fails if you don't finalize in time.       |
| `custom_editor_path` | empty            | Used only with `Custom path`. No quotes.           |

## Editors

The node checks the usual install locations (GIMP 2.10 and 3, Krita, under
`Program Files` and `%LOCALAPPDATA%` on Windows, and `/usr/bin`,
`/usr/local/bin`, `/snap/bin` on Linux), then falls back to the bare command
(`gimp`, `krita`) on your `PATH`. For anything else, choose `Custom path`, e.g.
`C:\Tools\MyEditor\editor.exe`.

## Notes

- **Overwrite, don't Save.** A plain Save writes `.xcf` or `.kra` next to the
  temp file, and that isn't picked up. The temp PNG itself has to be
  overwritten. Most editors have a quick overwrite option for this.
- **Forgot to overwrite?** If a file wasn't changed, the original frame passes
  through and a warning is logged.
- **Size mismatch.** An edited image with different dimensions is resized back
  to the original.
- **Finalize button is gray** while the workflow is paused? Right-click the
  node and choose *External Editor: force-enable Finalize button*.
- **GIMP on Windows** starts a process that exits right away, so the node can't
  tell when you're done. That's why you click Finalize.
- **The queue is blocked while you edit.** The node holds the execution thread
  until you finalize, stop, or hit the timeout.

   <img width="263" height="557" alt="image" src="https://github.com/user-attachments/assets/35c61527-bdc5-4422-babd-94c6fd2806cb" />


## Security

The editor opens on the machine running ComfyUI, and `Custom path` launches
whatever executable it's given. That's fine for a local install. Don't use this
node on a ComfyUI server that other people can reach.
