(function () {
  "use strict";

  const metaKey = "infinite-canvas-shared-sync-v1";
  const writeHeader = { "X-Canvas-Client": "1" };
  const pendingAssets = new Map();
  const recoverAssets = new Set();
  const uploadedAssets = new Set();
  const assetReads = new Map();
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
        revision, dirty, assets: [...new Set([...pendingAssets.keys(), ...recoverAssets])]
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
    const response = await fetch("/_shared/workspace", { headers, cache: "no-store", signal: AbortSignal.timeout(12000) });
    if (response.status === 304) return null;
    if (!response.ok) throw new Error("无法读取共享项目");
    return response.json();
  }

  async function commit(base, workspace) {
    const response = await fetch("/_shared/workspace", {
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
      }
    } catch (_) {}
    status("正在连接共享项目");
    void sync();
    setInterval(() => { if (!document.hidden) void sync(); }, 2800);
    window.addEventListener("online", sync);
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

  async function putAsset(id, blob, meta, required = false) {
    if (!validAssetId.test(id) || !blob.size) {
      if (required) throw new Error("素材标识或内容无效");
      return;
    }
    if (uploadedAssets.has(id)) return;
    if (!pendingAssets.has(id)) {
      pendingAssets.set(id, { blob, meta: { ...meta } });
      remember();
    }
    try { await uploadAsset(id); }
    catch (error) {
      if (required) throw error;
      // 保存项目时会重新上传待同步的素材。
    }
  }

  function uploadAsset(id) {
    const asset = pendingAssets.get(id);
    if (!asset) return Promise.resolve();
    if (asset.request) return asset.request;
    asset.request = (async () => {
      try {
        const { blob, meta } = asset;
        const kind = meta.kind || blob.type.split("/", 1)[0];
        const mime = [meta.mime, blob.type].find(value => typeof value === "string" && value.startsWith(kind + "/")) ||
          ({ image: "image/png", video: "video/mp4", audio: "audio/mpeg" })[kind];
        const response = await fetch("/_shared/assets/" + encodeURIComponent(id), {
          method: "PUT",
          headers: { ...writeHeader, "Content-Type": mime, "X-Canvas-Kind": kind, "X-Canvas-Name": encodeURIComponent((meta.name || "素材").slice(0, 512)) },
          body: blob,
          signal: AbortSignal.timeout(45000)
        });
        if (!response.ok) throw new Error(response.status === 413 ? "单个素材超过 512 MB" : "素材还未同步到电脑");
        uploadedAssets.add(id);
        pendingAssets.delete(id);
        remember();
      } finally { asset.request = null; }
    })();
    return asset.request;
  }

  async function flushAssets() {
    for (const id of recoverAssets) {
      const record = await callbacks.localAsset(id);
      if (record?.blob?.size && !pendingAssets.has(id) && !uploadedAssets.has(id)) {
        pendingAssets.set(id, { blob: record.blob, meta: record.meta || {} });
      }
      recoverAssets.delete(id);
    }
    for (const id of pendingAssets.keys()) await uploadAsset(id);
  }

  function getAsset(id) {
    if (!validAssetId.test(id)) return Promise.resolve(null);
    if (assetReads.has(id)) return assetReads.get(id);
    const request = (async () => {
      try {
        const response = await fetch("/_shared/assets/" + encodeURIComponent(id));
        if (!response.ok) return null;
        const blob = await response.blob();
        uploadedAssets.add(id);
        return { blob, meta: {
          mime: blob.type,
          kind: response.headers.get("X-Canvas-Kind") || blob.type.split("/", 1)[0],
          name: decodeURIComponent(response.headers.get("X-Canvas-Name") || "素材")
        } };
      } catch (_) { return null; }
      finally { assetReads.delete(id); }
    })();
    assetReads.set(id, request);
    return request;
  }

  async function requestLease(job, release = false) {
    try {
      const response = await fetch("/_shared/jobs/" + encodeURIComponent(job), {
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
    clientId, start, queue, contentChanged, resolveConflict, refresh, syncState, forcePull, putAsset, getAsset, claimJob, releaseJob,
    async config() {
      const response = await fetch("/_shared/status", { signal: AbortSignal.timeout(8000) });
      if (!response.ok) throw new Error("共享入口未就绪");
      return response.json();
    }
  };
  document.documentElement.classList.add("shared-canvas");
})();
