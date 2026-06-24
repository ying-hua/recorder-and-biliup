#!/usr/bin/env python3
import argparse
import base64
import errno
import html
import json
import os
import pathlib
import pty
import re
import secrets
import select
import shlex
import signal
import subprocess
import threading
import time
import traceback
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


APP_DIR = pathlib.Path("/opt/biliup-panel")
DATA_DIR = APP_DIR / "data"
JOBS_DIR = DATA_DIR / "jobs"
COOKIE_FILE = DATA_DIR / "cookies.json"
XDG_DATA_HOME = DATA_DIR / "xdg-data"
XDG_CACHE_HOME = DATA_DIR / "xdg-cache"
XDG_CONFIG_HOME = DATA_DIR / "xdg-config"
SUBPROCESS_HOME = DATA_DIR / "home"
BILIUP = APP_DIR / "bin" / "biliup"
BURNER = pathlib.Path("/usr/local/bin/burn-danmaku-mp4")
DEFAULT_SCAN_ROOT = pathlib.Path("/var/lib/bililive-recorder")
MEDIA_SUFFIXES = {".flv", ".mp4"}

MAX_LOG_BYTES = 300_000
MAX_SCAN_FILES = 500
ACTIVE_JOB_STATUSES = {"running", "cancelling"}

jobs = {}
jobs_lock = threading.Lock()


HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Biliup 投稿面板</title>
  <style>
    :root {
      --bg: #f6f1e8;
      --ink: #1f2729;
      --muted: #647175;
      --line: #d7ccbc;
      --panel: rgba(255, 250, 242, 0.92);
      --accent: #177e73;
      --accent-2: #b84d2f;
      --soft: #e6efe6;
      --code: #132528;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      color: var(--ink);
      background:
        linear-gradient(135deg, rgba(23,126,115,.09), transparent 30rem),
        radial-gradient(circle at right top, rgba(184,77,47,.12), transparent 26rem),
        var(--bg);
      font: 15px/1.55 "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
    }
    header {
      padding: 28px clamp(18px, 4vw, 54px) 18px;
      border-bottom: 1px solid var(--line);
      background: rgba(255, 250, 242, .76);
      backdrop-filter: blur(8px);
    }
    h1 { margin: 0; font-size: 28px; letter-spacing: 0; }
    .sub { margin-top: 6px; color: var(--muted); }
    main {
      display: grid;
      grid-template-columns: minmax(320px, 1fr) minmax(360px, 1fr);
      gap: 18px;
      padding: 18px clamp(18px, 4vw, 54px) 36px;
    }
    section {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 16px;
      box-shadow: 0 18px 40px rgba(33, 35, 31, .08);
    }
    .logs { grid-column: 1 / -1; }
    h2 { margin: 0 0 12px; font-size: 18px; }
    label { display: block; margin: 11px 0 5px; color: #304042; font-weight: 650; }
    input, textarea, select {
      width: 100%;
      border: 1px solid var(--line);
      border-radius: 7px;
      background: #fffdf8;
      color: var(--ink);
      padding: 10px 11px;
      font: inherit;
      outline-color: var(--accent);
    }
    textarea { min-height: 92px; resize: vertical; }
    .row { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
    .actions { display: flex; flex-wrap: wrap; gap: 9px; margin-top: 14px; }
    button {
      border: 0;
      border-radius: 7px;
      background: var(--accent);
      color: white;
      padding: 10px 14px;
      font: inherit;
      font-weight: 700;
      cursor: pointer;
    }
    button.secondary { background: #314b4f; }
    button.warn { background: var(--accent-2); }
    button:disabled { opacity: .55; cursor: not-allowed; }
    .status {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 8px;
      margin-bottom: 12px;
    }
    .pill {
      border: 1px solid var(--line);
      background: var(--soft);
      border-radius: 7px;
      padding: 8px 10px;
      color: #2b3b39;
      min-height: 40px;
    }
    .small { color: var(--muted); font-size: 13px; }
    .file-list {
      max-height: 340px;
      overflow: auto;
      border: 1px solid var(--line);
      border-radius: 7px;
      background: #fffdf8;
    }
    .file-item {
      display: grid;
      grid-template-columns: 1fr auto;
      gap: 10px;
      padding: 10px;
      border-bottom: 1px solid #eee6d7;
      cursor: pointer;
    }
    .file-item:last-child { border-bottom: 0; }
    .file-item:hover { background: #f5efe4; }
    .file-item.selected { background: #e7f4ef; }
    .path { overflow-wrap: anywhere; font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12px; }
    .file-actions { display: flex; gap: 6px; align-items: flex-start; flex-wrap: wrap; justify-content: flex-end; }
    .file-action { padding: 3px 8px; font-size: 12px; white-space: nowrap; }
    .badge { color: white; background: #314b4f; border-radius: 999px; padding: 2px 8px; font-size: 12px; align-self: start; }
    .badge.ok { background: var(--accent); }
    .badge.miss { background: var(--accent-2); }
    .log {
      background: var(--code);
      color: #e8f4ef;
      border-radius: 8px;
      min-height: 420px;
      max-height: 680px;
      overflow: auto;
      padding: 14px;
      white-space: pre-wrap;
      word-break: break-word;
      font: 13px/1.55 ui-monospace, SFMono-Regular, Consolas, monospace;
    }
    .jobs {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      margin: 10px 0;
    }
    .job-link {
      border: 1px solid var(--line);
      background: #fffdf8;
      border-radius: 999px;
      padding: 5px 10px;
      cursor: pointer;
      color: #263638;
      font-size: 13px;
    }
    .qr-box {
      margin-top: 12px;
      min-height: 0;
    }
    .qr-box img {
      display: none;
      width: min(260px, 100%);
      border: 1px solid var(--line);
      border-radius: 8px;
      background: white;
      padding: 8px;
      image-rendering: pixelated;
    }
    @media (max-width: 920px) {
      main { grid-template-columns: 1fr; }
      .row, .status { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>
  <header>
    <h1>Biliup 投稿面板</h1>
    <div class="sub">扫描 FLV 和 MP4。FLV 可选择烧录或直接投稿，MP4 可直接投稿。</div>
  </header>

  <main>
    <section>
      <h2>文件选择</h2>
      <label for="scanRoot">扫描目录</label>
      <input id="scanRoot" value="/var/lib/bililive-recorder" />
      <div class="actions">
        <button class="secondary" onclick="scanFiles()">扫描</button>
        <button class="secondary" onclick="addCurrentFlv()">加入当前输入</button>
        <button class="secondary" onclick="clearSelections()">清空选择</button>
      </div>
      <div id="selectionSummary" class="small">未选择文件</div>

      <label for="flvPaths">待烧录 FLV 列表，一行一个绝对路径</label>
      <textarea id="flvPaths" placeholder="/abs/path/a.flv"></textarea>

      <label for="flvPath">单个 FLV 快速输入</label>
      <input id="flvPath" placeholder="/abs/path/a.flv" />

      <label for="mediaPaths">待投稿视频列表（FLV/MP4），一行一个绝对路径</label>
      <textarea id="mediaPaths" placeholder="/abs/path/a.flv&#10;/abs/path/b.mp4"></textarea>

      <label for="outputPath">烧录输出路径，仅单文件时有效</label>
      <input id="outputPath" placeholder="/abs/path/a.burned.mp4" />

      <div id="fileList" class="file-list" style="margin-top:12px"></div>
    </section>

    <section>
      <h2>投稿信息</h2>
      <div class="status" id="status"></div>
      <div class="actions">
        <button class="secondary" onclick="startLogin()">登录 B 站</button>
        <button class="secondary" onclick="checkLogin()">检查登录</button>
        <button class="secondary" onclick="loadStatus()">刷新状态</button>
      </div>
      <div class="qr-box">
        <img id="qrImage" alt="B 站登录二维码" />
      </div>

      <div class="row">
        <div>
          <label for="publishMode">投稿模式</label>
          <select id="publishMode">
            <option value="upload">新稿件（多 P）</option>
            <option value="append">追加分P</option>
          </select>
        </div>
        <div>
          <label for="vid">已有稿件 VID</label>
          <input id="vid" placeholder="BV... 或 av..." />
          <div id="vidHelp" class="small">追加分P时必须填写；新稿件可留空。</div>
        </div>
      </div>

      <div class="row">
        <div>
          <label for="title">标题</label>
          <input id="title" maxlength="80" placeholder="投稿标题" />
        </div>
        <div>
          <label for="tid">分区 tid</label>
          <input id="tid" value="171" />
        </div>
      </div>

      <label for="desc">简介</label>
      <textarea id="desc" placeholder="投稿简介"></textarea>

      <div class="row">
        <div>
          <label for="tag">标签，逗号分隔</label>
          <input id="tag" placeholder="录播,直播切片" />
        </div>
        <div>
          <label for="submit">提交接口</label>
          <select id="submit">
            <option value="web">web</option>
            <option value="app">app</option>
            <option value="b-cut-android">b-cut-android</option>
          </select>
        </div>
      </div>

      <div class="row">
        <div>
          <label for="copyright">版权</label>
          <select id="copyright">
            <option value="1">自制</option>
            <option value="2">转载</option>
          </select>
        </div>
        <div>
          <label for="cover">封面路径，可留空</label>
          <input id="cover" placeholder="/path/to/cover.jpg" />
        </div>
      </div>

      <label for="dynamic">空间动态，可留空</label>
      <input id="dynamic" />

      <div class="actions">
        <button onclick="startBurnOnly()">烧录</button>
        <button id="burnUploadButton" onclick="startBurnAndUpload()">烧录并投稿</button>
        <button id="uploadButton" class="secondary" onclick="startUploadOnly()">投稿</button>
        <button id="cancelBurnButton" class="warn" onclick="cancelCurrentBurn()" disabled>停止烧录</button>
        <button class="warn" onclick="clearLog()">清空日志</button>
      </div>

      <p class="small">FLV 和 MP4 均可直接投稿；多条视频会按顺序作为多 P。新稿件模式使用 `biliup upload`，追加分P模式使用 `biliup append --vid`。</p>
    </section>

    <section class="logs">
      <h2>任务日志</h2>
      <div id="jobs" class="jobs"></div>
      <div id="log" class="log">等待任务。</div>
    </section>
  </main>

  <script>
    let currentJob = null;
    let activeBurnJobId = null;
    let activeUploadJobId = null;
    let uploadRequestInFlight = false;
    let burnUploadRequestInFlight = false;
    let pollTimer = null;
    let lastScanFiles = [];
    const selectedFlvSet = new Set();
    const selectedPublishSet = new Set();
    const BURN_JOB_KINDS = new Set(["burn", "burn-upload"]);
    const UPLOAD_JOB_KINDS = new Set(["upload", "burn-upload"]);
    const FINISHED_STATUSES = new Set(["done", "failed", "cancelled"]);
    const JOB_KIND_LABELS = {
      "burn": "烧录",
      "burn-upload": "烧录并投稿",
      "upload": "投稿",
      "login": "登录",
      "check-login": "检查登录"
    };

    function $(id) { return document.getElementById(id); }

    function readLines(value) {
      return String(value || "").split(/\r?\n/).map(line => line.trim()).filter(Boolean);
    }

    function escapeHtml(value) {
      return String(value).replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
    }

    async function request(path, options = {}) {
      const res = await fetch(path, {
        ...options,
        headers: { "Content-Type": "application/json", ...(options.headers || {}) }
      });
      if (!res.ok) throw new Error(await res.text());
      return res.json();
    }

    function setLog(text) {
      $("log").textContent = text;
    }

    function refreshQrImage() {
      const img = $("qrImage");
      img.style.display = "block";
      img.src = `/qrcode.png?t=${Date.now()}`;
    }

    function syncSelectionFromTextarea() {
      const values = readLines($("flvPaths").value);
      selectedFlvSet.clear();
      values.forEach(value => selectedFlvSet.add(value));
      updateSelectionSummary();
      renderFileList(lastScanFiles);
    }

    function syncPublishSelectionFromTextarea() {
      const values = readLines($("mediaPaths").value);
      selectedPublishSet.clear();
      values.forEach(value => selectedPublishSet.add(value));
      updateSelectionSummary();
      renderFileList(lastScanFiles);
    }

    function updateSelectionSummary() {
      const flvValues = readLines($("flvPaths").value);
      const publishValues = readLines($("mediaPaths").value);
      if (!flvValues.length && !publishValues.length) {
        $("selectionSummary").textContent = "未选择文件";
        return;
      }
      $("selectionSummary").textContent = `${flvValues.length} 个 FLV 待烧录，${publishValues.length} 个视频待投稿`;
    }

    function clearSelections() {
      selectedFlvSet.clear();
      selectedPublishSet.clear();
      $("flvPaths").value = "";
      $("mediaPaths").value = "";
      updateSelectionSummary();
      renderFileList(lastScanFiles);
    }

    function addCurrentFlv() {
      const path = $("flvPath").value.trim();
      if (!path) {
        setLog("请先填写一个 FLV 绝对路径。");
        return;
      }
      const values = readLines($("flvPaths").value);
      if (!values.includes(path)) {
        values.push(path);
      }
      $("flvPaths").value = values.join("\n");
      syncSelectionFromTextarea();
      if (!$("title").value) {
        const name = path.split("/").pop().replace(/\.flv$/i, "");
        $("title").value = name.slice(0, 80);
      }
      $("flvPath").value = path;
    }

    function toggleFlvFile(path) {
      const values = readLines($("flvPaths").value);
      const index = values.indexOf(path);
      if (index >= 0) {
        values.splice(index, 1);
      } else {
        values.push(path);
      }
      $("flvPaths").value = values.join("\n");
      $("flvPath").value = path;
      if (!$("title").value) {
        const name = path.split("/").pop().replace(/\.flv$/i, "");
        $("title").value = name.slice(0, 80);
      }
      syncSelectionFromTextarea();
    }

    function togglePublishFile(path) {
      const values = readLines($("mediaPaths").value);
      const index = values.indexOf(path);
      if (index >= 0) {
        values.splice(index, 1);
      } else {
        values.push(path);
      }
      $("mediaPaths").value = values.join("\n");
      if (!$("title").value) {
        const name = path.split("/").pop().replace(/\.(flv|mp4)$/i, "");
        $("title").value = name.slice(0, 80);
      }
      syncPublishSelectionFromTextarea();
    }

    function toggleScanFile(path) {
      const file = lastScanFiles.find(item => item.path === path);
      if (file && file.kind === "mp4") {
        togglePublishFile(path);
        return;
      }
      toggleFlvFile(path);
    }

    function collectFlvPaths() {
      const values = readLines($("flvPaths").value);
      if (values.length) {
        return values;
      }
      const single = $("flvPath").value.trim();
      return single ? [single] : [];
    }

    function collectPublishPaths() {
      const values = readLines($("mediaPaths").value);
      if (values.length) {
        return values;
      }
      const output = $("outputPath").value.trim();
      if (output) {
        return [output];
      }
      const single = $("flvPath").value.trim();
      if (single && /\.(flv|mp4)$/i.test(single)) {
        return [single];
      }
      return [];
    }

    function payloadBase() {
      const flvPaths = collectFlvPaths();
      const mediaPaths = collectPublishPaths();
      return {
        publish_mode: $("publishMode").value,
        vid: $("vid").value.trim(),
        flv_paths: flvPaths,
        flv_path: flvPaths[0] || $("flvPath").value.trim(),
        media_paths: mediaPaths,
        media_path: mediaPaths[0] || "",
        output_path: $("outputPath").value.trim(),
        title: $("title").value.trim(),
        desc: $("desc").value,
        tag: $("tag").value.trim(),
        tid: $("tid").value.trim(),
        submit: $("submit").value,
        copyright: $("copyright").value,
        cover: $("cover").value.trim(),
        dynamic: $("dynamic").value.trim()
      };
    }

    function updateModeUI() {
      const append = $("publishMode").value === "append";
      $("vidHelp").textContent = append ? "追加分P时必须填写已有稿件的 VID。多条视频会按顺序追加。" : "新稿件可留空。多条视频会作为一个多 P 稿件。";
      $("vid").toggleAttribute("required", append);
    }

    function renderStatus(data) {
      const bits = [
        ["biliup", data.biliup_version || "未检测到"],
        ["cookie", data.cookie_exists ? "已存在" : "未登录"],
        ["烧录脚本", data.burner_exists ? "可用" : "缺失"],
        ["监听", data.bind + ":" + data.port]
      ];
      $("status").innerHTML = bits.map(([k, v]) => `<div class="pill"><b>${escapeHtml(k)}</b><br><span>${escapeHtml(v)}</span></div>`).join("");
    }

    async function loadStatus() {
      renderStatus(await request("/api/status"));
      await loadJobs();
    }

    function renderFileList(files) {
      lastScanFiles = files;
      if (!files.length) {
        $("fileList").innerHTML = `<div class="file-item"><div>没有找到 FLV 或 MP4</div></div>`;
        return;
      }
      $("fileList").innerHTML = files.map(file => {
        const burnSelected = file.kind === "flv" && selectedFlvSet.has(file.path);
        const publishSelected = selectedPublishSet.has(file.path);
        const selected = burnSelected || publishSelected;
        const typeLabel = file.kind === "mp4" ? "MP4" : "FLV";
        const detail = file.kind === "mp4" ? "可投稿" : `${file.has_xml ? "XML" : "缺 XML"} · 可投稿${file.burned_exists ? " · 已烧录" : ""}`;
        const selections = [burnSelected ? "待烧录" : "", publishSelected ? "待投稿" : ""].filter(Boolean);
        const status = `${selections.length ? selections.join("+") + " · " : ""}${typeLabel} · ${detail}`;
        const publishAction = file.kind === "flv" ? `
          <button type="button" class="file-action ${publishSelected ? "warn" : "secondary"}"
            data-path="${escapeHtml(file.path)}"
            onclick="event.stopPropagation(); togglePublishFile(this.dataset.path)">
            ${publishSelected ? "移出投稿" : "加入投稿"}
          </button>` : "";
        return `
          <div class="file-item ${selected ? "selected" : ""}" data-path="${escapeHtml(file.path)}" onclick="toggleScanFile(this.dataset.path)">
            <div>
              <div class="path">${escapeHtml(file.path)}</div>
              <div class="small">${escapeHtml(file.size_human)} · ${escapeHtml(file.mtime)}</div>
            </div>
            <div class="file-actions">
              <span class="badge ${file.kind === "mp4" || file.has_xml ? "ok" : "miss"}">${escapeHtml(status)}</span>
              ${publishAction}
            </div>
          </div>
        `;
      }).join("");
    }

    async function scanFiles() {
      const root = encodeURIComponent($("scanRoot").value.trim());
      const data = await request(`/api/media?root=${root}`);
      renderFileList(data.files || []);
    }

    function requireFlvSelection() {
      const flvPaths = collectFlvPaths();
      if (!flvPaths.length) {
        throw new Error("请先选择一个或多个 FLV。");
      }
      return flvPaths;
    }

    function requirePublishSelection() {
      const mediaPaths = collectPublishPaths();
      if (!mediaPaths.length) {
        throw new Error("请先选择一个或多个 FLV/MP4 投稿文件。");
      }
      return mediaPaths;
    }

    function requireAppendVid() {
      if ($("publishMode").value === "append" && !$("vid").value.trim()) {
        throw new Error("追加分P时必须填写 VID。");
      }
    }

    async function startBurnOnly() {
      try {
        const flvPaths = requireFlvSelection();
        if (flvPaths.length > 1 && $("outputPath").value.trim()) {
          throw new Error("多文件烧录时请留空输出路径，让每个 FLV 生成自己的 burned MP4。");
        }
        const job = await request("/api/burn", { method: "POST", body: JSON.stringify(payloadBase()) });
        setJob(job.job_id);
      } catch (err) {
        setLog(err.message);
      }
    }

    async function startUploadOnly() {
      if (uploadRequestInFlight || activeUploadJobId) {
        setLog("已有投稿任务正在运行，请等待完成后再提交。");
        return;
      }
      uploadRequestInFlight = true;
      updateUploadButton();
      try {
        requirePublishSelection();
        requireAppendVid();
        const job = await request("/api/upload", { method: "POST", body: JSON.stringify(payloadBase()) });
        activeUploadJobId = job.job_id;
        setJob(job.job_id);
      } catch (err) {
        setLog(err.message);
      } finally {
        uploadRequestInFlight = false;
        updateUploadButton();
      }
    }

    async function startBurnAndUpload() {
      if (burnUploadRequestInFlight || activeBurnJobId || activeUploadJobId) {
        setLog("已有烧录或投稿任务正在运行，请等待完成后再提交。");
        return;
      }
      burnUploadRequestInFlight = true;
      updateBurnUploadButton();
      try {
        const flvPaths = requireFlvSelection();
        if (flvPaths.length > 1 && $("outputPath").value.trim()) {
          throw new Error("多文件烧录时请留空输出路径，让每个 FLV 生成自己的 burned MP4。");
        }
        requireAppendVid();
        const job = await request("/api/burn-upload", { method: "POST", body: JSON.stringify(payloadBase()) });
        activeBurnJobId = job.job_id;
        activeUploadJobId = job.job_id;
        setJob(job.job_id);
      } catch (err) {
        setLog(err.message);
      } finally {
        burnUploadRequestInFlight = false;
        updateBurnUploadButton();
      }
    }

    async function cancelCurrentBurn() {
      const targetJob = activeBurnJobId || currentJob;
      if (!targetJob || !confirm("确定停止当前烧录任务？未完成的输出文件将被删除。")) return;
      const button = $("cancelBurnButton");
      button.disabled = true;
      button.textContent = "停止中...";
      try {
        await request(`/api/jobs/${targetJob}/cancel`, { method: "POST", body: "{}" });
        currentJob = targetJob;
        await pollJob();
      } catch (err) {
        setLog(err.message);
        button.textContent = "停止烧录";
      }
    }

    function isBurnPhase(job) {
      if (!job || !BURN_JOB_KINDS.has(job.kind)) return false;
      const phase = (job.result || {}).phase || "";
      return job.kind === "burn" || phase !== "upload";
    }

    function updateCancelButton(job) {
      const button = $("cancelBurnButton");
      const runningBurn = job && isBurnPhase(job) && job.status === "running";
      button.disabled = !runningBurn;
      button.textContent = job && isBurnPhase(job) && job.status === "cancelling"
        ? "停止中..."
        : "停止烧录";
    }

    function updateUploadButton() {
      const button = $("uploadButton");
      if (!button) return;
      const disabled = uploadRequestInFlight || Boolean(activeUploadJobId);
      button.disabled = disabled;
      button.textContent = uploadRequestInFlight
        ? "启动中..."
        : activeUploadJobId
          ? "投稿中..."
          : "投稿";
    }

    function updateBurnUploadButton() {
      const button = $("burnUploadButton");
      if (!button) return;
      const disabled = burnUploadRequestInFlight || Boolean(activeBurnJobId) || Boolean(activeUploadJobId);
      button.disabled = disabled;
      button.textContent = burnUploadRequestInFlight
        ? "启动中..."
        : activeBurnJobId || activeUploadJobId
          ? "进行中..."
          : "烧录并投稿";
    }

    async function startLogin() {
      try {
        const job = await request("/api/login", { method: "POST", body: "{}" });
        setJob(job.job_id);
        setTimeout(refreshQrImage, 1800);
        setTimeout(refreshQrImage, 4200);
      } catch (err) {
        setLog(err.message);
      }
    }

    async function checkLogin() {
      try {
        const job = await request("/api/check-login", { method: "POST", body: "{}" });
        setJob(job.job_id);
      } catch (err) {
        setLog(err.message);
      }
    }

    function setJob(id) {
      currentJob = id;
      updateCancelButton(null);
      updateBurnUploadButton();
      $("log").textContent = "任务已启动: " + id + "\n";
      if (pollTimer) clearInterval(pollTimer);
      pollTimer = setInterval(pollJob, 1500);
      pollJob();
      loadJobs();
    }

    async function pollJob() {
      if (!currentJob) return;
      const data = await request(`/api/jobs/${currentJob}`);
      const log = $("log");
      const previousScrollTop = log.scrollTop;
      const wasAtBottom = log.scrollHeight - log.scrollTop - log.clientHeight <= 24;
      log.textContent = data.log || "";
      log.scrollTop = wasAtBottom ? log.scrollHeight : previousScrollTop;
      updateCancelButton(data);
      if (FINISHED_STATUSES.has(data.status)) {
        if (UPLOAD_JOB_KINDS.has(data.kind)) {
          activeUploadJobId = null;
        }
        if (BURN_JOB_KINDS.has(data.kind)) {
          activeBurnJobId = null;
        }
        updateUploadButton();
        updateBurnUploadButton();
        clearInterval(pollTimer);
        pollTimer = null;
        loadStatus();
      }
    }

    async function loadJobs() {
      const data = await request("/api/jobs");
      const jobs = data.jobs || [];
      const activeBurn = jobs.find(job => BURN_JOB_KINDS.has(job.kind) && ["running", "cancelling"].includes(job.status) && isBurnPhase(job));
      const activeUpload = jobs.find(job => UPLOAD_JOB_KINDS.has(job.kind) && job.status === "running");
      activeBurnJobId = activeBurn ? activeBurn.id : null;
      activeUploadJobId = activeUpload ? activeUpload.id : null;
      if (activeBurn || !currentJob) {
        updateCancelButton(activeBurn || null);
      }
      updateUploadButton();
      updateBurnUploadButton();
      $("jobs").innerHTML = jobs.map(job => `
        <button class="job-link" onclick="setJob('${job.id}')">${escapeHtml(JOB_KIND_LABELS[job.kind] || job.kind)} · ${escapeHtml(job.status)}</button>
      `).join("");
    }

    function clearLog() {
      $("log").textContent = "";
    }

    $("flvPaths").addEventListener("input", syncSelectionFromTextarea);
    $("mediaPaths").addEventListener("input", syncPublishSelectionFromTextarea);
    $("publishMode").addEventListener("change", updateModeUI);

    updateModeUI();
    loadStatus().then(scanFiles).catch(err => setLog(err.message));
  </script>
</body>
</html>
"""


def now_ts():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def human_size(size):
    value = float(size)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024


def read_tail(path, limit=MAX_LOG_BYTES):
    if not path.exists():
        return ""
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size > limit:
            handle.seek(size - limit)
        return handle.read().decode("utf-8", "replace")


def shell_quote_cmd(cmd):
    return " ".join(shlex.quote(str(part)) for part in cmd)


def run_capture(cmd):
    return subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)


class Job:
    def __init__(self, kind):
        self.id = f"{int(time.time())}-{secrets.token_hex(4)}"
        self.kind = kind
        self.status = "running"
        self.created_at = now_ts()
        self.updated_at = self.created_at
        self.result = {}
        self.cancel_event = threading.Event()
        self.process_lock = threading.Lock()
        self.process = None
        self.process_pid = None
        self.process_pgid = None
        self.log_path = JOBS_DIR / f"{self.id}.log"
        self.meta_path = JOBS_DIR / f"{self.id}.json"
        self.write_log(f"[{now_ts()}] job started: {kind}\n")
        self.save()

    def write_log(self, text):
        JOBS_DIR.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(text)

    def save(self):
        self.updated_at = now_ts()
        data = {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "result": self.result,
            "process_pid": self.process_pid,
            "process_pgid": self.process_pgid,
        }
        self.meta_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def snapshot(self, with_log=False):
        data = {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "result": self.result,
            "process_pid": self.process_pid,
            "process_pgid": self.process_pgid,
        }
        if with_log:
            data["log"] = read_tail(self.log_path)
        return data

    def attach_process(self, proc):
        with self.process_lock:
            self.process = proc
            self.process_pid = proc.pid
            try:
                self.process_pgid = os.getpgid(proc.pid)
            except OSError:
                self.process_pgid = proc.pid
            should_cancel = self.cancel_event.is_set()
        self.save()
        if should_cancel:
            terminate_process_group(proc)

    def detach_process(self, proc):
        with self.process_lock:
            if self.process is proc:
                self.process = None
                self.process_pid = None
                self.process_pgid = None
                should_save = True
            else:
                should_save = False
        if should_save:
            self.save()

    def request_cancel(self):
        if self.kind not in {"burn", "burn-upload"}:
            raise ValueError("only burn jobs can be cancelled")
        with self.process_lock:
            if self.status not in {"running", "cancelling"}:
                return False
            first_request = not self.cancel_event.is_set()
            self.cancel_event.set()
            self.status = "cancelling"
            proc = self.process
        if first_request:
            self.write_log(f"\n[{now_ts()}] cancellation requested\n")
            self.save()
        if proc is not None:
            terminate_process_group(proc)
            threading.Thread(target=force_kill_after_timeout, args=(proc,), daemon=True).start()
        return first_request


class JobCancelled(RuntimeError):
    pass


class JobAlreadyRunning(RuntimeError):
    def __init__(self, kind, job_id):
        self.kind = kind
        self.job_id = job_id
        super().__init__(f"{kind} job already running: {job_id}")


def terminate_process_group(proc, force=False):
    if proc.poll() is not None:
        return
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        return
    except OSError:
        try:
            proc.kill() if force else proc.terminate()
        except OSError:
            pass


def process_group_exists(group_id):
    try:
        os.killpg(group_id, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def force_kill_after_timeout(proc, timeout=3):
    group_id = proc.pid
    deadline = time.time() + timeout
    while process_group_exists(group_id) and time.time() < deadline:
        time.sleep(0.1)
    if process_group_exists(group_id):
        try:
            os.killpg(group_id, signal.SIGKILL)
        except ProcessLookupError:
            pass


def register_job(kind, target, *args, reject_if_active=False, reject_kinds=None):
    with jobs_lock:
        blocked_kinds = set(reject_kinds or ())
        if reject_if_active:
            blocked_kinds.add(kind)
        if blocked_kinds:
            for existing in jobs.values():
                if existing.kind in blocked_kinds and existing.status in ACTIVE_JOB_STATUSES:
                    raise JobAlreadyRunning(kind, existing.id)
        job = Job(kind)
        jobs[job.id] = job
    thread = threading.Thread(target=run_job_wrapper, args=(job, target, args), daemon=True)
    thread.start()
    return job


def run_job_wrapper(job, target, args):
    try:
        target(job, *args)
        if job.cancel_event.is_set():
            job.status = "cancelled"
        elif job.status == "running":
            job.status = "done"
    except JobCancelled:
        job.status = "cancelled"
    except Exception:
        if job.cancel_event.is_set():
            job.status = "cancelled"
        else:
            job.status = "failed"
            job.write_log("\n" + traceback.format_exc() + "\n")
    finally:
        job.write_log(f"[{now_ts()}] job {job.status}\n")
        job.save()


def subprocess_env(env=None):
    for path in (XDG_DATA_HOME, XDG_CACHE_HOME, XDG_CONFIG_HOME, SUBPROCESS_HOME):
        path.mkdir(parents=True, exist_ok=True)

    merged_env = os.environ.copy()
    merged_env.setdefault("PYTHONUNBUFFERED", "1")
    merged_env["HOME"] = str(SUBPROCESS_HOME)
    merged_env["XDG_DATA_HOME"] = str(XDG_DATA_HOME)
    merged_env["XDG_CACHE_HOME"] = str(XDG_CACHE_HOME)
    merged_env["XDG_CONFIG_HOME"] = str(XDG_CONFIG_HOME)
    if env:
        merged_env.update(env)
    return merged_env


def run_logged(job, cmd, cwd=None, env=None, timeout=None):
    if job.cancel_event.is_set():
        raise JobCancelled("job cancelled before command start")
    job.write_log(f"\n$ {shell_quote_cmd(cmd)}\n")
    merged_env = subprocess_env(env)
    proc = subprocess.Popen(
        [str(part) for part in cmd],
        cwd=str(cwd) if cwd else None,
        env=merged_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        errors="replace",
        start_new_session=True,
    )
    job.attach_process(proc)
    start = time.time()
    try:
        assert proc.stdout is not None
        while True:
            line = proc.stdout.readline()
            if line:
                job.write_log(line)
            if proc.poll() is not None:
                rest = proc.stdout.read()
                if rest:
                    job.write_log(rest)
                break
            if timeout and time.time() - start > timeout:
                terminate_process_group(proc, force=True)
                raise RuntimeError(f"command timed out after {timeout} seconds")
    finally:
        if proc.poll() is None:
            terminate_process_group(proc, force=True)
        job.detach_process(proc)
    if job.cancel_event.is_set():
        raise JobCancelled("job cancelled")
    if proc.returncode != 0:
        raise RuntimeError(f"command failed with exit code {proc.returncode}: {shell_quote_cmd(cmd)}")


def run_logged_pty(job, cmd, cwd=None, env=None, timeout=None, input_rules=None):
    job.write_log(f"\n$ {shell_quote_cmd(cmd)}\n")
    merged_env = subprocess_env(env)
    merged_env.setdefault("TERM", "xterm-256color")
    merged_env.setdefault("COLUMNS", "120")
    merged_env.setdefault("LINES", "40")

    master_fd, slave_fd = pty.openpty()
    proc = None
    start = time.time()
    rules = [
        {"needle": needle, "text": text, "sent": False}
        for needle, text in (input_rules or [])
    ]
    recent_output = ""
    try:
        proc = subprocess.Popen(
            [str(part) for part in cmd],
            cwd=str(cwd) if cwd else None,
            env=merged_env,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            start_new_session=True,
        )
        os.close(slave_fd)
        slave_fd = None

        while True:
            if timeout and time.time() - start > timeout:
                proc.kill()
                raise RuntimeError(f"command timed out after {timeout} seconds")

            try:
                ready, _, _ = select.select([master_fd], [], [], 0.2)
                if ready:
                    data = os.read(master_fd, 4096)
                    if data:
                        chunk = data.decode("utf-8", "replace")
                        job.write_log(chunk)
                        recent_output = (recent_output + chunk)[-8000:]
                        for rule in rules:
                            if not rule["sent"] and rule["needle"] in recent_output:
                                job.write_log("\n[panel] 自动选择扫码登录。\n")
                                os.write(master_fd, rule["text"].encode("utf-8"))
                                rule["sent"] = True
            except OSError as exc:
                if exc.errno != errno.EIO or proc.poll() is None:
                    raise

            if proc.poll() is not None:
                while True:
                    try:
                        ready, _, _ = select.select([master_fd], [], [], 0)
                        if not ready:
                            break
                        data = os.read(master_fd, 4096)
                        if not data:
                            break
                        job.write_log(data.decode("utf-8", "replace"))
                    except OSError as exc:
                        if exc.errno == errno.EIO:
                            break
                        raise
                break
    finally:
        if slave_fd is not None:
            os.close(slave_fd)
        try:
            os.close(master_fd)
        except OSError:
            pass
        if proc is not None and proc.poll() is None:
            proc.kill()

    if proc is not None and proc.returncode != 0:
        raise RuntimeError(f"command failed with exit code {proc.returncode}: {shell_quote_cmd(cmd)}")


def require_abs_file(path_value, suffix=None):
    if not path_value:
        raise ValueError("path is required")
    path = pathlib.Path(path_value).expanduser()
    if not path.is_absolute():
        raise ValueError(f"path must be absolute: {path_value}")
    if not path.is_file():
        raise ValueError(f"file not found: {path}")
    if suffix and path.suffix.lower() != suffix:
        raise ValueError(f"expected {suffix} file: {path}")
    return path


def normalize_path_list(values, suffix=None, label="files"):
    if isinstance(suffix, str):
        allowed_suffixes = {suffix.lower()}
    else:
        allowed_suffixes = {str(item).lower() for item in (suffix or ())}

    if values is None:
        raw_values = []
    elif isinstance(values, list):
        raw_values = values
    elif isinstance(values, str):
        raw_values = re.split(r"[\r\n,]+", values)
    else:
        raw_values = [values]

    paths = []
    seen = set()
    for raw in raw_values:
        text = str(raw).strip()
        if not text:
            continue
        path = pathlib.Path(text).expanduser()
        if not path.is_absolute():
            raise ValueError(f"path must be absolute: {text}")
        if allowed_suffixes and path.suffix.lower() not in allowed_suffixes:
            expected = "/".join(sorted(allowed_suffixes))
            raise ValueError(f"expected {expected} {label}: {path}")
        if not path.is_file():
            raise ValueError(f"file not found: {path}")
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        paths.append(path)

    if not paths:
        raise ValueError(f"at least one {label} is required")
    return paths


def default_burned_path(flv_path):
    return flv_path.with_name(f"{flv_path.stem}.burned.mp4")


def output_fingerprint(path):
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns)


def remove_incomplete_output(job, output_path, before_fingerprint=None):
    try:
        if not output_path.exists():
            job.write_log(f"[{now_ts()}] no incomplete output to remove: {output_path}\n")
            return
        if before_fingerprint and output_fingerprint(output_path) == before_fingerprint:
            job.write_log(f"[{now_ts()}] preserved unchanged existing output: {output_path}\n")
            return
        output_path.unlink()
        job.result.setdefault("removed_incomplete_outputs", []).append(str(output_path))
        job.write_log(f"[{now_ts()}] removed incomplete output: {output_path}\n")
        job.save()
    except OSError as exc:
        job.write_log(f"[{now_ts()}] could not remove incomplete output: {exc}\n")


def parse_publish_mode(payload):
    mode = (payload.get("publish_mode") or "upload").strip().lower()
    if mode not in {"upload", "append"}:
        raise ValueError("publish_mode must be upload or append")
    return mode


def burn_many(job, flv_paths, output_value=""):
    if output_value and len(flv_paths) != 1:
        raise ValueError("custom output_path only supports a single FLV")

    burned_paths = []
    for index, flv_path in enumerate(flv_paths, 1):
        xml_path = flv_path.with_suffix(".xml")
        if not xml_path.is_file():
            raise ValueError(f"matching XML not found: {xml_path}")

        output_path = pathlib.Path(output_value).expanduser() if output_value else default_burned_path(flv_path)
        if not output_path.is_absolute():
            raise ValueError(f"output path must be absolute: {output_path}")

        before_fingerprint = output_fingerprint(output_path)
        job.result["active_output_path"] = str(output_path)
        job.save()
        job.write_log(f"[{now_ts()}] burn {index}/{len(flv_paths)}: {flv_path}\n")
        cmd = [BURNER, str(flv_path), "-o", str(output_path), "--overwrite"]
        try:
            run_logged(job, cmd)
        except JobCancelled:
            remove_incomplete_output(job, output_path, before_fingerprint)
            raise
        finally:
            if job.result.get("active_output_path") == str(output_path):
                job.result.pop("active_output_path", None)
                job.save()
        burned_paths.append(output_path)
        job.write_log(f"[{now_ts()}] output -> {output_path}\n")

    return burned_paths


def publish_media(job, payload, media_paths):
    if not COOKIE_FILE.is_file():
        raise ValueError(f"BiliBili login cookie not found: {COOKIE_FILE}. Run login first.")
    if not media_paths:
        raise ValueError("at least one media file is required")

    mode = parse_publish_mode(payload)
    title = (payload.get("title") or "").strip() or media_paths[0].stem[:80]

    cmd = [BILIUP, "-u", COOKIE_FILE, mode]
    if mode == "append":
        vid = (payload.get("vid") or "").strip()
        if not vid:
            raise ValueError("append mode requires vid")
        cmd.extend(["--vid", vid])

    cmd.extend(str(path) for path in media_paths)
    cmd.extend(
        [
            "--title",
            title[:80],
            "--desc",
            payload.get("desc") or "",
            "--tag",
            payload.get("tag") or "",
            "--tid",
            str(payload.get("tid") or "171"),
            "--copyright",
            str(payload.get("copyright") or "1"),
        ]
    )

    submit = (payload.get("submit") or "").strip()
    if submit:
        cmd.extend(["--submit", submit])
    cover = (payload.get("cover") or "").strip()
    if cover:
        require_abs_file(cover)
        cmd.extend(["--cover", cover])
    dynamic = (payload.get("dynamic") or "").strip()
    if dynamic:
        cmd.extend(["--dynamic", dynamic])

    run_logged(job, cmd, cwd=DATA_DIR)
    job.result["publish_mode"] = mode
    job.result["published_paths"] = [str(path) for path in media_paths]
    job.result["title"] = title[:80]
    if mode == "append":
        job.result["vid"] = vid
    job.save()


def job_burn(job, payload):
    flv_paths = normalize_path_list(payload.get("flv_paths") or payload.get("flv_path"), suffix=".flv", label="FLV")
    burned_paths = burn_many(job, flv_paths, payload.get("output_path") or "")
    job.result["source_flv_paths"] = [str(path) for path in flv_paths]
    job.result["burned_mp4_paths"] = [str(path) for path in burned_paths]
    if len(burned_paths) == 1:
        job.result["mp4_path"] = str(burned_paths[0])
    job.save()


def job_burn_upload(job, payload):
    flv_paths = normalize_path_list(payload.get("flv_paths") or payload.get("flv_path"), suffix=".flv", label="FLV")
    job.result["phase"] = "burn"
    job.save()
    burned_paths = burn_many(job, flv_paths, payload.get("output_path") or "")
    job.result["source_flv_paths"] = [str(path) for path in flv_paths]
    job.result["burned_mp4_paths"] = [str(path) for path in burned_paths]
    if len(burned_paths) == 1:
        job.result["mp4_path"] = str(burned_paths[0])
    if job.cancel_event.is_set():
        raise JobCancelled("job cancelled")
    job.result["phase"] = "upload"
    job.write_log(f"[{now_ts()}] burn complete, starting upload\n")
    job.save()
    publish_media(job, payload, burned_paths)


def job_upload(job, payload):
    values = (
        payload.get("media_paths")
        or payload.get("media_path")
        or payload.get("mp4_paths")
        or payload.get("mp4_path")
    )
    media_paths = normalize_path_list(values, suffix=MEDIA_SUFFIXES, label="video")
    publish_media(job, payload, media_paths)


def job_login(job, payload):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [BILIUP, "-u", COOKIE_FILE, "login"]
    run_logged_pty(
        job,
        cmd,
        cwd=DATA_DIR,
        timeout=600,
        input_rules=[("\u9009\u62e9\u4e00\u79cd\u767b\u5f55\u65b9\u5f0f", "\x1b[B\r")],
    )


def job_check_login(job, payload):
    cmd = [BILIUP, "-u", COOKIE_FILE, "list"]
    run_logged(job, cmd, cwd=DATA_DIR, timeout=120)


def load_recent_jobs():
    result = []
    if not JOBS_DIR.exists():
        return result
    for meta in sorted(JOBS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:12]:
        try:
            result.append(json.loads(meta.read_text(encoding="utf-8")))
        except Exception:
            continue
    return result


def command_output(cmd):
    proc = run_capture([str(part) for part in cmd])
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def scan_media(root_value):
    root = pathlib.Path(root_value or DEFAULT_SCAN_ROOT).expanduser()
    if not root.is_absolute() or not root.exists() or not root.is_dir():
        raise ValueError(f"scan root must be an existing absolute directory: {root}")

    files = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in MEDIA_SUFFIXES:
            continue
        relative_parts = path.relative_to(root).parts
        if any(part.startswith(".") for part in relative_parts):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        kind = path.suffix.lower().lstrip(".")
        item = {
            "path": str(path),
            "kind": kind,
            "size": stat.st_size,
            "size_human": human_size(stat.st_size),
            "mtime_ts": stat.st_mtime,
            "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
        }
        if kind == "flv":
            item["has_xml"] = path.with_suffix(".xml").is_file()
            item["burned_exists"] = default_burned_path(path).is_file()
        else:
            item["has_xml"] = False
            item["burned_exists"] = False
        files.append(
            item
        )
        if len(files) >= MAX_SCAN_FILES:
            break
    files.sort(key=lambda item: item["mtime_ts"], reverse=True)
    return files


class Handler(BaseHTTPRequestHandler):
    server_version = "BiliupPanel/2.0"

    def log_message(self, fmt, *args):
        return

    def unauthorized(self):
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("WWW-Authenticate", 'Basic realm="biliup-panel"')
        self.end_headers()

    def check_auth(self):
        user = os.environ.get("PANEL_USER", "")
        password = os.environ.get("PANEL_PASS", "")
        if not user or not password:
            return True
        auth = self.headers.get("Authorization", "")
        prefix = "Basic "
        if not auth.startswith(prefix):
            return False
        try:
            raw = base64.b64decode(auth[len(prefix):]).decode("utf-8")
        except Exception:
            return False
        expected = f"{user}:{password}"
        return secrets.compare_digest(raw, expected)

    def send_json(self, payload, status=HTTPStatus.OK):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_text(self, text, status=HTTPStatus.OK, content_type="text/plain; charset=utf-8"):
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_bytes(self, data, content_type, status=HTTPStatus.OK):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def read_json_body(self):
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def do_GET(self):
        if not self.check_auth():
            return self.unauthorized()
        parsed = urllib.parse.urlparse(self.path)
        try:
            if parsed.path == "/":
                return self.send_text(HTML, content_type="text/html; charset=utf-8")
            if parsed.path == "/qrcode.png":
                path = DATA_DIR / "qrcode.png"
                if not path.is_file():
                    return self.send_json({"error": "qrcode not found"}, HTTPStatus.NOT_FOUND)
                return self.send_bytes(path.read_bytes(), "image/png")
            if parsed.path == "/api/status":
                return self.send_json(
                    {
                        "biliup_version": command_output([BILIUP, "--version"]) if BILIUP.exists() else "",
                        "cookie_exists": COOKIE_FILE.is_file(),
                        "cookie_path": str(COOKIE_FILE),
                        "burner_exists": BURNER.is_file(),
                        "bind": self.server.server_address[0],
                        "port": self.server.server_address[1],
                    }
                )
            if parsed.path in {"/api/media", "/api/flvs"}:
                query = urllib.parse.parse_qs(parsed.query)
                root = query.get("root", [str(DEFAULT_SCAN_ROOT)])[0]
                return self.send_json({"files": scan_media(root)})
            if parsed.path == "/api/jobs":
                return self.send_json({"jobs": load_recent_jobs()})
            if parsed.path.startswith("/api/jobs/"):
                job_id = pathlib.PurePosixPath(parsed.path).name
                with jobs_lock:
                    job = jobs.get(job_id)
                if job:
                    return self.send_json(job.snapshot(with_log=True))
                meta = JOBS_DIR / f"{job_id}.json"
                if meta.exists():
                    data = json.loads(meta.read_text(encoding="utf-8"))
                    data["log"] = read_tail(JOBS_DIR / f"{job_id}.log")
                    return self.send_json(data)
                return self.send_json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            return self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def do_POST(self):
        if not self.check_auth():
            return self.unauthorized()
        parsed = urllib.parse.urlparse(self.path)
        try:
            payload = self.read_json_body()
            cancel_match = re.fullmatch(r"/api/jobs/([^/]+)/cancel", parsed.path)
            if cancel_match:
                job_id = cancel_match.group(1)
                with jobs_lock:
                    job = jobs.get(job_id)
                if not job:
                    return self.send_json({"error": "running job not found"}, HTTPStatus.NOT_FOUND)
                requested = job.request_cancel()
                return self.send_json(
                    {"job_id": job.id, "status": job.status, "cancel_requested": requested}
                )
            if parsed.path == "/api/login":
                job = register_job("login", job_login, payload)
            elif parsed.path == "/api/check-login":
                job = register_job("check-login", job_check_login, payload)
            elif parsed.path == "/api/burn":
                job = register_job("burn", job_burn, payload)
            elif parsed.path == "/api/burn-upload":
                job = register_job(
                    "burn-upload",
                    job_burn_upload,
                    payload,
                    reject_kinds={"upload", "burn-upload"},
                )
            elif parsed.path == "/api/upload":
                job = register_job("upload", job_upload, payload, reject_kinds={"upload", "burn-upload"})
            else:
                return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            return self.send_json({"job_id": job.id})
        except JobAlreadyRunning as exc:
            return self.send_json({"error": str(exc), "job_id": exc.job_id}, HTTPStatus.CONFLICT)
        except Exception as exc:
            return self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bind", default=os.environ.get("PANEL_BIND", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PANEL_PORT", "18088")))
    args = parser.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    JOBS_DIR.mkdir(parents=True, exist_ok=True)

    server = ThreadingHTTPServer((args.bind, args.port), Handler)
    print(f"biliup panel listening on http://{html.escape(args.bind)}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
