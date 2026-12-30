import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const source = readFileSync(new URL("../web/js/byteplus_media_inputs.js", import.meta.url));
const { MEDIA_INPUTS, migrateMediaInputs } = await import(`data:text/javascript;base64,${source.toString("base64")}`);

test("saved 2.6 Flash graphs gain MP4 once without shifting seed, reference controls or links", () => {
    const prefix = ["Seedance 2.6 Flash", "a bird", "1080p"];
    const tail = [123, "fixed", true, 3, false];
    for (const [type, controls, rest] of [
        ["BytePlusSeedance2TextToVideo", ["16:9", 8, true], tail],
        ["BytePlusSeedance2FirstLastFrame", [8, true], [123, "fixed", true, "", "", 3, false]],
        ["BytePlusSeedance2Reference", ["16:9", 8, true, "extend"], [false, true, ...tail]],
    ]) {
        const node = { type, id: 2, inputs: [{ name: "seed", link: 1 }], widgets_values: [...prefix, ...controls, ...rest] };
        const subgraph = { nodes: [node], links: [[1, 1, 0, 2, 0, "INT"]] };
        const graph = { definitions: { subgraphs: [subgraph] } };
        migrateMediaInputs(graph);
        migrateMediaInputs(graph);
        assert.deepEqual(node.widgets_values, [...prefix, ...controls, "mp4", ...rest]);
        assert.equal(node.inputs[subgraph.links[0][4]].name, "seed");
        node.widgets_values = [...prefix, ...controls, "mov", ...rest];
        migrateMediaInputs(graph);
        assert.deepEqual(node.widgets_values, [...prefix, ...controls, "mov", ...rest]);
    }
});

test("old media names migrate without shifting widget values or links", () => {
    for (const [type, [combo, names]] of Object.entries(MEDIA_INPUTS)) {
        const values = ["model or mode", 42, "fixed"];
        const graph = {
            nodes: [{ id: 2, type, widgets_values: [...values],
                inputs: names.map((name, i) => ({ name: `${combo}.${name}`, link: i + 1 })) }],
            links: names.map((name, i) => [i + 1, 1, 0, 2, i, "IMAGE"]),
        };
        const links = structuredClone(graph.links);
        migrateMediaInputs(graph);
        assert.deepEqual(graph.nodes[0].inputs.map(i => i.name), names);
        assert.deepEqual(graph.nodes[0].widgets_values, values);
        assert.deepEqual(graph.links, links);
        const once = structuredClone(graph);
        migrateMediaInputs(graph);
        assert.deepEqual(graph, once);
    }
});

test("duplicate unconnected ports collapse and target slots are remapped", () => {
    const graph = {
        nodes: [{ id: 2, type: "BytePlusSeed", inputs: [
            { name: "images.image_1", link: null },
            { name: "model.images.image_1", link: 1 },
            { name: "model.videos.video_1", link: 2 },
        ] }],
        links: [[1, 1, 0, 2, 1, "IMAGE"], [2, 3, 0, 2, 2, "VIDEO"]],
    };
    migrateMediaInputs(graph);
    assert.deepEqual(graph.nodes[0].inputs, [
        { name: "images.image_1", link: 1 }, { name: "videos.video_1", link: 2 },
    ]);
    assert.equal(graph.links[0][4], 0);
    assert.equal(graph.links[1][4], 1);
});

test("conflicting connected sources are never silently lost", () => {
    const graph = { nodes: [{ type: "BytePlusSeedreamLayerSeparation", inputs: [
        { name: "image", link: 1 }, { name: "model.image", link: 2 },
    ] }] };
    assert.throws(() => migrateMediaInputs(graph), /two connected sources/);
});

test("subgraphs and object-form links migrate; unrelated controls do not", () => {
    const subgraph = {
        nodes: [{ id: "2", type: "BytePlusSeed", inputs: [
            { name: "images.image_1", link: null }, { name: "model.images.image_1", link: 1 },
            { name: "model.temperature", link: null },
        ] }],
        links: [{ id: 1, target_id: 2, target_slot: 1 }],
    };
    migrateMediaInputs({ definitions: { subgraphs: [subgraph] } });
    assert.equal(subgraph.links[0].target_slot, 0);
    assert.equal(subgraph.nodes[0].inputs[1].name, "model.temperature");
});

test("migrations preserve link destinations across mixed socket layouts and link formats", () => {
    for (const [type, [combo, names]] of Object.entries(MEDIA_INPUTS)) {
        for (const media of names) {
            for (let mask = 0; mask < 16; mask++) {
                const legacy = { name: `${combo}.${media}`, link: mask & 1 ? 0 : null };
                const current = { name: media, link: mask & 1 ? null : 0 };
                const inputs = mask & 2 ? [legacy, current] : [current, legacy];
                inputs.splice(mask & 4 ? 0 : 1, 0, { name: "control", link: 1 });
                inputs.push({ name: "other", link: 2 });
                const links = [0, 1, 2].map(id => {
                    const slot = inputs.findIndex(i => i.link === id);
                    return mask & 8 ? { id, target_id: "2", target_slot: slot } : [id, 1, 0, 2, slot, "X"];
                });
                const graph = { nodes: [{ id: 2, type, inputs }], links };
                migrateMediaInputs(graph);
                assert.equal(graph.nodes[0].inputs.length, 3);
                for (const [id, expected] of [media, "control", "other"].entries()) {
                    const slot = links[id].target_slot ?? links[id][4];
                    assert.deepEqual(graph.nodes[0].inputs[slot], { name: expected, link: id });
                }
                const once = structuredClone(graph);
                migrateMediaInputs(graph);
                assert.deepEqual(graph, once);
            }
        }
    }
});

test("an unrelated node or repeated non-media socket is untouched", () => {
    for (const type of ["constructor", "toString", "__proto__", "BytePlusSeed"]) {
        const graph = { nodes: [{ type, id: 2,
            inputs: [{ name: "extra", link: 1 }, { name: "extra", link: 2 }] }] };
        const original = structuredClone(graph);
        migrateMediaInputs(graph);
        assert.deepEqual(graph, original);
    }
});

test("a conflict anywhere leaves the workflow, Flash widgets and links intact", () => {
    for (const nested of [false, true]) {
        const invalid = { type: "BytePlusSeed", id: 3, inputs: [
            { name: "videos.video_1", link: 0 }, { name: "model.videos.video_1", link: 2 },
        ] };
        const graph = {
            nodes: [{
                type: "BytePlusSeedance2Reference", id: 2,
                widgets_values: ["Seedance 2.6 Flash", "prompt", "1080p", "16:9", 8, true, "extend", false, true, 5],
                inputs: [{ name: "reference_images", link: null }, { name: "model.reference_images", link: 1 }],
            }],
            links: [[1, 1, 0, 2, 1, "IMAGE"]],
        };
        if (nested) graph.definitions = { subgraphs: [{ nodes: [invalid] }] };
        else graph.nodes.push(invalid);
        const original = structuredClone(graph);
        assert.throws(() => migrateMediaInputs(graph), /two connected sources/);
        assert.deepEqual(graph, original);
    }
});

test("connected Flash formats and other models keep their widget positions", () => {
    for (const type of ["BytePlusSeedance2TextToVideo", "BytePlusSeedance2FirstLastFrame", "BytePlusSeedance2Reference"]) {
        const controls = type.endsWith("FirstLastFrame") ? [8, true] : ["16:9", 8, true];
        const tail = type.endsWith("Reference") ? ["extend", true, false] : [];
        for (const model of ["Seedance 2.6 Flash", "Seedance 2.6", "Seedance 2.5 Flash", "Seedance 2.0"]) {
            const graph = { nodes: [{ type, id: 2,
                inputs: model === "Seedance 2.6 Flash" ? [{ name: "model.output_format", link: 0 }] : [],
                widgets_values: [model, "bird", "720p", ...controls, ...tail, 23, "fixed", false, 2, true, "project"],
            }] };
            const original = structuredClone(graph);
            migrateMediaInputs(graph);
            assert.deepEqual(graph, original);
        }
    }
});

test("older Seedream 5.5 layouts keep the actual background, prompt mode and all later controls", () => {
    for (const background of ["opaque", "transparent", "auto"]) {
        for (const control of [[], ["fixed"], ["randomize"], ["increment"], ["decrement"]]) {
            const prefix = ["portrait", "seedream 5.5", "Custom", 864, 1152];
            const middle = [41, ...control, false, 3, "png"];
            const tail = ["custom-identifier", ...control];
            const node = { type: "BytePlusSeedream",
                widgets_values: [...prefix, "standard", ...middle, background, ...tail] };
            const graph = { nodes: [node] };
            const expected = [...prefix, background, ...middle, "standard", ...tail];
            migrateMediaInputs(graph);
            assert.deepEqual(node.widgets_values, expected);
            migrateMediaInputs(graph);
            assert.deepEqual(node.widgets_values, expected);
        }
    }
    for (const [model, mode, background] of [
        ["seedream 5.0 pro", "standard", "opaque"],
        ["seedream 5.5", "custom", "opaque"],
        ["seedream 5.5", "standard", "unknown"],
    ]) {
        const graph = { nodes: [{ type: "BytePlusSeedream",
            widgets_values: ["portrait", model, "Custom", 864, 1152, mode, 23, "fixed", true, 1, "jpeg", background] }] };
        const original = structuredClone(graph);
        migrateMediaInputs(graph);
        assert.deepEqual(graph, original);
    }
});

test("the saved 5.5 portrait preset keeps its exact dimensions on both the first and later loads", () => {
    const graph = JSON.parse(readFileSync(new URL("../example_workflows/Avatar Generation.json", import.meta.url)));
    const node = graph.nodes.find(({ type }) => type === "BytePlusSeedream");
    const [prompt, model, , width, height] = node.widgets_values;
    const other = { type: node.type, widgets_values: [prompt, "seedream 5.0 pro", "(1K) 864x1152 (3:4)", width, height] };
    const current = { type: node.type, widgets_values: [prompt, model, "(1K) 880x1184 (3:4)", width, height] };
    const unchanged = structuredClone([other, current]);
    graph.nodes.push(other, current);
    for (let pass = 0; pass < 2; pass++) {
        migrateMediaInputs(graph);
        assert.deepEqual(node.widgets_values.slice(2, 6), ["Custom", 864, 1152, "opaque"]);
        assert.equal(node.widgets_values[11], "standard");
        assert.deepEqual([other, current], unchanged);
    }
});
