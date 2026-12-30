import { app } from "../../../scripts/app.js";
import { api } from "../../../scripts/api.js";
import { getRootGraph, isBytePlusNode, isVueNodesEnabled } from "./byteplus_ui.js";

// A subgraph execution id is a colon path ("12:5" means node 5 inside node 12).
function findGraphNode(executionId) {
    let graph = getRootGraph();
    let node;
    for (const id of String(executionId).split(":")) {
        node = graph?.getNodeById(id);
        graph = node?.subgraph;
    }
    return node;
}

app.registerExtension({
    name: "ComfyUI.BytePlus.ProgressBar",

    async setup() {
        api.addEventListener("progress", ({ detail }) => {
            const { value, max, node } = detail;
            const graphNode = findGraphNode(node);
            if (!isBytePlusNode(graphNode) || !(max > 0)) return;
            graphNode.byteplus_progress_ratio = value / max;
            graphNode.byteplus_progress_text = `${value}s / ${max}s`;
            getRootGraph()?.setDirtyCanvas(true, false);
        });
    },

    nodeCreated(node) {
        if (!isBytePlusNode(node)) return;
        const original = node.onDrawForeground;
        node.onDrawForeground = function (ctx) {
            original?.apply(this, arguments);
            // Nodes 2.0 uses the built-in progress bar.
            const ratio = this.byteplus_progress_ratio;
            if (!(ratio > 0 && ratio < 1) || isVueNodesEnabled()) return;
            const width = this.size[0];
            ctx.save();
            ctx.fillStyle = "rgba(0, 0, 0, 0.2)";
            ctx.fillRect(0, 0, width, 4);
            ctx.fillStyle = "#4caf50";
            ctx.beginPath();
            if (ratio > 0.99) ctx.rect(0, 0, width * ratio, 4);
            else ctx.roundRect(0, 0, width * ratio, 4, [0, 4, 4, 0]);
            ctx.fill();
            if (this.byteplus_progress_text) {
                ctx.fillStyle = "rgba(255, 255, 255, 0.6)";
                ctx.font = "12px Arial";
                ctx.textAlign = "right";
                ctx.textBaseline = "middle";
                ctx.fillText(this.byteplus_progress_text, width - 10, -14);
            }
            ctx.restore();
        };
    }
});
