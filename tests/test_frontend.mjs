// Load the real extension modules with local ComfyUI app/api shims.
import assert from "node:assert/strict";
import { cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { after, test } from "node:test";
import { pathToFileURL } from "node:url";

const dir = mkdtempSync(tmpdir() + "/byteplus-ui-");
after(() => rmSync(dir, { recursive: true, force: true }));
mkdirSync(dir + "/scripts");
writeFileSync(dir + "/package.json", '{"type":"module"}');
writeFileSync(dir + "/scripts/app.js", `
    export const app = {
        registerExtension(extension) { this[extension.name] = extension; },
        ui: { settings: new EventTarget() },
    };
`);
writeFileSync(dir + "/scripts/api.js", "export const api = new EventTarget();");
cpSync(new URL("../web/js", import.meta.url), dir + "/extensions/pack/js", { recursive: true });
const { app } = await import(pathToFileURL(dir + "/scripts/app.js"));
const { api } = await import(pathToFileURL(dir + "/scripts/api.js"));
await import(pathToFileURL(dir + "/extensions/pack/js/byteplus_dynamic_widgets.js"));
await import(pathToFileURL(dir + "/extensions/pack/js/byteplus_progress.js"));
const dynamic = app["ComfyUI.BytePlus.DynamicWidgets"];
const progress = app["ComfyUI.BytePlus.ProgressBar"];
await progress.setup();

test("progress follows the execution path and ignores other packs and missing nodes", () => {
    const event = node => api.dispatchEvent(new CustomEvent("progress", { detail: { node, value: 1, max: 4 } }));
    for (let depth = 0; depth <= 8; depth++) {
        const target = { comfyClass: "BytePlusSeedream" };
        const others = [{}, { comfyClass: "Other" }];
        let current = target;
        for (let i = depth; i >= 0; i--) {
            const leaf = current;
            current = { subgraph: { getNodeById: id => [leaf, ...others][Number(id) - i] } };
        }
        let draws = 0;
        app.rootGraph = { ...current.subgraph, setDirtyCanvas: () => draws++ };
        for (const id of ["1", "2", "3", "0:99"]) event(id);
        assert.equal(draws, 0);
        event(Array.from({ length: depth + 1 }, (_, i) => i).join(":"));
        assert.equal(target.byteplus_progress_ratio, 0.25);
        assert.equal(draws, 1);
    }
});

test("switching renderers preserves the original draw and only paints active Classic progress", () => {
    let vue = false, draws = 0;
    app.extensionManager = { setting: { get: () => vue } };
    const node = { comfyClass: "BytePlusSeed", size: [200, 180], onDrawForeground() { draws++; } };
    progress.nodeCreated(node);
    const bars = [];
    const ctx = {
        save() {}, restore() {}, beginPath() {}, fillRect() {}, fill() {},
        roundRect(x, y, width) { bars.push(width); },
        rect(x, y, width) { bars.push(width); },
    };
    for (vue of [false, true, false]) {
        for (const ratio of [0, 0.25, 0.995, 1]) {
            node.byteplus_progress_ratio = ratio;
            node.onDrawForeground(ctx);
        }
    }
    assert.deepEqual(bars, [50, 199, 50, 199]);
    assert.equal(draws, 12);
});

test("seed controls with or without a generated widget never shift later values", async () => {
    for (const control of ["fixed", "increment", "decrement", "randomize"]) {
        for (const name of [null, "control_after_generate", "model.control_after_generate#1"]) {
            const widgets = ["model.seed", name, "model.watermark", "model.count"].filter(Boolean).map(name => ({ name }));
            const node = { comfyClass: "BytePlusSeedream", widgets };
            dynamic.nodeCreated(node);
            node.configure({ widgets_values: [123, control, false, 7] });
            await Promise.resolve();
            assert.deepEqual(widgets.map(w => w.value), name ? [123, control, false, 7] : [123, false, 7]);
        }
    }
});

test("delayed widget restoration cannot write into a later workflow using the same node ID", async t => {
    const timers = [];
    t.mock.method(globalThis, "setTimeout", callback => timers.push(callback));
    for (const change of ["removed", "replaced", "moved", "reconfigured"]) {
        for (const settled of [false, true]) {
            let active;
            const graph = { getNodeById: id => id === 3 ? active : undefined };
            // Some frontends share backing storage by node ID, including across graph loads.
            const writes = [];
            const widget = { name: "prompt", set value(value) { writes.push(value); } };
            const node = { id: 3, graph, comfyClass: "BytePlusSeedream", widgets: [widget],
                setSize(size) { writes.push(size[0]); } };
            active = node;
            dynamic.nodeCreated(node);
            node.configure({ widgets_values: ["previous", 1], size: [100, 200] });
            if (settled) await Promise.resolve();
            writes.length = 0;
            if (change === "removed") node.graph = null;
            if (change === "replaced") active = { id: 3 };
            if (change === "moved") node.graph = { getNodeById: () => node };
            if (change === "reconfigured") node.configure({ widgets_values: ["new", 1], size: [300, 200] });
            await Promise.resolve();
            for (const run of timers.splice(0).reverse()) run();
            assert.ok(!writes.includes("previous") && !writes.includes(100), change);
            if (change === "reconfigured") {
                assert.ok(writes.includes("new"));
                assert.ok(writes.includes(300));
            }
        }
    }
});

test("effort follows reasoning and links without overriding values or other controls", () => {
    for (const vue of [false, true]) {
        app.extensionManager = { setting: { get: () => vue } };
        for (const disabled of [false, true]) {
            let mode = "auto";
            const reason = {
                name: "reasoning_mode",
                get value() { return mode; },
                callback(next) { mode = next; return next; },
            };
            const effort = { name: "reasoning_effort", disabled, options: { disabled } };
            const input = { name: effort.name, link: null };
            const node = { comfyClass: "BytePlusSeed", widgets: [reason, effort], inputs: [input],
                size: [300, 200], computeSize() { return this.size; }, setSize(size) { this.size = size; } };
            dynamic.nodeCreated(node);
            for (const next of ["enabled", "disabled", "auto"]) {
                assert.equal(reason.callback(next), next);
                assert.equal(reason.value, next);
                for (const link of [null, 0, 17, null]) {
                    input.link = link;
                    node.onConnectionsChange();
                    const hide = next === "disabled" && link == null;
                    assert.equal(!!effort.hidden, hide && !vue);
                    assert.equal(effort.disabled, disabled || (vue && hide));
                    assert.equal(effort.options.disabled, effort.disabled);
                }
            }
        }
    }
});

test("a failed load cannot suppress later linked-input updates", () => {
    app.extensionManager = { setting: { get: () => false } };
    const effort = { name: "model.reasoning_effort" };
    const input = { name: effort.name, link: null };
    const node = {
        comfyClass: "BytePlusSeed", inputs: [input], size: [300, 200],
        widgets: [{ name: "model.reasoning_mode", value: "disabled" }, effort],
        computeSize() { return this.size; }, setSize(size) { this.size = size; },
        configure() { throw new Error("invalid workflow"); },
    };
    dynamic.nodeCreated(node);
    assert.throws(() => node.configure({}), /invalid workflow/);
    input.link = 0;
    node.onConnectionsChange();
    assert.equal(!!effort.hidden, false);
    input.link = null;
    node.onConnectionsChange();
    assert.equal(effort.hidden, true);
});

async function credentialSettings(t) {
    // Exercise the settings render functions without a renderer or a server.
    class Element extends EventTarget {
        constructor(tag) {
            super();
            this.tag = tag;
            this.children = [];
            this.style = {};
            this.options = [];
        }
        setAttribute(key, value) { this[key] = value; }
        append(...items) { this.children.push(...items); }
        add(option) { this.options.push(option); }
    }
    globalThis.document = { createElement: tag => new Element(tag) };
    globalThis.Option = class { constructor(text, value) { this.value = value; } };
    t.after(() => {
        delete globalThis.document;
        delete globalThis.Option;
        delete api.fetchApi;
    });
    const url = pathToFileURL(dir + "/extensions/pack/js/byteplus_credentials.js");
    url.searchParams.set("test", t.name); // Each dialog starts with fresh editors.
    await import(url);
    return app["ComfyUI.BytePlus.Credentials"].settings;
}

const settle = () => new Promise(resolve => setImmediate(resolve));

test("credential rows honor overrides and discard rejected or abandoned secrets", async t => {
    const settings = await credentialSettings(t);
    const status = {
        credentials: { modelark: { configured: true, in_file: true, source: "environment", shadowed: true } },
        region_source: "environment", region: "eu-west-1", regions: ["ap-southeast-1", "eu-west-1"],
    };
    let reads = 0;
    api.fetchApi = async (_, { method }) => {
        if (method === "GET") {
            reads++;
            return { ok: true, json: async () => status };
        }
        return { ok: false, json: async () => ({ error: "Rejected" }) };
    };
    const rows = settings.map(setting => {
        const editor = setting.type();
        const controls = editor.children[0].children;
        return { setting, editor, controls, fields: controls.filter(c => c.type === "password") };
    }).filter(row => row.fields.length);
    await settle();
    assert.equal(reads, 1);
    assert.ok(rows.length > 0);
    const model = rows.find(row => row.controls.some(c => c.tag === "select"));
    const region = model.controls.find(c => c.tag === "select");
    assert.equal(region.value, status.region);
    assert.equal(region.disabled, true);
    assert.equal(model.controls.find(c => c.textContent === "Remove").disabled, false);

    for (const { setting, fields, controls, editor } of rows) {
        for (const field of fields) {
            assert.equal(field.autocomplete, "new-password");
            field.value = "unsaved";
        }
        setting.type(); // The previous editor is detached.
        assert.ok(fields.every(field => field.value === ""));
        for (const field of fields) field.value = "invalid";
        controls.find(c => c.textContent === "Save").dispatchEvent(new Event("click"));
        await settle();
        assert.equal(editor.children.find(c => c.role === "status").textContent, "Rejected");
        assert.ok(fields.every(field => field.value === ""));
    }

    // A successful save must preserve the other rows' rejection and success
    // messages, even when several editors share the same status response.
    for (const [index, row] of rows.entries()) {
        api.fetchApi = async () => ({ ok: true, json: async () => ({ ...status, message: row.setting.id }) });
        for (const field of row.fields) field.value = "replacement";
        row.controls.find(c => c.textContent === "Save").dispatchEvent(new Event("click"));
        await settle();
        for (const [i, { editor, setting }] of rows.entries()) {
            const text = editor.children.find(c => c.role === "status").textContent;
            assert.ok(text.endsWith(i <= index ? setting.id : "Rejected"));
        }
    }
});

for (const order of [["GET", "POST"], ["POST", "GET"]]) {
    for (const accepted of [true, false]) {
        test(`credential refresh and ${accepted ? "accepted" : "rejected"} save finish ${order.join(" then ")}`, async t => {
            const settings = await credentialSettings(t);
            const open = id => {
                const editor = settings.find(s => s.id === "BytePlus.Credentials." + id).type();
                editor.isConnected = true;
                const controls = editor.children[0].children;
                return {
                    field: controls.find(c => c.tag === "input"),
                    save: controls.find(c => c.textContent === "Save"),
                    remove: controls.find(c => c.textContent === "Remove"),
                    status: editor.children.find(c => c.role === "status"),
                };
            };
            const reply = (data, ok = true) => ({ ok, json: async () => data });
            const status = { credentials: { modelark: { configured: true, in_file: true, hint: "old" } } };
            api.fetchApi = async () => reply({ ...status, message: "Speech saved" });
            const model = open("ModelArk"), speech = open("SeedSpeech");
            await settle();
            speech.field.value = "first";
            speech.save.dispatchEvent(new Event("click"));
            await settle();
            speech.field.value = "unsaved";

            // A refresh of the existing row shares a read with a newly opened endpoint.
            const pending = {}, calls = [];
            api.fetchApi = (_, { method }) => new Promise(resolve => {
                calls.push(method);
                pending[method] = resolve;
            });
            open("ModelArk");
            const endpoint = open("Seedance25Endpoint");
            model.field.value = "replacement";
            model.save.dispatchEvent(new Event("click"));
            const checkSaving = () => {
                assert.equal(model.field.value, "");
                assert.ok(model.save.disabled && model.remove.disabled && model.field.disabled);
            };
            checkSaving();
            const result = accepted ? reply({ ...status, message: "Model saved" }) : reply({ error: "Rejected" }, false);
            for (const method of order) {
                pending[method](method === "GET" ? reply(status) : result);
                await settle();
                if (method === "GET" && order[0] === "GET") checkSaving();
                assert.equal(speech.field.value, "unsaved");
                assert.match(speech.status.textContent, /Speech saved/);
            }
            assert.deepEqual(calls, ["GET", "POST"]);
            assert.match(model.status.textContent, accepted ? /Model saved/ : /Rejected/);
            assert.ok(!model.save.disabled && !model.remove.disabled && !model.field.disabled);
            assert.equal(endpoint.save.disabled, false);
        });
    }
}

test("the UGC voiceover uses 8-bit only on cores requiring an integer", () => {
    const template = new URL("../example_workflows/Image to UGC Video.json", import.meta.url);
    const original = JSON.parse(readFileSync(template, "utf8"));
    const video = graph => graph.nodes.find(node => node.type === "CreateVideo");
    const register = bit_depth => dynamic.beforeRegisterNodeDef(null, {
        name: "CreateVideo", input: { optional: { bit_depth } },
    });
    for (const kind of [undefined, "INT", "COMBO"]) {
        register(kind && [kind, { default: kind === "INT" ? 8 : "auto" }]);
        for (const change of [
            null,
            graph => { video(graph).widgets_values[1] = 10; },
            graph => { video(graph).widgets_values[2] = "HDR"; },
            graph => { video(graph).widgets_values[3] = "custom"; },
            graph => { video(graph).inputs.find(i => i.name === "fps").link = null; },
            graph => { video(graph).inputs.push({ name: "bit_depth", link: 30 }); },
            graph => { video(graph).inputs.find(i => i.name === "audio").link = null; },
            graph => { graph.nodes.find(n => n.type === "BytePlusSeedTTS").type = "LoadAudio"; },
            graph => { graph.nodes.find(n => n.type === "BytePlusSeedance2Reference").type = "LoadVideo"; },
        ]) {
            const graph = structuredClone(original);
            change?.(graph);
            const before = structuredClone(video(graph));
            dynamic.beforeConfigureGraph(graph);
            dynamic.beforeConfigureGraph(graph);
            if (kind === "INT" && !change) before.widgets_values[1] = 8;
            assert.deepEqual(video(graph), before);
            assert.deepEqual(graph.links, original.links);
        }
    }
});

test("the UGC voiceover maps an unlinked none to auto only on hosts that require it", () => {
    const template = new URL("../example_workflows/Image to UGC Video.json", import.meta.url);
    const original = JSON.parse(readFileSync(template, "utf8"));
    const video = graph => graph.nodes.find(node => node.type === "CreateVideo");
    const modes = ["auto", "444", "422", "420"];
    for (const [chroma, needsAuto] of [
        [["COMBO", { options: modes }], true],
        [[modes, { default: "auto" }], true],
        [["COMBO", { options: [...modes, "none"] }], false],
        [["COMBO", { options: ["420", "444"] }], false],
        [undefined, false],
    ]) {
        const optional = { bit_depth: ["COMBO", { options: ["auto", 8, 10] }], chroma_subsampling: chroma };
        dynamic.beforeRegisterNodeDef(null, { name: "CreateVideo", input: { optional } });
        for (const change of [
            null,
            graph => { video(graph).widgets_values[3] = "444"; },
            graph => { video(graph).widgets_values[2] = "HDR"; },
            graph => { video(graph).inputs.push({ name: "chroma_subsampling", link: 30 }); },
            graph => { video(graph).inputs.find(i => i.name === "images").link = null; },
            graph => { graph.nodes.find(n => n.type === "BytePlusSeedTTS").type = "LoadAudio"; },
        ]) {
            const graph = structuredClone(original);
            change?.(graph);
            const expected = structuredClone(video(graph));
            if (needsAuto && !change) expected.widgets_values[3] = "auto";
            dynamic.beforeConfigureGraph(graph);
            dynamic.beforeConfigureGraph(graph);
            assert.deepEqual(video(graph), expected);
            assert.deepEqual(graph.links, original.links);
        }
    }
});
