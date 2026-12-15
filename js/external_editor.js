// ComfyUI External Editor - frontend extension
//
// Adds "Finalize Edit" and "Stop" button widgets to every ExternalEditorNode.
// Finalize resumes the workflow; Stop calls ComfyUI's /interrupt API so the
// run is killed immediately without reading edited files back.
//
// Backend signals via two channels:
//   - websocket event "external_editor_state" with
//       { node_id, state: "waiting" | "resuming" | "idle", temp_path }
//   - HTTP GET /external_editor/state for polling / page-reload recovery
//
// The status line under the button cycles:
//   idle -> "Editor open - export your file, then click Finalize" -> "Resuming workflow..." -> idle
//
// Fallback: if for any reason the backend never signals "waiting", the
// button stays disabled. The user can still right-click the node and use
// "Force enable finalize button" to manually arm it - this is the safety
// net mentioned in the spec.

import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const NODE_TYPE = "ExternalEditorNode";

const COLORS = {
    activeBg: "#2e7d32",     // green (Finalize, waiting)
    activeFg: "#ffffff",
    idleBg: "#3a3a3a",       // gray (disabled)
    idleFg: "#9a9a9a",
    resumingBg: "#8a6d1a",   // amber
    resumingFg: "#ffffff",
    stopBg: "#c62828",       // red (Stop, waiting)
    stopActiveBg: "#8e0000", // darker red (Stopping...)
    stopFg: "#ffffff",
};

const STATUS_TEXT = {
    idle: "idle",
    waiting: "Editor open \u2014 export your file(s), then click Finalize",
    resuming: "Resuming workflow...",
    stopping: "Stopping workflow...",
};

function formatTempPaths(tempPaths, tempPath) {
    const paths = Array.isArray(tempPaths) && tempPaths.length
        ? tempPaths
        : tempPath
          ? [tempPath]
          : [];
    if (paths.length <= 1) {
        return paths[0] || "";
    }
    return paths.map((path, index) => `[${index}] ${path}`).join("\n");
}

// Tracks per-node UI state in this tab so the button survives prompt restarts.
const nodeState = new Map(); // node_id (string) -> "idle" | "waiting" | "resuming" | "stopping"

function updateNodeButtons(node, state) {
    if (node._extEditorButton) {
        const b = node._extEditorButton;
        b.disabled = state !== "waiting";
        b.name = state === "waiting" ? "Finalize Edit \u2714" : "Finalize Edit";
    }
    if (node._extEditorStopButton) {
        const s = node._extEditorStopButton;
        s.disabled = state !== "waiting";
        s.name = state === "stopping" ? "Stopping..." : "Stop";
    }
}

function setNodeState(node, state) {
    if (!node) return;
    const id = String(node.id);
    nodeState.set(id, state);
    node._extEditorState = state;

    updateNodeButtons(node, state);
    if (node._extEditorStatus) {
        node._extEditorStatus.value = STATUS_TEXT[state] || STATUS_TEXT.idle;
    }
    node.setDirtyCanvas?.(true, true);
}

async function postInterrupt() {
    try {
        const promptId =
            app.lastPromptId ??
            app.runningPromptId ??
            null;
        if (typeof api.interrupt === "function") {
            await api.interrupt(promptId);
            return true;
        }
        const body = promptId ? JSON.stringify({ prompt_id: promptId }) : undefined;
        const res = await fetch("/interrupt", {
            method: "POST",
            headers: body ? { "Content-Type": "application/json" } : undefined,
            body,
        });
        return res.ok;
    } catch (err) {
        console.warn("[ExternalEditor] interrupt failed:", err);
        return false;
    }
}

async function postFinalize(nodeId) {
    try {
        const res = await fetch("/external_editor/finalize", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ node_id: String(nodeId) }),
        });
        if (!res.ok) {
            const txt = await res.text().catch(() => "");
            console.warn(
                `[ExternalEditor] finalize POST returned ${res.status}: ${txt}`
            );
            return false;
        }
        return true;
    } catch (err) {
        console.warn("[ExternalEditor] finalize POST failed:", err);
        return false;
    }
}

function findNodeById(nodeId) {
    const id = Number(nodeId);
    if (!Number.isNaN(id)) {
        const n = app.graph?.getNodeById?.(id);
        if (n) return n;
    }
    // Some graphs use string ids; fall back to linear scan.
    return app.graph?._nodes?.find((n) => String(n.id) === String(nodeId)) || null;
}

// --- Custom widget that paints a colored button ----------------------------
//
// ComfyUI's built-in "button" widget renders a flat text button. We want
// it to clearly change color between disabled/enabled/resuming, so we
// register a tiny custom widget with its own draw + mouse handler.

function addEditorButton(node, role, label, onClick) {
    const isStop = role === "stop";
    const widget = {
        type: isStop ? "ext_editor_stop_button" : "ext_editor_button",
        name: label,
        value: null,
        disabled: true,
        serialize: false,
        draw(ctx, drawNode, width, y, H) {
            const margin = 10;
            const w = width - margin * 2;
            const h = 26;
            const state = drawNode._extEditorState || "idle";

            let bg = COLORS.idleBg;
            let fg = COLORS.idleFg;
            if (isStop) {
                if (state === "waiting") {
                    bg = COLORS.stopBg;
                    fg = COLORS.stopFg;
                } else if (state === "stopping") {
                    bg = COLORS.stopActiveBg;
                    fg = COLORS.stopFg;
                }
            } else if (state === "waiting") {
                bg = COLORS.activeBg;
                fg = COLORS.activeFg;
            } else if (state === "resuming") {
                bg = COLORS.resumingBg;
                fg = COLORS.resumingFg;
            }

            ctx.save();
            ctx.fillStyle = bg;
            ctx.strokeStyle = "#000";
            ctx.lineWidth = 1;
            const r = 6;
            ctx.beginPath();
            ctx.moveTo(margin + r, y);
            ctx.lineTo(margin + w - r, y);
            ctx.quadraticCurveTo(margin + w, y, margin + w, y + r);
            ctx.lineTo(margin + w, y + h - r);
            ctx.quadraticCurveTo(margin + w, y + h, margin + w - r, y + h);
            ctx.lineTo(margin + r, y + h);
            ctx.quadraticCurveTo(margin, y + h, margin, y + h - r);
            ctx.lineTo(margin, y + r);
            ctx.quadraticCurveTo(margin, y, margin + r, y);
            ctx.closePath();
            ctx.fill();
            ctx.stroke();

            ctx.fillStyle = fg;
            ctx.font = "bold 13px sans-serif";
            ctx.textAlign = "center";
            ctx.textBaseline = "middle";
            ctx.fillText(widget.name, margin + w / 2, y + h / 2 + 1);
            ctx.restore();

            widget._bounds = { x: margin, y, w, h };
        },
        mouse(event, pos, mouseNode) {
            if (event.type !== "pointerdown") return false;
            if (widget.disabled) return false;
            const b = widget._bounds;
            if (!b) return false;
            if (
                pos[0] >= b.x &&
                pos[0] <= b.x + b.w &&
                pos[1] >= b.y &&
                pos[1] <= b.y + b.h
            ) {
                onClick(mouseNode);
                return true;
            }
            return false;
        },
        computeSize(width) {
            return [width, 32];
        },
    };

    node.addCustomWidget(widget);
    return widget;
}

function addStatusLabel(node) {
    // ComfyUI's "text" widget is editable; we want a read-only label.
    const widget = {
        type: "ext_editor_status",
        name: "status",
        value: STATUS_TEXT.idle,
        serialize: false,
        draw(ctx, drawNode, width, y) {
            ctx.save();
            ctx.fillStyle = "#cfcfcf";
            ctx.font = "11px sans-serif";
            ctx.textAlign = "left";
            ctx.textBaseline = "top";
            const text = widget.value || "";
            const lines = text.split("\n");
            const lineHeight = 14;
            const maxLines = 6;
            const maxW = width - 20;
            let lineY = y + 2;
            for (let i = 0; i < Math.min(lines.length, maxLines); i++) {
                let display = lines[i];
                if (ctx.measureText(display).width > maxW) {
                    while (display.length > 4 && ctx.measureText(display + "...").width > maxW) {
                        display = display.slice(0, -1);
                    }
                    display += "...";
                }
                ctx.fillText(display, 10, lineY);
                lineY += lineHeight;
            }
            if (lines.length > maxLines) {
                ctx.fillText("...", 10, lineY);
            }
            ctx.restore();
        },
        computeSize(width) {
            const lines = (widget.value || "").split("\n").length;
            return [width, Math.max(20, Math.min(lines, 6) * 14 + 6)];
        },
    };
    node.addCustomWidget(widget);
    return widget;
}

// --- The extension ---------------------------------------------------------

app.registerExtension({
    name: "Comfy.ExternalEditor",

    async setup() {
        // Listen for backend state pushes.
        api.addEventListener("external_editor_state", (event) => {
            const { node_id, state, temp_path, temp_paths, batch_size } = event.detail || {};
            if (!node_id) return;
            const node = findNodeById(node_id);
            if (!node) return;

            if (state === "waiting") {
                setNodeState(node, "waiting");
                const pathsText = formatTempPaths(temp_paths, temp_path);
                if (pathsText) {
                    const count = batch_size || (temp_paths?.length ?? 1);
                    const header =
                        count > 1
                            ? `Editor open (${count} tabs) \u2014 export each tab to:`
                            : "Editor open \u2014 export to:";
                    node._extEditorStatus.value = `${header}\n${pathsText}`;
                    node.setDirtyCanvas?.(true, true);
                }
            } else if (state === "resuming") {
                setNodeState(node, "resuming");
            } else {
                setNodeState(node, "idle");
            }
        });

        // ComfyUI broadcasts this when /interrupt aborts a running prompt.
        api.addEventListener("execution_interrupted", (event) => {
            const { node_id } = event.detail || {};
            if (!node_id) return;
            const node = findNodeById(node_id);
            if (node?.comfyClass !== NODE_TYPE && node?.type !== NODE_TYPE) return;
            setNodeState(node, "idle");
        });

        // On page load, ask the server which nodes are currently mid-edit
        // so we can re-arm buttons after a refresh.
        try {
            const res = await fetch("/external_editor/state");
            if (res.ok) {
                const data = await res.json();
                const active = (data && data.active) || {};
                // Defer slightly; nodes may not be created yet.
                setTimeout(() => {
                    for (const nid of Object.keys(active)) {
                        const node = findNodeById(nid);
                        if (node) setNodeState(node, "waiting");
                    }
                }, 250);
            }
        } catch (_err) {
            /* server probably restarted; ignore */
        }
    },

    async nodeCreated(node) {
        if (node?.comfyClass !== NODE_TYPE && node?.type !== NODE_TYPE) return;

        // Build the Finalize button.
        const button = addEditorButton(node, "finalize", "Finalize Edit", async (n) => {
            setNodeState(n, "resuming");
            const ok = await postFinalize(n.id);
            if (!ok) {
                setNodeState(n, "idle");
            }
        });
        node._extEditorButton = button;

        // Stop button — kills the workflow via ComfyUI's interrupt API.
        const stopButton = addEditorButton(node, "stop", "Stop", async (n) => {
            setNodeState(n, "stopping");
            const ok = await postInterrupt();
            if (!ok) {
                setNodeState(n, "idle");
            }
        });
        node._extEditorStopButton = stopButton;

        // Status line below the buttons.
        const status = addStatusLabel(node);
        node._extEditorStatus = status;

        // Initial state.
        setNodeState(node, "idle");

        // Right-click escape hatch: force-arm the button. Useful if the
        // websocket event was missed for any reason - clicking it when no
        // workflow is running just gets a 404 from the server, which we
        // treat as a no-op and drop back to idle.
        const origGetExtraMenuOptions = node.getExtraMenuOptions;
        node.getExtraMenuOptions = function (canvas, options) {
            origGetExtraMenuOptions?.apply(this, arguments);
            options.push({
                content: "External Editor: force-enable Finalize button",
                callback: () => setNodeState(node, "waiting"),
            });
            options.push({
                content: "External Editor: reset to idle",
                callback: () => setNodeState(node, "idle"),
            });
        };
    },
});
