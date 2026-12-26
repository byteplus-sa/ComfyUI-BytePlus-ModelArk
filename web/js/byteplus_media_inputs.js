// Media ports moved out of DynamicCombo groups. Keep saved link indices intact.
export const MEDIA_INPUTS = {
    BytePlusSeedAudio15: ["mode", ["audio", "video", "reference_image",
        ...Array.from({ length: 6 }, (_, i) => `reference_audio_${i + 1}`)]],
    BytePlusSeedAudio: ["reference_mode", ["reference_image",
        ...Array.from({ length: 3 }, (_, i) => `reference_audio_${i + 1}`)]],
    BytePlusSeed: ["model", ["images", "videos", "audios"]],
    BytePlusSeedream: ["model", ["images", "reference_mask"]],
    BytePlusSeedreamLayerSeparation: ["model", ["image"]],
    BytePlusSeedance2Reference: ["model", ["reference_images", "reference_videos", "reference_audios"]],
};

// In 0.18.0 and 0.18.1 Flash used the service default. Insert the new
// widget before the saved seed (or auto_downscale on Reference).
const FLASH_FORMAT_INDEX = {
    BytePlusSeedance2TextToVideo: 6,
    BytePlusSeedance2FirstLastFrame: 5,
    BytePlusSeedance2Reference: 7,
};

function planSavedWidgets(node, changes) {
    const values = node.widgets_values;
    if (!Array.isArray(values)) return;
    // The original 5.5 portrait preset is still valid as an explicit size.
    if (node.type === "BytePlusSeedream" && values[1] === "seedream 5.5" &&
        values[2] === "(1K) 864x1152 (3:4)" && values[3] === 864 && values[4] === 1152) {
        changes.push(() => { values[2] = "Custom"; });
    }
    // Early 5.5 graphs saved prompt optimization and background in reverse
    // order. Match only that pair, with or without a control after seed.
    if (node.type === "BytePlusSeedream" && values[1] === "seedream 5.5" && values[5] === "standard") {
        const index = typeof values[7] === "boolean" ? 10 : 11;
        if (["png", "jpeg"].includes(values[index - 1]) && ["auto", "opaque", "transparent"].includes(values[index])) {
            changes.push(() => { [values[5], values[index]] = [values[index], values[5]]; });
        }
    }
    if (values[0] !== "Seedance 2.6 Flash") return;
    const index = FLASH_FORMAT_INDEX[node.type];
    if (!Number.isInteger(index)) return;
    const nextType = node.type === "BytePlusSeedance2Reference" ? "boolean" : "number";
    if (typeof values[index] !== nextType || node.inputs?.some(input => input.name === "model.output_format")) return;
    changes.push(() => values.splice(index, 0, "mp4"));
}

function planMigration(graph, changes) {
    const remaps = new Map();
    for (const node of graph?.nodes ?? []) {
        planSavedWidgets(node, changes);
        if (!Object.hasOwn(MEDIA_INPUTS, node.type) || !Array.isArray(node.inputs)) continue;
        const [combo, names] = MEDIA_INPUTS[node.type];
        const prefix = `${combo}.`;
        const slots = new Map();
        const remap = [];
        const inputs = [];
        for (const [index, input] of node.inputs.entries()) {
            const name = input.name.startsWith(prefix) ? input.name.slice(prefix.length) : input.name;
            const dot = name.indexOf(".");
            remap[index] = inputs.length;
            if (!names.includes(dot < 0 ? name : name.slice(0, dot))) {
                inputs.push(input);
                continue;
            }
            const previous = slots.get(name);
            if (previous === undefined) {
                slots.set(name, inputs.length);
                inputs.push(name === input.name ? input : { ...input, name });
                continue;
            }
            const kept = inputs[previous];
            if (kept.link != null && input.link != null && kept.link !== input.link) {
                throw new Error(`BytePlus: ${name} has two connected sources. Disconnect one before upgrading this workflow.`);
            }
            if (input.link != null) inputs[previous] = { ...input, name };
            remap[index] = previous;
        }
        if (inputs.length !== node.inputs.length) remaps.set(String(node.id), remap);
        changes.push(() => { node.inputs = inputs; });
    }
    // Only collapsed ports shift slots. Visit each affected graph's links once.
    if (remaps.size) changes.push(() => {
        for (const link of graph.links ?? []) {
            const [target, slot] = Array.isArray(link) ? [3, 4] : ["target_id", "target_slot"];
            const index = remaps.get(String(link[target]))?.[link[slot]];
            if (Number.isInteger(index)) link[slot] = index;
        }
    });
    for (const subgraph of graph?.definitions?.subgraphs ?? []) planMigration(subgraph, changes);
}

export function migrateMediaInputs(graph) {
    // Reject conflicting sources anywhere in the workflow before editing any node.
    const changes = [];
    planMigration(graph, changes);
    for (const apply of changes) apply();
}
