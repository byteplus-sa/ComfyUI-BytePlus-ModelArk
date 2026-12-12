import { app } from "../../../scripts/app.js";
import { api } from "../../../scripts/api.js";

// Settings > BytePlus: default credentials, saved to ComfyUI's user/.env by the
// backend (nodes/credentials_routes.py). The keys never go through ComfyUI's
// settings store (so never into comfy.settings.json): the fields below talk to
// the backend directly, are cleared after saving, and the backend only ever
// answers with whether a key is set and its last four characters.

const ROUTE = "/byteplus/credentials";
const CATEGORY = ["BytePlus", "Default credentials"];

const SOURCE_TEXT = {
    environment: "from an environment variable",
    file: "from user/.env",
};

async function request(method, body) {
    const response = await api.fetchApi(ROUTE, {
        method,
        mode: "same-origin",
        cache: "no-store",
        redirect: "error",
        headers: body ? { "Content-Type": "application/json" } : undefined,
        body: body ? JSON.stringify(body) : undefined,
    });
    let data = {};
    try {
        data = await response.json();
    } catch {
        // an empty or non-JSON body is reported through the status code below
    }
    if (!response.ok) {
        throw new Error(data?.error || `Request failed (${response.status})`);
    }
    if (!data?.credentials || typeof data.credentials !== "object") throw new Error("Invalid credential settings response.");
    return data;
}

// The rows render together and the status covers all of them, so they
// share one request (also when the dialog re-renders them).
let statusRequest = null;
function loadStatus() {
    if (!statusRequest) {
        const pending = request("GET");
        statusRequest = pending;
        const reset = () => setTimeout(() => {
            if (statusRequest === pending) statusRequest = null;
        }, 1000);
        pending.then(reset, reset);
    }
    return statusRequest;
}

function element(tag, props = {}, style = {}) {
    const node = document.createElement(tag);
    Object.assign(node, props);
    Object.assign(node.style, style);
    return node;
}

const INPUT_STYLE = {
    flex: "1 1 12rem",
    minWidth: "0",
    padding: "0.35rem 0.5rem",
    borderRadius: "0.375rem",
    border: "1px solid var(--border-color, #4e4e4e)",
    background: "var(--comfy-input-bg, #222)",
    color: "var(--input-text, inherit)",
};

const BUTTON_STYLE = {
    padding: "0.35rem 0.8rem",
    borderRadius: "0.375rem",
    border: "1px solid var(--border-color, #4e4e4e)",
    background: "var(--comfy-menu-bg, #353535)",
    color: "var(--input-text, inherit)",
    cursor: "pointer",
    flex: "0 0 auto",
};

/**
 * A row of fields with Save / Remove buttons and a status line. `fields` are
 * {name, placeholder, type?} (password inputs by default); `select` an optional
 * region dropdown.
 */
function credentialEditor({ credential, endpoint, fields, select, label, showFile = false, guideUrl }) {
    const root = element("div", {}, {
        display: "flex",
        flexDirection: "column",
        gap: "0.35rem",
        width: "30rem",
        maxWidth: "100%",
    });
    const row = element("div", {}, { display: "flex", gap: "0.4rem", flexWrap: "wrap", alignItems: "center" });
    const inputs = {};
    for (const field of fields) {
        const input = element("input", {
            type: field.type || "password",
            placeholder: field.placeholder,
            // "new-password" (not "off", which browsers ignore for passwords) and the
            // password managers' own opt-outs: an API key is not a login to remember.
            autocomplete: "new-password",
            spellcheck: false,
            name: `byteplus-${endpoint || credential}-${field.name}`,
        }, INPUT_STYLE);
        input.setAttribute("aria-label", field.placeholder);
        for (const attribute of ["data-1p-ignore", "data-lpignore", "data-bwignore", "data-form-type"]) {
            input.setAttribute(attribute, attribute === "data-form-type" ? "other" : "true");
        }
        inputs[field.name] = input;
        row.append(input);
    }
    let regionSelect = null;
    // A region the user picked but has not saved yet survives re-renders.
    let regionTouched = false;
    if (select) {
        regionSelect = element("select", { name: select.name }, { ...INPUT_STYLE, flex: "0 0 auto" });
        regionSelect.setAttribute("aria-label", "ModelArk region");
        regionSelect.addEventListener("change", () => { regionTouched = true; });
        row.append(regionSelect);
    }
    const save = element("button", { type: "button", textContent: "Save" }, BUTTON_STYLE);
    const remove = element("button", { type: "button", textContent: "Remove" }, BUTTON_STYLE);
    row.append(save, remove);
    const status = element("div", {}, { fontSize: "0.8rem", opacity: "0.8", minHeight: "1.1rem" });
    status.setAttribute("role", "status");
    root.append(row, status);
    // Where the keys are saved, so the file can be found and edited by hand.
    const fileLine = element("div", {}, { fontSize: "0.75rem", opacity: "0.6", wordBreak: "break-all" });
    if (showFile) root.append(fileLine);
    if (guideUrl) {
        root.append(element("a", {
            href: guideUrl,
            textContent: "API key setup guide",
            target: "_blank",
            rel: "noopener noreferrer",
        }, { fontSize: "0.8rem" }));
    }

    const show = (text, isError = false) => {
        status.textContent = text;
        status.style.color = isError ? "var(--error-text, #ff6b6b)" : "";
    };
    const clearInputs = () => {
        for (const input of Object.values(inputs)) input.value = "";
    };

    let canManage = false;
    let removable = false;
    let saving = false;
    let regionLocked = false;
    const syncButtons = () => {
        const disabled = !canManage || saving;
        save.disabled = disabled;
        remove.disabled = disabled || !removable;
        for (const input of Object.values(inputs)) input.disabled = disabled;
        if (regionSelect) regionSelect.disabled = disabled || regionLocked;
    };

    const render = (data) => {
        // Another row's save can finish while this one is still being checked.
        if (saving) return;
        canManage = true;
        if (showFile && data.env_file) {
            fileLine.textContent = `Saved in ${data.env_file_display || data.env_file}`;
            fileLine.title = data.env_file;
        }
        const info = endpoint ? data.endpoints?.[endpoint] : data.credentials?.[credential];
        if (regionSelect && data.regions && !regionSelect.options.length) {
            for (const region of data.regions) regionSelect.add(new Option(region, region));
        }
        if (regionSelect) {
            // BYTEPLUS_REGION in the environment overrides whatever is picked here.
            regionLocked = data.region_source === "environment";
            regionSelect.title = regionLocked
                ? "Set by the BYTEPLUS_REGION environment variable; change it there."
                : "";
            if (data.region && (regionLocked || !regionTouched)) regionSelect.value = data.region;
        }
        if (credential === "iam" && info?.incomplete) {
            const advice = info.source === "environment"
                ? "Set both BYTEPLUS_ACCESS_KEY and BYTEPLUS_SECRET_KEY in the process environment, or remove its IAM variables to use the saved pair."
                : "Fill in both IAM fields and press Save.";
            show(`Incomplete IAM credentials ${SOURCE_TEXT[info.source]}. ${advice}`, true);
        } else if (!info?.configured) {
            show(endpoint ? "Using the built-in model. Optional: enter an ep- endpoint ID." : `${label}: not set.`);
        } else if (endpoint && !info.valid) {
            show(`Invalid endpoint ${SOURCE_TEXT[info.source] || ""}. Set an ep- ID or remove it.`, true);
        } else {
            const parts = [`${label}: set (${endpoint ? info.value : info.hint})`, SOURCE_TEXT[info.source] ?? ""];
            let text = parts.filter(Boolean).join(", ");
            if (info.shadowed) text += ". An environment variable overrides the value in user/.env";
            show(text + ".");
        }
        // Remove deletes what user/.env holds, also when an environment variable hides it.
        removable = !!info?.in_file;
        if (!removable && info?.configured) {
            remove.title = "This value comes from an environment variable; remove it there.";
        } else if (removable && info.source === "environment") {
            remove.title = "Removes the value in user/.env; the environment variable stays in use.";
        } else {
            remove.title = "";
        }
        syncButtons();
    };

    const refresh = async () => {
        if (saving) return;
        // Reopening a detached editor must not restore a previous unsaved key or region.
        if (!root.isConnected) {
            clearInputs();
            regionTouched = false;
        }
        const pending = loadStatus();
        try {
            const data = await pending;
            // A successful save invalidates any older status request.
            if (pending === statusRequest) render(data);
        } catch (error) {
            if (saving || pending !== statusRequest) return;
            canManage = false;
            clearInputs();
            syncButtons();
            show(`Could not read the credential status: ${error.message}`, true);
        }
    };

    const send = async (body) => {
        saving = true;
        syncButtons();
        show(body.clear ? "Removing…" : "Saving…");
        // Cached editors outlive the dialog. Do not retain rejected secrets in the DOM.
        if (!endpoint) clearInputs();
        try {
            const data = await request("POST", { credential, ...(endpoint ? { endpoint } : {}), ...body });
            statusRequest = null;
            saving = false;
            if (endpoint) clearInputs();
            regionTouched = false;
            // A save changes this row only. Preserve other rows' validation feedback.
            render(data);
            if (data.message) status.textContent += ` ${data.message}`;
        } catch (error) {
            saving = false;
            show(error.message, true);
            syncButtons();
        }
    };

    save.addEventListener("click", () => {
        const values = Object.fromEntries(Object.entries(inputs).map(([name, input]) => [name, input.value.trim()]));
        const missing = fields.find((field) => !values[field.name]);
        if (missing && !endpoint) {
            show(`Fill in ${missing.placeholder.toLowerCase()} first.`, true);
            return;
        }
        const body = fields.length === 1 && fields[0].name === "value" ? { value: values.value } : values;
        if (regionSelect) body.region = regionSelect.value;
        send(body);
    });
    remove.addEventListener("click", () => send({ clear: true }));

    syncButtons();
    refresh();
    // Re-read when the Settings dialog shows this row again (another tab may have changed the file).
    root.refresh = refresh;
    return root;
}

// ComfyUI re-runs a custom setting's render function whenever the dialog
// re-renders, so each editor is built once and handed out again.
const editors = new Map();
function editorFor(id, options) {
    let editor = editors.get(id);
    if (!editor) {
        editor = credentialEditor(options);
        editors.set(id, editor);
    } else {
        editor.refresh?.();
    }
    return editor;
}

function setting(id, name, tooltip, options) {
    return {
        id: `BytePlus.Credentials.${id}`,
        name,
        category: [...CATEGORY, name],
        tooltip,
        type: () => editorFor(id, options),
        // Never used: nothing is stored in ComfyUI's settings.
        defaultValue: "",
    };
}

app.registerExtension({
    name: "ComfyUI.BytePlus.Credentials",
    settings: [
        setting(
            "ModelArk",
            "ModelArk API key",
            "Used by Seedream, Seedance, Seed Audio 1.5, LLM, 3D and asset nodes. Saved to user/.env as BYTEPLUS_API_KEY.",
            {
                credential: "modelark",
                showFile: true,
                label: "ModelArk API key",
                fields: [{ name: "value", placeholder: "ModelArk API key" }],
                select: { name: "region" },
            },
        ),
        setting(
            "SeedSpeech",
            "Seed Speech API key",
            "Separate from the ModelArk key. Used by Seed Audio 1.0, TTS, ASR and Voice Clone nodes. Saved as BYTEPLUS_SEED_SPEECH_API_KEY.",
            {
                credential: "speech",
                label: "Seed Speech API key",
                fields: [{ name: "value", placeholder: "Seed Speech API key" }],
            },
        ),
        setting(
            "MediaKit",
            "AI MediaKit API key",
            "Separate from the ModelArk key. Used by the Video / Image Enhance nodes. Saved as BYTEPLUS_VOD_MEDIAKIT_API_KEY.",
            {
                credential: "mediakit",
                label: "AI MediaKit API key",
                fields: [{ name: "value", placeholder: "AI MediaKit API key" }],
            },
        ),
        setting(
            "OmniHuman",
            "OmniHuman Vision AI API key",
            "Separate Vision AI key for OmniHuman 2.0. Saved as BYTEPLUS_CV_API_KEY. Saving does not validate account access, start generation or change the ModelArk region.",
            {
                credential: "omnihuman",
                label: "OmniHuman Vision AI API key",
                fields: [{ name: "value", placeholder: "Vision AI API key" }],
                guideUrl: "https://docs.byteplus.com/en/docs/byteplus-vision/api-key-usage-instructions",
            },
        ),
        setting(
            "AssetLibrary",
            "Asset library IAM AK/SK",
            "Only for the private asset library nodes and asset_N references. Use an IAM sub-user whose policy allows the asset library only. Saved as BYTEPLUS_ACCESS_KEY and BYTEPLUS_SECRET_KEY.",
            {
                credential: "iam",
                label: "IAM access key and secret key",
                fields: [
                    { name: "access_key", placeholder: "IAM access key (AK)" },
                    { name: "secret_key", placeholder: "IAM secret key (SK)" },
                ],
            },
        ),
        ...[
            ["Seedance20Endpoint", "seedance_2_0", "Seedance 2.0"],
            ["Seedance25Endpoint", "seedance_2_5", "Seedance 2.5"],
            ["Seedream50ProEndpoint", "seedream_5_0_pro", "Seedream 5.0 Pro"],
        ].map(([id, endpoint, model]) => setting(
            id,
            `${model} default endpoint`,
            `Optional ModelArk ep- ID for ${model}, not a URL. Must match this model and your ModelArk key's region. Uses the existing ModelArk API key. Blank or Remove restores the built-in model. Saving does not check model or access and does not generate media.`,
            {
                credential: "endpoint",
                endpoint,
                label: `${model} endpoint`,
                fields: [{ name: "value", placeholder: `${model} endpoint ID (ep-...)`, type: "text" }],
            },
        )),
    ],
});
