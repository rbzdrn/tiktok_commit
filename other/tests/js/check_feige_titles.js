// 用最小假 DOM 验证注入脚本的取标题逻辑：未读角标 [title="1"] 必须被跳过。
// 运行：node tests/js/check_feige_titles.js
const path = require("path");
const fs = require("fs");
const vm = require("vm");

const bridgePath = path.join(__dirname, "..", "..", "Channel", "douyin", "feige_bridge.py");
const py = fs.readFileSync(bridgePath, "utf8");

function extract(name) {
  const re = new RegExp('^' + name + ' = """([\\s\\S]*?)"""', "m");
  const m = py.match(re);
  if (!m) throw new Error("missing JS const: " + name);
  // Python 三引号字符串里的 `\\d`/`\\s` 在运行时才变成 `\d`/`\s`，
  // 这里把双反斜杠还原成单反斜杠，否则拿到的是字面量 `\\d`，正则永不该匹配。
  return m[1].replace(/\\\\/g, "\\");
}

// 极简元素桩：支持 getAttribute / querySelectorAll / textContent / click
function el(attrs = {}, children = [], text = "") {
  return {
    attrs,
    children,
    textContent: text,
    className: "",
    clicked: false,
    getAttribute(k) {
      return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null;
    },
    querySelectorAll(sel) {
      const keys = sel.split(",").map((s) => s.trim());
      return children.filter((c) => keys.some((k) => c._matches(k)));
    },
    click() {
      this.clicked = true;
    },
    _matches(sel) {
      if (sel === "[title]") return this.getAttribute("title") != null;
      if (sel === ".auxo-badge" || sel === ".auxo-badge sup, .auxo-badge") return false;
      return false;
    },
  };
}

// 未读角标 / 纯红点 / 等待计时都必须被识别成「买家在等」。
const dotOnly = el({}, [], "");          // 纯红点：无文字
dotOnly._matches = (sel) => sel === ".auxo-badge";
const numBadge = el({}, [], "2");
numBadge._matches = (sel) => sel === ".auxo-badge";

function convWith(children, text) {
  const nameEl = el({ title: "用户5064311041567" }, [], "用户5064311041567");
  return el({ "data-qa-id": "qa-conversation-chat-item" }, [...children, nameEl], text);
}

function listFor(item) {
  const ctx2 = {
    document: {
      querySelectorAll: (sel) =>
        sel === '[data-qa-id="qa-conversation-chat-item"]' ? [item] : [],
      querySelector: () => null,
    },
    location: { href: "https://im.jinritemai.com/pc_seller_v2/main/workspace" },
    console,
  };
  vm.createContext(ctx2);
  return vm.runInContext("(" + extract("JS_LIST_CONVS") + ")", ctx2);
}

const cases = [
  ["纯红点（无数字）", convWith([dotOnly], "用户5064311041567 你好"), 1],
  ["数字角标 2", convWith([numBadge], "用户5064311041567 在吗"), 2],
  ["无角标无计时", convWith([], "用户5064311041567 已读"), 0],
  ["等待计时 136秒后超时", convWith([], "用户5064311041567 136秒后超时"), 1],
];

for (const [label, item, want] of cases) {
  const got = listFor(item)().find((c) => c.title === "用户5064311041567");
  if (!got || got.unread !== want) {
    console.error(`FAIL unread ${label}: expected ${want}, got ${JSON.stringify(got && got.unread)}`);
    process.exit(1);
  }
  console.log(`OK unread ${label}: ${got.unread}`);
}

for (const constName of ["JS_LIST_CONVS", "JS_CLICK_CONV"]) {
  const src = extract(constName);
  // 会话项里，角标 [title="1"] 排在会话名之前（真实 DOM 顺序）
  const badge = el({ title: "1" }, [], "1");
  const nameEl = el({ title: "用户5064311041567" }, [], "用户5064311041567");
  const item = el({ "data-qa-id": "qa-conversation-chat-item" }, [badge, nameEl], "用户5064311041567 亲，…");
  const ctx = {
    document: {
      querySelectorAll: (sel) =>
        sel === '[data-qa-id="qa-conversation-chat-item"]' ? [item] : [],
      querySelector: () => null,
      body: { innerText: "" },
    },
    location: { href: "https://im.jinritemai.com/pc_seller_v2/main/workspace" },
    console,
  };
  vm.createContext(ctx);
  const fn = vm.runInContext("(" + src + ")", ctx);
  if (constName === "JS_LIST_CONVS") {
    const out = fn();
    const title = out[0] && out[0].title;
    if (title !== "用户5064311041567") {
      console.error(`FAIL ${constName}: expected 用户5064311041567, got ${JSON.stringify(title)}`);
      process.exit(1);
    }
    console.log(`OK ${constName}: title=${title}`);
  } else {
    const hit = fn("用户5064311041567");
    if (hit !== true) {
      console.error(`FAIL ${constName}: conversation name not clickable`);
      process.exit(1);
    }
    if (fn("1") !== false) {
      console.error(`FAIL ${constName}: badge title "1" must not match a conversation`);
      process.exit(1);
    }
    console.log(`OK ${constName}: clicks by conversation name, ignores badge`);
  }
}
