/**
 * flow_dom_injector.js — Fresh-per-upload Google Flow first-frame file injector
 *
 * WHY THIS PATTERN IS REQUIRED IN GOOGLE FLOW:
 * Google Flow (https://labs.google/fx/tools/flow) dynamically instantiates a brand-new,
 * detached or portal-scoped `<input type="file">` element each time the user clicks the
 * "Add frame / Upload image" trigger button, and immediately discards prior `<input>` nodes
 * after selection.
 *
 * Consequently:
 *   1. Caching or querying `document.querySelector('input[type="file"]')` across uploads
 *      binds to a stale, unmounted DOM handle that Flow's React/Lit state machine ignores.
 *   2. Calling native `.click()` without interception opens an OS file dialog that blocks
 *      headless / DevTools MCP automation.
 *
 * SOLUTION:
 *   1. Pre-fetch the image bytes from `flow_upload_bridge.py` (`http://127.0.0.1:18765/<file>`)
 *      and construct a typed `File` + `DataTransfer` payload BEFORE touching the DOM.
 *   2. Temporarily wrap `HTMLInputElement.prototype.click` for a single file-input invocation,
 *      suppressing the OS file picker dialog while capturing `this` (the freshly created
 *      `<input type="file">` instance).
 *   3. Trigger Flow's "Upload / First Frame" UI button so Flow wires its internal event
 *      listeners onto the fresh input and calls `.click()`.
 *   4. Inject `dataTransfer.files` via the native `HTMLInputElement.prototype` `files`
 *      descriptor, dispatch bubbling `input` + `change` events, and ALWAYS restore
 *      `HTMLInputElement.prototype.click` inside a `finally` + timeout safety guard.
 */

(function installFlowDomInjector(globalScope) {
  "use strict";

  const DEFAULT_BRIDGE_ORIGIN = "http://127.0.0.1:18765";

  function inferMimeType(filename, responseContentType) {
    if (responseContentType && responseContentType.startsWith("image/")) {
      return responseContentType.split(";")[0].trim();
    }
    const lower = filename.toLowerCase();
    if (lower.endsWith(".png")) return "image/png";
    if (lower.endsWith(".webp")) return "image/webp";
    if (lower.endsWith(".avif")) return "image/avif";
    return "image/jpeg";
  }

  function findDefaultUploadButton() {
    const candidates = Array.from(
      document.querySelectorAll("button, [role='button']")
    );
    const labelPatterns = [
      /upload/i,
      /add\s*frame/i,
      /first\s*frame/i,
      /add\s*image/i,
      /上傳|上传|新增影格|添加帧/,
    ];
    for (const pattern of labelPatterns) {
      const match = candidates.find((el) => {
        const text = [
          el.innerText || "",
          el.getAttribute("aria-label") || "",
          el.getAttribute("title") || "",
        ].join(" ");
        return pattern.test(text) && !el.disabled;
      });
      if (match) return match;
    }
    return null;
  }

  /**
   * Fetch an image from flow_upload_bridge.py and inject it into Google Flow's
   * freshly created <input type="file"> on button trigger.
   *
   * @param {string} filename - Image filename inside inputs/ (e.g., "shrine_rain_01.png")
   * @param {object} [options]
   * @param {string} [options.bridgeOrigin="http://127.0.0.1:18765"]
   * @param {string} [options.triggerSelector] - CSS selector for the Flow Upload/Frame button
   * @param {() => void} [options.triggerFn] - Custom callback that clicks the upload button
   * @param {number} [options.timeoutMs=4000] - Safety timeout before auto-restoring prototype
   * @returns {Promise<{ok: boolean, filename: string, bytes: number, mimeType: string, accept: string}>}
   */
  async function injectFlowFirstFrame(filename, options = {}) {
    if (!filename || typeof filename !== "string") {
      throw new Error("injectFlowFirstFrame requires a non-empty filename string.");
    }

    const bridgeOrigin = (options.bridgeOrigin || DEFAULT_BRIDGE_ORIGIN).replace(/\/+$/, "");
    const timeoutMs = Number(options.timeoutMs) > 0 ? Number(options.timeoutMs) : 4000;
    const url = `${bridgeOrigin}/${encodeURIComponent(filename)}`;

    // Step 1: Fetch raw bytes from local read-only bridge before patching DOM prototype.
    const resp = await fetch(url, {
      method: "GET",
      mode: "cors",
      credentials: "omit",
      cache: "no-store",
    });
    if (!resp.ok) {
      throw new Error(`Bridge fetch failed (${resp.status} ${resp.statusText}) for ${url}`);
    }

    const blob = await resp.blob();
    const mimeType = inferMimeType(filename, resp.headers.get("Content-Type"));
    const file = new File([blob], filename, {
      type: mimeType,
      lastModified: Date.now(),
    });

    const dataTransfer = new DataTransfer();
    dataTransfer.items.add(file);

    // Step 2: Arm single-shot fresh HTMLInputElement.prototype.click interceptor.
    const originalClick = HTMLInputElement.prototype.click;
    let restored = false;
    let timerId = null;

    const restorePrototype = () => {
      if (!restored) {
        HTMLInputElement.prototype.click = originalClick;
        restored = true;
      }
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
    };

    try {
      const capturedInputPromise = new Promise((resolve, reject) => {
        timerId = setTimeout(() => {
          restorePrototype();
          reject(
            new Error(
              `Timed out after ${timeoutMs}ms waiting for Google Flow to invoke <input type="file">.click().`
            )
          );
        }, timeoutMs);

        HTMLInputElement.prototype.click = function interceptedInputClick(...args) {
          if (this instanceof HTMLInputElement && this.type === "file") {
            // Immediately restore native .click so we NEVER reuse or leak the hook.
            restorePrototype();
            resolve(this);
            return undefined;
          }
          return originalClick.apply(this, args);
        };
      });

      // Step 3: Trigger Flow's UI action that dynamically creates & clicks the fresh file input.
      if (typeof options.triggerFn === "function") {
        await options.triggerFn();
      } else if (options.triggerSelector) {
        const btn = document.querySelector(options.triggerSelector);
        if (!btn) {
          throw new Error(`Upload trigger selector not found: ${options.triggerSelector}`);
        }
        btn.click();
      } else {
        const autoBtn = findDefaultUploadButton();
        if (!autoBtn) {
          throw new Error(
            "Could not auto-locate Flow upload button; pass { triggerSelector } or { triggerFn }."
          );
        }
        autoBtn.click();
      }

      const freshFileInput = await capturedInputPromise;

      // Step 4: Assign DataTransfer.files via native setter and dispatch framework events.
      const nativeFilesSetter = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        "files"
      )?.set;

      if (nativeFilesSetter) {
        nativeFilesSetter.call(freshFileInput, dataTransfer.files);
      } else {
        freshFileInput.files = dataTransfer.files;
      }

      freshFileInput.dispatchEvent(
        new Event("input", { bubbles: true, composed: true })
      );
      freshFileInput.dispatchEvent(
        new Event("change", { bubbles: true, composed: true })
      );

      return {
        ok: true,
        filename,
        bytes: file.size,
        mimeType,
        accept: freshFileInput.accept || "",
      };
    } finally {
      restorePrototype();
    }
  }

  globalScope.injectFlowFirstFrame = injectFlowFirstFrame;
})(typeof window !== "undefined" ? window : globalThis);
