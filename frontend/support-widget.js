// The shop's AI support chat. Add to any shop page with
//   <script src="/static/support-widget.js"></script>
// The conversation is kept for this browser tab, so it follows the
// customer from page to page. Replies are shown as plain text (never as
// HTML); product links in them become real links. When a person on the
// team takes over, the window checks for their replies every few seconds.
// Under each AI answer the customer can say whether it helped (thumbs up
// or down); clicking the same thumb again takes the rating back.

(function () {
  const STORE_KEY = "support_chat";
  const saved = JSON.parse(sessionStorage.getItem(STORE_KEY) || "null") ||
                { id: null, messages: [], open: false, lastId: 0, waiting: false };
  let busy = false;
  let pollTimer = null;

  const style = document.createElement("style");
  style.textContent = `
    .sw-launch { position: fixed; right: 20px; bottom: 20px; z-index: 60; background: #000; color: #fff;
      border: 0; border-radius: 22px; padding: 12px 18px; font: 600 14px 'Inter', sans-serif; cursor: pointer;
      box-shadow: 0 4px 14px rgba(0,0,0,.18); }
    .sw-panel { position: fixed; right: 20px; bottom: 20px; z-index: 61; width: 420px; max-width: calc(100vw - 24px);
      height: 620px; max-height: calc(100vh - 40px); display: flex; flex-direction: column; background: #fff;
      border: 1px solid #dddddb; border-radius: 10px; box-shadow: 0 10px 34px rgba(0,0,0,.16);
      font: 14px/1.5 'Inter', sans-serif; color: #000; }
    .sw-panel[hidden], .sw-launch[hidden] { display: none; }
    .sw-panel.sw-large { width: 780px; height: calc(100vh - 40px); font-size: 16.5px; }
    .sw-panel.sw-large .sw-title { font-size: 17px; }
    .sw-panel.sw-large .sw-note, .sw-panel.sw-large .sw-msg.system, .sw-panel.sw-large .sw-msg.notice { font-size: 14px; }
    .sw-panel.sw-large .sw-who { font-size: 12.5px; }
    .sw-panel.sw-large input { font-size: 16px; }
    .sw-head { padding: 14px 16px 10px; border-bottom: 1px solid #ececea; }
    .sw-title { display: flex; align-items: center; gap: 8px; font-weight: 600; font-size: 15px; }
    .sw-new { margin-left: 4px; font: inherit; font-size: 12px; font-weight: 500; padding: 2px 8px; border-radius: 6px; border: 1px solid currentColor; background: transparent; color: inherit; cursor: pointer; opacity: .85; }
    .sw-new:hover { opacity: 1; }
    .sw-tag { font: 600 11px 'Inter', sans-serif; border: 1px solid #000; border-radius: 3px; padding: 1px 6px; }
    .sw-size { margin-left: auto; display: inline-flex; align-items: center; padding: 4px; background: none; border: 0;
               cursor: pointer; color: #5c5c5c; }
    .sw-size:hover, .sw-close:hover { color: #000; }
    .sw-close { margin-left: 4px; background: none; border: 0; font-size: 22px; line-height: 1; cursor: pointer; color: #5c5c5c; }
    .sw-note { color: #5c5c5c; font-size: 12.5px; margin-top: 3px; }
    .sw-log { flex: 1; overflow-y: auto; padding: 14px 16px; display: flex; flex-direction: column; gap: 10px; }
    .sw-msg { max-width: 85%; padding: 9px 12px; border-radius: 10px; white-space: pre-wrap; overflow-wrap: anywhere; }
    .sw-msg.assistant { background: #f3f3f1; align-self: flex-start; border-bottom-left-radius: 3px; }
    .sw-msg.customer { background: #000; color: #fff; align-self: flex-end; border-bottom-right-radius: 3px; }
    .sw-msg.system { align-self: center; background: none; color: #b3261e; font-size: 12.5px; text-align: center; }
    .sw-msg.notice { align-self: center; background: none; color: #5c5c5c; font-size: 12.5px; text-align: center; max-width: 92%; }
    .sw-msg.staff { background: #fff; border: 1px solid #000; align-self: flex-start; border-bottom-left-radius: 3px; }
    .sw-who { display: block; font-size: 11.5px; font-weight: 600; color: #5c5c5c; margin-bottom: 2px; }
    .sw-launch.has-news { background: #1b7f4b; }
    .sw-msg a { color: inherit; text-decoration: underline; }
    .sw-foot { border-top: 1px solid #ececea; padding: 10px 12px 12px; }
    .sw-row { display: flex; gap: 8px; }
    .sw-row input { flex: 1; min-width: 0; padding: 10px 12px; border: 1px solid #dddddb; border-radius: 6px; font: inherit; }
    .sw-row input:focus { outline: none; border-color: #000; }
    .sw-row button { background: #000; color: #fff; border: 0; border-radius: 6px; padding: 0 14px; font: 600 14px 'Inter', sans-serif; cursor: pointer; }
    .sw-row button:disabled { opacity: .45; cursor: default; }
    .sw-human { background: none; border: 0; padding: 0; margin-top: 8px; color: #5c5c5c; font: 12.5px 'Inter', sans-serif;
      text-decoration: underline; cursor: pointer; }
    .sw-fb { align-self: flex-start; display: flex; gap: 6px; margin-top: -4px; }
    .sw-fb button { display: grid; place-items: center; background: none; border: 1px solid #dddddb; border-radius: 12px;
      padding: 3px 9px; color: #5c5c5c; cursor: pointer; }
    .sw-fb button:hover { border-color: #000; color: #000; }
    .sw-fb button.on { background: #000; color: #fff; border-color: #000; }
    .sw-fb svg { width: 14px; height: 14px; }
    .sw-memory { margin-top: 8px; padding: 6px 10px; border-radius: 8px; background: #f5f5f3; font-size: 12.5px;
      color: #3d3d3d; display: flex; gap: 8px; align-items: flex-start; }
    .sw-memory[hidden] { display: none; }
    .sw-memory span { flex: 1; }
    .sw-forget { background: none; border: 0; padding: 0; font: inherit; color: #000; text-decoration: underline;
      cursor: pointer; white-space: nowrap; }
  `;
  document.head.appendChild(style);

  const launch = document.createElement("button");
  launch.className = "sw-launch";
  launch.type = "button";
  launch.textContent = "Questions? Ask us";
  launch.setAttribute("aria-haspopup", "dialog");

  const panel = document.createElement("section");
  panel.className = "sw-panel";
  panel.setAttribute("role", "dialog");
  panel.setAttribute("aria-label", "Chat with the store's AI assistant");
  panel.hidden = true;
  panel.innerHTML = `
    <div class="sw-head">
      <div class="sw-title"><span class="sw-name">Store assistant</span><span class="sw-tag">AI</span><button type="button" class="sw-new" title="Start a new conversation">New chat</button>
        <button class="sw-size" type="button"></button>
        <button class="sw-close" type="button" aria-label="Close chat">&times;</button></div>
      <div class="sw-note">You're chatting with an AI assistant. Ask for a person anytime.</div>
      <div class="sw-memory" hidden><span></span><button type="button" class="sw-forget">Forget</button></div>
    </div>
    <div class="sw-log" aria-live="polite"></div>
    <div class="sw-foot">
      <div class="sw-row">
        <input type="text" maxlength="1000" placeholder="Ask about a part, fitment or an order" aria-label="Your message">
        <button type="button" class="sw-send">Send</button>
      </div>
      <button type="button" class="sw-human">Talk to a person</button>
    </div>`;
  document.body.append(launch, panel);

  const log = panel.querySelector(".sw-log");
  const input = panel.querySelector("input");
  const send = panel.querySelector(".sw-send");

  function persist() { sessionStorage.setItem(STORE_KEY, JSON.stringify(saved)); }

  // Memory: a random id for this browser, kept across visits, so the assistant can remember the basics a
  // customer shared (their name, vehicle, what they were looking for). Without storage there's no memory,
  // and the chat still works.
  const VISITOR_KEY = "support_visitor";
  const visitor = (() => {
    try {
      let id = localStorage.getItem(VISITOR_KEY);
      if (!/^v_[0-9a-f]{24}$/.test(id || "")) {
        id = "v_" + [...crypto.getRandomValues(new Uint8Array(12))].map(b => b.toString(16).padStart(2, "0")).join("");
        localStorage.setItem(VISITOR_KEY, id);
      }
      return id;
    } catch { return null; }
  })();
  const memoryBar = panel.querySelector(".sw-memory");

  async function loadMemory() {
    if (!visitor) return;
    try {
      const res = await fetch("/api/support/memory", { method: "POST", headers: { "Content-Type": "application/json" },
                                                        body: JSON.stringify({ visitor_id: visitor }) });
      const data = await res.json();
      const facts = res.ok ? data.facts : [];
      memoryBar.hidden = !facts.length;
      memoryBar.querySelector("span").textContent = facts.length
        ? `Remembered on this browser for ${data.days} days: ${facts.map(f => f.text).join(" · ")}` : "";
    } catch { /* memory is a convenience: the chat works without it */ }
  }

  memoryBar.querySelector(".sw-forget").onclick = async () => {
    try {
      await fetch("/api/support/memory/forget", { method: "POST", headers: { "Content-Type": "application/json" },
                                                  body: JSON.stringify({ visitor_id: visitor }) });
      memoryBar.querySelector("span").textContent = "Forgotten. Nothing from earlier chats is kept now.";
      setTimeout(() => { memoryBar.hidden = true; }, 3000);
    } catch { /* try again later */ }
  };

   // Plain text with product links, built as elements (never as HTML):
  // "[Title](/product?sku=X)" shows the title as the link; a bare "/product?sku=X" shows "View product".
  // Markdown list markers and **bold** are tidied into plain text.
  const LINK = /(\[[^\]\n]{1,200}\]\(\/product\?sku=[A-Za-z0-9._-]+\)|\/product\?sku=[A-Za-z0-9._-]+)/;
  function bubble(role, text, who) {
    const el = document.createElement("div");
    el.className = `sw-msg ${role}`;
    if (who) {
      const label = document.createElement("span");
      label.className = "sw-who";
      label.textContent = who;
      el.appendChild(label);
    }
    const tidy = String(text)
      .replace(/^[ \t]*[*-][ \t]+/gm, "• ")        // "*   item" or "- item" -> "• item"
      .replace(/\*\*([^*\n]+)\*\*/g, "$1");          // **bold** -> bold
    for (const part of tidy.split(LINK)) {
      if (!part) continue;
      const md = part.match(/^\[([^\]]+)\]\((\/product\?sku=[A-Za-z0-9._-]+)\)$/);
      const bare = !md && /^\/product\?sku=/.test(part);
      if (md || bare) {
        let href = md ? md[2] : part;
        const tail = href.match(/[.-]+$/);           // a sentence's full stop is not part of the SKU
        if (tail) href = href.slice(0, -tail[0].length);
        const a = document.createElement("a");
        a.href = href;
        a.textContent = md ? md[1] : "View product";
        el.appendChild(a);
        if (tail && !md) el.appendChild(document.createTextNode(tail[0]));
      } else {
        el.appendChild(document.createTextNode(part));
      }
    }
    log.appendChild(el);
    log.scrollTop = log.scrollHeight;
    return el;
  }
  const staffLabel = name => `${name || "Our team"}, from our team`;

  const ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" ' +
               'stroke-linejoin="round" aria-hidden="true">';
  const THUMBS = [
    [1, "Helpful", ICON + '<path d="M7 10v12"/><path d="M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2a3.13 3.13 0 0 1 3 3.88Z"/></svg>'],
    [-1, "Not helpful", ICON + '<path d="M17 14V2"/><path d="M9 18.12 10 14H4.17a2 2 0 0 1-1.92-2.56l2.33-8A2 2 0 0 1 6.5 2H20a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-2.76a2 2 0 0 0-1.79 1.11L12 22a3.13 3.13 0 0 1-3-3.88Z"/></svg>'],
  ];

  // Thumbs under an AI answer. The rating is kept with the message, so it survives page changes.
  function addFeedback(m) {
    const row = document.createElement("div");
    row.className = "sw-fb";
    const paint = () => row.querySelectorAll("button").forEach(b => {
      const on = m.feedback === Number(b.dataset.rating);
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", String(on));
    });
    for (const [rating, label, icon] of THUMBS) {
      const b = document.createElement("button");
      b.type = "button";
      b.dataset.rating = rating;
      b.title = label;
      b.setAttribute("aria-label", label);
      b.innerHTML = icon;                    // a fixed icon, never text from a message
      b.onclick = async () => {
        const next = m.feedback === rating ? null : rating;
        try {
          const res = await fetch("/api/support/feedback", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ conversation_id: saved.id, message_id: m.id, rating: next }),
          });
          if (!res.ok) return;
          m.feedback = next;
          persist();
          paint();
        } catch { /* not saved; the customer can click again */ }
      };
      row.appendChild(b);
    }
    paint();
    log.appendChild(row);
    log.scrollTop = log.scrollHeight;
  }

  function show(m) {
    if (m.role === "staff") bubble("staff", m.text, staffLabel(m.staff_name));
    else bubble(m.role, m.text);
    if (m.role === "assistant" && m.id) addFeedback(m);    // AI answers only, not the greeting
  }

  // Already in the chat? A reply can arrive twice: in the answer to the message and in a poll that
  // ran while the assistant was still writing it.
  function known(id) {
    return Boolean(id) && saved.messages.some((m) => m.id === id);
  }

  function remember(m) {
    saved.messages.push(m);
    if (m.id) saved.lastId = Math.max(saved.lastId || 0, m.id);
    persist();
  }

  function setOpen(open) {
    saved.open = open;
    persist();
    panel.hidden = !open;
    launch.hidden = open;
    launch.setAttribute("aria-expanded", String(open));
    if (open) {
      launch.classList.remove("has-news");
      launch.textContent = "Questions? Ask us";
      input.focus();
    }
    schedulePoll();
  }

  // While a person is handling the conversation, ask for new messages every
  // 4 seconds (open or not); otherwise every 15 seconds while it's open.
  function schedulePoll() {
    clearTimeout(pollTimer);
    if (!saved.id) return;
    const every = saved.waiting ? 4000 : saved.open ? 15000 : 0;
    if (every) pollTimer = setTimeout(poll, every);
  }

  async function poll() {
    if (busy) { schedulePoll(); return; }      // a message is on its way; its answer will bring the news
    try {
      const res = await fetch(`/api/support/chat/${encodeURIComponent(saved.id)}/messages?after=${saved.lastId || 0}`);
      if (res.ok) {
        const data = await res.json();
        let news = false;
        for (const m of data.messages) {
          if (known(m.id)) continue;
          const msg = { id: m.id, role: m.role, text: m.text, staff_name: m.staff_name };
          remember(msg);
          if (m.role !== "customer") { show(msg); news = news || m.role === "staff"; }
        }
        saved.waiting = data.needs_human;
        persist();
        if (news && !saved.open) {
          launch.classList.add("has-news");
          launch.textContent = "New reply from our team";
        }
      }
    } catch { /* try again next time */ }
    schedulePoll();
  }

  async function ask(text) {
    if (busy || !text.trim()) return;
    busy = true;
    send.disabled = true;
    bubble("customer", text);
    input.value = "";
    const typing = bubble("assistant", "…");
    try {
      const res = await fetch("/api/support/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ conversation_id: saved.id, message: text, visitor_id: visitor,
          context_sku: location.pathname === "/product" ? new URLSearchParams(location.search).get("sku") : null }),
      });
      const data = await res.json().catch(() => null);     // an error page from the server isn't JSON
      typing.remove();
      if (!res.ok || !data) throw new Error((data && data.error) ||
                                            "Sorry, something went wrong on our side. Please try again in a moment.");
      saved.id = data.conversation_id;
      if (!known(data.customer_message_id)) remember({ id: data.customer_message_id, role: "customer", text });
      if (data.reply && !known(data.message_id)) {
        const reply = { id: data.message_id, role: "assistant", text: data.reply };
        remember(reply);
        show(reply);
      }
      // Tell the customer once that a person will reply here.
      if (data.notice && !saved.waiting) {
        bubble("notice", data.notice);
        remember({ role: "notice", text: data.notice });
      }
      saved.waiting = data.needs_human;
      persist();
      schedulePoll();
      loadMemory();
    } catch (e) {
      typing.remove();
      bubble("system", e.message === "Failed to fetch" ? "Can't reach the store right now. Please try again." : e.message);
    }
    busy = false;
    send.disabled = false;
    input.focus();
  }

  fetch("/api/support/config").then(r => r.json()).then(config => {
    panel.querySelector(".sw-name").textContent = config.assistant_name;
    if (!saved.messages.length) bubble("assistant", config.greeting);
  }).catch(() => {});
  for (const m of saved.messages) show(m);
  loadMemory();

  launch.onclick = () => setOpen(true);
  panel.querySelector(".sw-close").onclick = () => setOpen(false);
  // Bigger or smaller chat window, remembered in this tab (New chat keeps it too).
  const sizeButton = panel.querySelector(".sw-size");
  const icon = d => `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
    stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${d}"/></svg>`;
  function applySize() {
    const label = saved.large ? "Make the chat smaller" : "Make the chat bigger";
    panel.classList.toggle("sw-large", Boolean(saved.large));
    sizeButton.innerHTML = saved.large ? icon("M4 14h6v6M20 10h-6V4M14 10l7-7M3 21l7-7")
                                       : icon("M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7");
    sizeButton.setAttribute("aria-label", label);
    sizeButton.title = label;
  }
  sizeButton.onclick = () => { saved.large = !saved.large; persist(); applySize(); };
  applySize();
  send.onclick = () => ask(input.value);
  input.onkeydown = e => { if (e.key === "Enter") ask(input.value); };
  panel.querySelector(".sw-human").onclick = () => ask("I'd like to talk to a person, please.");
  // New chat: forget this conversation in this tab and start over with the greeting.
  const newChat = document.querySelector(".sw-new");
  if (newChat) newChat.addEventListener("click", (e) => {
    e.stopPropagation();
    sessionStorage.setItem(STORE_KEY, JSON.stringify({ messages: [], open: true, large: Boolean(saved.large) }));
    location.reload();
  });
  if (saved.open) setOpen(true);
  else schedulePoll();
})();
