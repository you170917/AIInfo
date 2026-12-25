/* AI Daily Web/H5 前端（无构建依赖，原生 ES2020） */
(() => {
  "use strict";

  const CONFIGURED_API = String(window.AI_DAILY_API_BASE || "").trim();
  const QUERY_API = (() => {
    try {
      return new URLSearchParams(location.search).get("api") || "";
    } catch {
      return "";
    }
  })();
  const API_BASE = (CONFIGURED_API || QUERY_API).replace(/\/+$/, "");
  const PAGE_SIZE = 20;
  const FAV_KEY = "ai_daily_favs_v1";

  const app = document.getElementById("app");
  const topSlot = document.getElementById("topbar-slot");
  const drawer = document.getElementById("drawer");
  const backdrop = document.getElementById("drawer-backdrop");
  const toastEl = document.getElementById("toast");
  const lightbox = document.getElementById("lightbox");
  const lightboxImg = document.getElementById("lightbox-img");

  // ------------------------------------------------------------------ icons
  const ICONS = {
    more: '<svg viewBox="0 0 24 24" width="20" height="20" fill="currentColor"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>',
    target: '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="2.2" fill="currentColor" stroke="none"/></svg>',
    back: '<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 5l-7 7 7 7"/></svg>',
    share: '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 15V4"/><path d="M8 7.5L12 3.5l4 4"/><path d="M5 12v6.5A1.5 1.5 0 006.5 20h11a1.5 1.5 0 001.5-1.5V12"/></svg>',
    bookmark: '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"><path d="M6.5 3.5h11a1 1 0 011 1V21l-6.5-4.2L5.5 21V4.5a1 1 0 011-1z"/></svg>',
    bookmarkFilled: '<svg viewBox="0 0 24 24" width="20" height="20" fill="currentColor" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"><path d="M6.5 3.5h11a1 1 0 011 1V21l-6.5-4.2L5.5 21V4.5a1 1 0 011-1z"/></svg>',
    link: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M10.5 13.5a4 4 0 005.66 0l3-3a4 4 0 10-5.66-5.66l-1.2 1.2"/><path d="M13.5 10.5a4 4 0 00-5.66 0l-3 3a4 4 0 105.66 5.66l1.2-1.2"/></svg>',
  };

  // ------------------------------------------------------------------ state
  const state = {
    route: "feed",
    feed: {
      items: [],
      cursor: null,
      hasMore: true,
      tag: "",
      loading: false,
      loaded: false,
      scrollY: 0,
      requestId: 0,
    },
    tags: null,
    detailCache: new Map(),
    favs: loadFavs(),
  };
  let observer = null;
  let toastTimer = null;

  // ------------------------------------------------------------------ utils
  function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }
  function escRegExp(s) {
    return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }
  function safeImageUrl(url) {
    const value = String(url || "").trim();
    return /^https?:\/\//i.test(value) ? value : "";
  }
  function openLightbox(url) {
    if (!lightbox || !lightboxImg) return;
    const safe = safeImageUrl(url);
    if (!safe || !lightbox.hidden) return;
    lightboxImg.src = safe;
    lightbox.hidden = false;
    requestAnimationFrame(() => lightbox.classList.add("open"));
    document.body.style.overflow = "hidden";
  }
  function closeLightbox() {
    if (!lightbox || !lightboxImg) return;
    lightbox.classList.remove("open");
    document.body.style.overflow = "";
    setTimeout(() => {
      if (!lightbox.classList.contains("open")) {
        lightbox.hidden = true;
        lightboxImg.removeAttribute("src");
      }
    }, 180);
  }
  function parseTime(iso) {
    if (!iso) return null;
    const t = new Date(iso);
    return Number.isNaN(t.getTime()) ? null : t;
  }
  function beijingDateParts(date) {
    const parts = new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      year: "numeric",
      month: "numeric",
      day: "numeric",
    }).formatToParts(date);
    const get = (type) => Number((parts.find((p) => p.type === type) || {}).value);
    return { year: get("year"), month: get("month"), day: get("day") };
  }
  function timeAgo(iso) {
    const t = parseTime(iso);
    if (!t) return "";
    const diff = Math.max(0, (Date.now() - t.getTime()) / 1000);
    if (diff < 60) return "刚刚";
    if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
    if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
    const bj = beijingDateParts(t);
    const nowBj = beijingDateParts(new Date());
    const sameYear = bj.year === nowBj.year;
    return `${bj.month} 月 ${bj.day} 日${sameYear ? "" : " " + bj.year}`;
  }
  function showToast(msg) {
    if (!toastEl) return;
    toastEl.textContent = msg;
    toastEl.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.remove("show"), 2000);
  }
  function loadFavs() {
    try {
      const raw = JSON.parse(localStorage.getItem(FAV_KEY) || "[]");
      return new Set(Array.isArray(raw) ? raw.map(String) : []);
    } catch {
      return new Set();
    }
  }
  function saveFavs() {
    try {
      localStorage.setItem(FAV_KEY, JSON.stringify([...state.favs]));
    } catch {
      /* storage may be unavailable */
    }
  }
  function toggleFav(id) {
    const key = String(id);
    if (state.favs.has(key)) state.favs.delete(key);
    else state.favs.add(key);
    saveFavs();
  }

  async function apiGet(path) {
    let resp;
    try {
      resp = await fetch(API_BASE + path, { headers: { Accept: "application/json" } });
    } catch {
      const err = new Error("网络连接失败，请稍后重试");
      err.network = true;
      throw err;
    }
    if (!resp.ok) {
      let message = `请求失败（${resp.status}）`;
      try {
        const body = await resp.json();
        if (body && body.error && body.error.message) message = body.error.message;
      } catch {
        /* ignore */
      }
      const err = new Error(message);
      err.status = resp.status;
      throw err;
    }
    return resp.json();
  }

  async function copyText(text) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch {
      /* fallthrough */
    }
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return ok;
    } catch {
      return false;
    }
  }

  async function shareLink(url, title) {
    if (navigator.share) {
      try {
        await navigator.share({ title: title || "AI Daily", url });
        return;
      } catch (err) {
        if (err && err.name === "AbortError") return;
      }
    }
    const ok = await copyText(url);
    showToast(ok ? "链接已复制" : "复制失败，请手动复制地址栏链接");
  }

  function footerHtml() {
    return `<footer class="site-footer">
      © 2026 AI Daily | <a href="#" data-footer-action="subscribe">订阅每日简报</a> | <a href="#" data-footer-action="group">加入交流群</a>
    </footer>`;
  }

  // ------------------------------------------------------------------ top bar
  function renderTopbar(kind) {
    if (kind === "detail") {
      topSlot.innerHTML = `<header class="topbar">
        <div class="topbar-inner">
          <div class="topbar-left"><button class="back-btn" id="backBtn" aria-label="返回">${ICONS.back}</button></div>
          <div class="topbar-center">话题详情</div>
          <div class="topbar-right"></div>
        </div>
      </header>`;
      const backBtn = document.getElementById("backBtn");
      if (backBtn) backBtn.addEventListener("click", goBack);
      return;
    }
    topSlot.innerHTML = `<header class="topbar">
      <div class="topbar-inner">
        <div class="topbar-left"><span class="avatar" aria-hidden="true">AI</span></div>
        <div class="topbar-center">AI Daily</div>
        <div class="topbar-right">
          <button class="pill-btn" id="menuBtn" aria-label="打开菜单">
            ${ICONS.more}<span class="pill-divider"></span>${ICONS.target}
          </button>
        </div>
      </div>
    </header>`;
    const menuBtn = document.getElementById("menuBtn");
    if (menuBtn) menuBtn.addEventListener("click", openDrawer);
  }

  // ------------------------------------------------------------------ drawer
  function openDrawer() {
    backdrop.hidden = false;
    requestAnimationFrame(() => {
      backdrop.classList.add("open");
      drawer.classList.add("open");
    });
    drawer.setAttribute("aria-hidden", "false");
  }
  function closeDrawer() {
    backdrop.classList.remove("open");
    drawer.classList.remove("open");
    drawer.setAttribute("aria-hidden", "true");
    setTimeout(() => {
      if (!drawer.classList.contains("open")) backdrop.hidden = true;
    }, 220);
  }
  async function loadTags() {
    try {
      const data = await apiGet("/api/tags");
      state.tags = Array.isArray(data.tags) ? data.tags : [];
    } catch {
      state.tags = [];
    }
    renderDrawerTags();
  }
  function renderDrawerTags() {
    const box = document.getElementById("drawer-tags");
    if (!box) return;
    const tags = state.tags;
    if (!tags) {
      box.innerHTML = '<span class="muted">加载中…</span>';
      return;
    }
    const active = state.feed.tag;
    const pills = [`<button class="tag-pill ${active === "" ? "active" : ""}" data-drawer-tag="">全部</button>`];
    for (const t of tags) {
      const key = t.key || t;
      const count = t.count !== undefined ? ` ${t.count}` : "";
      pills.push(
        `<button class="tag-pill ${active === key ? "active" : ""}" data-drawer-tag="${esc(key)}">#${esc(key)}${esc(count)}</button>`
      );
    }
    box.innerHTML = pills.join("");
  }

  // ------------------------------------------------------------------ feed
  function skeletonCard() {
    return `<div class="card skeleton" aria-hidden="true">
      <div class="sk-line w1"></div><div class="sk-line w2"></div>
      <div class="sk-line w3"></div><div class="sk-line w4"></div><div class="sk-line w5"></div>
      <div class="sk-line w6"></div>
    </div>`;
  }

  function adCardHtml(item) {
    const ad = item.ad && typeof item.ad === "object" ? item.ad : {};
    const title = ad.title || item.title || "推广内容";
    const summary = ad.summary || item.summary || "";
    return `<article class="card card-ad" data-ad-url="${esc(item.source && item.source.url ? item.source.url : "")}">
      <span class="ad-badge">Ad</span>
      <h2 class="card-title">${esc(title)}</h2>
      <p class="card-summary">${esc(summary)}</p>
      <div class="card-meta"><div class="meta-left"><span>${esc(timeAgo(item.published_at))}</span></div></div>
    </article>`;
  }

  function mediaLabel(url) {
    try {
      const u = new URL(url);
      const host = u.hostname.replace(/^www\./i, "");
      if (host === "x.com" || host === "twitter.com" || host === "mobile.twitter.com" || host === "mobile.x.com") {
        const seg = u.pathname.split("/").filter(Boolean)[0];
        if (seg && !["i", "home", "explore", "search", "intent", "share", "status"].includes(seg.toLowerCase())) return `@${seg}`;
        return host;
      }
      return host || url;
    } catch {
      return String(url || "");
    }
  }

  function mediaLinksHtml(item) {
    const raw = Array.isArray(item.links) && item.links.length
      ? item.links
      : item.source && item.source.url
        ? [item.source]
        : [];
    const seen = new Set();
    const links = [];
    for (const l of raw) {
      const url = l && l.url ? String(l.url) : "";
      if (!url || seen.has(url)) continue;
      seen.add(url);
      links.push(url);
    }
    if (!links.length) return "";
    return `<span class="meta-sources">${links
      .map((url) => `<span class="meta-source">${esc(mediaLabel(url))}</span>`)
      .join('<span class="meta-dot">·</span>')}</span>`;
  }

  function cardHtml(item) {
    if (item.is_ad) return adCardHtml(item);
    const sources = mediaLinksHtml(item);
    return `<article class="card" data-id="${esc(item.id)}" tabindex="0" role="link" aria-label="${esc(item.title)}">
      <h2 class="card-title">${esc(item.title)}</h2>
      <p class="card-summary">${esc(item.summary)}</p>
      <div class="card-meta">
        <div class="meta-left">
          <span>${esc(timeAgo(item.published_at))}</span>
          ${sources ? `<span class="meta-dot">·</span>${sources}` : ""}
        </div>
        <button class="icon-btn share-btn" data-share="${esc(item.id)}" aria-label="分享">${ICONS.share}</button>
      </div>
    </article>`;
  }

  function applyCardClamps() {
    document.querySelectorAll(".card-title, .card-summary").forEach((el) => {
      el.classList.remove("is-clamped");
      if (el.scrollHeight > el.clientHeight + 1) el.classList.add("is-clamped");
    });
  }

  function renderFeedDom({ skeleton = false } = {}) {
    const f = state.feed;
    if (skeleton) {
      app.innerHTML = `<div class="feed">
        <div id="feed-list">${skeletonCard()}${skeletonCard()}${skeletonCard()}</div>
        <div id="feed-status" class="feed-status"></div>
        <div id="sentinel"></div>
      </div>${footerHtml()}`;
      return;
    }
    const listHtml = f.items.length
      ? f.items.map(cardHtml).join("")
      : `<div class="feed-empty">暂时还没有内容，稍后再来看看</div>`;
    const statusText = f.loading ? "加载中…" : !f.hasMore && f.items.length ? "已经到底了" : "";
    app.innerHTML = `<div class="feed">
      <div id="feed-list">${listHtml}</div>
      <div id="feed-status" class="feed-status">${statusText}</div>
      <div id="sentinel"></div>
    </div>${footerHtml()}`;
    bindFeedEvents();
    setupInfinite();
    applyCardClamps();
  }

  function bindFeedEvents() {
    const list = document.getElementById("feed-list");
    if (!list) return;
    list.addEventListener("click", (ev) => {
      const shareBtn = ev.target.closest(".share-btn");
      if (shareBtn) {
        ev.stopPropagation();
        const id = shareBtn.getAttribute("data-share");
        const item = state.feed.items.find((it) => String(it.id) === String(id));
        shareLink(`${location.origin}/topic/${encodeURIComponent(id)}`, item ? item.title : "AI Daily");
        return;
      }
      const ad = ev.target.closest(".card-ad");
      if (ad) {
        const url = ad.getAttribute("data-ad-url");
        if (url) window.open(url, "_blank", "noopener,noreferrer");
        return;
      }
      const card = ev.target.closest(".card[data-id]");
      if (card) openTopic(card.getAttribute("data-id"));
    });
    list.addEventListener("keydown", (ev) => {
      if (ev.key !== "Enter" && ev.key !== " ") return;
      const card = ev.target.closest(".card[data-id]");
      if (card) {
        ev.preventDefault();
        openTopic(card.getAttribute("data-id"));
      }
    });
  }

  function setupInfinite() {
    if (observer) observer.disconnect();
    const sentinel = document.getElementById("sentinel");
    if (!sentinel) return;
    observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) loadMore();
      },
      { rootMargin: "500px 0px" }
    );
    observer.observe(sentinel);
  }

  async function loadMore() {
    const f = state.feed;
    if (f.loading || !f.hasMore) return;
    f.loading = true;
    const rid = f.requestId;
    const params = new URLSearchParams({ limit: String(PAGE_SIZE) });
    if (f.cursor) params.set("cursor", f.cursor);
    if (f.tag) params.set("tag", f.tag);
    const statusEl = document.getElementById("feed-status");
    if (statusEl && f.loaded) statusEl.textContent = "加载中…";
    try {
      const data = await apiGet(`/api/news?${params.toString()}`);
      if (rid !== state.feed.requestId) return;
      const incoming = Array.isArray(data.items) ? data.items : [];
      const seen = new Set(f.items.map((it) => String(it.id)));
      for (const it of incoming) {
        if (!seen.has(String(it.id))) f.items.push(it);
      }
      f.cursor = data.next_cursor || null;
      f.hasMore = !!data.has_more && !!f.cursor;
      f.loaded = true;
      f.loading = false;
      renderFeedDom();
    } catch (err) {
      if (rid !== state.feed.requestId) return;
      f.loading = false;
      if (!f.loaded) {
        app.innerHTML = `<div class="feed"><div class="feed-error">
          <div>内容加载失败：${esc(err.message || "未知错误")}</div>
          <button id="retryFeed">重试</button>
        </div></div>${footerHtml()}`;
        const retry = document.getElementById("retryFeed");
        if (retry) retry.addEventListener("click", () => reloadFeed());
      } else {
        f.hasMore = true;
        if (statusEl) {
          statusEl.innerHTML = '加载失败，<button id="retryMore" style="border:none;background:none;color:var(--accent);cursor:pointer;padding:0">点击重试</button>';
          const retryMore = document.getElementById("retryMore");
          if (retryMore) retryMore.addEventListener("click", () => loadMore());
        }
      }
    }
  }

  function resetFeed(tag) {
    const prev = state.feed;
    state.feed = {
      items: [],
      cursor: null,
      hasMore: true,
      tag: tag === undefined ? prev.tag : tag,
      loading: false,
      loaded: false,
      scrollY: 0,
      requestId: prev.requestId + 1,
    };
  }

  function reloadFeed() {
    resetFeed(state.feed.tag);
    renderFeedDom({ skeleton: true });
    loadMore();
  }

  function selectTag(tag) {
    closeDrawer();
    if (state.feed.tag === tag && state.feed.loaded) return;
    resetFeed(tag);
    window.scrollTo(0, 0);
    renderFeedDom({ skeleton: true });
    loadMore();
  }

  function showFeed({ restore = false } = {}) {
    closeLightbox();
    state.route = "feed";
    document.body.classList.remove("detail-mode");
    document.title = "AI Daily";
    renderTopbar("feed");
    closeDrawer();
    if (restore && state.feed.loaded) {
      renderFeedDom();
      const y = state.feed.scrollY || 0;
      requestAnimationFrame(() => window.scrollTo(0, y));
    } else {
      resetFeed(state.feed.tag);
      renderFeedDom({ skeleton: true });
      loadMore();
    }
  }

  // ------------------------------------------------------------------ detail
  function detailSkeleton() {
    return `<div class="detail-wrap"><article class="detail-card skeleton" style="padding:12px 2px">
      <div class="sk-line w1" style="height:26px;width:90%"></div>
      <div class="sk-line w2" style="height:26px;width:62%"></div>
      <div class="sk-line w3"></div><div class="sk-line w4"></div><div class="sk-line w3"></div><div class="sk-line w5"></div>
    </article></div>`;
  }

  function renderDetail(data) {
    const fav = state.favs.has(String(data.id));
    const body = data.detail || data.summary || "";
    const source = data.source || null;
    const images = (Array.isArray(data.images) ? data.images : [])
      .map(safeImageUrl)
      .filter((url, index, arr) => url && arr.indexOf(url) === index)
      .slice(0, 8);
    const imagesHtml = images.length
      ? `<div class="detail-images" aria-label="话题配图">${images
          .map(
            (url) => `<button type="button" class="detail-image-btn" data-full="${esc(url)}" aria-label="双击查看大图" title="双击查看大图">
              <img src="${esc(url)}" alt="话题配图" loading="lazy" decoding="async" referrerpolicy="no-referrer">
            </button>`
          )
          .join("")}</div>`
      : "";
    const sourceHtml =
      source && source.url
        ? `<a class="source-card" href="${esc(source.url)}" target="_blank" rel="noopener noreferrer">
            <span class="source-icon">${ICONS.link}</span>
            <span class="source-info">
              <span class="source-title" style="display:block">${esc(source.title || source.domain || source.url)}</span>
              <span class="source-domain" style="display:block">${esc(source.domain || "")}</span>
            </span>
          </a>`
        : "";
    app.innerHTML = `<div class="detail-wrap">
      <article class="detail-card">
        <h1 class="detail-title">${esc(data.title)}</h1>
        <div class="detail-meta">
          <span>${esc(timeAgo(data.published_at))}</span>
          <div class="detail-meta-actions">
            <button class="icon-btn ${fav ? "fav-on" : ""}" id="favBtn" aria-label="${fav ? "取消收藏" : "收藏"}" aria-pressed="${fav}">${fav ? ICONS.bookmarkFilled : ICONS.bookmark}</button>
            <button class="icon-btn" id="shareDetailBtn" aria-label="分享">${ICONS.share}</button>
          </div>
        </div>
        ${imagesHtml}
        <div class="detail-body">${esc(body)}</div>
        ${sourceHtml}
      </article>
      <div class="detail-note">内容由 AI 摘要，版权归原作者所有</div>
      ${footerHtml()}
    </div>`;

    let lastTapTime = 0;
    let lastTapBtn = null;
    document.querySelectorAll(".detail-image-btn").forEach((btn) => {
      const img = btn.querySelector("img");
      if (img) {
        const dropImage = () => {
          btn.remove();
          const wrap = document.querySelector(".detail-images");
          if (wrap && !wrap.children.length) wrap.remove();
        };
        img.addEventListener("error", dropImage);
        if (img.complete && img.naturalWidth === 0) dropImage();
      }
      const openThis = () => openLightbox(btn.getAttribute("data-full"));
      btn.addEventListener("dblclick", (ev) => {
        ev.preventDefault();
        openThis();
      });
      // 兼容不派发 dblclick 的移动端浏览器：400ms 内连续两次点击/轻触视为双击
      btn.addEventListener("click", (ev) => {
        ev.preventDefault();
        const now = Date.now();
        if (lastTapBtn === btn && now - lastTapTime <= 400) {
          lastTapTime = 0;
          lastTapBtn = null;
          openThis();
        } else {
          lastTapTime = now;
          lastTapBtn = btn;
        }
      });
    });

    const favBtn = document.getElementById("favBtn");
    if (favBtn) {
      favBtn.addEventListener("click", () => {
        toggleFav(data.id);
        const on = state.favs.has(String(data.id));
        favBtn.classList.toggle("fav-on", on);
        favBtn.setAttribute("aria-pressed", String(on));
        favBtn.setAttribute("aria-label", on ? "取消收藏" : "收藏");
        favBtn.innerHTML = on ? ICONS.bookmarkFilled : ICONS.bookmark;
        showToast(on ? "已收藏（仅保存在本机）" : "已取消收藏");
      });
    }
    const shareBtn = document.getElementById("shareDetailBtn");
    if (shareBtn) {
      shareBtn.addEventListener("click", () => shareLink(`${location.origin}/topic/${encodeURIComponent(data.id)}`, data.title));
    }
  }

  async function showTopic(id, { fromPop = false } = {}) {
    closeLightbox();
    state.route = "topic";
    document.body.classList.add("detail-mode");
    renderTopbar("detail");
    window.scrollTo(0, 0);
    if (!fromPop) {
      // 确保 history state 标记来源，返回时能回到信息流的原滚动位置
      if (!history.state || history.state.topic !== id) {
        history.replaceState({ topic: id, fromFeed: !!history.state && history.state.fromFeed }, "", `/topic/${encodeURIComponent(id)}`);
      }
    }
    app.innerHTML = detailSkeleton();
    let data = state.detailCache.get(String(id));
    if (!data) {
      try {
        data = await apiGet(`/api/news/${encodeURIComponent(id)}`);
        state.detailCache.set(String(id), data);
      } catch (err) {
        if (state.route !== "topic") return;
        const notFound = err.status === 404;
        app.innerHTML = `<div class="detail-wrap"><div class="feed-error" style="margin-top:24px">
          <div>${esc(notFound ? "话题不存在或已下线" : `加载失败：${err.message || "未知错误"}`)}</div>
          <button id="backFromError">返回信息流</button>
        </div></div>`;
        const btn = document.getElementById("backFromError");
        if (btn) btn.addEventListener("click", goHome);
        return;
      }
    }
    if (state.route !== "topic") return;
    document.title = `${data.title || "话题详情"} · AI Daily`;
    renderDetail(data);
  }

  function openTopic(id) {
    if (state.route !== "topic") state.feed.scrollY = window.scrollY;
    history.pushState({ topic: String(id), fromFeed: true }, "", `/topic/${encodeURIComponent(id)}`);
    showTopic(String(id));
  }

  function goBack() {
    if (history.state && history.state.fromFeed) {
      history.back();
    } else {
      goHome();
    }
  }

  function goHome() {
    history.replaceState({ feed: true }, "", "/");
    showFeed({ restore: state.feed.loaded });
  }

  // ------------------------------------------------------------------ init
  function initLightbox() {
    if (!lightbox || !lightboxImg) return;
    // 放大后单击/轻触屏幕任意位置即关闭预览
    lightbox.addEventListener("click", (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      closeLightbox();
    });
  }

  function initDrawer() {
    const closeBtn = document.getElementById("drawer-close");
    if (closeBtn) closeBtn.addEventListener("click", closeDrawer);
    backdrop.addEventListener("click", closeDrawer);
    drawer.addEventListener("click", (ev) => {
      if (ev.target.closest("[data-close-drawer]")) closeDrawer();
      if (ev.target.closest("#drawer-subscribe") || ev.target.closest("#drawer-group")) {
        ev.preventDefault();
        showToast("即将上线，敬请期待");
      }
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        closeDrawer();
        closeLightbox();
      }
    });
  }

  function init() {
    initDrawer();
    initLightbox();
    window.addEventListener("popstate", () => {
      const m = location.pathname.match(/^\/topic\/([^/]+)\/?$/);
      if (m) {
        showTopic(decodeURIComponent(m[1]), { fromPop: true });
      } else {
        showFeed({ restore: true });
      }
    });
    document.addEventListener("click", (ev) => {
      const action = ev.target.closest("[data-footer-action]");
      if (action) {
        ev.preventDefault();
        showToast("即将上线，敬请期待");
      }
    });
    const m = location.pathname.match(/^\/topic\/([^/]+)\/?$/);
    if (m) {
      showTopic(decodeURIComponent(m[1]));
    } else {
      history.replaceState({ feed: true }, "", location.pathname === "/" ? "/" : "/");
      renderTopbar("feed");
      renderFeedDom({ skeleton: true });
      loadMore();
    }
  }

  init();
})();
