# Taking the docs screenshots

Node pages show one canvas screenshot per node (`src/assets/nodes/<slug>.png`), template pages show the
workflow (`src/assets/templates/<slug>-workflow.webp`) and a result image from a live run. Retake them when
a node or template changes.

1. Start a ComfyUI that has this pack installed and **no keys saved** (screenshots need no API calls).
2. `python3 scripts/capture/capture_server.py --origin http://127.0.0.1:8188` (port 8300).
   Use the exact origin of your ComfyUI page, including its scheme, hostname and port.
   For example, a page at `http://localhost:8188` needs `--origin http://localhost:8188`.
   The helper binds only to `127.0.0.1`; `--port` changes its port when needed.
3. Open ComfyUI in a browser, then in the page console load the helpers and call them:

   ```js
   const s = document.createElement('script'); s.src = 'http://127.0.0.1:8300/capture.js'; document.head.append(s);
   await DOCS.shotNode('BytePlusSeedream', 'nodes/seedream.png', { prompt: 'A glossy 3D badge of a paper crane' });
   await DOCS.shotWorkflow('seedream');
   ```

4. Convert the workflow PNGs: files land in `src/assets/templates/_wf/<slug>.png`; save them as
   `src/assets/templates/<slug>-workflow.webp` (max 2400 px wide, quality 86), then delete `_wf/`.
5. To update result panels and sample media, run `python3 scripts/import_evidence.py /path/to/YYYY-MM-DD`
   with Pillow and ffmpeg available. Use a dated report folder for accurate provenance. The importer uses
   primary and extra case IDs from `src/data/evidence.json`. It preserves unrelated entries and processes
   known redaction regions before replacing files. Map new cases in the catalog first.
6. Run `python3 scripts/redact_results.py` for standalone redaction of replacement panels. The tool skips
   exact matches in `scripts/redacted.json`. Commit that manifest with reviewed panels. The masks depend
   on layout, so inspect every changed result for IDs, keys and signed URLs before committing.

Run this helper on a trusted local workstation. The configured ComfyUI page obtains an in-memory capture token.
Workflow reads and screenshot writes require both that origin and the token; it is never
included in a URL, log or saved workflow. Restarting the server invalidates the token.
Reload the helper script after a restart, or retry the capture after its first authorization failure.
There are no provider API keys involved. Screenshots are limited to 32 MiB per request.
Use a relative path ending in `.png` with only letters, digits, underscores and hyphens in
each name, such as `nodes/seedream.png`. The helper rejects symbolic links.
When using a custom helper port, change the script URL above to match.

Stop the helper when finished. Browser mixed-content and local-network restrictions still
apply; do not disable those protections to make a capture work.
