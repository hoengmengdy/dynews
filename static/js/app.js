(() => {
  'use strict';

  const root = document.documentElement;
  const $ = (sel, scope = document) => scope.querySelector(sel);
  const $$ = (sel, scope = document) => Array.from(scope.querySelectorAll(sel));
  const store = {
    get(key, fallback) { try { const v = localStorage.getItem(key); return v === null ? fallback : JSON.parse(v); } catch { return fallback; } },
    set(key, value) { try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* storage unavailable */ } },
  };
  const escapeHtml = (value) => String(value ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  /* ------------------------------------------------------------ toast */
  const toast = (message) => {
    const stack = $('#toastStack');
    if (!stack) return;
    const el = document.createElement('div');
    el.className = 'toast-msg';
    el.textContent = message;
    stack.appendChild(el);
    setTimeout(() => { el.classList.add('out'); setTimeout(() => el.remove(), 350); }, 2400);
  };

  /* ------------------------------------------------------------ theme */
  $('#themeToggle')?.addEventListener('click', () => {
    const next = root.getAttribute('data-bs-theme') === 'dark' ? 'light' : 'dark';
    root.setAttribute('data-bs-theme', next);
    try { localStorage.setItem('ktn-theme', next); } catch { /* ignore */ }
  });

  /* ------------------------------------------------------------ image fallback (error events don't bubble; use capture) */
  const useFallback = (img) => {
    if (img instanceof HTMLImageElement && img.dataset.fallback && img.src.indexOf(img.dataset.fallback) === -1) {
      img.src = img.dataset.fallback;
    }
  };
  document.addEventListener('error', (event) => useFallback(event.target), true);
  // Images that already failed before this (deferred) script ran.
  $$('img[data-fallback]').forEach((img) => {
    if (img.complete && img.naturalWidth === 0 && img.getAttribute('src')) useFallback(img);
  });

  /* ------------------------------------------------------------ relative times */
  const relative = (iso) => {
    const then = new Date(iso);
    if (Number.isNaN(then.getTime())) return '';
    const seconds = Math.max(0, (Date.now() - then.getTime()) / 1000);
    if (seconds < 60) return 'Just now';
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes} minute${minutes === 1 ? '' : 's'} ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours} hour${hours === 1 ? '' : 's'} ago`;
    const days = Math.floor(hours / 24);
    if (days < 7) return `${days} day${days === 1 ? '' : 's'} ago`;
    return then.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'Asia/Phnom_Penh' });
  };
  const refreshTimes = () => $$('time[data-relative]').forEach((t) => { const text = relative(t.getAttribute('datetime')); if (text) t.textContent = text; });
  setInterval(refreshTimes, 60000);

  /* ------------------------------------------------------------ bookmarks */
  const BOOKMARK_KEY = 'dynews-bookmarks';
  const getBookmarks = () => (store.get(BOOKMARK_KEY, []) || []).filter((id) => Number.isInteger(id));
  const setBookmarks = (ids) => { store.set(BOOKMARK_KEY, ids.slice(0, 200)); syncBookmarkUi(); };
  const syncBookmarkUi = () => {
    const ids = new Set(getBookmarks());
    $$('[data-bookmark]').forEach((btn) => {
      const saved = ids.has(Number(btn.dataset.bookmark));
      btn.setAttribute('aria-pressed', String(saved));
      btn.title = saved ? 'Remove from saved' : 'Save';
    });
    $$('[data-bookmark-count]').forEach((el) => { el.textContent = ids.size ? String(ids.size) : ''; el.dataset.count = String(ids.size); });
  };
  document.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-bookmark]');
    if (!btn) return;
    event.preventDefault();
    const id = Number(btn.dataset.bookmark);
    const ids = getBookmarks();
    const index = ids.indexOf(id);
    if (index >= 0) { ids.splice(index, 1); toast('Removed from saved stories'); } else { ids.unshift(id); toast('Saved for later'); }
    btn.classList.remove('pop'); void btn.offsetWidth; btn.classList.add('pop');
    setBookmarks(ids);
    if (btn.closest('#bookmarkList') && index >= 0) btn.closest('.col-12')?.remove();
    if (btn.closest('#bookmarkList') && !getBookmarks().length) renderBookmarks();
  });
  window.addEventListener('storage', (e) => { if (e.key === BOOKMARK_KEY) syncBookmarkUi(); });
  syncBookmarkUi();

  /* ------------------------------------------------------------ cards rendered from the API */
  const cardHtml = (a, cfg) => {
    const href = cfg.articleBase.replace('__slug__', encodeURIComponent(a.slug));
    const catHref = cfg.categoryBase.replace('__cat__', encodeURIComponent(a.category_slug));
    return `<div class="col-12 col-sm-6 col-lg-4"><article class="story story--card">
      <a class="story-media" href="${href}" tabindex="-1" aria-hidden="true"><img src="${escapeHtml(a.image_url || cfg.fallback)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" data-fallback="${escapeHtml(cfg.fallback)}"></a>
      <div class="story-body"><a class="kicker" href="${catHref}">${escapeHtml(a.category)}</a>
      <h3 class="story-title"><a href="${href}">${escapeHtml(a.title)}</a></h3>
      ${a.description ? `<p class="story-dek">${escapeHtml(a.description)}</p>` : ''}
      <div class="story-meta"><strong>${escapeHtml(a.source)}</strong><span class="sep"></span><time datetime="${escapeHtml(a.published_at)}" data-relative>${escapeHtml(relative(a.published_at))}</time>
      <button type="button" class="bookmark-btn" data-bookmark="${Number(a.id)}" aria-pressed="true" aria-label="Remove from saved stories"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg></button></div>
      </div></article></div>`;
  };

  const bookmarkList = $('#bookmarkList');
  async function renderBookmarks() {
    if (!bookmarkList) return;
    const cfg = bookmarkList.dataset;
    const ids = getBookmarks();
    const clearBtn = $('[data-clear-bookmarks]');
    if (clearBtn) clearBtn.hidden = ids.length === 0;
    if (!ids.length) { bookmarkList.replaceChildren($('#bookmarkEmpty').content.cloneNode(true)); return; }
    try {
      const response = await fetch(`${cfg.endpoint}?ids=${ids.join(',')}`, { headers: { Accept: 'application/json' } });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      const found = new Set(data.items.map((a) => a.id));
      if (found.size !== ids.length) store.set(BOOKMARK_KEY, ids.filter((id) => found.has(id)));
      if (!data.items.length) { bookmarkList.replaceChildren($('#bookmarkEmpty').content.cloneNode(true)); syncBookmarkUi(); return; }
      bookmarkList.innerHTML = `<div class="row g-4">${data.items.map((a) => cardHtml(a, cfg)).join('')}</div>`;
      syncBookmarkUi();
    } catch (err) {
      bookmarkList.replaceChildren($('#bookmarkError').content.cloneNode(true));
      $('[data-retry]', bookmarkList)?.addEventListener('click', renderBookmarks);
    }
  }
  $('[data-clear-bookmarks]')?.addEventListener('click', () => {
    if (!confirm('Remove all saved stories?')) return;
    setBookmarks([]);
    renderBookmarks();
  });
  renderBookmarks();

  /* ------------------------------------------------------------ live latest panel */
  const live = $('[data-live-latest]');
  if (live) {
    const timeline = $('[data-timeline]', live);
    const button = $('[data-new-stories]', live);
    let pending = [];
    const known = () => new Set($$('li[data-id]', timeline).map((li) => Number(li.dataset.id)));
    const articleUrl = (a) => a.article_url;
    const poll = async () => {
      if (document.hidden) return;
      try {
        const response = await fetch(live.dataset.endpoint, { headers: { Accept: 'application/json' } });
        if (!response.ok) return;
        const data = await response.json();
        const ids = known();
        pending = data.items.filter((a) => !ids.has(a.id));
        if (pending.length) {
          button.textContent = `${pending.length} new stor${pending.length === 1 ? 'y' : 'ies'} — show`;
          button.classList.add('show');
        }
      } catch { /* offline: try again next interval */ }
    };
    button?.addEventListener('click', () => {
      pending.slice().reverse().forEach((a) => {
        const li = document.createElement('li');
        li.dataset.id = a.id;
        li.className = 'is-new';
        li.innerHTML = `<time datetime="${escapeHtml(a.published_at)}" data-relative>${escapeHtml(relative(a.published_at))}</time><a href="${escapeHtml(articleUrl(a))}">${escapeHtml(a.title)}</a><span class="src">${escapeHtml(a.source)} · ${escapeHtml(a.category)}</span>`;
        timeline.prepend(li);
      });
      $$('li', timeline).slice(8).forEach((li) => li.remove());
      pending = [];
      button.classList.remove('show');
    });
    setInterval(poll, 120000);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
  }

  /* ------------------------------------------------------------ share */
  const share = $('[data-share]');
  if (share) {
    const { title, url } = share.dataset;
    const copy = async () => {
      try { await navigator.clipboard.writeText(url); toast('Link copied'); } catch { prompt('Copy this link:', url); }
    };
    const nativeBtn = $('[data-share-native]', share);
    if (!navigator.share) nativeBtn?.remove();
    nativeBtn?.addEventListener('click', async () => {
      try { await navigator.share({ title, url }); } catch (err) { if (err?.name !== 'AbortError') copy(); }
    });
    $('[data-copy-link]', share)?.addEventListener('click', copy);
  }

  /* ------------------------------------------------------------ article view beacon */
  const viewUrl = document.body.dataset.viewUrl;
  const articleId = document.body.dataset.articleId;
  if (viewUrl && articleId) {
    const key = `dynews-viewed-${articleId}`;
    let seen = false;
    try { seen = sessionStorage.getItem(key) === '1'; sessionStorage.setItem(key, '1'); } catch { /* ignore */ }
    if (!seen) {
      setTimeout(() => {
        if (navigator.sendBeacon) navigator.sendBeacon(viewUrl);
        else fetch(viewUrl, { method: 'POST', keepalive: true }).catch(() => {});
      }, 2500);
    }
  }

  /* ------------------------------------------------------------ search helpers */
  $$('[data-autosubmit]').forEach((el) => el.addEventListener('change', () => el.form?.submit()));
  const scope = $('[data-highlight-scope]');
  const term = scope?.dataset.highlightScope?.trim();
  if (scope && term && term.length > 1) {
    const words = term.split(/\s+/).filter((w) => w.length > 1).map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
    if (words.length) {
      const re = new RegExp(`(${words.join('|')})`, 'gi');
      $$('.story-title a, .story-dek', scope).forEach((el) => {
        el.innerHTML = escapeHtml(el.textContent).replace(re, '<mark>$1</mark>');
      });
    }
  }

  /* ------------------------------------------------------------ last update indicator */
  const updated = $('#lastUpdated');
  if (updated?.dataset.statusUrl) {
    fetch(updated.dataset.statusUrl, { headers: { Accept: 'application/json' } })
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => { if (data?.last_success_at) updated.innerHTML = `<span class="dot"></span>Updated ${escapeHtml(relative(data.last_success_at).toLowerCase())}`; })
      .catch(() => {});
  }

  /* ------------------------------------------------------------ header shadow, back-to-top, reveal */
  const header = $('#siteHeader');
  const toTop = $('#backToTop');
  const onScroll = () => {
    header?.classList.toggle('is-scrolled', window.scrollY > 8);
    toTop?.classList.toggle('show', window.scrollY > 900);
  };
  window.addEventListener('scroll', onScroll, { passive: true });
  onScroll();
  toTop?.addEventListener('click', () => window.scrollTo({ top: 0 }));

  const revealItems = $$('.reveal');
  if ('IntersectionObserver' in window && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
    const io = new IntersectionObserver((entries) => entries.forEach((entry) => {
      if (entry.isIntersecting) { entry.target.classList.add('in'); io.unobserve(entry.target); }
    }), { rootMargin: '0px 0px -40px 0px' });
    revealItems.forEach((el) => io.observe(el));
  } else {
    revealItems.forEach((el) => el.classList.add('in'));
  }

  /* ------------------------------------------------------------ ad banners
     One size per screen (lg/md/sm), loaded when the slot nears the viewport.
     Banners are loaded one at a time because each reads the global atOptions. */
  const adConfigEl = $('#adConfig');
  if (adConfigEl) {
    let adCfg = null;
    try { adCfg = JSON.parse(adConfigEl.textContent); } catch { /* invalid config: no banners */ }
    const breakpoint = () => (window.innerWidth >= 992 ? 'lg' : window.innerWidth >= 768 ? 'md' : 'sm');
    const queue = [];
    let loading = false;
    const loadNext = () => {
      if (loading || !queue.length) return;
      loading = true;
      const { target, size } = queue.shift();
      const [width, height] = size.split('x').map(Number);
      window.atOptions = { key: adCfg.keys[size], format: 'iframe', height, width, params: {} };
      const script = document.createElement('script');
      script.src = adCfg.host + adCfg.keys[size];
      script.setAttribute('data-cfasync', 'false');
      let finished = false;
      const finish = () => { if (finished) return; finished = true; loading = false; setTimeout(loadNext, 50); };
      script.onload = () => setTimeout(finish, 400); // let the banner read atOptions before the next one changes it
      script.onerror = finish;
      setTimeout(finish, 6000);
      target.appendChild(script);
    };

    const sticky = $('#adSticky');
    let stickyDismissed = false;
    try { stickyDismissed = sessionStorage.getItem('dynews-sticky-ad') === 'closed'; } catch { /* ignore */ }
    if (sticky && breakpoint() === 'sm' && !stickyDismissed) {
      sticky.hidden = false;
      document.body.classList.add('has-sticky-ad');
    }
    $('[data-ad-sticky-close]')?.addEventListener('click', () => {
      sticky.hidden = true;
      document.body.classList.remove('has-sticky-ad');
      try { sessionStorage.setItem('dynews-sticky-ad', 'closed'); } catch { /* ignore */ }
    });

    const observer = 'IntersectionObserver' in window
      ? new IntersectionObserver((entries) => entries.forEach((entry) => {
          if (!entry.isIntersecting) return;
          observer.unobserve(entry.target);
          queue.push(entry.target.__ad);
          loadNext();
        }), { rootMargin: '400px 0px' })
      : null;

    $$('[data-ad-slot]').forEach((slot) => {
      const size = slot.dataset[breakpoint()];
      const target = $('[data-ad-target]', slot);
      if (!adCfg || !size || !adCfg.keys?.[size] || !target) { slot.hidden = true; return; }
      const [width, height] = size.split('x').map(Number);
      target.style.minHeight = `${height}px`; // reserve space so the page doesn't jump
      target.style.maxWidth = `${width}px`;
      slot.__ad = { target, size };
      if (observer) observer.observe(slot);
      else { queue.push(slot.__ad); loadNext(); }
    });
  }

  /* ------------------------------------------------------------ Instagram embeds
     Instagram resizes its player once a video loads. If it is still collapsed after
     a while, the creator disabled embedding (or the post is private/restricted):
     show a clear "Watch on Instagram" card instead of an empty box. */
  $$('.video-instagram').forEach((figure) => {
    setTimeout(() => {
      const frame = $('iframe', figure);
      if (frame && frame.offsetHeight >= 250) return;
      // Instagram renames the blockquote's class once processed, so match by tag.
      $$('blockquote, iframe', figure).forEach((el) => el.remove());
      const fallback = $('.video-fallback', figure);
      if (fallback) fallback.hidden = false;
    }, 9000);
  });

  /* ------------------------------------------------------------ admin helpers */
  $$('[data-confirm]').forEach((form) => form.addEventListener('submit', (e) => { if (!confirm(form.dataset.confirm)) e.preventDefault(); }));
  $$('[data-loading]').forEach((form) => form.addEventListener('submit', () => {
    const btn = form.querySelector('button[type=submit], button:not([type])');
    if (btn) { btn.disabled = true; btn.dataset.label = btn.innerHTML; btn.innerHTML = `<span class="spinner-border spinner-border-sm me-2" aria-hidden="true"></span>${escapeHtml(form.dataset.loading)}`; }
  }));
  $('[data-sidebar-toggle]')?.addEventListener('click', () => $('.admin-sidebar')?.classList.toggle('open'));
  const slugSource = $('[data-slug-source]');
  const slugTarget = $('[data-slug-target]');
  if (slugSource && slugTarget && !slugTarget.value) {
    slugSource.addEventListener('input', () => {
      if (slugTarget.dataset.touched) return;
      slugTarget.value = slugSource.value.toLowerCase().normalize('NFKD').replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 80);
    });
    slugTarget.addEventListener('input', () => { slugTarget.dataset.touched = '1'; });
  }
})();
