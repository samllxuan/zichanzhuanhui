"use strict";

const layout = document.querySelector(".rework-layout");
async function refreshCounts() {
  if (document.hidden || document.querySelector("dialog[open], details[open], #copy-manifest:disabled") ||
      document.getElementById("drama-search")?.value || document.querySelector("#manual-copy:not([hidden])")) return;
  const url = new URL(location.href);
  url.searchParams.set("poll","1");
  try {
    const response = await fetch(url,{cache:"no-store",headers:{Accept:"application/json"}});
    if (response.ok && response.headers.get("content-type")?.includes("application/json")) {
      const state = await response.json();
      if (state.watch !== layout.dataset.watch && !document.querySelector("details[open], dialog[open], textarea:focus")) location.reload();
    }
  } catch { /* The next visible check retries. */ }
}
setInterval(refreshCounts,30000);

const search = document.getElementById("drama-search");
search?.addEventListener("input", () => {
  const term = search.value.trim().normalize("NFKC").toLocaleLowerCase();
  let matches = 0;
  for (const item of document.querySelectorAll(".drama-list li")) {
    item.hidden = !item.dataset.title.normalize("NFKC").toLocaleLowerCase().includes(term);
    if (!item.hidden) matches++;
  }
  document.getElementById("search-empty").hidden = matches > 0;
});

const copyButton = document.getElementById("copy-manifest");
async function currentManifest() {
  for (let attempt = 0; attempt < 8; attempt++) {
    const response = await fetch(copyButton.dataset.url, {
      method: "POST", cache: "no-store", headers: {Accept: "application/json"},
      body: new URLSearchParams({csrf: copyButton.dataset.csrf, digest: copyButton.dataset.digest})
    });
    if (response.status === 202) {
      await new Promise(resolve => setTimeout(resolve, 1200));
      continue;
    }
    if (response.redirected) throw new Error("登录已过期，请重新登录后复制。");
    if (response.status === 409) {
      document.getElementById("refresh-manifest").hidden = false;
      throw new Error("审核意见或图片版本已更新，请刷新清单后再复制。");
    }
    if (!response.ok) throw new Error("无法核对正式服目录，请稍后再试。");
    const manifest = await response.json();
    if (!manifest.count || manifest.digest !== copyButton.dataset.digest) {
      document.getElementById("refresh-manifest").hidden = false;
      throw new Error("审核意见或图片版本已更新，请刷新清单后再复制。");
    }
    return manifest;
  }
  throw new Error("正式服目录仍在同步，请稍后再点复制。");
}

copyButton?.addEventListener("click", async () => {
  const status = document.getElementById("copy-status");
  const manual = document.getElementById("manual-copy");
  manual.hidden = true;
  status.textContent = "正在核对整剧清单…";
  copyButton.disabled = true;
  const checked = currentManifest();
  // Start the clipboard operation during the click gesture, including on Safari.
  let clipboardResult;
  if (window.ClipboardItem && navigator.clipboard?.write) {
    const content = checked.then(m => new Blob([m.text], {type: "text/plain"}));
    content.catch(() => {});
    try {
      clipboardResult = navigator.clipboard.write([new ClipboardItem({"text/plain": content})])
        .then(() => true, () => false);
    } catch { clipboardResult = false; }
  }
  try {
    const manifest = await checked;
    let copied = await clipboardResult;
    if (!copied && navigator.clipboard?.writeText) {
      try { await navigator.clipboard.writeText(manifest.text); copied = true; } catch { /* manual fallback */ }
    }
    if (!copied) {
      const field = manual.querySelector("textarea");
      field.value = manifest.text;
      manual.hidden = false;
      field.focus();
      field.select();
      try { copied = document.execCommand("copy"); } catch { /* keep the selected text visible */ }
      manual.hidden = Boolean(copied);
    }
    status.textContent = copied ? "已复制 " + manifest.count + " 张图的修改意见，可粘贴给 Codex。" :
      "浏览器未允许自动复制，完整清单已选中。";
  } catch (error) {
    status.textContent = error instanceof TypeError ? "网络连接失败，请再试一次。" : error.message;
  } finally {
    copyButton.disabled = false;
  }
});
