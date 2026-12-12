// The shop's AI support chat. Add to any shop page with
//   <script src="/static/support-widget.js"></script>
// or, to make the chat the page itself (the home page), put a <div id="chat-page"></div> where it goes and
//   <script src="/static/support-widget.js" data-layout="page"></script>
// The conversation is kept for this browser tab, so it follows the customer from page to page; a random
// visitor id kept in the browser lets the assistant remember the basics a customer shared (their name,
// vehicle, what they were looking for). Replies are shown as plain text (never as HTML); product links in
// them become links, and the parts they name are shown as cards. When a person on the team takes over,
// the window checks for their replies every few seconds. Under each AI answer the customer can say whether
// it helped; clicking the same thumb again takes the rating back.

(function () {
  // Page layout: the chat fills its place on the page and stays open (no floating button, no close).
  const PAGE = Boolean(document.currentScript && document.currentScript.dataset.layout === "page");
  const STORE_KEY = "support_chat";
  const saved = JSON.parse(sessionStorage.getItem(STORE_KEY) || "null") ||
                { id: null, messages: [], open: false, lastId: 0, waiting: false };
  let busy = false;
  let pollTimer = null;
  let config = { assistant_name: "Parts help", greeting: "", store_name: "" };

  // ---------------------------------------------------------------------------------------------------
  // Look: the shop's own palette (paper, ink, brass) and type (Source Serif 4, Inter, IBM Plex Mono for
  // part numbers and prices). The one bold element is the vehicle plate for a returning customer.
  // ---------------------------------------------------------------------------------------------------
  const style = document.createElement("style");
  style.textContent = `
    .sw-root { --ink: #000; --paper: #fff; --shelf: #f3f3f1; --line: #dddddb; --muted: #5c5c5c; --brass: #8c6418;
      --brass-soft: #f6efe1; --brass-light: #d9c39a; --signal: #b3261e;
      font: 14px/1.5 'Inter', system-ui, -apple-system, sans-serif; color: var(--ink); }
    .sw-root *, .sw-root *::before, .sw-root *::after { box-sizing: border-box; }
    .sw-root :focus-visible { outline: 2px solid var(--brass); outline-offset: 2px; }
    .sw-root button { font: inherit; }

    .sw-launch { position: fixed; right: 20px; bottom: 20px; z-index: 60; display: inline-flex; align-items: center;
      gap: 10px; background: var(--ink); color: #fff; border: 0; border-radius: 999px; padding: 12px 20px 12px 16px;
      font: 600 14px/1 'Inter', sans-serif; cursor: pointer; box-shadow: 0 8px 24px rgba(0,0,0,.22); }
    .sw-launch svg { width: 20px; height: 20px; }
    .sw-launch .sw-dot { display: none; width: 8px; height: 8px; border-radius: 50%; background: var(--brass-light); }
    .sw-launch.has-news .sw-dot { display: inline-block; }

    .sw-panel { position: fixed; right: 20px; bottom: 20px; z-index: 61; width: 400px; max-width: calc(100vw - 24px);
      height: 640px; max-height: calc(100vh - 40px); display: flex; flex-direction: column; background: var(--paper);
      border: 1px solid var(--ink); border-radius: 14px; overflow: hidden; box-shadow: 0 18px 48px rgba(0,0,0,.18); }
    .sw-panel[hidden], .sw-launch[hidden], .sw-root [hidden] { display: none !important; }
    .sw-panel.sw-large { width: 760px; height: calc(100vh - 40px); font-size: 15.5px; }

    .sw-head { background: var(--ink); color: #fff; padding: 14px 10px 14px 16px; display: grid;
      grid-template-columns: auto 1fr auto; gap: 12px; align-items: center; }
    .sw-mark { width: 36px; height: 36px; border: 1px solid var(--brass-light); border-radius: 8px; display: grid;
      place-items: center; font: 600 18px/1 'Source Serif 4', Georgia, serif; color: var(--brass-light); }
    .sw-title { font: 600 16px/1.25 'Source Serif 4', Georgia, serif; }
    .sw-status { font-size: 12.5px; color: #cfcfcc; display: flex; align-items: center; gap: 6px; }
    .sw-status::before { content: ""; width: 7px; height: 7px; border-radius: 50%; background: #9ccf8f; flex: none; }
    .sw-status.waiting::before { background: var(--brass-light); }
    .sw-tools { display: flex; gap: 2px; align-self: start; }
    .sw-icon { width: 32px; height: 32px; display: grid; place-items: center; background: none; border: 0;
      border-radius: 8px; color: #e6e6e3; cursor: pointer; }
    .sw-icon:hover { background: rgba(255,255,255,.14); color: #fff; }
    .sw-icon svg { width: 17px; height: 17px; }

    .sw-memory { border-bottom: 1px solid var(--line); background: var(--brass-soft); font-size: 13px; }
    .sw-memory summary { list-style: none; cursor: pointer; display: flex; align-items: center; gap: 10px;
      padding: 10px 16px; }
    .sw-memory summary::-webkit-details-marker { display: none; }
    .sw-plate { position: relative; display: inline-block; padding: 3px 15px; border: 1.5px solid var(--brass);
      border-radius: 4px; background: var(--paper); color: var(--brass); font: 500 12.5px/1.3 'IBM Plex Mono', monospace;
      letter-spacing: .02em; }
    .sw-plate::before, .sw-plate::after { content: ""; position: absolute; top: 50%; width: 4px; height: 4px;
      margin-top: -2px; border-radius: 50%; background: var(--brass); }
    .sw-plate::before { left: 5px; }
    .sw-plate::after { right: 5px; }
    .sw-who-name { font-weight: 600; }
    .sw-more { margin-left: auto; color: var(--brass); font-size: 12.5px; white-space: nowrap; }
    .sw-memory[open] .sw-more { visibility: hidden; }
    .sw-memory ul { margin: 0; padding: 0 16px 4px 32px; color: #2b2b2b; }
    .sw-memory li { margin: 2px 0; }
    .sw-memory-foot { display: flex; justify-content: space-between; gap: 12px; padding: 4px 16px 12px; color: var(--muted);
      font-size: 12px; }
    .sw-forget { background: none; border: 0; padding: 0; color: var(--ink); font-weight: 600; text-decoration: underline;
      cursor: pointer; }

    .sw-log { flex: 1; overflow-y: auto; padding: 14px 16px 10px; display: flex; flex-direction: column; gap: 4px; }
    .sw-meta { font-size: 11.5px; color: var(--muted); margin: 10px 4px 2px; }
    .sw-meta.customer { align-self: flex-end; }
    .sw-msg { max-width: 84%; padding: 9px 13px; border-radius: 16px; white-space: pre-wrap; overflow-wrap: anywhere; }
    .sw-msg.assistant { align-self: flex-start; background: var(--shelf); border-top-left-radius: 5px; }
    .sw-msg.customer { align-self: flex-end; background: var(--ink); color: #fff; border-top-right-radius: 5px; }
    .sw-msg.staff { align-self: flex-start; background: var(--paper); border: 1.5px solid var(--brass);
      border-top-left-radius: 5px; }
    .sw-msg a { color: inherit; text-decoration: underline; text-underline-offset: 2px; }
    .sw-msg.notice { align-self: center; max-width: 92%; margin: 10px 0; padding: 6px 12px; border-radius: 8px;
      background: var(--brass-soft); color: #5a4110; font-size: 12.5px; text-align: center; }
    .sw-msg.system { align-self: center; max-width: 92%; color: var(--signal); font-size: 12.5px; text-align: center; }

    .sw-part { align-self: flex-start; width: min(300px, 84%); margin: 4px 0; display: grid; grid-template-columns: 56px 1fr;
      gap: 10px; padding: 10px; border: 1px solid var(--line); border-radius: 12px; background: var(--paper);
      color: inherit; text-decoration: none; }
    .sw-part:hover { border-color: var(--ink); }
    .sw-part .ph { width: 56px; height: 56px; border-radius: 8px; background: var(--shelf); object-fit: cover; }
    .sw-part .sku { font: 500 11.5px/1.3 'IBM Plex Mono', monospace; color: var(--muted); }
    .sw-part .t { font-weight: 600; line-height: 1.3; margin: 2px 0 4px; }
    .sw-part .row { display: flex; align-items: baseline; gap: 10px; }
    .sw-part .p { font: 500 13.5px 'IBM Plex Mono', monospace; }
    .sw-part .s { font-size: 12px; color: var(--brass); }
    .sw-part .s.out { color: var(--signal); }

    .sw-typing { align-self: flex-start; display: inline-flex; gap: 4px; padding: 13px 14px; border-radius: 16px;
      border-top-left-radius: 5px; background: var(--shelf); }
    .sw-typing i { width: 6px; height: 6px; border-radius: 50%; background: #8a8a86; animation: sw-dot 1.1s infinite ease-in-out; }
    .sw-typing i:nth-child(2) { animation-delay: .15s; }
    .sw-typing i:nth-child(3) { animation-delay: .3s; }
    @keyframes sw-dot { 0%, 70%, 100% { opacity: .35; transform: none; } 35% { opacity: 1; transform: translateY(-3px); } }

    .sw-fb { align-self: flex-start; display: flex; gap: 2px; margin: 0 0 4px 2px; }
    .sw-fb button { display: grid; place-items: center; width: 30px; height: 26px; background: none; border: 1px solid transparent;
      border-radius: 7px; color: #8a8a86; cursor: pointer; }
    .sw-fb button:hover { color: var(--ink); border-color: var(--line); }
    .sw-fb button.on { color: #fff; background: var(--ink); }
    .sw-fb svg { width: 14px; height: 14px; }

    .sw-starts { display: flex; flex-wrap: wrap; gap: 6px; padding: 0 16px 10px; }
    .sw-start { border: 1px solid var(--line); background: var(--paper); border-radius: 999px; padding: 6px 12px;
      font-size: 13px; font-weight: 500; cursor: pointer; }
    .sw-start:hover { border-color: var(--ink); }

    .sw-foot { border-top: 1px solid var(--line); padding: 10px 12px 12px; }
    .sw-compose { display: flex; align-items: flex-end; gap: 8px; border: 1px solid #c9c9c5; border-radius: 12px;
      padding: 5px 5px 5px 12px; background: var(--paper); }
    .sw-compose:focus-within { border-color: var(--ink); box-shadow: 0 0 0 3px rgba(140,100,24,.18); }
    .sw-compose textarea:focus-visible { outline: none; }          /* the box around it shows the focus */
    .sw-compose textarea { flex: 1; min-height: 36px; max-height: 128px; padding: 8px 0; border: 0; outline: 0; resize: none;
      background: transparent; font: inherit; color: inherit; line-height: 1.4; }
    .sw-send { flex: none; width: 36px; height: 36px; display: grid; place-items: center; border: 0; border-radius: 9px;
      background: var(--ink); color: #fff; cursor: pointer; }
    .sw-send:disabled { opacity: .3; cursor: default; }
    .sw-send svg { width: 18px; height: 18px; }
    .sw-fine { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin: 8px 2px 0;
      font-size: 12px; color: var(--muted); }
    .sw-human { background: none; border: 0; padding: 0; color: var(--ink); font-weight: 600; font-size: 12.5px;
      text-decoration: underline; text-underline-offset: 2px; cursor: pointer; white-space: nowrap; }

    @media (max-width: 520px) {
      .sw-panel, .sw-panel.sw-large { right: 0; bottom: 0; top: 0; left: 0; width: 100%; max-width: none; height: 100%;
        max-height: none; border: 0; border-radius: 0; padding-bottom: env(safe-area-inset-bottom); }
      .sw-head { padding-top: calc(14px + env(safe-area-inset-top)); }
      .sw-size { display: none; }
      .sw-launch { right: 14px; bottom: calc(14px + env(safe-area-inset-bottom)); }
      .sw-compose textarea { font-size: 16px; }
    }

    .sw-root.sw-page { height: 100%; }
    .sw-page .sw-launch { display: none !important; }
    .sw-page .sw-panel, .sw-page .sw-panel.sw-large { position: relative; inset: auto; z-index: auto; width: 100%;
      max-width: 860px; height: 100%; max-height: none; margin: 0 auto; font-size: 15.5px;
      box-shadow: 0 10px 32px rgba(0,0,0,.08); }
    .sw-page .sw-size, .sw-page .sw-close { display: none; }
    @media (prefers-reduced-motion: reduce) { .sw-typing i { animation: none; opacity: .7; } }
  `;
  document.head.appendChild(style);

  const SVG = (d, extra = "") => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
    stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" ${extra}>${d}</svg>`;
  const ICONS = {
    chat: SVG('<path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12Z"/>'),
    close: SVG('<path d="M18 6 6 18M6 6l12 12"/>'),
    fresh: SVG('<path d="M3 12a9 9 0 0 1 15.5-6.2L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-15.5 6.2L3 16"/><path d="M3 21v-5h5"/>'),
    grow: SVG('<path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/>'),
    shrink: SVG('<path d="M4 14h6v6M20 10h-6V4M14 10l7-7M3 21l7-7"/>'),
    send: SVG('<path d="M5 12h14M13 6l6 6-6 6"/>'),
  };

  const root = document.createElement("div");
  root.className = "sw-root";
  root.innerHTML = `
    <button class="sw-launch" type="button" aria-haspopup="dialog">${ICONS.chat}<span class="sw-launch-text">Parts help</span><span class="sw-dot"></span></button>
    <section class="sw-panel" role="dialog" aria-label="Chat with the store's parts assistant" hidden>
      <div class="sw-head">
        <div class="sw-mark" aria-hidden="true">P</div>
        <div><div class="sw-title">Parts help</div>
          <div class="sw-status" role="status">AI replies right away</div></div>
        <div class="sw-tools">
          <button class="sw-icon sw-new" type="button" title="Start a new conversation" aria-label="Start a new conversation">${ICONS.fresh}</button>
          <button class="sw-icon sw-size" type="button"></button>
          <button class="sw-icon sw-close" type="button" title="Close" aria-label="Close chat">${ICONS.close}</button>
        </div>
      </div>
      <details class="sw-memory" hidden>
        <summary><span class="sw-plate" hidden></span><span class="sw-who-name"></span><span class="sw-more">What we remember</span></summary>
        <ul></ul>
        <div class="sw-memory-foot"><span class="sw-memory-days"></span><button type="button" class="sw-forget">Forget all</button></div>
      </details>
      <div class="sw-log" aria-live="polite"></div>
      <div class="sw-starts" hidden>
        <button type="button" class="sw-start" data-fill="I'm looking for a part for my ">Find a part for my machine</button>
        <button type="button" class="sw-start" data-send="Where's my order?">Where's my order?</button>
        <button type="button" class="sw-start" data-send="How do returns and refunds work?">Returns and refunds</button>
      </div>
      <div class="sw-foot">
        <div class="sw-compose">
          <textarea rows="1" maxlength="1000" placeholder="Ask about a part, fitment or an order" aria-label="Your message"></textarea>
          <button type="button" class="sw-send" aria-label="Send">${ICONS.send}</button>
        </div>
        <div class="sw-fine"><span>AI answers can be wrong. Check fitment before you order.</span>
          <button type="button" class="sw-human">Talk to a person</button></div>
      </div>
    </section>`;
  if (PAGE) root.classList.add("sw-page");
  (PAGE && document.getElementById("chat-page") || document.body).append(root);

  const launch = root.querySelector(".sw-launch");
  const panel = root.querySelector(".sw-panel");
  const log = root.querySelector(".sw-log");
  const input = root.querySelector("textarea");
  const send = root.querySelector(".sw-send");
  const statusLine = root.querySelector(".sw-status");
  const starts = root.querySelector(".sw-starts");

  function persist() { sessionStorage.setItem(STORE_KEY, JSON.stringify(saved)); }

  // ---------------------------------------------------------------------------------------------------
  // Memory: a random id for this browser, kept across visits. Without storage there's no memory, and the
  // chat still works.
  // ---------------------------------------------------------------------------------------------------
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
  const memoryBox = root.querySelector(".sw-memory");

  async function loadMemory() {
    if (!visitor) return;
    try {
      const res = await fetch("/api/support/memory", { method: "POST", headers: { "Content-Type": "application/json" },
                                                        body: JSON.stringify({ visitor_id: visitor }) });
      const data = await res.json();
      const facts = res.ok ? data.facts : [];
      memoryBox.hidden = !facts.length;
      if (!facts.length) return;
      const vehicle = facts.find(f => f.kind === "vehicle") || facts.find(f => f.kind === "vehicle_mentioned");
      const name = facts.find(f => f.kind === "name");
      const plate = memoryBox.querySelector(".sw-plate");
      plate.hidden = !vehicle;
      plate.textContent = vehicle ? vehicle.fact : "";
      plate.title = vehicle ? (vehicle.kind === "vehicle" ? "Your vehicle" : "A vehicle you asked about") : "";
      memoryBox.querySelector(".sw-who-name").textContent = name ? name.fact : (vehicle ? "" : "From earlier chats");
      const list = memoryBox.querySelector("ul");
      list.replaceChildren(...facts.map(f => Object.assign(document.createElement("li"), { textContent: f.text })));
      memoryBox.querySelector(".sw-memory-days").textContent = `Kept on this browser for ${data.days} days.`;
    } catch { /* memory is a convenience: the chat works without it */ }
  }

  memoryBox.querySelector(".sw-forget").onclick = async () => {
    try {
      await fetch("/api/support/memory/forget", { method: "POST", headers: { "Content-Type": "application/json" },
                                                  body: JSON.stringify({ visitor_id: visitor }) });
      memoryBox.open = false;
      memoryBox.hidden = true;
      bubble("notice", "Forgotten. Nothing from earlier chats is kept now.");
    } catch { /* try again later */ }
  };

  // ---------------------------------------------------------------------------------------------------
  // Messages. Plain text with product links, built as elements (never as HTML): "[Title](/product?sku=X)"
  // shows the title as the link; a bare "/product?sku=X" shows "View part". Markdown list markers and
  // **bold** are tidied into plain text. The parts a reply links to follow it as cards.
  // ---------------------------------------------------------------------------------------------------
  const LINK = /(\[[^\]\n]{1,200}\]\(\/product\?sku=[A-Za-z0-9._-]+\)|\/product\?sku=[A-Za-z0-9._-]+)/;
  const SKUS = /\/product\?sku=([A-Za-z0-9._-]+?)(?=[.-]*(?:[)\s]|$))/g;
  let lastRole = null;

  const clock = at => at ? new Date(at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) : "";
  const staffLabel = name => `${name || "Our team"}, from our team`;

  function meta(role, label, at) {
    if (role === lastRole || role === "notice" || role === "system") return;
    lastRole = role;
    const el = document.createElement("div");
    el.className = `sw-meta ${role}`;
    el.textContent = [label, clock(at)].filter(Boolean).join(", ");
    log.appendChild(el);
  }

  function bubble(role, text, who, at) {
    if (role !== "notice" && role !== "system") {
      meta(role, who || (role === "customer" ? "You" : `${config.assistant_name} (AI)`), at);
    }
    const el = document.createElement("div");
    el.className = `sw-msg ${role}`;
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
        if (PAGE) {                                   // the page's chat has no product pages: the name only
          if (md) el.appendChild(document.createTextNode(md[1]));
        } else {
          const a = document.createElement("a");
          a.href = href;
          a.textContent = md ? md[1] : "View part";
          el.appendChild(a);
        }
        if (tail && !md) el.appendChild(document.createTextNode(tail[0]));
      } else {
        el.appendChild(document.createTextNode(part));
      }
    }
    log.appendChild(el);
    if (role === "assistant" || role === "staff") partCards(text);
    log.scrollTop = log.scrollHeight;
    return el;
  }

  // The parts a reply links to, as cards with the price and stock from the shop (at most three).
  const parts = new Map();
  function partCards(text) {
    const skus = [...new Set([...String(text).matchAll(SKUS)].map(m => m[1]))].slice(0, 3);
    for (const sku of skus) {
      const card = document.createElement(PAGE ? "div" : "a");
      card.className = "sw-part";
      if (!PAGE) card.href = `/product?sku=${encodeURIComponent(sku)}`;
      card.hidden = true;
      log.appendChild(card);
      if (!parts.has(sku)) parts.set(sku, fetch(`/api/products/${encodeURIComponent(sku)}`).then(r => r.ok ? r.json() : null).catch(() => null));
      parts.get(sku).then(p => {
        if (!p) { card.remove(); return; }
        const photo = (p.images || [])[0];
        const ph = document.createElement(photo ? "img" : "div");
        ph.className = "ph";
        if (photo) {
          ph.src = photo; ph.alt = ""; ph.loading = "lazy";
          ph.onerror = () => { const blank = document.createElement("div"); blank.className = "ph"; ph.replaceWith(blank); };
        }
        const body = document.createElement("div");
        const stock = Number(p.inventory_qty || 0);
        body.innerHTML = `<div class="sku"></div><div class="t"></div><div class="row"><span class="p"></span><span class="s"></span></div>`;
        body.querySelector(".sku").textContent = p.sku;
        body.querySelector(".t").textContent = p.title;
        body.querySelector(".p").textContent = p.price == null ? "" : `$${Number(p.price).toFixed(2)}`;
        const s = body.querySelector(".s");
        s.textContent = stock > 0 ? `In stock, ${stock} left` : "Out of stock";
        s.classList.toggle("out", stock <= 0);
        card.replaceChildren(ph, body);
        card.setAttribute("aria-label", `${p.title}, ${s.textContent}`);
        card.hidden = false;
        log.scrollTop = log.scrollHeight;
      });
    }
  }

  const THUMBS = [
    [1, "Helpful", SVG('<path d="M7 10v12"/><path d="M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2a3.13 3.13 0 0 1 3 3.88Z"/>')],
    [-1, "Not helpful", SVG('<path d="M17 14V2"/><path d="M9 18.12 10 14H4.17a2 2 0 0 1-1.92-2.56l2.33-8A2 2 0 0 1 6.5 2H20a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-2.76a2 2 0 0 0-1.79 1.11L12 22a3.13 3.13 0 0 1-3-3.88Z"/>')],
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
    if (m.role === "staff") bubble("staff", m.text, staffLabel(m.staff_name), m.at);
    else bubble(m.role, m.text, null, m.at);
    if (m.role === "assistant" && m.id) addFeedback(m);    // AI answers only, not the greeting
  }
  // Already in the chat? A reply can arrive twice: in the answer to the message and in a poll that
  // ran while the assistant was still writing it.
  function known(id) {
    return Boolean(id) && saved.messages.some((m) => m.id === id);
  }
  function remember(m) {
    if (!m.at) m.at = Date.now();
    saved.messages.push(m);
    if (m.id) saved.lastId = Math.max(saved.lastId || 0, m.id);
    persist();
  }

  function paintStatus() {
    statusLine.classList.toggle("waiting", Boolean(saved.waiting));
    statusLine.textContent = saved.waiting ? "A person will reply here" : "AI replies right away";
  }
  function paintStarts() {
    starts.hidden = saved.messages.some(m => m.role === "customer");
  }

  function setOpen(open) {
    if (PAGE) open = true;          // the page's chat doesn't close
    saved.open = open;
    persist();
    panel.hidden = !open;
    launch.hidden = open;
    launch.setAttribute("aria-expanded", String(open));
    if (open) {
      launch.classList.remove("has-news");
      launch.querySelector(".sw-launch-text").textContent = "Parts help";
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
          const msg = { id: m.id, role: m.role, text: m.text, staff_name: m.staff_name,
                        at: m.created_at ? Date.parse(m.created_at.replace(" ", "T")) || Date.now() : Date.now() };
          remember(msg);
          if (m.role !== "customer") { show(msg); news = news || m.role === "staff"; }
        }
        saved.waiting = data.needs_human;
        persist();
        paintStatus();
        if (news && !saved.open) {
          launch.classList.add("has-news");
          launch.querySelector(".sw-launch-text").textContent = "New reply from our team";
        }
      }
    } catch { /* try again next time */ }
    schedulePoll();
  }

  function typing() {
    const el = document.createElement("div");
    el.className = "sw-typing";
    el.setAttribute("aria-label", "The assistant is writing");
    el.innerHTML = "<i></i><i></i><i></i>";
    log.appendChild(el);
    log.scrollTop = log.scrollHeight;
    return el;
  }

  function fit() {
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 128)}px`;
    send.disabled = busy || !input.value.trim();
  }

  async function ask(text) {
    if (busy || !text.trim()) return;
    busy = true;
    bubble("customer", text, null, Date.now());
    input.value = "";
    fit();
    starts.hidden = true;
    const dots = typing();
    try {
      const res = await fetch("/api/support/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ conversation_id: saved.id, message: text, visitor_id: visitor,
          context_sku: location.pathname === "/product" ? new URLSearchParams(location.search).get("sku") : null }),
      });
      const data = await res.json().catch(() => null);     // an error page from the server isn't JSON
      dots.remove();
      if (!res.ok || !data) throw new Error((data && data.error) ||
                                            "Something went wrong on our side. Try again in a moment.");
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
      paintStatus();
      schedulePoll();
      loadMemory();
    } catch (e) {
      dots.remove();
      bubble("system", e.message === "Failed to fetch" ? "Can't reach the store right now. Check your connection and try again." : e.message);
    }
    busy = false;
    fit();
    input.focus();
  }

  // ---------------------------------------------------------------------------------------------------
  // Start-up and controls
  // ---------------------------------------------------------------------------------------------------
  fetch("/api/support/config").then(r => r.json()).then(c => {
    config = { ...config, ...c };
    root.querySelector(".sw-title").textContent = config.assistant_name;
    root.querySelector(".sw-mark").textContent = (config.store_name || config.assistant_name || "P").trim().charAt(0).toUpperCase();
    if (!saved.messages.length) bubble("assistant", config.greeting, `${config.assistant_name} (AI)`);
  }).catch(() => {});
  for (const m of saved.messages) show(m);
  paintStatus();
  paintStarts();
  loadMemory();

  launch.onclick = () => setOpen(true);
  root.querySelector(".sw-close").onclick = () => setOpen(false);
  panel.addEventListener("keydown", e => { if (e.key === "Escape") setOpen(false); });
  // Bigger or smaller chat window, remembered in this tab (a new conversation keeps it too).
  const sizeButton = root.querySelector(".sw-size");
  function applySize() {
    const label = saved.large ? "Make the chat smaller" : "Make the chat bigger";
    panel.classList.toggle("sw-large", Boolean(saved.large));
    sizeButton.innerHTML = saved.large ? ICONS.shrink : ICONS.grow;
    sizeButton.setAttribute("aria-label", label);
    sizeButton.title = label;
  }
  sizeButton.onclick = () => { saved.large = !saved.large; persist(); applySize(); };
  applySize();
  send.onclick = () => ask(input.value);
  input.addEventListener("input", fit);
  input.addEventListener("keydown", e => {
    // Enter sends, Shift+Enter starts a new line; Enter that confirms an input method's word (Chinese,
    // Japanese) doesn't send.
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      ask(input.value);
    }
  });
  root.querySelector(".sw-human").onclick = () => ask("I'd like to talk to a person, please.");
  starts.querySelectorAll(".sw-start").forEach(b => {
    b.onclick = () => {
      if (b.dataset.send) { ask(b.dataset.send); return; }
      input.value = b.dataset.fill;
      fit();
      input.focus();
      input.setSelectionRange(input.value.length, input.value.length);
    };
  });
  // New conversation: forget this one in this tab and start over with the greeting (memory stays).
  root.querySelector(".sw-new").addEventListener("click", (e) => {
    e.stopPropagation();
    sessionStorage.setItem(STORE_KEY, JSON.stringify({ messages: [], open: true, large: Boolean(saved.large) }));
    location.reload();
  });
  fit();
  // ?ask=... in the address (the presentation's demo links): open the chat with the question filled in, ready to
  // send with Enter. The address is tidied, so a reload doesn't fill it in again.
  const asked = new URLSearchParams(location.search).get("ask");
  if (asked) {
    const url = new URL(location.href);
    url.searchParams.delete("ask");
    history.replaceState(null, "", url.pathname + url.search + url.hash);
    saved.open = true;
    setTimeout(() => { input.value = asked.slice(0, 1000); fit(); input.focus(); }, 0);
  }
  if (saved.open || PAGE) setOpen(true);
  else schedulePoll();
})();
