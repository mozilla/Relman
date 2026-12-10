// Save reddit .json pages opened by the reddit-triage skill, then close the tab.
// Only URLs carrying relman_export=1 are touched, so normal browsing is unaffected.
// The download goes through the browser, so it carries the user's Reddit session.

const MARKER = "relman_export";
const handled = new Set(); // tab ids already being saved
const pending = new Map(); // download id -> tab id

function fileNameFor(url) {
  const u = new URL(url);
  const sort = u.searchParams.get("sort") || "default";
  let m = u.pathname.match(/\/comments\/([a-z0-9]+)/i);
  if (m) {
    return `${m[1]}-${sort}.json`;
  }
  m = u.pathname.match(/^\/r\/([^/]+)\/(new|hot|top|rising|search)\b/i);
  if (m) {
    const q = u.searchParams.get("q");
    const tail = q ? `-${q.replace(/[^\w.-]+/g, "_").slice(0, 40)}` : "";
    return `${m[1]}-${m[2]}${tail}.json`;
  }
  return `reddit-${Date.now()}.json`;
}

browser.tabs.onUpdated.addListener(
  async (tabId, changeInfo, tab) => {
    if (changeInfo.status !== "complete" || handled.has(tabId)) {
      return;
    }
    let u;
    try {
      u = new URL(tab.url);
    } catch {
      return;
    }
    if (u.searchParams.get(MARKER) !== "1" || !u.pathname.endsWith(".json")) {
      return;
    }
    handled.add(tabId);
    try {
      const id = await browser.downloads.download({
        url: tab.url,
        filename: `reddit-export/${fileNameFor(tab.url)}`,
        conflictAction: "overwrite",
        saveAs: false,
      });
      pending.set(id, tabId);
    } catch (e) {
      // Leave the tab open so the user can see what happened.
      console.error("reddit export failed", tab.url, e);
      handled.delete(tabId);
    }
  },
  { urls: ["*://*.reddit.com/*"], properties: ["status"] }
);

browser.downloads.onChanged.addListener(delta => {
  if (!pending.has(delta.id) || !delta.state) {
    return;
  }
  const tabId = pending.get(delta.id);
  if (delta.state.current === "complete") {
    pending.delete(delta.id);
    handled.delete(tabId);
    browser.downloads.search({ id: delta.id }).then(async ([item]) => {
      const blocked = !item || item.fileSize === 0 || /html/i.test(item.mime || "");
      if (blocked) {
        // Reddit served a block or login page: delete the file and leave the tab open
        // so the user can see it, and the waiting side reports it as missing.
        await browser.downloads.removeFile(delta.id).catch(() => {});
      } else {
        browser.tabs.remove(tabId).catch(() => {});
      }
      browser.downloads.erase({ id: delta.id }); // drop the Downloads list entry
    });
  } else if (delta.state.current === "interrupted") {
    pending.delete(delta.id);
    handled.delete(tabId);
  }
});

browser.tabs.onRemoved.addListener(tabId => handled.delete(tabId));
