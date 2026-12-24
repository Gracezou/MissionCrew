"""频道附件上传:落盘位置、回读、越界防护、执行授权目录与前端每频道独立草稿/附件保留。"""
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from missioncrew.api import create_app
from missioncrew.collab.chat import ChatEngine
from missioncrew.collab.workspace import channel_uploads_dir

WEB_JS = Path(__file__).resolve().parent.parent / "missioncrew" / "web" / "js"


def test_upload_saves_file_and_reports_local_path(seeded):
    client = TestClient(create_app())
    r = client.post("/api/chat/general/uploads",
                    params={"filename": "notes.txt"}, content=b"hello")
    assert r.status_code == 200
    data = r.json()
    assert data["name"].endswith("-notes.txt")
    assert data["size"] == 5
    assert data["is_image"] is False
    saved = Path(data["path"])
    assert saved.read_bytes() == b"hello"
    assert saved.parent == channel_uploads_dir("webshop", "general")
    # 回读接口供消息内预览与人工下载
    fetched = client.get(data["url"])
    assert fetched.status_code == 200
    assert fetched.content == b"hello"
    # 带内容 ETag + no-cache:刷新页面时消息里的图片回 304,不再整份重下
    assert fetched.headers["Cache-Control"] == "no-cache"
    cached = client.get(data["url"], headers={"If-None-Match": fetched.headers["ETag"]})
    assert cached.status_code == 304
    assert cached.content == b""


def test_upload_sanitizes_filename_and_flags_images(seeded):
    client = TestClient(create_app())
    r = client.post("/api/chat/general/uploads",
                    params={"filename": "../../evil path.png"}, content=b"\x89PNG")
    assert r.status_code == 200
    data = r.json()
    assert data["is_image"] is True
    assert "/" not in data["name"] and ".." not in data["name"]
    assert Path(data["path"]).parent == channel_uploads_dir("webshop", "general")


def test_upload_rejects_unknown_channel_and_empty_body(seeded):
    client = TestClient(create_app())
    assert client.post("/api/chat/nope/uploads", params={"filename": "a.txt"},
                       content=b"x").status_code == 404
    assert client.post("/api/chat/general/uploads", params={"filename": "a.txt"},
                       content=b"").status_code == 400


def test_download_rejects_missing_or_out_of_dir_names(seeded):
    client = TestClient(create_app())
    assert client.get("/api/chat/general/uploads/missing.txt").status_code == 404
    assert client.get(
        "/api/chat/general/uploads/%2e%2e%2fdb.sqlite3").status_code == 404


def test_uploads_dir_is_authorized_after_first_upload(seeded):
    client = TestClient(create_app())
    chat = ChatEngine(seeded)
    message = seeded.add_message("general", "human", "human", "@dev 看附件", ["dev"])
    before = chat._assemble(seeded.get_channel("general"),
                            seeded.get_role("webshop", "dev"),
                            seeded.get_backend("std-1"), message)
    uploads_path = str(channel_uploads_dir("webshop", "general"))
    assert uploads_path not in before.allowed_dirs  # 无附件时不授权空目录

    client.post("/api/chat/general/uploads",
                params={"filename": "spec.md"}, content=b"# spec")
    after = chat._assemble(seeded.get_channel("general"),
                           seeded.get_role("webshop", "dev"),
                           seeded.get_backend("std-1"), message)
    assert uploads_path in after.allowed_dirs
    assert uploads_path in after.runtime_policy.readable_paths


# 在 Node VM 里装载真实 sidebar.js。只模拟输入框、请求完成顺序和标签页存储。
_CHANNEL_DRAFTS_SCRIPT = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert").strict;
const source = fs.readFileSync(process.argv[1] + "/sidebar.js", "utf8");
const text = value => ({ nodeType: 3, nodeValue: value, textContent: value });
const storage = () => {
  const data = new Map();
  return { getItem: k => data.get(k) ?? null, setItem: (k, v) => data.set(k, v),
    removeItem: k => data.delete(k) };
};
const localStorage = storage();

function makeElement(id) {
  const el = {
    id, nodeType: 1, tagName: "DIV", dataset: {}, style: {}, childNodes: [], events: {},
    get textContent() { return this.childNodes.map(n => n.textContent).join(""); },
    set textContent(value) { this.replaceChildren(text(value)); },
    classList: { contains: name => (el.className || "").split(" ").includes(name) },
    append(...nodes) { this.childNodes.push(...nodes); },
    appendChild(n) { this.append(n); },
    replaceChildren(...nodes) { this.childNodes = nodes.flatMap(n => n.fragment ? n.childNodes : [n]); },
    addEventListener(event, fn) { this.events[event] = fn; },
    querySelector() { return null; },
    focus() { this.focused = true; },
  };
  return el;
}
function tab(sessionStorage = storage()) {
  const elements = {};
  const get = id => elements[id] ||= makeElement(id);
  const uploads = [], posted = [], revoked = [], toasts = [];
  class FakeXHR {
    constructor() { this.upload = {}; }
    open(method, url) { this.url = url; }
    setRequestHeader() {}
    send(file) { uploads.push(this); }
    abort() { this.aborted = true; this.onabort(); }
    finish(name) {
      this.status = 200;
      this.response = { name, path: "/uploads/" + name, is_image: true, url: "/images/" + name };
      this.onload();
    }
  }
  const ctx = {
    document: {
      getElementById: get, querySelector: () => null, addEventListener() {},
      createTextNode: text, createDocumentFragment: () => Object.assign(makeElement(), { fragment: true }),
      createElement: makeElement,
    },
    window: { addEventListener() {}, getSelection: () => ({ rangeCount: 0 }) },
    Node: { TEXT_NODE: 3, ELEMENT_NODE: 1 }, XMLHttpRequest: FakeXHR, AbortController,
    URL: { createObjectURL: f => "blob:" + f.name, revokeObjectURL: url => revoked.push(url) },
    localStorage, sessionStorage, currentProject: "webshop", currentTab: "chat", currentChan: null,
    runCards: new Map(), roleColor: {}, esc: String, peer: false,
    projRoles: () => [{ id: "dev" }], peerModeProject: () => ctx.peer,
    overview: { channels: [{ id: "general" }, { id: "webshop:docs" }] },
    projChannels: () => ctx.overview.channels, switchTab: name => { ctx.currentTab = name; },
    renderSidebar() {}, syncUrl() {}, expandChannelGroupOf() {}, refreshChannelTasks() {},
    holdChannelFilterFor() {}, releaseChannelFilterHold() {},
    toast: (...args) => toasts.push(args), detectSecret: s => s.includes("PRIVATE"),
    confirmSecretInMessage: async () => true,
    api: async (method, url, body) => posted.push({ url, body }),
  };
  vm.createContext(ctx);
  vm.runInContext(source, ctx);
  ctx.pollMessages = async () => {};
  const box = get("input");
  return Object.assign(ctx, {
    uploads, posted, revoked, toasts, box, chips: get("composer-attachments"), msgs: get("msgs"),
    type(...nodes) { box.replaceChildren(...nodes); box.events.input(); },
    upload: name => ctx.addChatAttachments([{ name, type: "image/png" }]),
    saved: id => JSON.parse(sessionStorage.getItem("mc.channelDraft." + id)),
  });
}

async function startFailedSend(page) {
  const original = page.api;
  let rejectSend, started;
  const ready = new Promise(resolve => { started = resolve; });
  page.api = () => new Promise((_, reject) => { rejectSend = reject; started(); });
  const pending = page.send();
  await ready;
  page.api = original;
  return async () => { rejectSend(new Error("network")); await pending; };
}

(async () => {
  const a = "general", b = "webshop:docs", p = tab();
  p.selectChannel(a);
  p.msgs.innerHTML = "history";
  p.type(text("👍 "), p.createComposerMention("dev"), text(" 看图 "));
  const uploading = p.upload("shot.png");
  p.switchTab("docs");
  p.selectChannel(a);
  assert.equal(p.currentTab, "chat");
  assert.equal(p.msgs.innerHTML, "history");
  assert.equal(p.box.textContent, "👍 @dev 看图 ");
  assert.match(p.chips.innerHTML, /shot.png/);
  assert.ok(!p.uploads[0].aborted);
  await p.send();
  assert.equal(p.posted.length, 0);

  // A 的上传不阻塞 B 发送，完成后只归入 A。切回后保留 Unicode 位置、尾空格与结构化提及。
  p.selectChannel(b);
  assert.equal(p.box.textContent, "");
  assert.ok(!p.box.focused && p.chips.hidden);
  p.type(text("第二个频道\n第二行"));
  await p.send();
  assert.equal(p.posted[0].body.content, "第二个频道\n第二行");
  assert.equal(p.saved(b), null);
  p.uploads[0].finish("shot.png");
  await uploading;
  assert.ok(p.chips.hidden);
  p.selectChannel(a);
  assert.match(p.chips.innerHTML, /images\/shot.png/);
  assert.equal(p.box.textContent, "👍 @dev 看图 ");
  assert.deepEqual(p.saved(a).mentions, [{ role_id: "dev", start: 2, end: 6 }]);
  assert.equal(p.box.childNodes[1].dataset.roleId, "dev");

  // 共享 localStorage 的另一个标签页有自己的草稿，刷新只恢复本标签页。
  const other = tab();
  other.selectChannel(a);
  assert.equal(other.box.textContent, "");
  other.type(text("另一个标签"));
  const reload = tab(p.sessionStorage);
  reload.selectChannel(a);
  assert.equal(reload.box.textContent, p.box.textContent);
  assert.match(reload.chips.innerHTML, /shot.png/);
  assert.equal(other.saved(a).content, "另一个标签");

  // 等待确认时切走不得发送，提交后切走再失败只恢复原频道的草稿。
  const delayed = p.send();
  p.selectChannel(b);
  await delayed;
  assert.equal(p.posted.length, 1);
  p.selectChannel(a);
  const fail = await startFailedSend(p);
  p.selectChannel(b);
  p.type(text("新频道内容"));
  await fail();
  assert.equal(p.box.textContent, "新频道内容");
  assert.ok(p.chips.hidden);
  p.selectChannel(a);
  assert.equal(p.box.textContent, "👍 @dev 看图");
  assert.equal(p.box.childNodes[1].dataset.roleId, "dev");
  assert.match(p.chips.innerHTML, /shot.png/);

  // 同频道失败也不能覆盖新输入，疑似密钥不写入持久化存储。
  const failHere = await startFailedSend(p);
  p.type(text("新的输入"));
  await failHere();
  assert.equal(p.box.textContent, "新的输入");
  assert.equal(p.saved(a).content, "新的输入");
  assert.match(p.chips.innerHTML, /shot.png/);
  assert.equal(typeof p.toasts.at(-1)[3], "function");
  p.type(text("PRIVATE"));
  assert.ok(!p.saved(a)?.content);
  p.selectChannel(b);
  p.selectChannel(a);
  assert.equal(p.box.textContent, "PRIVATE");

  // 删除成功后取消上传，迟到的失败不能复活草稿，也不应清除别的频道。
  const afterDelete = await startFailedSend(p);
  const doomed = p.upload("doomed.png");
  p.discardChannelDraft(a);
  await Promise.all([doomed, afterDelete()]);
  assert.ok(p.uploads[1].aborted && p.chips.hidden);
  assert.deepEqual(p.revoked, ["blob:shot.png", "blob:doomed.png"]);
  assert.equal(p.channelDraft(a), null);
  assert.equal(p.saved(a), null);
  assert.equal(p.saved(b).content, "新频道内容");

  // 主控关闭时，不把默认点名误存成手动点名；已上传附件仍会恢复。
  p.peer = true;
  localStorage.setItem("mc.stickyMentions", JSON.stringify({ [p.stickyMentionKey()]: ["dev"] }));
  p.selectChannel(b);
  p.selectChannel(a);
  const only = p.upload("only.png");
  p.uploads[2].finish("only.png");
  await only;
  assert.equal(p.saved(a).content, "");
  p.selectChannel(b);
  p.selectChannel(a);
  assert.equal(p.box.textContent, "@dev ");
  assert.ok(p.composerHoldsOnlySticky(p.box));
  assert.match(p.chips.innerHTML, /only.png/);
  p.removePendingUpload(0);
  assert.equal(p.saved(a), null);
  process.stdout.write("ok");
})().catch(e => { console.error(e); process.exitCode = 1; });
"""


def test_channel_drafts_and_attachments_survive_navigation_and_isolate_channels():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute the browser script")
    result = subprocess.run(
        [node, "-e", _CHANNEL_DRAFTS_SCRIPT, str(WEB_JS)],
        text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "ok"
