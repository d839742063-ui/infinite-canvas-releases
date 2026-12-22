(function () {
  "use strict";

  // Older tablet browsers may lack the newer AbortSignal helpers. A missing
  // timeout used to reject the first workspace request before fetch ran.
  if (typeof AbortSignal !== "undefined" && typeof AbortController !== "undefined") {
    if (!AbortSignal.timeout) AbortSignal.timeout = function (milliseconds) {
      const controller = new AbortController();
      setTimeout(() => controller.abort(new DOMException("请求超时", "TimeoutError")), milliseconds);
      return controller.signal;
    };
    if (!AbortSignal.any) AbortSignal.any = function (signals) {
      const controller = new AbortController(), listeners = [];
      const cleanup = () => listeners.forEach(([signal, listener]) => signal.removeEventListener("abort", listener));
      for (const signal of signals) {
        if (signal.aborted) { controller.abort(signal.reason); cleanup(); break; }
        const listener = () => { controller.abort(signal.reason); cleanup(); };
        listeners.push([signal, listener]);
        signal.addEventListener("abort", listener, { once: true });
      }
      return controller.signal;
    };
    if (!AbortSignal.prototype.throwIfAborted) AbortSignal.prototype.throwIfAborted = function () {
      if (this.aborted) throw this.reason || new DOMException("请求已取消", "AbortError");
    };
  }

  const scope = location.pathname.match(/^\/d\/[a-f0-9]{24}(?=\/)/)?.[0] || "";
  const metaKey = "infinite-canvas-shared-sync-v1" + scope;
  if (scope) {
    window.addEventListener("pageshow", e => { if (e.persisted) location.reload(); });
  }
  const writeHeader = { "X-Canvas-Client": "1" };
  const pendingAssets = new Map();
  const recoverAssets = new Set();
  const uploadedAssets = new Set();
  const pausedAssets = new Set();
  const blobAssets = new WeakMap();
  const chunkSize = 1024 * 1024;
  const uploadWaiters = new Set();
  let uploadSlots = 2;
  const assetReads = new Map();
  const readQueue = [];
  let activeReads = 0, activeOriginals = 0;
  const leases = new Map();
  const clientId = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
  let callbacks, revision = null, baseline = null, dirty = false, conflict = false, running = false;
  let saveTimer = 0, firstPoll = true;
  const validAssetId = /^[A-Za-z0-9_-]{1,160}$/;

  function wireData(data) {
    if (!data) return null;
    const comfy = data.settings?.comfy;
    return {
      version: data.version || 2,
      nodes: data.nodes || [],
      edges: data.edges || [],
      generationHistory: data.generationHistory || [],
      settings: comfy ? { comfy: { timeoutMs: comfy.timeoutMs, image: comfy.image, video: comfy.video } } : undefined
    };
  }

  function contentChanged(a, b) {
    return JSON.stringify(wireData(a)) !== JSON.stringify(wireData(b));
  }

  function wireWorkspace(workspace) {
    return JSON.parse(JSON.stringify({
      folders: workspace.folders,
      projects: workspace.projects.map(project => ({ ...project, data: wireData(project.data) }))
    }));
  }

  function remember() {
    try {
      localStorage.setItem(metaKey, JSON.stringify({
        revision, dirty, assets: [...new Set([...pendingAssets.keys(), ...recoverAssets])], paused: [...pausedAssets]
      }));
    } catch (_) {}
  }

  function status(text, warning = false) {
    callbacks.status(text, warning, conflict);
  }

  function queue() {
    if (!callbacks || (firstPoll && revision === null)) return;
    const content = JSON.stringify(wireWorkspace(callbacks.read()));
    dirty = content !== baseline;
    remember();
    clearTimeout(saveTimer);
    if (dirty && !conflict) saveTimer = setTimeout(sync, 250);
  }

  async function remoteWorkspace(ifChanged = false) {
    const headers = ifChanged && revision !== null ? { "If-None-Match": '"' + revision + '"' } : undefined;
    const response = await fetch(scope + "/_shared/workspace", { headers, cache: "no-store", signal: AbortSignal.timeout(12000) });
    if (scope && [401,403].includes(response.status)) location.replace("/");
    if (response.status === 304) return null;
    if (!response.ok) throw new Error("无法读取共享项目");
    return response.json();
  }

  async function commit(base, workspace) {
    const response = await fetch(scope + "/_shared/workspace", {
      method: "PUT",
      headers: { ...writeHeader, "Content-Type": "application/json" },
      body: JSON.stringify({ revision: base, workspace }),
      signal: AbortSignal.timeout(20000)
    });
    if (response.status === 409) return null;
    if (!response.ok) throw new Error("电脑暂时无法保存项目");
    return (await response.json()).revision;
  }

  function receive(remote, reopenId) {
    revision = remote.revision;
    baseline = remote.workspace ? JSON.stringify(remote.workspace) : null;
    conflict = false;
    dirty = !remote.workspace;
    firstPoll = false;
    if (remote.workspace) callbacks.receive(remote.workspace, reopenId);
    remember();
  }

  async function sync() {
    if (running || conflict || !callbacks) return;
    running = true;
    let initializing = false;
    try {
      if (firstPoll) {
        const remote = await remoteWorkspace();
        initializing = !dirty && !remote.workspace;
        firstPoll = false;
        if (dirty && revision !== null && remote.revision !== revision) {
          conflict = true;
          status("另一台设备更新了项目，点击处理", true);
          return;
        }
        if (!dirty || revision === null) receive(remote);
      }
      if (dirty) {
        status("正在同步到电脑");
        await flushAssets();
        const workspace = wireWorkspace(callbacks.read());
        const next = await commit(revision, workspace);
        if (next === null) {
          if (initializing) {
            receive(await remoteWorkspace());
            status("已同步到电脑");
            return;
          }
          conflict = true;
          status("另一台设备更新了项目，点击处理", true);
          return;
        }
        revision = next;
        baseline = JSON.stringify(workspace);
        queue();
      } else if (callbacks.canReceive()) {
        const remote = await remoteWorkspace(true);
        if (remote && !dirty && callbacks.canReceive()) receive(remote);
      }
      if (!dirty) status("已同步到电脑");
      callbacks.resume();
    } catch (error) {
      status(error.message || "同步暂时中断，连接后会重试", true);
    } finally {
      running = false;
      callbacks.ready(!firstPoll || revision !== null);
    }
  }

  function start(options) {
    callbacks = options;
    try {
      const saved = JSON.parse(localStorage.getItem(metaKey));
      if (Number.isInteger(saved?.revision)) {
        revision = saved.revision;
        dirty = !!saved.dirty;
        for (const id of saved.assets || []) if (validAssetId.test(id)) recoverAssets.add(id);
        for (const id of saved.paused || []) if (recoverAssets.has(id)) pausedAssets.add(id);
      }
    } catch (_) {}
    status("正在连接共享项目");
    void sync();
    setInterval(() => { if (!document.hidden) void sync(); }, 2800);
    window.addEventListener("online", () => {
      for (const [id, asset] of pendingAssets) {
        if (asset.retryAt && Number.isFinite(asset.retryAt)) void retryAsset(id);
      }
      void sync();
    });
    document.addEventListener("visibilitychange", () => { if (!document.hidden) void sync(); });
  }

  async function resolveConflict(keepCopy) {
    if (!conflict || running) return;
    running = true;
    try {
      const remote = await remoteWorkspace();
      if (keepCopy) {
        await flushAssets();
        const local = wireWorkspace(callbacks.read());
        const previous = JSON.parse(baseline || '{"projects":[]}');
        const old = new Map(previous.projects.map(project => [project.id, JSON.stringify(project)]));
        const workspace = remote.workspace || { folders: [], projects: [] };
        const folderIds = new Set(workspace.folders.map(folder => folder.id));
        for (const folder of local.folders) {
          if (!folderIds.has(folder.id)) workspace.folders.push(folder);
        }
        let reopenId = callbacks.active();
        const copies = local.projects.filter(project => JSON.stringify(project) !== old.get(project.id)).map(project => {
          const id = "p_copy_" + crypto.randomUUID();
          if (project.id === reopenId) reopenId = id;
          return { ...project, id, name: project.name + "（同步副本）", updatedAt: Date.now() };
        });
        workspace.projects.unshift(...copies);
        const next = await commit(remote.revision, workspace);
        if (next === null) throw new Error("项目刚刚又有更新，请重试");
        receive({ revision: next, workspace }, reopenId);
      } else receive(remote);
      status("已同步到电脑");
    } catch (error) {
      status(error.message || "暂时无法处理同步冲突", true);
    } finally {
      running = false;
    }
  }

  function trackAsset(id, blob, meta) {
    if (validAssetId.test(id) && blob?.size) blobAssets.set(blob, { id, meta });
  }

  function assetIdFor(blob) {
    const id = blobAssets.get(blob)?.id;
    return uploadedAssets.has(id) ? id : "";
  }

  async function ensureAsset(id, blob, meta) {
    await putAsset(id, blob, meta, true);
    return id;
  }

  async function ensureAssetFor(blob) {
    const item = blobAssets.get(blob);
    return item ? ensureAsset(item.id, blob, item.meta) : "";
  }

  async function putAsset(id, blob, meta, required = false) {
    if (!validAssetId.test(id) || !blob.size) {
      if (required) throw new Error("素材标识或内容无效");
      return;
    }
    trackAsset(id, blob, meta);
    if (uploadedAssets.has(id)) return;
    if (!pendingAssets.has(id)) {
      pendingAssets.set(id, { blob, meta: { ...meta } });
      if (pausedAssets.has(id)) report(id, "cancelled", "已取消，可继续上传");
      remember();
    }
    try { await uploadAsset(id); }
    catch (error) {
      if (required) throw error;
      // 保存项目时会重新上传待同步的素材。
    }
  }

  function report(id, state, message, loaded) {
    const asset = pendingAssets.get(id);
    if (!asset) return;
    const detail = {
      id: "shared:" + id, name: asset.meta.name || "共享素材",
      loaded: loaded ?? asset.offset ?? 0, total: asset.blob.size, state, message,
      cancel() {
        const item = pendingAssets.get(id);
        if (!item) return;
        pausedAssets.add(id);
        remember();
        item.controller?.abort();
        if (!item.request) report(id, "cancelled", "已取消，可继续上传");
      },
      retry: () => retryAsset(id)
    };
    window.dispatchEvent(new CustomEvent("canvas-transfer", { detail }));
  }

  async function retryAsset(id) {
    const asset = pendingAssets.get(id);
    if (!asset) return;
    if (asset.controller?.signal.aborted) await asset.request?.catch(() => {});
    pausedAssets.delete(id);
    asset.retryAt = 0;
    remember();
    try { await uploadAsset(id); } catch (_) { return; }
    void sync();
  }

  function waitForSlot(signal) {
    signal.throwIfAborted();
    if (uploadSlots) { uploadSlots--; return; }
    return new Promise((resolve, reject) => {
      const start = () => { signal.removeEventListener("abort", cancel); resolve(); };
      const cancel = () => { uploadWaiters.delete(start); reject(signal.reason); };
      uploadWaiters.add(start);
      signal.addEventListener("abort", cancel, { once: true });
    });
  }

  function releaseSlot() {
    const next = uploadWaiters.values().next().value;
    if (!next) { uploadSlots++; return; }
    uploadWaiters.delete(next);
    next();
  }

  const hex = bytes => Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
  async function assetManifest(blob, signal) {
    const parts = new Uint8Array(Math.ceil(blob.size / chunkSize) * 32);
    for (let start = 0; start < blob.size; start += chunkSize) {
      signal.throwIfAborted();
      const bytes = await blob.slice(start, start + chunkSize).arrayBuffer();
      parts.set(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)), start / chunkSize * 32);
    }
    return { parts, digest: hex(new Uint8Array(await crypto.subtle.digest("SHA-256", parts))) };
  }

  // A progressing upload can take as long as necessary. Only a stalled
  // connection (including waiting for the host acknowledgement) times out.
  function sendPart(path, headers, body, signal, progress) {
    signal.throwIfAborted();
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("PUT", path);
      for (const [key, value] of Object.entries(headers)) xhr.setRequestHeader(key, value);
      let timer;
      const abort = () => xhr.abort();
      const reset = () => { clearTimeout(timer); timer = setTimeout(abort, 45000); };
      xhr.upload.onprogress = event => { reset(); if (progress) progress(event.loaded); };
      xhr.onload = () => {
        if (xhr.status >= 200 && xhr.status < 300) { resolve(xhr.responseText); return; }
        const hint = {
          401: "共享登录已失效，请重新登录", 403: "没有共享上传权限", 413: "单个素材超过 512 MB",
          415: "不支持此素材类型", 422: "素材校验失败，请重试"
        }[xhr.status];
        reject(Object.assign(new Error(hint || "共享素材上传失败（HTTP " + xhr.status + "）"), {
          permanent: xhr.status < 500 && ![0, 408, 422, 429].includes(xhr.status)
        }));
      };
      xhr.onerror = xhr.onabort = () => reject(signal.aborted ? signal.reason : new Error("上传连接中断"));
      xhr.onloadend = () => { clearTimeout(timer); signal.removeEventListener("abort", abort); };
      signal.addEventListener("abort", abort, { once: true });
      reset();
      xhr.send(body);
    });
  }

  async function transfer(id, asset, signal) {
    const { blob, meta } = asset;
    const kind = meta.kind || blob.type.split("/", 1)[0];
    const mime = [meta.mime, blob.type].find(value => value?.startsWith(kind + "/")) ||
      ({ image: "image/png", video: "video/mp4", audio: "audio/mpeg" })[kind];
    const headers = { ...writeHeader, "Content-Type": mime, "X-Canvas-Kind": kind,
      "X-Canvas-Name": encodeURIComponent((meta.name || "素材").slice(0, 512)) };
    if (!crypto.subtle) {
      await sendPart(scope + "/_shared/assets/" + id, headers, blob, signal, n => report(id, "running", "上传到共享电脑", n));
      return;
    }
    report(id, "running", "正在校验素材");
    asset.manifest ||= await assetManifest(blob, signal);
    const { parts, digest } = asset.manifest;
    const path = scope + "/_shared/uploads/" + id;
    let failures = 0, probe = true, bestOffset = 0;
    while (true) {
      signal.throwIfAborted();
      const offset = asset.offset || 0;
      const part = offset / chunkSize * 32;
      headers["X-Canvas-Upload"] = digest + ":" + blob.size + ":" +
        (probe ? "probe" : offset + ":" + hex(parts.subarray(part, part + 32)));
      const payload = probe ? new Uint8Array(1) : blob.slice(offset, offset + chunkSize);
      try {
        const reply = await sendPart(path, headers, payload, signal,
          probe ? null : n => report(id, "running", "上传到共享电脑", offset + n));
        const next = JSON.parse(reply).offset;
        if (next === blob.size) return;
        if (!Number.isInteger(next) || next < 0 || next >= blob.size || next % chunkSize || (!probe && next === offset)) {
          throw new Error("共享电脑未确认分片");
        }
        if (next > bestOffset) { bestOffset = next; failures = 0; }
        asset.offset = next;
        report(id, "running", next ? "继续上传到共享电脑" : "上传到共享电脑");
        probe = false;
      } catch (error) {
        signal.throwIfAborted();
        if (error.permanent || ++failures > 3) throw error;
        probe = true; // The previous data may have arrived despite a lost response.
        report(id, "retrying", "连接中断，正在续传（" + failures + "/3）");
        signal.throwIfAborted();
        await new Promise((resolve, reject) => {
          const timer = setTimeout(() => { signal.removeEventListener("abort", stop); resolve(); }, 1000 * 2 ** (failures - 1));
          const stop = () => { clearTimeout(timer); reject(signal.reason); };
          signal.addEventListener("abort", stop, { once: true });
        });
      }
    }
  }

  async function uploadAsset(id) {
    const asset = pendingAssets.get(id);
    if (!asset) return;
    if (asset.request) return asset.request;
    if (pausedAssets.has(id)) throw new DOMException("已取消素材上传，可点重试继续同步", "AbortError");
    if (asset.retryAt > Date.now()) throw asset.error;
    const controller = new AbortController();
    asset.controller = controller;
    asset.request = Promise.resolve().then(async () => {
      report(id, "running", "等待上传");
      await waitForSlot(controller.signal);
      try { await transfer(id, asset, controller.signal); }
      finally { releaseSlot(); }
      controller.signal.throwIfAborted();
      uploadedAssets.add(id);
      pausedAssets.delete(id);
      report(id, "done", "已同步到电脑", asset.blob.size);
      pendingAssets.delete(id);
      remember();
    }).catch(error => {
      if (controller.signal.aborted) {
        report(id, "cancelled", "已取消，可继续上传");
        throw new DOMException("已取消素材上传，可点重试继续同步", "AbortError");
      }
      asset.error = error;
      asset.retryAt = error.permanent ? Infinity : Date.now() + 15000;
      report(id, "error", error.message || "上传失败，可点重试");
      throw error;
    }).finally(() => { asset.controller = null; asset.request = null; });
    return asset.request;
  }

  async function flushAssets() {
    for (const id of recoverAssets) {
      const record = await callbacks.localAsset(id);
      if (record?.blob?.size && !pendingAssets.has(id) && !uploadedAssets.has(id)) {
        pendingAssets.set(id, { blob: record.blob, meta: record.meta || {} });
        if (pausedAssets.has(id)) report(id, "cancelled", "已取消，可继续上传");
      }
      recoverAssets.delete(id);
    }
    // Start other files even if one is paused. Never publish references
    // to unfinished uploads. Removing a paused node unblocks the save.
    while (pendingAssets.size) {
      const data = JSON.stringify(wireWorkspace(callbacks.read()));
      const ids = [...pendingAssets.keys()].filter(id => data.includes('"' + id + '"'));
      if (!ids.length) break;
      await Promise.all(ids.map(uploadAsset));
    }
  }

  // Leave room for workspace sync and for visible thumbnails even when
  // several large videos or full-resolution downloads are outstanding.
  function pumpReads() {
    while (activeReads < 3) {
      const i = readQueue.findIndex(item => item.preview || activeOriginals < 2);
      if (i === -1) return;
      const item = readQueue.splice(i, 1)[0];
      activeReads++;
      if (!item.preview) activeOriginals++;
      item.start();
    }
  }

  function fetchAsset(id, preview) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      let timer;
      const reset = () => {
        clearTimeout(timer);
        timer = setTimeout(() => xhr.abort(), preview ? 18000 : 35000);
      };
      const fail = () => {
        clearTimeout(timer);
        const code = xhr.status;
        const message = code === 401 || code === 403 ? "请重新登录共享画布" :
          code === 404 ? "电脑上未找到素材" : "素材加载中断";
        reject(Object.assign(new Error(message), {
          permanent: code >= 400 && code < 500 && ![408, 425, 429].includes(code)
        }));
      };
      xhr.open("GET", scope + "/_shared/assets/" + encodeURIComponent(id) + (preview ? "?preview=640" : ""));
      xhr.responseType = "blob";
      xhr.onprogress = reset;
      xhr.onerror = xhr.onabort = xhr.ontimeout = fail;
      xhr.onload = () => {
        clearTimeout(timer);
        const blob = xhr.response;
        const length = Number(xhr.getResponseHeader("Content-Length"));
        const reduced = xhr.getResponseHeader("X-Canvas-Preview") === "640";
        if (xhr.status !== 200 || !blob?.size || !/^(image|video|audio)\//.test(blob.type) ||
            (length && !xhr.getResponseHeader("Content-Encoding") && length !== blob.size) ||
            (reduced && !preview)) return fail();
        let name = xhr.getResponseHeader("X-Canvas-Name") || "素材";
        try { name = decodeURIComponent(name); } catch (_) {}
        const meta = { name, mime: blob.type, kind: xhr.getResponseHeader("X-Canvas-Kind") || blob.type.split("/", 1)[0] };
        // Older hosts and unsupported formats return a real original. Only
        // those originals can be reused by generation and upload code.
        if (!reduced) {
          uploadedAssets.add(id);
          trackAsset(id, blob, meta);
        }
        resolve({ blob, meta, preview: reduced });
      };
      xhr.send();
      reset();
    });
  }

  function readAsset(id, preview, needed) {
    if (!validAssetId.test(id)) return Promise.resolve(null);
    const key = (preview ? "preview:" : "original:") + id;
    let work = assetReads.get(key);
    if (work) {
      work.consumers.add(needed);
      return work.request;
    }
    work = { consumers: new Set([needed]) };
    assetReads.set(key, work);
    work.request = (async () => {
      for (let attempt = 0; ; attempt++) {
        if (attempt) await new Promise(resolve => setTimeout(resolve, 600 * attempt * attempt));
        await new Promise(start => { readQueue.push({ start, preview }); pumpReads(); });
        try {
          if (![...work.consumers].some(test => !test || test())) return null;
          return await fetchAsset(id, preview);
        } catch (error) {
          if (error.permanent || attempt >= 2 || !navigator.onLine) throw error;
        } finally {
          activeReads--;
          if (!preview) activeOriginals--;
          pumpReads();
        }
      }
    })().finally(() => assetReads.delete(key));
    return work.request;
  }

  function getAsset(id) {
    return readAsset(id, false).catch(() => null);
  }

  function getPreview(id, needed) {
    return readAsset(id, true, needed);
  }

  // Android download managers need a navigable URL and an actual tap.
  // Never feed a preview Blob to a download, a new tab, or the share sheet.
  async function saveOriginal(asset) {
    const { id, kind } = asset;
    if (document.getElementById("mobileSaveDialog")) return;
    const image = kind === "image";
    const label = image ? "原图" : "原视频";
    const dialog = document.createElement("dialog");
    dialog.id = "mobileSaveDialog";
    dialog.setAttribute("aria-labelledby", "mobileSaveTitle");
    dialog.innerHTML = `
      <div class="modal-head"><h3 id="mobileSaveTitle">保存${label}</h3>
        <button type="button" aria-label="关闭" class="inspector-close">×</button></div>
      <div class="mobile-save-body">
        <div class="mobile-save-name"></div>
        <a class="btn accent" target="_blank" rel="noopener" hidden>下载${label}</a>
        <button type="button" class="btn mobile-open-file">打开${label}</button>
        <div class="mobile-save-view"></div>
        <button type="button" class="btn mobile-share-file" hidden>系统分享</button>
        <p role="status">正在读取文件信息…</p>
      </div>`;
    const link = dialog.querySelector("a");
    const open = dialog.querySelector(".mobile-open-file");
    const view = dialog.querySelector(".mobile-save-view");
    const share = dialog.querySelector(".mobile-share-file");
    const status = dialog.querySelector("p");
    let url = "", file, clicked = false;
    const localUrl = blob => url || (url = URL.createObjectURL(blob));
    dialog.querySelector(".inspector-close").onclick = () => dialog.close();
    dialog.addEventListener("close", () => {
      view.querySelector("video")?.pause();
      dialog.remove();
      if (url) {
        if (clicked) setTimeout(() => URL.revokeObjectURL(url), 60000);
        else URL.revokeObjectURL(url);
      }
    }, { once: true });
    document.body.appendChild(dialog);
    open.disabled = true;
    dialog.showModal();
    const cached = await asset.local();
    if (!dialog.open) return;
    const meta = cached?.meta || (await asset.preview())?.meta || {};
    if (!dialog.open) return;
    const mime = (cached?.blob?.type || asset.mime || "").toLowerCase().split(";")[0];
    const ext = ({ "image/jpeg":"jpg", "image/webp":"webp", "image/gif":"gif", "image/avif":"avif",
      "image/heic":"heic", "video/quicktime":"mov", "video/webm":"webm", "video/x-matroska":"mkv" })[mime] ||
      (image ? "png" : "mp4");
    let name = String(meta.name || asset.name || label).replace(/[\\/:*?"<>|\x00-\x1f]/g, "_").trim().replace(/[. ]+$/, "") || label;
    if (!/\.(?:png|jpe?g|gif|bmp|webp|heic|avif|tiff?|svg|mp4|webm|mov|m4v|mkv|avi)$/i.test(name)) name += "." + ext;
    dialog.querySelector(".mobile-save-name").textContent = name;
    link.download = name;
    if (validAssetId.test(id) && !pendingAssets.has(id) && !recoverAssets.has(id) && navigator.onLine !== false) {
      link.href = scope + "/_shared/assets/" + encodeURIComponent(id) + "?download=1";
    } else if (cached?.blob?.size) {
      link.href = localUrl(cached.blob);
    }
    link.hidden = !link.hasAttribute("href");
    open.disabled = false;
    const hint = image ? "如果没有弹出下载，请打开原图，长按图片保存。" : "如果没有弹出下载，请打开原视频，再使用播放器菜单或系统分享。";
    status.textContent = hint;
    link.addEventListener("click", () => {
      clicked = true;
      status.textContent = "可在浏览器的「下载内容」里查看进度。" + hint;
    });
    function prepareShare(blob) {
      if (!navigator.share || !navigator.canShare || !window.File) return;
      try {
        file = new File([blob], name, { type: blob.type || mime });
        share.hidden = !navigator.canShare({ files: [file] });
      } catch (_) { share.hidden = true; }
    }
    if (cached?.blob?.size) prepareShare(cached.blob);
    share.onclick = async () => {
      try { await navigator.share({ files: [file] }); }
      catch (error) {
        if (error.name !== "AbortError") status.textContent = "系统无法分享此文件，请使用下载或打开原文件。";
      }
    };
    open.onclick = async () => {
      open.disabled = true;
      status.textContent = "正在加载" + label + "…";
      try {
        const record = cached?.blob?.size ? cached : await asset.original();
        if (!dialog.open) return;
        if (!record?.blob?.size || record.preview) throw new Error();
        const media = document.createElement(image ? "img" : "video");
        if (image) media.alt = name;
        else { media.controls = true; media.playsInline = true; media.preload = "metadata"; }
        media.onerror = () => { status.textContent = "浏览器无法预览此格式，请下载原文件。"; };
        media.src = localUrl(record.blob);
        view.replaceChildren(media);
        open.hidden = true;
        prepareShare(record.blob);
        status.textContent = image ? "长按上方原图，选择保存图片。" : "可使用播放器菜单保存视频。";
        if (!share.hidden) status.textContent += "也可以使用系统分享。";
      } catch (_) {
        open.disabled = false;
        status.textContent = "原文件读取失败，请检查网络与共享状态后再试。";
      }
    };
  }

  async function requestLease(job, release = false) {
    try {
      const response = await fetch(scope + "/_shared/jobs/" + encodeURIComponent(job), {
        method: "PUT",
        headers: { ...writeHeader, "Content-Type": "application/json" },
        body: JSON.stringify({ client: clientId, release }),
        signal: AbortSignal.timeout(8000)
      });
      return response.ok;
    } catch (_) { return false; }
  }

  async function claimJob(job, onLost) {
    if (leases.has(job)) return false;
    leases.set(job, 0);
    if (!(await requestLease(job))) {
      leases.delete(job);
      return false;
    }
    const renewal = setInterval(async () => {
      if (await requestLease(job) || leases.get(job) !== renewal) return;
      clearInterval(renewal);
      leases.delete(job);
      onLost();
    }, 12000);
    leases.set(job, renewal);
    return true;
  }

  function releaseJob(job) {
    if (!leases.has(job)) return;
    clearInterval(leases.get(job));
    leases.delete(job);
    void requestLease(job, true);
  }

  async function refresh() {
    if (!callbacks || running || conflict || firstPoll) return;
    if (dirty) {
      status("这个设备有未保存的改动，稍后会自动同步", true);
      return;
    }
    running = true;
    try {
      const remote = await remoteWorkspace(true);
      if (!remote) {
        status("已是最新版本");
      } else if (!dirty) {
        receive(remote);
        status("已从电脑拉取最新");
      }
      callbacks.resume();
    } catch (error) {
      status(error.message || "拉取失败，稍后会自动重试", true);
    } finally {
      running = false;
      callbacks.ready(!firstPoll || revision !== null);
    }
  }

  function syncState() {
    return { dirty, conflict, revision, firstPoll };
  }

  async function forcePull() {
    if (!callbacks || running) return;
    running = true;
    try {
      const remote = await remoteWorkspace();
      if (!remote.workspace) { status("电脑上没有可同步的项目", true); return; }
      dirty = false;
      conflict = false;
      receive(remote);
      status("已用电脑上的最新项目覆盖本机");
      callbacks.resume();
    } catch (error) {
      status(error.message || "拉取失败，稍后会自动重试", true);
    } finally {
      running = false;
      callbacks.ready(!firstPoll || revision !== null);
    }
  }

  window.canvasShared = {
    scope, clientId, start, queue, contentChanged, resolveConflict, refresh, syncState, forcePull, putAsset, getAsset, getPreview, saveOriginal, claimJob, releaseJob,
    trackAsset, assetIdFor, ensureAsset, ensureAssetFor, hasAsset: id => uploadedAssets.has(id),
    async config() {
      const response = await fetch(scope + "/_shared/status", { signal: AbortSignal.timeout(8000) });
      if (!response.ok) throw new Error("共享入口未就绪");
      return response.json();
    }
  };
  document.documentElement.classList.add("shared-canvas");
})();
