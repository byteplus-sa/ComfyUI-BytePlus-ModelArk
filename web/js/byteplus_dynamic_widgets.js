import { app } from "../../../scripts/app.js";
import { migrateMediaInputs } from "./byteplus_media_inputs.js";
import { getRootGraph, isBytePlusNode, isVueNodesEnabled, VUE_NODES_SETTING } from "./byteplus_ui.js";

function markDirty(node) {
    (node.graph ?? getRootGraph())?.setDirtyCanvas?.(true, true);
}

function findWidget(node, name) {
    return node.widgets?.find(w => w.name === name || String(w.name || "").endsWith(`.${name}`));
}

function getWidgetBaseName(widget) {
    return String(widget?.name || "").split(".").pop();
}

// Older Vue nodes ignore a plain hidden flag. Newer frontends expose a setter
// which hides the widget in both renderers and the side panel.
function hasVisibilityApi(widget) {
    for (let proto = Object.getPrototypeOf(widget); proto; proto = Object.getPrototypeOf(proto)) {
        const descriptor = Object.getOwnPropertyDescriptor(proto, "hidden");
        if (descriptor) return typeof descriptor.set === "function";
    }
    return false;
}

// Never enable an input disabled by the frontend or another extension.
function setWidgetDisabled(widget, disabled) {
    if (!widget._byteplusDisabled &&
        (!disabled || widget.disabled || widget.options?.disabled || widget.inputEl?.disabled)) return false;
    const changed = widget.disabled !== disabled || widget.options?.disabled !== disabled;
    widget.disabled = disabled;
    widget.options ??= {};
    widget.options.disabled = disabled;
    if (widget.inputEl) widget.inputEl.disabled = disabled;
    widget._byteplusDisabled = disabled;
    return changed;
}

// Only the last visible Classic widget gets the eight-pixel bottom margin.
function applyBottomPadding(widgets) {
    let last;
    for (const widget of widgets) {
        if (widget.hidden !== true && widget.type !== "hidden") last = widget;
    }
    let changed = false;
    for (const widget of widgets) {
        if (widget !== last && widget.hasBottomPadding) {
            widget.computeSize = widget.origComputeSizeBeforePadding;
            delete widget.origComputeSizeBeforePadding;
            delete widget.hasBottomPadding;
            changed = true;
        }
    }
    if (!last || last.hasBottomPadding) return changed;
    const original = last.computeSize;
    last.origComputeSizeBeforePadding = original;
    last.computeSize = function (...args) {
        const [width, height] = original?.apply(this, args) ?? [0, 20];
        return [width, height + 8];
    };
    last.hasBottomPadding = true;
    return true;
}

function updateReasoningEffort(node, mode) {
    const effort = findWidget(node, "reasoning_effort");
    if (!effort) return;
    const vue = isVueNodesEnabled();
    const resize = !vue && node.size && node.computeSize && !node.flags?.collapsed && !node._isConfiguring;
    const extra = resize ? Math.max(0, node.size[1] - node.computeSize()[1]) : 0;
    const linked = node.inputs?.some(input => input.name === effort.name && input.link != null);
    const inactive = mode.value === "disabled" && !linked;
    const disableOnly = vue && !hasVisibilityApi(effort);
    let changed = setWidgetDisabled(effort, inactive && disableOnly);
    const hidden = inactive && !disableOnly;
    if ((effort.hidden === true) !== hidden) {
        effort.hidden = hidden;
        changed = true;
    }
    if (!vue && applyBottomPadding(node.widgets)) changed = true;
    if (!changed) return;
    if (resize) node.setSize([node.size[0], node.computeSize()[1] + extra]);
    markDirty(node);
}

// Chain callbacks so Vue's value store stays intact. Programmatic changes do
// not fire callbacks, so also refresh after load and renderer or link changes.
function refreshReasoning(node) {
    if (node.comfyClass !== "BytePlusSeed") return;
    const mode = findWidget(node, "reasoning_mode");
    if (!mode) return;
    if (!mode._byteplusWatcherInstalled) {
        mode._byteplusWatcherInstalled = true;
        const original = mode.callback;
        mode.callback = function (...args) {
            const result = original?.apply(this, args);
            updateReasoningEffort(node, mode);
            return result;
        };
    }
    updateReasoningEffort(node, mode);
}

// Nodes with a DynamicCombo input whose saved values need re-applying after load.
const DYNAMIC_COMBO_NODES = new Set([
    "BytePlusSeedream",
    "BytePlusSeedreamLayerSeparation",
    "BytePlusSeedance2TextToVideo",
    "BytePlusSeedance2FirstLastFrame",
    "BytePlusSeedance2Reference",
    "BytePlusSeed",
    "BytePlusSeedAudio",
    "BytePlusVideoEnhance",
    "BytePlusVideoSmoothness",
    "BytePlusImageEnhance",
]);
const SEED_CONTROL_VALUES = ["fixed", "increment", "decrement", "randomize"];

// Saved widgets_values keep a control_after_generate value after each seed,
// but DynamicCombo children get no control widget, so the frontend assigns
// every later value one slot too early. Re-apply the values in widget order,
// skipping the control slot.
function restoreDynamicComboWidgetValues(node, values) {
    const widgets = node.widgets || [];
    let index = 0;
    for (let w = 0; w < widgets.length && index < values.length; w++) {
        const widget = widgets[w];
        if (widget.value !== values[index]) widget.value = values[index];
        index++;
        // The control widget may carry a suffix (frontend 1.53 names it "control_after_generate#1").
        const nextIsControl = getWidgetBaseName(widgets[w + 1]).startsWith('control_after_generate');
        if (getWidgetBaseName(widget) === 'seed' && !nextIsControl &&
            SEED_CONTROL_VALUES.includes(values[index])) {
            index++;
        }
    }
}

// DynamicCombo children are created after configure. Keep the saved size.
function refreshAfterConfigure(node, data, latest) {
    const values = data?.widgets_values;
    const restore = DYNAMIC_COMBO_NODES.has(node.comfyClass) && Array.isArray(values) && values.length > 1;
    // A new graph can reuse the same node ID and its backing widget store.
    const graph = node.graph;
    const current = () => latest() && (!graph || (node.graph === graph && graph.getNodeById(node.id) === node));
    const refresh = () => {
        if (restore) restoreDynamicComboWidgetValues(node, values);
        refreshReasoning(node);
    };
    if (restore) queueMicrotask(() => {
        if (current()) restoreDynamicComboWidgetValues(node, values);
    });
    if (restore || node.comfyClass === "BytePlusSeed") setTimeout(() => {
        if (current()) refresh();
    }, 0);
    setTimeout(() => {
        if (!current()) return;
        refresh();
        if (Array.isArray(data?.size) && data.size.length >= 2) {
            node.setSize?.([data.size[0], data.size[1]]);
        }
    }, 120);
}

function onRendererChanged() {
    setTimeout(() => {
        const root = getRootGraph();
        if (!root) return;
        for (const graph of [root, ...(root.subgraphs?.values?.() ?? [])]) {
            for (const node of graph.nodes ?? graph._nodes ?? []) refreshReasoning(node);
        }
    }, 150);
}

// CreateVideo changed its widget types and order. Use the host's accepted
// equivalent for the original UGC voiceover, without touching other graphs.
let voiceoverFix;

function voiceoverSetting(inputs) {
    if (inputs?.bit_depth?.[0] === "INT") return { name: "bit_depth", index: 1, value: 8 };
    const chroma = inputs?.chroma_subsampling;
    const options = Array.isArray(chroma?.[0]) ? chroma[0] : chroma?.[1]?.options;
    if (Array.isArray(options) && options.includes("auto") && !options.includes("none")) {
        return { name: "chroma_subsampling", index: 3, value: "auto" };
    }
}

function restoreVoiceoverSetting(graph, { name, index, value }) {
    const videos = graph?.nodes?.filter(({ type, widgets_values: values }) =>
        type === "CreateVideo" && values?.[1] === "auto" && values[2] === "sRGB" && values[3] === "none");
    if (!videos?.length) return;
    const nodes = new Map(graph.nodes.map(node => [node.id, node]));
    const links = new Map((graph.links ?? []).map(link =>
        Array.isArray(link) ? [link[0], link[1]] : [link.id, link.origin_id]));
    function source(node, name) {
        const id = node.inputs?.find(input => input.name === name)?.link;
        return id == null ? undefined : nodes.get(links.get(id));
    }
    for (const video of videos) {
        const frames = source(video, "images");
        if (frames?.type === "GetVideoComponents" && frames === source(video, "fps") &&
            source(frames, "video")?.type === "BytePlusSeedance2Reference" &&
            source(video, "audio")?.type === "BytePlusSeedTTS" &&
            !video.inputs.some(input => input.name === name && input.link != null)) {
            video.widgets_values[index] = value;
        }
    }
}

app.registerExtension({
    name: "ComfyUI.BytePlus.DynamicWidgets",

    beforeRegisterNodeDef(_nodeType, data) {
        if (data.name === "CreateVideo") voiceoverFix = voiceoverSetting(data.input?.optional);
    },

    beforeConfigureGraph(graphData) {
        migrateMediaInputs(graphData);
        if (voiceoverFix) restoreVoiceoverSetting(graphData, voiceoverFix);
    },

    async setup() {
        app.ui?.settings?.addEventListener?.(`${VUE_NODES_SETTING}.change`, onRendererChanged);
    },

    nodeCreated(node) {
        if (!isBytePlusNode(node)) return;
        const origConfigure = node.configure;
        let revision = 0;
        node.configure = function (data) {
            const version = ++revision;
            this._isConfiguring = true;
            try {
                const result = origConfigure?.apply(this, arguments);
                refreshAfterConfigure(this, data, () => version === revision);
                return result;
            } finally {
                delete this._isConfiguring;
            }
        };

        if (node.comfyClass !== "BytePlusSeed") return;
        const onConnectionsChange = node.onConnectionsChange;
        node.onConnectionsChange = function () {
            const result = onConnectionsChange?.apply(this, arguments);
            if (!this._isConfiguring) refreshReasoning(this);
            return result;
        };

        refreshReasoning(node);
        const update = () => {
            if (node.graph?.getNodeById(node.id) === node) refreshReasoning(node);
        };
        setTimeout(update, 0);
        setTimeout(update, 120);
    }
});
