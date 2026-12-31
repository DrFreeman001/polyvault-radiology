/** PolyVault Radiology REST API client */

function getApiToken() {
  return document.querySelector('meta[name="polyvault-token"]')?.content || "";
}

async function requestJSON(url, options = {}) {
  const token = getApiToken();
  const headers = {
    "Content-Type": "application/json",
    ...(token ? { "X-PolyVault-Token": token } : {}),
    ...(options.headers || {}),
  };
  const resp = await fetch(url, {
    ...options,
    headers,
  });
  const text = await resp.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { raw: text };
  }
  if (!resp.ok) {
    throw new Error(data.error || `Erreur HTTP ${resp.status}`);
  }
  return data;
}

export const api = {
  getDashboard: () => requestJSON("/api/dashboard"),
  getDrives: () => requestJSON("/api/drives"),
  getFormats: () => requestJSON("/api/formats"),
  setStorageTier: (payload) => requestJSON("/api/storage/tiers", { method: "POST", body: JSON.stringify(payload) }),
  browseDir: (path = "") => requestJSON(`/api/fs/browse?path=${encodeURIComponent(path)}`),
  startScan: (payload) => requestJSON("/api/scan/start", { method: "POST", body: JSON.stringify(payload) }),
  getScanStatus: () => requestJSON("/api/scan/status"),
  pauseScan: () => requestJSON("/api/scan/pause", { method: "POST", body: JSON.stringify({}) }),
  resumeScan: () => requestJSON("/api/scan/resume", { method: "POST", body: JSON.stringify({}) }),
  cancelScan: () => requestJSON("/api/scan/cancel", { method: "POST" }),
  prioritizeThumbnails: (modelIds) =>
    requestJSON("/api/thumbnails/prioritize", {
      method: "POST",
      body: JSON.stringify({ model_ids: modelIds }),
    }),

  getFolders: (drive = "", prefix = "") => {
    const qs = new URLSearchParams();
    if (drive) qs.set("drive", drive);
    if (prefix) qs.set("prefix", prefix);
    const q = qs.toString();
    return requestJSON(q ? `/api/folders?${q}` : "/api/folders");
  },

  getSmartViews: () => requestJSON("/api/smart-views"),
  createSmartView: (payload) =>
    requestJSON("/api/smart-views", { method: "POST", body: JSON.stringify(payload) }),
  deleteSmartView: (id) => requestJSON("/api/smart-views/" + id, { method: "DELETE" }),

  getWatcher: () => requestJSON("/api/watcher"),
  addWatchedFolder: (path) =>
    requestJSON("/api/watcher", { method: "POST", body: JSON.stringify({ path }) }),
  deleteWatchedFolder: (id) => requestJSON("/api/watcher/" + id, { method: "DELETE" }),
  reconcileLibrary: () =>
    requestJSON("/api/library/reconcile", { method: "POST", body: JSON.stringify({}) }),

  queryModels: (params = {}) => {
    const qs = new URLSearchParams();
    const allowedKeys = [
      "q",
      "theme",
      "project",
      "drive",
      "folder_prefix",
      "ext",
      "family",
      "tag",
      "collection_id",
      "min_max_dim_mm",
      "recent_days",
      "offline_only",
      "favorites_only",
      "duplicates_only",
      "watertight_only",
      "sort",
      "limit",
      "offset",
    ];
    for (const [k, v] of Object.entries(params)) {
      if (v === undefined || v === null || v === "" || v === false) continue;
      if (allowedKeys.includes(k) || typeof v === "string" || typeof v === "number" || typeof v === "boolean") {
        qs.set(k, v === true ? "true" : String(v));
      }
    }
    return requestJSON(`/api/models?${qs.toString()}`);
  },
  getModel: (id) => requestJSON(`/api/models/${id}`),
  patchModel: (id, payload) => requestJSON(`/api/models/${id}`, { method: "PATCH", body: JSON.stringify(payload) }),
  batchModels: (modelIds, action, payload) =>
    requestJSON("/api/models/batch", {
      method: "POST",
      body: JSON.stringify({ model_ids: modelIds, action, payload }),
    }),
  uploadThumbnail: (id, imageDataUrl) =>
    requestJSON(`/api/models/${id}/thumbnail`, {
      method: "POST",
      body: JSON.stringify({ image_data: imageDataUrl }),
    }),
  revealModel: (id) => requestJSON(`/api/models/${id}/reveal`, { method: "POST", body: JSON.stringify({}) }),

  getProjects: () => requestJSON("/api/projects"),
  getDuplicates: (strategy = "nas_first") =>
    requestJSON(`/api/duplicates?strategy=${encodeURIComponent(strategy)}&include_near=1`),
  quarantineDuplicates: (modelIds) =>
    requestJSON("/api/duplicates/quarantine", { method: "POST", body: JSON.stringify({ model_ids: modelIds }) }),
  getQuarantinedModels: () => requestJSON("/api/duplicates/quarantine"),
  autoQuarantineDuplicates: (strategy = "nas_first") =>
    requestJSON("/api/duplicates/auto-quarantine", { method: "POST", body: JSON.stringify({ strategy }) }),
  restoreQuarantinedModels: (modelIds) =>
    requestJSON("/api/duplicates/restore", { method: "POST", body: JSON.stringify({ model_ids: modelIds }) }),

  getCatalogBackups: () => requestJSON("/api/backups"),
  createCatalogBackup: (payload = {}) =>
    requestJSON("/api/backups/create", { method: "POST", body: JSON.stringify(payload) }),

  checkSystemUpdate: (edition = "radiology") =>
    requestJSON(`/api/system/update-check?edition=${encodeURIComponent(edition)}`),
  getCacheStats: () => requestJSON("/api/system/cache-stats"),
  purgePreviewCache: () =>
    requestJSON("/api/system/purge-preview-cache", { method: "POST", body: JSON.stringify({}) }),

  getCollections: () => requestJSON("/api/collections"),
  createCollection: (payload) => requestJSON("/api/collections", { method: "POST", body: JSON.stringify(payload) }),
  deleteCollection: (id) => requestJSON(`/api/collections/${id}`, { method: "DELETE" }),
  addToCollection: (id, modelIds) =>
    requestJSON(`/api/collections/${id}/items`, { method: "POST", body: JSON.stringify({ model_ids: modelIds }) }),

  getContextMenuStatus: () => requestJSON("/api/integrations/context-menu"),
  setContextMenu: (action, lang) =>
    requestJSON("/api/integrations/context-menu", { method: "POST", body: JSON.stringify({ action, lang }) }),

  lifecycleHeartbeat: (tabId, autoExit) =>
    requestJSON("/api/lifecycle/heartbeat", {
      method: "POST",
      body: JSON.stringify(
        autoExit === undefined ? { tab_id: tabId } : { tab_id: tabId, auto_exit_on_close: Boolean(autoExit) }
      ),
    }),
  lifecycleShutdown: () =>
    requestJSON("/api/lifecycle/shutdown", { method: "POST", body: JSON.stringify({}) }),

  getGpuStatus: (refresh = false) =>
    requestJSON(refresh ? "/api/system/gpu?refresh=1" : "/api/system/gpu"),
  saveGpuConfig: (payload) =>
    requestJSON("/api/system/gpu", { method: "POST", body: JSON.stringify(payload) }),
  getAiConfig: () => requestJSON("/api/dicom/ai-config"),
  saveAiConfig: (payload) =>
    requestJSON("/api/dicom/ai-config", { method: "POST", body: JSON.stringify(payload) }),
  getDicomSliceRaw16Url: (id, plane, index, wl, ww) =>
    `/api/dicom/${id}/slice-raw16?plane=${encodeURIComponent(plane)}&index=${encodeURIComponent(index)}&wl=${encodeURIComponent(wl)}&ww=${encodeURIComponent(ww)}`,
  aiEnhanceDicom: (id, payload) =>
    requestJSON(`/api/dicom/${id}/ai-enhance`, { method: "POST", body: JSON.stringify(payload) }),
  getDicomInfo: (id) => requestJSON(`/api/dicom/${id}/info`),
  getDicomSliceUrl: (id, plane, index, wl, ww, roi = null, { sharpness = 0, metalGuard = true } = {}) => {
    let url = `/api/dicom/${id}/slice?plane=${encodeURIComponent(plane)}&index=${encodeURIComponent(index)}&wl=${encodeURIComponent(wl)}&ww=${encodeURIComponent(ww)}`;
    if (roi) {
      url += `&roi=${encodeURIComponent(`${roi.x0},${roi.x1},${roi.y0},${roi.y1},${roi.z0},${roi.z1}`)}`;
    }
    const sharpVal = Math.max(0, Math.min(100, Number(sharpness) || 0));
    if (sharpVal > 0) {
      url += `&sharpness=${encodeURIComponent(sharpVal)}&metal_guard=${metalGuard ? "1" : "0"}`;
    }
    return url;
  },
  getDicomRaycastUrl: (
    id,
    { mode = "composite", azimuth = 35, elevation = 20, wl = 300, ww = 1500, suppressMetal = false, roi = null, maxDim = 192, sharpness = 0, metalGuard = true } = {}
  ) => {
    let url =
      `/api/dicom/${id}/raycast?mode=${encodeURIComponent(mode)}` +
      `&azimuth=${encodeURIComponent(azimuth)}&elevation=${encodeURIComponent(elevation)}` +
      `&wl=${encodeURIComponent(wl)}&ww=${encodeURIComponent(ww)}` +
      `&suppress_metal=${suppressMetal ? "1" : "0"}&max_dim=${encodeURIComponent(maxDim)}`;
    if (roi) {
      url += `&roi=${encodeURIComponent(`${roi.x0},${roi.x1},${roi.y0},${roi.y1},${roi.z0},${roi.z1}`)}`;
    }
    const sharpVal = Math.max(0, Math.min(100, Number(sharpness) || 0));
    if (sharpVal > 0) {
      url += `&sharpness=${encodeURIComponent(sharpVal)}&metal_guard=${metalGuard ? "1" : "0"}`;
    }
    return url;
  },
  getDicomVolume3dUrl: (id, { wl = null, ww = null, suppressMetal = false, roi = null, maxDim = 96 } = {}) => {
    let url = `/api/dicom/${id}/volume-3d?max_dim=${encodeURIComponent(maxDim)}&suppress_metal=${suppressMetal ? "1" : "0"}`;
    if (wl !== null && wl !== undefined) url += `&wl=${encodeURIComponent(wl)}`;
    if (ww !== null && ww !== undefined) url += `&ww=${encodeURIComponent(ww)}`;
    if (roi) {
      url += `&roi=${encodeURIComponent(`${roi.x0},${roi.x1},${roi.y0},${roi.y1},${roi.z0},${roi.z1}`)}`;
    }
    return url;
  },
  rebuildDicomIsosurface: (id, thresholdHu, extra = {}) =>
    requestJSON(`/api/dicom/${id}/isosurface`, {
      method: "POST",
      body: JSON.stringify({ threshold_hu: Number(thresholdHu), ...extra }),
    }),
  buildDicomPrintable: (id, payload) =>
    requestJSON(`/api/dicom/${id}/print-anatomy`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  revealDicomExport: (id, filename) =>
    requestJSON(`/api/dicom/${id}/reveal-export`, {
      method: "POST",
      body: JSON.stringify({ filename }),
    }),
  exportAnonymizedDicom: (id, targetDir = "") =>
    requestJSON(`/api/dicom/${id}/export-anonymized`, {
      method: "POST",
      body: JSON.stringify(targetDir ? { target_dir: targetDir } : {}),
    }),
  dentavaultHandoff: (id, inboxDir = "") =>
    requestJSON(`/api/dicom/${id}/dentavault-handoff`, {
      method: "POST",
      body: JSON.stringify(inboxDir ? { inbox_dir: inboxDir } : {}),
    }),
  lifecycleClientCloseKeepalive: (tabId) => {
    const token = getApiToken();
    try {
      fetch("/api/lifecycle/client-close", {
        method: "POST",
        keepalive: true,
        headers: {
          "Content-Type": "application/json",
          ...(token ? { "X-PolyVault-Token": token } : {}),
        },
        body: JSON.stringify({ tab_id: tabId }),
      });
    } catch {
      // ignore during page teardown
    }
  },
};
