// Exercise the actual preview action without loading ComfyUI or the 3D viewer.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const widget = new URL("../web/js/gallery_widget.js", import.meta.url);
const source = readFileSync(widget, "utf8").replace(/^import .*;$/gm, "")
    .replace("import.meta.url", JSON.stringify(widget.href));
let queued = 0;
const context = vm.createContext({
    app: { registerExtension() {}, queuePrompt() { queued++; } },
    document: { createElement() { return {}; }, head: { appendChild() {} } },
    window: { confirm() { return true; } },
    URL,
});
const [regenerate, state] = vm.runInContext(
    source + "\n[regenerateSingleAsset, GALLERY_STATE]", context);
const override = { name: "user_selection_override" };
const gallery = { comfyClass: "GalleryApprovalNode", widgets: [override] };
state.set(gallery, { container: { dataset: { batchSignature: "displayed" } } });
const permission = { name: "rodin_upload", value: "Off" };
const engine = { name: "engine", value: "tripo" };
const generator = { graph: { _nodes: [gallery] }, widgets: [permission, engine] };
const values = { engine: "rodin", format: "GLB", topology: "quad", faces: 15000 };
const modal = {
    remove() {},
    querySelector(selector) {
        return { value: values[selector.split('"')[1]], checked: selector.includes("texture") };
    },
};
const run = () => regenerate({ id: "jar", name: "Jar" }, generator, modal);
run();
assert.equal(queued, 0);
permission.value = "Upload with public trial";
gallery.inputs = [{ name: "user_selection_override", link: 1 }];
run();
assert.equal(queued, 0);
assert.equal(engine.value, "tripo");
gallery.inputs = [];
run();
assert.equal(queued, 1);
assert.equal(engine.value, "rodin");
const result = JSON.parse(override.value);
assert.equal(result.__batch__, "displayed");
assert.equal(result.__rodin_single__, "jar");
assert.equal(result.jar.approved, true);
console.log("Preview consent, linked override and single selection passed");
