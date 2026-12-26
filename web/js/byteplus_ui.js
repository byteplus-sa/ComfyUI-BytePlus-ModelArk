import { app } from "../../../scripts/app.js";

export const VUE_NODES_SETTING = "Comfy.VueNodes.Enabled";

// Renderer changes take effect without reloading the workflow.
export function isVueNodesEnabled() {
    try {
        const setting = app.extensionManager?.setting;
        if (typeof setting?.get === "function") return setting.get(VUE_NODES_SETTING) === true;
        return app.ui?.settings?.getSettingValue?.(VUE_NODES_SETTING, false) === true;
    } catch {
        return false;
    }
}

// Avoid accessing the rootGraph getter before the graph is available.
export function getRootGraph() {
    if ("rootGraphOrUndefined" in app) return app.rootGraphOrUndefined;
    if (app.isGraphReady === false) return undefined;
    return app.rootGraph ?? app.graph;
}

export function isBytePlusNode(node) {
    return typeof node?.comfyClass === "string" && node.comfyClass.startsWith("BytePlus");
}
