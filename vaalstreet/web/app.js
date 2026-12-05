import { drawChart, spark, css } from './chart.js';

const $ = (sel, root = document) => root.querySelector(sel);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
// What is counted in money or names a market (the unit, the bankroll, the Gold budget, the kind of plan,
// the smallest trade) is filled in by `setGame`, once the desk has said which game this window shows.
const state = {
  status: null, league: null, bridge: null, rates: null, unit: null, share: +(localStorage.share || 0.1),
  generation: -1, filters: { q: '', category: '', minValue: 0, watched: false, capital: '', goldBudget: '',
    // The Flips page's choices stay as you left them, like the bankroll: which plans, the smallest margin, the ranking.
    kind: 'all',
    minMargin: +localStorage.flipMinMargin >= 0 && localStorage.flipMinMargin ? +localStorage.flipMinMargin : 0.03,
    rankBy: ['gold', 'own'].includes(localStorage.flipRank) ? localStorage.flipRank : 'profit' },
  league_view: { horizon: 7, unit: null }, hideout: new URLSearchParams(location.search).has('hideout'),
};

// ------------------------------------------------------------ the game's money
// The desk serves two games, and what differs between them is the money (vaalstreet/games.py). The
// page asks the desk once which game it shows and what its currencies are (/api/game); everything
// that writes an amount, names a market or words a sentence about one asks `game`:
//   markets  the currencies an item is priced in, each a market of its own (`by` finds one by its key,
//            `order` lists them from the everyday currency to the one wealth is kept in)
//   ref      the currency every amount from the desk is counted in: Chaos in PoE 1, Divines in PoE 2
//   base     the everyday currency, and the unit amounts are shown in until you choose another
//   store    the currency wealth is kept in, and so what a flip is measured against: the Divine
//   unit     how many of the reference currency compare with one Chaos Orb of PoE 1; the desk's
//            thresholds and example amounts were set in PoE 1 Chaos, and `sized` turns them
//   kinds    every kind of flip plan, with the market it buys in and the one it sells in
// A window shows one game for as long as it lives: when the desk is switched, here or in another
// window, the window loads again (`leave`), so nothing it kept for one game is ever shown for the other.
let game = null, games = [];
const GAME_HEADER = 'X-Vaal-Game';
function setGame(d) {
  games = d.games;
  const g = games.find(x => x.realm === d.game), by = Object.fromEntries(g.markets.map(m => [m.key, m]));
  const ref = by[g.ref], base = by[g.base], store = by[g.store];
  game = { ...g, by, ref, base, store, order: [base, ...g.markets.filter(m => m !== base && m !== store), ...(store === base ? [] : [store])],
    words: Object.fromEntries(g.markets.map(m => [m.word, m])), names: Object.fromEntries(g.markets.map(m => [m.name, m])),
    // Whether "against holding Divines" says something an amount does not say already: not where amounts are counted in Divines.
    vsStore: ref !== store, crosses: g.kinds.filter(k => k.buy !== k.sell) };
  for (const m of g.markets) CUR[m.letter] = `<span class="cur ${m.letter}" title="${esc(m.name)}"> ${m.letter}</span>`;
  const kept = key => { try { return localStorage[gameKey(key)]; } catch { return undefined; } }, f = state.filters;
  state.unit = by[kept('unit')] ? kept('unit') : base.key;
  f.minValue = sized(1000); f.capital = kept('bankroll') || ''; f.goldBudget = kept('goldBudget') || '';
  f.kind = flipKinds().includes(kept('flipKind')) ? kept('flipKind') : 'all';
  state.league_view.unit = store.key;
}
// A choice that is counted in a game's money, or names one of its markets, is remembered for each game.
// PoE 1 keeps the names it always had.
const gameKey = key => game.realm === 'poe1' ? key : `${key}.${game.realm}`;
// An amount that was set in PoE 1 Chaos (a threshold, a default, an example), in this game's reference currency.
const sized = v => +(v * game.unit).toPrecision(12);
// A market's word ("Chaos") and the mark after a number in its currency. A key the game does not know reads as the everyday currency.
const wordOf = key => (game.by[key] || game.base).word;
const curOf = key => CUR[(game.by[key] || game.base).letter];
// "Chaos and Divine", "Exalted, Chaos or Divine".
const listOf = (words, last) => words.length < 2 ? words.join('') : `${words.slice(0, -1).join(', ')} ${last} ${words[words.length - 1]}`;
const andList = words => listOf(words, 'and'), orList = words => listOf(words, 'or');
// The kinds of flip plan the Flips page tells apart: each market, and buying in one to sell in another.
const flipKinds = () => ['all', ...game.order.map(m => m.key), 'cross'];
// The desk no longer shows this window's game: load the window again, once, for the game it shows now.
let leaving = false;
function leave() { if (!leaving) { leaving = true; location.reload(); } }
// Series colours for charts that compare many lines; the tokens live in style.css.
const palette = () => ['--s1', '--s2', '--s3', '--s4', '--s5', '--s6', '--s7', '--s8'].map(css);

// ---------------------------------------------------------------- plumbing
// The answers this window last got, by request. A redraw that asks the desk nothing new (prices in the
// other currency, a table's other view) reads them again instead of asking: see `route`. They are kept
// no longer than the page waits between two looks at the desk, and dropped as soon as this window
// learns that something changed: it wrote, another window wrote, a new hour or practice hour came, or
// the screen check recorded something. So a redraw from them never shows less than the page already did.
const answers = new Map(), ANSWER_SECONDS = 20, ANSWERS_KEPT = 16;
const NOT_KEPT = /^\/api\/(status|readings|hideout|stash_round|ratio|rehearsal|names|game)\b/;  // looks at the desk's state, and arithmetic
// `forgotten` counts the times the answers were dropped: an answer that was asked for before a change
// and arrives after it describes the desk as it was, and is not kept.
let forgotten = 0;
const forget = () => { answers.clear(); forgotten++; };
let again = 0;  // the redraw (a turn of `route`) that may read `answers`
async function api(path, body) {
  if (!body && again) {
    const kept = answers.get(path);
    if (kept && performance.now() - kept.t < ANSWER_SECONDS * 1000) return kept.data;
  }
  const opts = body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {};
  // Every request says which game this window shows, so that the desk refuses one meant for the other
  // game (its answer names the game it shows now) instead of writing to the wrong ledger.
  if (game) opts.headers = { ...opts.headers, [GAME_HEADER]: game.realm };
  const asked = forgotten;
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({ error: res.statusText }));
  if (res.status === 409 && game && data.game && data.game !== game.realm) leave();
  if (!res.ok) throw new Error(data.error || res.statusText);
  // A hideout window says it is open every few seconds; that changes nothing a page shows.
  if (body) { if (!path.startsWith('/api/hideout')) forget(); }
  else if (!NOT_KEPT.test(path) && asked === forgotten) {
    answers.delete(path); answers.set(path, { data, t: performance.now() });
    if (answers.size > ANSWERS_KEPT) answers.delete(answers.keys().next().value);
  }
  practiceFrom(data);
  // This window wrote to the ledger: it draws itself again, and tells the desk's other windows to look.
  // Only an answer to a write: the status the page reads also carries the count.
  // The count is taken only when this write is the one it counts: if something else wrote in between
  // (the screen check's record key, say), the next look at the status still sees a change and redraws.
  if (body && data.writes != null) { if (state.writes == null || data.writes === state.writes + 1) state.writes = data.writes; windows?.postMessage('wrote'); }
  return data;
}
// The desk's windows (the main one and the hideout) tell each other when one of them wrote, so an
// order recorded in one shows in the other at once and not at the next hourly refresh.
const windows = 'BroadcastChannel' in window ? new BroadcastChannel('vaal-street') : null;
const bankQuery = () => (+state.filters.capital > 0 ? { bankroll: +state.filters.capital } : {});
const withLeague = (path, extra = {}) => {
  const q = new URLSearchParams({ ...(state.league ? { league: state.league } : {}), ...extra });
  return `${path}?${q}`;
};
function toast(message, bad) {
  const el = document.createElement('div');
  el.className = 'toast' + (bad ? ' err' : ''); el.textContent = message;
  $('#toasts').append(el); setTimeout(() => el.remove(), 5000);
}
// --------------------------------------------------------------- formatting
function fmt(v) {
  if (v == null || !isFinite(v)) return '–';
  const a = Math.abs(v);
  if (a >= 1e9) return (v / 1e9).toFixed(2) + 'B';
  if (a >= 1e6) return (v / 1e6).toFixed(2) + 'M';
  if (a >= 1000) return Math.round(v).toLocaleString('en-US');
  if (a >= 100) return v.toFixed(1);
  if (a >= 10) return v.toFixed(2);
  if (a >= 1) return v.toFixed(3);
  return v.toPrecision(3);
}
const tick = unit => v => (Math.abs(v) >= 1e4 ? compact(v) : String(parseFloat(v.toPrecision(3)))) + ' ' + unit;
const compact = v => v == null ? '–' : Math.abs(v) >= 1e9 ? (v / 1e9).toFixed(1) + 'B' : Math.abs(v) >= 1e6 ? (v / 1e6).toFixed(1) + 'M' : Math.abs(v) >= 1e3 ? (v / 1e3).toFixed(1) + 'K' : v.toFixed(0);
// What one of a market's currency is worth in the reference currency, at the hour the page shows.
// `at` is an answer that carries its own prices. Where amounts are counted in the everyday currency,
// the Divine's rate is the Divine's price (`bridge`), which every answer carries; the other rates
// come with the desk's summary (`rates`).
const rateOf = (key, at = state) => key === game.ref.key ? 1 : key === game.store.key && game.ref === game.base ? at.bridge : at.rates?.[key];
// A reference-currency amount in a unit: the number, and the market whose currency it is in. Without a
// price for the unit's currency the amount stays as it is.
const asUnit = (v, unit = state.unit, at = state) => { const r = rateOf(unit, at); return r ? [v / r, game.by[unit]] : [v, game.ref]; };
// A chart's hours each have their own prices. `s` is a series from the desk: it carries each hour's
// rates by market (`rates`), and the Divine's price by hour (`bridge`), which is the Divine's rate where
// amounts are counted in the everyday currency. The rates of the top bar's unit, or null when the
// amounts stay as they are; an hour with no rate is left out of the line.
const seriesRates = s => state.unit === game.ref.key ? null : (state.unit === game.store.key && game.ref === game.base ? s.bridge : s.rates?.[state.unit]) || null;
const inSeries = (arr, s) => { const r = seriesRates(s); return !r ? arr : arr.map((v, i) => v == null ? null : r[i] ? v / r[i] : null); };
const seriesLetter = s => (seriesRates(s) ? game.by[state.unit] : game.ref).letter;
// The prices an answer was made at: they are what the page converts with until the next answer.
const priced = a => { state.bridge = a.bridge; if (a.rates) state.rates = a.rates; };
// A big amount, short ("8.4M c" or "57K d"), in the unit the trader chose.
const compactMoney = (v, at = state) => { const [x, m] = asUnit(v, state.unit, at); return `${compact(x)}${CUR[m.letter]}`; };
// A reference-currency amount in the unit the trader chose.
function money(v, unit = state.unit) {
  if (v == null) return '<span class="dim">–</span>';
  const [x, m] = asUnit(v, unit);
  return `${fmt(x)}${CUR[m.letter]}`;
}
// A stake as a count: whole where the reference currency is small change, to three figures where one of it is a lot.
const stakeCount = v => (game.unit < 1 ? +(+v).toPrecision(3) : Math.round(v)).toLocaleString('en-US');
// What a replay made per hour, with the stake it was measured on: "9.8 c / h on 1,000 c". A plan's
// "Est. / hour" is at whatever capital its markets absorb, so the stake has to be said.
const replayRate = rp => rp.per_hour == null || rp.stake == null ? '' : `${money(rp.per_hour)} / h on ${stakeCount(rp.stake)}${CUR[game.ref.letter]}`;
const pct = (v, digits = 1) => v == null ? '<span class="dim">–</span>' : `<span class="${v > 0 ? 'up' : v < 0 ? 'down' : 'muted'}">${v > 0 ? '+' : ''}${(v * 100).toFixed(digits)}%</span>`;
const dur = h => h == null ? '–' : h < 1 ? Math.max(1, Math.round(h * 60)) + ' min' : h < 48 ? h.toFixed(1) + ' h' : Math.round(h / 24) + ' d';
// Minutes as people say them: "2 min", "1.5 min", never "2.000".
const mins = v => v == null || !isFinite(v) ? '–' : `${+(+v).toFixed(v >= 10 ? 0 : 1)} min`;
const plainPct = (v, digits = 0) => v == null ? '–' : (v * 100).toFixed(digits) + '%';
// "12 min ago" for a number of seconds, and for a time.
const agoSeconds = s => s < 5400 ? Math.max(1, Math.round(s / 60)) + ' min ago' : s < 172800 ? Math.round(s / 3600) + ' h ago' : Math.round(s / 86400) + ' d ago';
const ago = t => agoSeconds(Date.now() / 1000 - t);
// An item's picture. The two games give some items the same id and another picture, and a browser
// keeps a picture by its address: PoE 1 keeps the address it always had, the other game adds its name.
const iconUrl = id => `/icon?id=${encodeURIComponent(id)}${game.realm === 'poe1' ? '' : `&game=${game.realm}`}`;
const icon = id => `<img loading="lazy" alt="" src="${esc(iconUrl(id))}" onerror="this.outerHTML='<span class=ph></span>'">`;
const itemCell = (r, sub) => `<div class="item">${icon(r.id)}<div style="min-width:0"><b>${esc(r.name)}</b>${sub ? `<span class="sub">${sub}</span>` : ''}</div></div>`;
// "29 Chaos for 9" (what you pay for how many) / "64 for 1 Divine" (how many you give for what).
const order = (o, buying) => buying
  ? `${o.currency_units} ${curWord(o.currency)} <span class="dim">for</span> ${o.item_units}`
  : `${o.item_units} <span class="dim">for</span> ${o.currency_units} ${curWord(o.currency)}`;
// A price per item in a market's own currency, as the game states a ratio: "7.4 Exalted", "1 Divine for 14".
const about2 = v => v >= 100 ? Math.round(v).toLocaleString('en-US') : String(+v.toPrecision(2));
const eachPrice = (price, m) => price >= 0.95 ? `${about2(price)} ${about2(price) === '1' ? m.word : m.plural}` : `1 ${m.word} for ${about2(1 / price)}`;
// Where the two sides of a plan's market stood lately, which is what the game shows a player who
// wants to trade now (`traded` in a plan; the desk says it for PoE 2). Any order says it on hover.
const tradedTitle = (r, side) => {
  const key = r[`${side}_market`], at = r.traded?.[key], m = game.by?.[key];
  return at && m ? `In the ${m.word} market sellers lately got about ${eachPrice(at.low, m)} each, and buyers paid about ${eachPrice(at.high, m)}.` : '';
};
const tradedTitled = (r, side, html) => { const t = tradedTitle(r, side); return t ? `<span title="${esc(t)}">${html}</span>` : html; };
// Where the market trades at two prices the order above is far from both, so they go on the page,
// under it and without the currency the order already names: "sellers get 5", "buyers pay 1 for 12".
// A plan within one market says each under the order it competes with; a plan across two says both
// under the order in that market. The table has no width to spare, so each is a line of its own.
const tradedLines = (r, side) => {
  const at = r.traded?.[r[`${side}_market`]];
  if (!at?.two_prices) return '';
  const short = v => v >= 0.95 ? about2(v) : `1 for ${about2(1 / v)}`, t = esc(tradedTitle(r, side));
  const got = `<span class="sub" title="${t}">sellers get ${short(at.low)}</span>`, paid = `<span class="sub" title="${t}">buyers pay ${short(at.high)}</span>`;
  return r.buy_market !== r.sell_market ? got + paid : side === 'buy' ? got : paid;
};
// The same, as plain text for toasts and sentences: "8 Chaos for 1" buying, "1 for 8 Chaos" selling.
const ratioWords = (side, itemUnits, currencyUnits, currency) => side === 'buy' ? `${currencyUnits} ${currency} for ${itemUnits}` : `${itemUnits} for ${currencyUnits} ${currency}`;
// A small icon for the button used most: the hideout window.
const BI = {
  hideout: '<svg class="bi" viewBox="0 0 24 24"><path d="M4 5h16v14H4zM4 9h16M13 13h4v3h-4z"/></svg>',
};
// What to do with an order you posted, as the Ledger and the hideout window word it.
const ADVICE = { keep: 'Keep', 're-price': '<span class="gold">Re-price</span>', cancel: '<span class="down">Cancel</span>', collect: '<span class="up">Collect</span>' };
// The advice's reason in words, as the server gives it: it already names the plan's ratio and the Gold a re-post costs.
const adviceWhy = r => r.reason || '';
// The advice word as a button. Its reason is in the title, and a click opens it under the row, so a long
// reason never pushes the row's buttons off the window (adviceRows; the hideout window opens it in place).
const adviceWord = r => `<button type="button" class="adv" data-why="${r.id}" aria-expanded="false" title="${esc(adviceWhy(r))}">${ADVICE[r.advice] || esc(r.advice)}<span class="dim" aria-hidden="true"> ▸</span></button>`;
// The ratio to re-post at is written as the Ratio column writes the order's own.
const adviceCell = r => adviceWord(r)
  + (r.suggest ? `<div class="small" title="The ratio to post instead">→ ${r.suggest.item_units} for ${r.suggest.currency_units} ${curWord(wordOf(r.market))}</div>` : '')
  + (r.repost_gold != null ? `<div class="gold small" title="Gold is not refunded on cancel, so re-posting pays the fee again">re-post ≈ ${Math.round(r.repost_gold).toLocaleString('en-US')} Gold</div>` : '');
// The Orders table's reasons: a click on the advice opens its reason under the row; open ones stay open through a sort.
function adviceRows(wrap, rows) {
  const open = new Set(), byId = new Map(rows.map(r => [String(r.id), r]));
  const unfold = () => {
    wrap.querySelectorAll('tr.advx').forEach(tr => tr.remove());
    wrap.querySelectorAll('[data-why]').forEach(b => {
      const on = open.has(b.dataset.why), tr = b.closest('tr'), r = byId.get(b.dataset.why);
      b.setAttribute('aria-expanded', on); b.lastElementChild.textContent = on ? ' ▾' : ' ▸';
      if (on && r) tr.insertAdjacentHTML('afterend', `<tr class="tripx advx"><td class="l" colspan="${tr.children.length}">${esc(adviceWhy(r)) || '<span class="dim">No reason given.</span>'}</td></tr>`);
    });
  };
  wrap.addEventListener('click', e => {
    const b = e.target.closest('[data-why]'); if (!b) return;
    open.has(b.dataset.why) ? open.delete(b.dataset.why) : open.add(b.dataset.why);
    unfold();
  });
  wrap.addEventListener('rendered', unfold);
}
// A kind of flip plan, or a market, in words: "Chaos market", "Chaos → Divine".
const kindOf = kind => game.kinds.find(k => k.kind === kind);
const kindName = kind => { const k = kindOf(kind); return !k ? kind : k.buy === k.sell ? `${wordOf(k.buy)} market` : `${wordOf(k.buy)} → ${wordOf(k.sell)}`; };
// Currency icons in place of unit words. The letter or word stays in the page, so copying a price keeps
// its unit and the page still reads right if the icons cannot be fetched: style.css shows the icons
// only once <html> carries "icons", which it gets after the game's images have loaded (see showIcons).
// One mark for each currency of the game, by its letter (`setGame` writes them): " c", " d", " ex".
const CUR = {};
const curWord = name => { const m = game.words[name]; return m ? `<span class="cur ${m.letter} word" title="${esc(m.name)}">${m.word}</span>` : esc(name); };
// A market as a badge: one market, or buying in one and selling in another.
const marketTag = kind => {
  const k = kindOf(kind), ic = key => `<i class="ci ${game.by[key].letter}"></i>`;
  const icons = !k ? '' : k.buy === k.sell ? ic(k.buy) : `${ic(k.buy)}<i class="ia">→</i>${ic(k.sell)}`;
  return `<span class="tag mk ${k && k.buy !== k.sell ? 'cross' : kind}" title="${esc(kindName(kind))}">${icons}<span class="kt">${esc(kindName(kind))}</span></span>`;
};
// Tried at start and again after each new hour (see poll): on a first run the item list that names
// the icons arrives with the first sync, and the letters should not stay until a reload.
let iconsTrying = false;
function showIcons() {
  const root = document.documentElement;
  if (!game || iconsTrying || root.classList.contains('icons')) return;
  iconsTrying = true;
  const urls = game.markets.map(m => [m.letter, iconUrl(m.id)]);
  Promise.all(urls.map(([, u]) => new Promise((ok, no) => { const im = new Image(); im.onload = ok; im.onerror = no; im.src = u; })))
    .then(() => { for (const [letter, u] of urls) root.style.setProperty(`--ic-${letter}`, `url("${u}")`); root.classList.add('icons'); }, () => { /* letters stay */ })
    .finally(() => { iconsTrying = false; });
}

// One redraw a frame, however fast the keys or the clicks come.
const soon = fn => { let due = false; return () => { if (!due) { due = true; requestAnimationFrame(() => { due = false; fn(); }); } }; };
// What you chose on a table (the column it is sorted by, how far "show more" went), by the table's name,
// so that a redraw for a new hour, a recorded order, a search or another currency keeps it.
const tableChoice = new Map();
// A long table draws the rows a window shows first and the rest a frame later, so that a key typed into
// a search box is answered at once. Not while the page is scrolled: a redraw must not move what you read.
const FIRST_ROWS = 60;
// A sortable table. cols: [{h, f(row)->html, s(row)->sortable value, l: left-aligned, title}]
// `id` names the table so that its sort and length are remembered (see tableChoice).
function table(cols, rows, { sort = null, desc = true, onRow = null, limit = 200, empty = 'Nothing to show.', dense = false, id = null } = {}) {
  const wrap = document.createElement('div'); wrap.className = dense ? 'tw dense' : 'tw';
  let shown = limit, data = rows, pass = 0;
  const kept = id ? tableChoice.get(id) : null;
  // A choice made on other columns (the table changed shape) is not this table's.
  if (kept && cols[kept.sort]?.s && plain(cols[kept.sort].h) === kept.h) { sort = kept.sort; desc = kept.desc; }
  if (kept) shown = Math.max(limit, kept.shown);
  const keep = () => { if (id) tableChoice.set(id, { sort, desc, shown, h: sort == null ? null : plain(cols[sort].h) }); };
  const body = (from, to) => data.slice(from, to).map((r, n) => `<tr class="${onRow ? 'click' : ''}" data-n="${from + n}">${cols.map(c => `<td class="${c.l ? 'l' : 'num'}">${c.f(r)}</td>`).join('')}</tr>`).join('');
  const render = () => {
    const turn = ++pass;
    data = sort == null ? rows : [...rows].sort((a, b) => {
      const x = cols[sort].s(a), y = cols[sort].s(b);
      if (x == null) return 1; if (y == null) return -1;
      return (typeof x === 'string' ? x.localeCompare(y) : x - y) * (desc ? -1 : 1);
    });
    if (!data.length) { wrap.innerHTML = `<div class="empty">${empty}</div>`; return; }
    const all = Math.min(shown, data.length), first = all > FIRST_ROWS && !(document.querySelector('#main')?.scrollTop > 0) ? FIRST_ROWS : all;
    wrap.innerHTML = `<table><thead><tr>${cols.map((c, i) => `<th class="${c.l ? 'l ' : ''}${c.s ? 'sort ' : ''}${i === sort ? 'sorted' : ''}" data-i="${i}" title="${esc(c.title || '')}">${c.h}${i === sort ? (desc ? ' ↓' : ' ↑') : ''}</th>`).join('')}</tr></thead>
      <tbody>${body(0, first)}</tbody></table>
      ${data.length > shown ? `<div class="empty"><button class="btn" data-more>Show ${Math.min(200, data.length - shown)} more (${data.length} in all)</button></div>` : ''}`;
    wrap.dispatchEvent(new CustomEvent('rendered'));
    if (first < all) requestAnimationFrame(() => {
      if (turn !== pass) return;  // drawn again meanwhile
      wrap.querySelector('tbody').insertAdjacentHTML('beforeend', body(first, all));
      wrap.dispatchEvent(new CustomEvent('rendered'));
    });
  };
  // One listener for the whole table: its rows come and go with every redraw.
  wrap.addEventListener('click', e => {
    const th = e.target.closest('th.sort');
    if (th) { const i = +th.dataset.i; if (sort === i) desc = !desc; else { sort = i; desc = true; } keep(); render(); return; }
    if (e.target.closest('[data-more]')) { shown += 200; keep(); render(); return; }
    const tr = onRow && !e.target.closest('button,a,input') ? e.target.closest('tbody tr[data-n]') : null;
    if (tr) onRow(data[+tr.dataset.n]);
  });
  render();
  return wrap;
}
// A panel. `more` is its explanation, behind an ⓘ next to the title (see about).
const panel = (title, cls, right = '', more = '') => {
  const el = document.createElement('section'); el.className = 'panel ' + cls;
  el.innerHTML = `<header><h2>${title}</h2>${about(plain(title), more)}<span class="grow"></span>${right}</header>`;
  return el;
};
// A page's head: its title, an ⓘ with what the page is and how its numbers are made, and at most one short line.
const pageHead = (title, more = '', line = '') => `<div class="head"><div><div class="ttl"><h1>${title}</h1>${about(plain(title), more)}</div>${line ? `<p>${line}</p>` : ''}</div></div>`;

// ------------------------------------------------------------------- about
// Explanations wait behind a small ⓘ, so a page opens on its numbers and controls. The text travels with
// its button in a <template>, so a panel drawn anywhere (a page, the item panel, the hideout window) needs
// nothing else, and one popover shows it, fixed to the window like the parts of a Divine: it never pushes
// a table, and a long text scrolls inside it. A click on the ⓘ, a click outside or Esc closes it again.
const plain = html => String(html).replace(/<[^>]*>/g, '').replace(/\s+/g, ' ').trim();
const ABOUT_ICON = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.5"/></svg>';
const about = (name, html) => html
  ? `<button type="button" class="abt" data-about aria-expanded="false" aria-controls="about" aria-label="About ${esc(name)}" title="About ${esc(name)}">${ABOUT_ICON}</button><template>${html}</template>`
  : '';
let aboutFrom = null;  // the button whose explanation is open
const aboutOpen = () => !!aboutFrom && !$('#about').hidden;
function openAbout(btn) {
  closeAbout();
  let pop = $('#about');
  if (!pop) { pop = document.createElement('aside'); pop.id = 'about'; pop.setAttribute('role', 'region'); document.body.append(pop); }
  const name = btn.getAttribute('aria-label');
  pop.setAttribute('aria-label', name);
  pop.innerHTML = `<header><h2>${esc(name.replace(/^About /, ''))}</h2><span class="grow"></span><button type="button" class="btn ghost" data-aboutx title="Close (Esc)" aria-label="Close">✕</button></header><div class="body">${btn.nextElementSibling?.innerHTML || ''}</div>`;
  pop.hidden = false; pop.scrollTop = 0;
  btn.setAttribute('aria-expanded', 'true'); aboutFrom = btn;
  // Under the button, or above it when the window has more room there; never off the window's edges.
  const r = btn.getBoundingClientRect(), gap = 6, edge = 8;
  const below = innerHeight - r.bottom - gap - edge, above = r.top - gap - edge;
  pop.style.left = `${Math.round(Math.max(edge, Math.min(r.left - 10, innerWidth - pop.offsetWidth - edge)))}px`;
  if (below >= 220 || below >= above) { pop.style.top = `${Math.round(r.bottom + gap)}px`; pop.style.bottom = ''; pop.style.maxHeight = `${Math.max(120, below)}px`; }
  else { pop.style.top = ''; pop.style.bottom = `${Math.round(innerHeight - r.top + gap)}px`; pop.style.maxHeight = `${above}px`; }
}
function closeAbout(refocus = false) {
  const pop = $('#about'), from = aboutFrom;
  if (pop) pop.hidden = true;
  aboutFrom = null;
  if (from) { from.setAttribute('aria-expanded', 'false'); if (refocus && from.isConnected) from.focus(); }
}
document.addEventListener('click', e => {
  const b = e.target.closest('[data-about]');
  if (b) { const again = b === aboutFrom; closeAbout(); if (!again) openAbout(b); return; }
  if (e.target.closest('[data-aboutx]')) return closeAbout(true);
  if (aboutOpen() && !e.target.closest('#about')) closeAbout();
});
// A page that scrolls or a window that changes size would leave it hanging away from its button.
document.addEventListener('scroll', e => { if (aboutOpen() && !(e.target instanceof Node && $('#about').contains(e.target))) closeAbout(); }, true);
window.addEventListener('resize', () => { if (aboutOpen()) closeAbout(); });

// --------------------------------------------------------------------- nav
const ICONS = {
  desk: '<path d="M3 12l9-8 9 8M5 10v10h14V10"/>', markets: '<path d="M4 19V5M4 19h16M8 15l3-4 3 2 5-7"/>',
  flips: '<path d="M4 8h13l-3-3M20 16H7l3 3"/>', arbitrage: '<path d="M12 3l8 5v8l-8 5-8-5V8zM12 3v18M4 8l16 8M20 8L4 16"/>',
  league: '<path d="M5 21V4M5 4h12l-2 4 2 4H5"/>',
  ledger: '<path d="M6 3h12v18l-3-2-3 2-3-2-3 2zM9 8h6M9 12h6"/>',
  stash: '<path d="M3 9h18v11H3zM3 9l2-4h14l2 4M10 13h4"/>',
};
const PAGES = [['desk', 'Desk'], ['markets', 'Markets'], ['flips', 'Flips'], ['arbitrage', 'Arbitrage'], ['ledger', 'Ledger'], ['stash', 'Stash'], ['league', 'League start']];
// poe.ninja, quietly: on or off, and when its prices were last fetched.
function ninjaLine() {
  const n = state.status?.ninja;
  if (!n || !poe1()) return '';  // the desk asks poe.ninja for PoE 1's card rewards only
  const what = state.practice ? 'not used in practice (its prices are today’s)' : !n.on ? 'off' : n.last_run ? `${n.from_cache ? 'last fetched' : 'fetched'} ${ago(n.last_run)}${n.errors?.length ? ' <span class="gold" title="' + esc(n.errors.join('; ')) + '">(last try failed)</span>' : ''}` : 'on, not fetched yet';
  return `<span title="Prices for card rewards the exchange does not trade">poe.ninja: ${what}</span><br>`;
}
// The Gold fee table, as quietly: how many items it lists and when it was fetched.
function feesLine() {
  const f = state.status?.fees;
  if (!f) return '';
  const failed = f.error ? ` <span class="gold" title="${esc(f.error)}">(last try failed)</span>` : '';
  const what = f.items ? `${f.items.toLocaleString()} items, fetched ${ago(f.fetched)}${f.stale ? ' (from an earlier league)' : ''}${failed}` : `not fetched yet${failed}`;
  return `<span title="What each item costs in Gold to order on the exchange. Fetched once per league.">Gold fees (${feeSite()}): ${what}</span><br>`;
}
// Whose image host PoE 2's item pictures are read from; PoE 1's are from GGG's own picture address.
const picturesLine = () => poe1() ? '' : '<span title="Each picture is fetched once, when a page first shows the item, and kept on this machine.">Item pictures: poe2db.tw</span><br>';
// The menu can fold into a rail of icons, which leaves the tables more room. Labels and the footer
// stay a hover away, and the choice is remembered on this machine.
const railOn = () => { try { return localStorage.navRail === '1'; } catch { return false; } };
const FOLD = '<svg viewBox="0 0 24 24"><path d="M15 6l-6 6 6 6"/></svg>', INFO = '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.5"/></svg>';
function renderNav(page) {
  const rail = railOn();
  $('#nav').classList.toggle('rail', rail);
  $('#nav').innerHTML = `<div class="brand"><img src="/mark.svg" alt=""><span>Vaal Street</span></div>
    ${PAGES.map(([id, label]) => `<a href="#/${id}" class="${id === page ? 'on' : ''}" aria-label="${label}"><svg viewBox="0 0 24 24">${ICONS[id]}</svg><span class="lb">${label}</span></a>`).join('')}
    <span class="spacer"></span>
    <button class="railbtn" id="railBtn" title="${rail ? 'Show the menu labels' : 'Fold the menu into icons'}" aria-label="${rail ? 'Show the menu labels' : 'Fold the menu into icons'}">${FOLD}<span class="lb">Fold the menu</span></button>
    <div class="footwrap"><button class="info" aria-label="Shortcuts and credits" title="Shortcuts and credits">${INFO}</button>
    <div class="foot"><kbd>/</kbd> search &nbsp; <kbd>H</kbd> hideout<br><kbd>?</kbd> <a href="#" id="tourLink">tour of the desk</a><br>${ninjaLine()}${feesLine()}${picturesLine()}Not affiliated with Grinding Gear Games.</div></div>`;
  $('#tourLink').onclick = e => { e.preventDefault(); openTour(); };
  $('#railBtn').onclick = () => { try { localStorage.navRail = rail ? '0' : '1'; } catch { /* stays as it is */ } renderNav(page); };
}
// The Divine price flashes green or red when a new hour moves it.
let lastBridge = { key: null, v: null };
function bridgeFlash(sm) {
  const key = `${state.league}|${state.practice ? 'practice' : 'live'}`, prev = lastBridge;
  lastBridge = { key, v: sm?.bridge ?? null };
  if (!sm || prev.key !== key || prev.v == null || sm.bridge == null || sm.bridge === prev.v) return '';
  return sm.bridge > prev.v ? 'flash-up' : 'flash-down';
}
// The top bar is written only when what it shows changed. The page looks at the desk every 20 seconds,
// and writing the bar each time closed the league list under the pointer and cut the Divine's flash short.
// `idle` is that look, with nothing new to draw: it also leaves the bar alone while the league list has
// the focus, since the minute that passed is no reason to close a list you are choosing from.
let topShown = null;
function renderTop(idle = false) {
  const s = state.status, sync = s.sync, sm = state.summary, flashed = bridgeFlash(sm);
  const leagues = (s.leagues || []).filter(l => l.kind !== 'variant' || l.league === state.league).slice(0, 40);
  const bar = flash => `
    ${gameSwitch()}<select id="leagueSel" title="${state.practice ? 'Stop the practice to change league' : 'League'}" ${state.practice ? 'disabled' : ''}>${leagues.map(l => `<option value="${esc(l.league)}" ${l.league === state.league ? 'selected' : ''}>${esc(l.league)}${l.family ? ` · ${esc(familyWord(l.family))}` : ''}</option>`).join('')}</select>
    ${sm ? `<div class="stat orb" data-divfrac role="button" tabindex="0" title="Parts of a ${game.store.word} in ${game.base.word}, and a converter"><i class="ci ${game.store.letter} big"></i><div><b${flash ? ` class="${flash}"` : ''}>${fmt(sm.bridge)}${CUR[game.base.letter]} ${pct(sm.bridge_change_24h)}</b><span>${game.store.name}</span></div></div>
    <div class="stat" title="${sm.league_day == null ? 'The archive does not reach back to this league’s first hour.' : ''}"><b>Day ${sm.league_day ?? '–'}</b><span>of league</span></div>
    <div class="stat"><b>${compactMoney(sm.value_24h, sm)}</b><span>traded, 24h</span></div>
    ${state.practice ? `<div class="stat"><b class="violet">${esc(practiceTime(state.practice))}</b><span>practice hour</span></div>` : `<div class="stat"><b>${ago(sm.as_of + 3600)}</b><span>latest hour</span></div>`}` : ''}
    <span class="grow"></span>
    <div class="sync" title="${esc(sync.error || sync.other_error || '')}"><span class="dot ${sync.error ? 'err' : sync.running ? 'busy' : ''}"></span>${esc(sync.error ? 'Sync failed' : sync.message)}</div>
    <div class="seg" id="unitSeg" title="Show prices in ${orList(game.order.map(m => m.word))}">${game.order.map(m => `<button class="${state.unit === m.key ? 'on' : ''}" data-u="${m.key}" title="Prices in ${m.word}"><i class="ci ${m.letter}"></i><span class="kt">${m.word}</span></button>`).join('')}</div>
    <button class="btn" id="hideoutBtn" title="Compact always-on-top view (H)">${BI.hideout}Hideout</button>`;
  const now = bar('');  // without the flash, which is a moment and not a state
  if (now !== topShown && !(idle && document.activeElement?.id === 'leagueSel')) {
    topShown = now;
    $('#top').innerHTML = bar(flashed);
    bindTop();
  }
  if ($('#dfrac') && !$('#dfrac').hidden) drawFractions();  // a new hour or practice step moves the Divine price
}
function bindTop() {
  if ($('#gameSeg')) $('#gameSeg').onclick = e => { const g = e.target.closest('[data-g]')?.dataset.g; if (g && g !== game.realm) switchGame(g); };
  if (!$('#leagueSel')) return;  // the bar of a game with no history yet holds the game switch alone
  $('#leagueSel').onchange = async e => { state.league = e.target.value; await api('/api/league', { league: state.league }); state.summary = null; route(); };
  // The other currency is the same answers shown differently: the page is drawn again from what it has.
  $('#unitSeg').onclick = e => { const u = e.target.closest('[data-u]')?.dataset.u; if (u && u !== state.unit) { state.unit = localStorage[gameKey('unit')] = u; route({ again: true }); } };
  $('#hideoutBtn').onclick = openHideout;
}
// The game switch, next to the league list: the desk keeps both games' markets current, and this says
// which one it shows. Each game has its own ledger. A rehearsal plays one game's past, so it is
// stopped before the other game is shown; the desk refuses the switch until then.
const gameSwitch = () => games.length < 2 ? '' : `<div class="seg" id="gameSeg" title="Game">${games.map(g => `<button type="button" data-g="${esc(g.realm)}" class="${g.realm === game.realm ? 'on' : ''}" title="${state.practice ? 'Stop the practice to change game' : esc(g.name)}" ${state.practice ? 'disabled' : ''}>${esc(g.short)}</button>`).join('')}</div>`;
// The desk may take a few seconds to show the other game. The window says it is working, and loads
// again once the desk has switched: every page, list and remembered choice is then the other game's.
async function switchGame(realm) {
  if (leaving || document.body.dataset.switching) return;
  document.body.dataset.switching = '1'; document.body.classList.add('busy');
  for (const b of document.querySelectorAll('#gameSeg button')) b.disabled = true;
  try { await api('/api/game', { game: realm }); leave(); }
  catch (err) {
    delete document.body.dataset.switching; document.body.classList.remove('busy');
    for (const b of document.querySelectorAll('#gameSeg button')) b.disabled = !!state.practice;
    if (!leaving) toast(err.message, true);
  }
}

// ------------------------------------------------------- parts of a Divine
// Prices under one Divine are paid in the everyday currency, so 0.1 to 0.9 Divine in whole Chaos (in
// PoE 2, whole Exalted), and a converter both ways: from each cheaper currency into Divines, and from
// Divines into each of them. It reads the prices the top bar shows (state.bridge, state.rates), so in
// a rehearsal it follows the practice hour. Opened from any [data-divfrac] (the top bar's Divine
// price, the hideout's).
const fractionFields = () => [...game.order.filter(m => m !== game.store), game.store];
function openFractions(anchor) {
  let pop = $('#dfrac');
  if (!pop) {
    const S = game.store;
    pop = document.createElement('aside'); pop.id = 'dfrac'; pop.setAttribute('aria-label', `Parts of a ${S.word}`); document.body.append(pop);
    pop.innerHTML = `<header><h2>Parts of a ${S.word}</h2><span class="grow"></span><button type="button" class="btn ghost" data-x title="Close (Esc)">✕</button></header>
      <div data-parts></div>${fractionFields().map(m => `
      <div class="conv"><label class="f">${m.plural}<input type="number" name="f${m.letter}" min="0" step="any" placeholder="${m === S ? '0.5' : '75'}"></label><span data-f${m.letter} class="muted"></span></div>`).join('')}`;
    pop.oninput = drawFractions;
    pop.onclick = e => { if (e.target.closest('[data-x]')) closeFractions(); };
    pop.onkeydown = e => { if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeFractions(); } };
  }
  pop.hidden = false;
  const r = anchor.getBoundingClientRect();
  pop.style.top = `${Math.round(r.bottom + 6)}px`;
  pop.style.left = `${Math.round(Math.max(6, Math.min(r.left, innerWidth - pop.offsetWidth - 6)))}px`;
  drawFractions();
}
function drawFractions() {
  const pop = $('#dfrac'), b = state.bridge, S = game.store, B = game.base;
  if (!pop) return;
  if (!b) { $('[data-parts]', pop).innerHTML = `<p class="muted">No ${S.word} price yet.</p>`; return; }
  $('[data-parts]', pop).innerHTML = `<p class="muted small">1 ${S.word} is ${fmt(b)}${CUR[B.letter]}${state.practice ? ' at the practice hour' : ''}.</p>
    <div class="parts">${[1, 2, 3, 4, 5, 6, 7, 8, 9].map(k => `<span>0.${k}${CUR[S.letter]}</span><b>${Math.round(k / 10 * b)}${CUR[B.letter]}</b>`).join('')}</div>`;
  // One Divine in a cheaper currency: the top bar's price for the everyday one, the two rates for another.
  const perStore = m => m === B ? b : rateOf(S.key) / rateOf(m.key);
  const cheaper = fractionFields().filter(m => m !== S && perStore(m) > 0);
  for (const m of fractionFields()) {
    const typed = $(`[name="f${m.letter}"]`, pop).value.trim(), v = typed === '' ? null : +typed, out = $(`[data-f${m.letter}]`, pop);
    out.innerHTML = v == null ? '' : !(v >= 0 && isFinite(v)) ? 'Type an amount of zero or more.'
      : m !== S ? (perStore(m) > 0 ? `= ${fmt(v / perStore(m))}${CUR[S.letter]}` : `No ${m.word} price yet.`)
      : `= ${cheaper.map(o => `${fmt(v * perStore(o))}${CUR[o.letter]}`).join(' <span class="dim">or</span> ')}`;
  }
}
function closeFractions() { const pop = $('#dfrac'); if (pop) pop.hidden = true; }
const fractionsOpen = () => $('#dfrac') && !$('#dfrac').hidden;
document.addEventListener('click', e => {
  const anchor = e.target.closest('[data-divfrac]');
  if (anchor) { fractionsOpen() ? closeFractions() : openFractions(anchor); return; }
  if (fractionsOpen() && !e.target.closest('#dfrac')) closeFractions();
});
document.addEventListener('keydown', e => {
  const anchor = e.target.closest?.('[data-divfrac]');
  if (anchor && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); openFractions(anchor); $('#dfrac input').focus(); }
});

// -------------------------------------------------------------------- views
async function loadDesk() {
  const want = state.league;
  const d = await api(withLeague('/api/desk'));
  // The top bar, the item list and every later request (a recorded trade too) read these. An answer
  // for a league the player has since left must not put that league back. It is told by the league
  // and not by which draw asked: the league list sets the league first and draws only after the
  // desk has stored the choice, and an answer may land in between. With no league chosen (the first
  // look, or a rehearsal that just ended) the desk's answer names it.
  if (state.league == null || state.league === want || d.summary.league === state.league) {
    state.summary = d.summary; priced(d.summary); state.league = d.summary.league; state.market = d.market;
  }
  return d;
}

// A part of a page that fills in when its answer comes. In its first seconds after a start the desk is
// still working out the plans, the round trips and the league figures; a page then opens on what is
// ready and says, where the answer will go, what it is waiting for.
function later(place, promise, draw, waiting) {
  place.className = 'empty wait'; place.textContent = waiting;
  promise.then(v => place.replaceWith(...[draw(v)].flat().filter(Boolean))).catch(err => { place.className = 'empty'; place.textContent = err.message; });
}
async function viewDesk(main) {
  const asked = [api(withLeague('/api/flips', { share: state.share, limit: 40, ...bankQuery() })), api(withLeague('/api/arbitrage', { share: state.share, ...bankQuery() })), api(withLeague('/api/league', { horizon: 7, unit: game.store.key })), api(withLeague('/api/ledger', { share: state.share }))];
  for (const p of asked) p.catch(() => {});  // each failure is shown where its answer would go
  const d = await loadDesk();
  // The four answers usually come together; the others get a moment before the page opens without them.
  await Promise.race([Promise.allSettled(asked), new Promise(done => setTimeout(done, 150))]);
  const [flipsAsked, setsAsked, leagueAsked, ordersAsked] = asked;
  renderTop();
  const s = d.summary, liquid = d.market.filter(r => r.value_24h > sized(20000) && r.active > 0.8 && r.change_24h != null);
  const movers = [...liquid].sort((x, y) => y.change_24h - x.change_24h);
  main.innerHTML = `${pageHead(`${esc(s.league)} desk`, `<p>What is worth doing this hour, from the exchange’s latest published prices.</p>
      <p>The exchange publishes an hour only after it ends, so the desk is one to two hours behind the game. Check the live ratio in game before you trade.</p>
      <p>Click any row for the item’s chart and flip plans. Star items in Markets to fill the watchlist.</p>`)}
    <div id="mine"></div><div class="grid" id="g"></div>`;
  const g = $('#g', main);
  const place = () => document.createElement('div');

  // The player's orders first: what needs them now. The rest of the page is what you could do next. The league,
  // its day, the Divine price and the age of the latest hour are in the top bar, and not repeated here.
  ordersAsked.then(led => {
    const all = led.orders || [], act = needsYou(all), fine = all.length - act.length, mine = $('#mine', main);
    if (!all.length) return;
    if (!act.length) {
      mine.innerHTML = `<p class="muted small" style="margin:0 0 12px">${all.length} order${all.length === 1 ? '' : 's'} on the exchange, fine where ${all.length === 1 ? 'it is' : 'they are'}. <a href="#/ledger">Orders →</a></p>`;
      return;
    }
    const acts = orderActions(led);
    const p = panel(`${act.length} order${act.length === 1 ? ' needs' : 's need'} you`, '', `<span class="muted small">${fine ? `${fine} more ${fine === 1 ? 'is' : 'are'} fine · ` : ''}</span><a href="#/ledger">All orders →</a>`,
      '<p>The orders you recorded that need something from you now: re-price (with the ratio to post instead), cancel or collect, or check in game because the desk thinks more of it has filled. Click the advice for its reason. The buttons record what you did in game; nothing is sent to the game. The orders that are fine are on the Ledger page.</p>');
    p.style.marginBottom = '14px';
    const t = table([
      { h: 'Item', l: 1, f: r => itemCell({ id: r.item, name: r.name }, `${r.side === 'buy' ? 'buying' : 'selling'} ${ratioWords(r.side, r.item_units, r.currency_units, curWord(wordOf(r.market)))}`) },
      { h: 'Filled', f: r => `${fmt(r.filled)} / ${fmt(r.units)}${acts.proposedLine(r)}` },
      { h: 'Age', f: r => dur(r.age / 3600), title: 'How long this order has stood at its ratio' },
      { h: 'Advice', l: 1, f: adviceCell },
      { h: '', f: r => acts.buttons(r, false) },
    ], act, { onRow: r => openItem(r.item) });
    adviceRows(t, act);
    p.addEventListener('click', acts.onClick);
    p.append(t); mine.append(p);
  }).catch(err => { $('#mine', main).innerHTML = `<p class="muted small" style="margin:0 0 12px">Orders: ${esc(err.message)}</p>`; });

  const flips = panel(+state.filters.capital > 0 ? `Best flips for ${fmt(+state.filters.capital)}${CUR[game.ref.letter]}` : 'Best flips right now', 'c7', '<a href="#/flips">All flips →</a>');
  later(flips.appendChild(place()), flipsAsked, f => table([
    { h: 'Item', l: 1, f: r => itemCell(r, `${marketTag(r.kind)}${flipWarn(r)}`) },
    { h: 'Buy order', f: r => tradedTitled(r, 'buy', order(r.buy_order, true)) + tradedLines(r, 'buy'), title: 'Currency you pay, for how many items' },
    { h: 'Sell order', f: r => tradedTitled(r, 'sell', order(r.sell_order, false)) + tradedLines(r, 'sell'), title: 'Items you give, for how much currency' },
    { h: 'Margin', f: r => pct(r.margin) },
    { h: 'Est. / hour', f: r => money(r.profit_per_hour) },
  ], f.flips.slice(0, 8), { onRow: r => openItem(r.id), empty: 'No market is liquid enough for a plan yet.' }), 'Working out this hour’s flip plans…');
  g.append(flips);

  const sets = panel(+state.filters.capital > 0 ? `Conversions within ${fmt(+state.filters.capital)}${CUR[game.ref.letter]}` : 'Sets worth completing', 'c5', '<a href="#/arbitrage">All conversions →</a>');
  later(sets.appendChild(place()), setsAsked, a => table([
    { h: 'Set', l: 1, f: r => itemCell(r, `${r.need} → ${r.gives} ${esc(r.reward)}`) },
    { h: 'Cost', f: r => money(r.cost) }, { h: 'Worth', f: r => money(r.proceeds) }, { h: 'Margin', f: r => pct(r.margin) },
  ], a.conversions.filter(r => r.margin > 0.02 && (r.value_24h || 0) >= sized(2000) && (r.reward_value_24h ?? Infinity) >= sized(2000) && (!(+state.filters.capital > 0) || r.cost <= +state.filters.capital)).sort((x, y) => (+state.filters.capital > 0 ? y.margin - x.margin : y.profit_per_hour - x.profit_per_hour)).slice(0, 8), { onRow: r => openItem(r.id), empty: poe1() ? 'No set is currently cheaper than its reward.' : 'No conversion is worth making right now.' }), 'Working out this hour’s conversions…');
  g.append(sets);
  const mv = (title, rows) => {
    const p = panel(title, 'c4');
    p.append(table([{ h: 'Item', l: 1, f: r => itemCell(r) }, { h: 'Price', f: r => money(r.price) }, { h: '24h', f: r => pct(r.change_24h) }], rows, { onRow: r => openItem(r.id) }));
    return p;
  };
  g.append(mv('Rising (24h)', movers.slice(0, 7)), mv('Falling (24h)', movers.slice(-7).reverse()));

  const watched = d.market.filter(r => r.watched);
  const w = panel('Watchlist', 'c4');
  w.append(table([{ h: 'Item', l: 1, f: r => itemCell(r) }, { h: 'Price', f: r => money(r.price) }, { h: '24h', f: r => pct(r.change_24h) }], watched,
    { onRow: r => openItem(r.id), empty: 'Star an item in Markets to pin it here and in Hideout mode.' }));
  g.append(w);

  // What past leagues did from this day on: two more panels, added when the league figures are there.
  leagueAsked.then(lg => {
    const pb = lg.playbook.items.filter(r => r.traded_now && (r.value_now || 0) >= sized(5000));
    if (!pb.length || lg.truncated) return;
    const cols = [
      { h: 'Item', l: 1, f: r => itemCell(r) },
      { h: 'Typical move', f: r => pct(r.median, 0), title: `Median over the next 7 days in past leagues, priced in ${game.store.word}` },
      { h: 'Rose in', f: r => `${Math.round(r.up_share * r.n)} of ${r.n}` },
    ];
    const hint = `<a href="#/league">Day ${lg.day} playbook →</a>`;
    const up = panel('Past leagues: rose from here', 'c6', hint), down = panel('Past leagues: fell from here', 'c6', hint);
    up.append(table(cols, pb.filter(r => r.median > 0).slice(0, 6), { onRow: r => openItem(r.id) }));
    down.append(table(cols, pb.filter(r => r.median < 0).reverse().slice(0, 6), { onRow: r => openItem(r.id) }));
    g.append(up, down);
  }, err => g.insertAdjacentHTML('beforeend', `<div class="empty c12">Past leagues: ${esc(err.message)}</div>`));
}

// A page's search box: the table follows what is typed, once a frame. Escape and the box's own ✕ empty
// a search box without an "input" event (the browser says "search"), so both are listened to; otherwise
// the box would be empty and the table still filtered.
function searchBox(box, f, draw) {
  const drawSoon = soon(draw);
  box.oninput = box.onsearch = () => { if (f.q !== box.value) { f.q = box.value; drawSoon(); } };
}
// Enter in a page's search box opens the first row of its table: type a name, press Enter, read the chart.
// The table is drawn first, in case the last key is still waiting for its frame.
function openFirst(e, main, draw) {
  if (e.key !== 'Enter' || e.isComposing) return;
  e.preventDefault(); draw();
  const first = $('#tbl tbody tr[data-n]', main); if (!first) return;
  // Out of the box, as after a click on the row: the next Escape closes the item's panel, and does not
  // empty the search first.
  e.target.blur(); first.click();
}
async function viewMarkets(main) {
  const d = await loadDesk(); renderTop();
  const f = state.filters, cats = [...new Set(d.market.map(r => r.category))].sort();
  main.innerHTML = `${pageHead('Markets', `<p>Every item that trades on the exchange.</p>
      <ul><li><b>Price</b> is the model’s fair value. The ± after it says how sure the model is of the value now; hover it for the range. It is not a forecast: single trades often land outside.</li>
      <li>${andList(game.order.map(m => `<b>vs ${m.word}</b>`))} are what the item’s ${game.markets.length === 2 ? 'two' : game.markets.length} markets actually pay. ${game.markets.length === 2 ? `The ${game.store.word} market is usually dearer, and for cheap items by a lot.` : `The ${game.store.word} market usually pays the most.`}</li>
      <li>The 24h and 7d changes are blank in an item’s first day of the league: launch prices are no level to compare with.</li></ul>
      <p>Click an item for its chart. Tick “Watchlist only” to copy a search string for the game’s search box.</p>`)}
    <div class="bar">
      <label class="f">Search<input type="search" id="q" placeholder="Item name" value="${esc(f.q)}"></label>
      <label class="f">Category<select id="cat"><option value="">All</option>${cats.map(c => `<option ${c === f.category ? 'selected' : ''}>${esc(c)}</option>`).join('')}</select></label>
      <label class="f">Min. traded / 24h (${game.ref.letter})<input type="number" id="minv" value="${f.minValue}" min="0" step="${sized(500)}"></label>
      <label class="f" style="flex-direction:row;align-items:center;gap:6px;padding-bottom:6px"><input type="checkbox" id="wonly" ${f.watched ? 'checked' : ''}> Watchlist only</label>
      <button class="btn" id="ssBtn" hidden title="A search string for the game's search box that finds the items shown">Copy search string</button>
      <span class="muted small" id="count" style="padding-bottom:7px"></span>
    </div><section class="panel" id="tbl"></section>`;
  const draw = () => {
    const q = f.q.toLowerCase();
    const rows = d.market.filter(r => (!q || r.name.toLowerCase().includes(q)) && (!f.category || r.category === f.category) && (r.value_24h || 0) >= f.minValue && (!f.watched || r.watched));
    $('#count', main).textContent = `${rows.length} of ${d.market.length} items`;
    const ss = $('#ssBtn', main);  // for the watchlist: shown with "Watchlist only" on
    ss.hidden = !f.watched || !rows.length;
    ss.onclick = () => openSearchString(rows.map(r => r.id), 'your watchlist');
    // What bids: Chaos where everything is counted in it, and each market's own currency otherwise.
    const bids = game.ref === game.base ? game.ref.word : 'currency';
    const cols = [
      { h: '', l: 1, f: r => `<button class="star ${r.watched ? 'on' : ''}" data-watch="${esc(r.id)}" title="Watch">★</button>` },
      { h: 'Item', l: 1, f: r => itemCell(r, esc(r.category)), s: r => r.name },
      { h: 'Price', f: r => `${money(r.price)}${fairRange(r)}`, s: r => r.price, title: 'Fair value, and how sure the model is of it (±). How sure the model is about the value now. Not a forecast: single trades often land outside.' },
      { h: '24h', f: r => pct(r.change_24h), s: r => r.change_24h },
      { h: '7d', f: r => pct(r.change_7d), s: r => r.change_7d },
      ...game.order.map(m => ({ h: `vs ${m.word}`, f: r => money(r[m.key]), s: r => r[m.key], title: `Typical price in the item-for-${m.word} market${m === game.ref ? '' : `, at the current ${m.word} price`}` })),
      { h: `${game.store.word} premium`, f: r => pct(r.premium), s: r => r.premium, title: `How much more the ${game.store.word} market pays than the ${game.base.word} market` },
      { h: 'Traded 24h', f: r => money(r.value_24h), s: r => r.value_24h },
      { h: 'Bids vs offers', f: r => r.imbalance == null ? '–' : `<span class="meter" title="${r.imbalance > 0 ? `More ${bids} bidding than items offered` : `More items offered than ${bids} bidding`}"><i style="left:${r.imbalance > 0 ? 50 : 50 + r.imbalance * 50}%;width:${Math.abs(r.imbalance) * 50}%;background:var(--${r.imbalance > 0 ? 'up' : 'down'})"></i></span>`, s: r => r.imbalance, title: `Resting ${bids} bids against resting item offers` },
      { h: '3 days', f: r => spark(r.spark, r.change_24h >= 0 ? 'var(--up)' : 'var(--down)') },
    ];
    // Sorted by what trades most; the column's place depends on how many markets the game has.
    const t = table(cols, rows, { id: 'markets', sort: cols.findIndex(c => c.h === 'Traded 24h'), onRow: r => openItem(r.id), empty: 'No item matches these filters.' });
    t.addEventListener('click', async e => {
      const b = e.target.closest('[data-watch]'); if (!b) return;
      const row = d.market.find(r => r.id === b.dataset.watch); row.watched = !row.watched; b.classList.toggle('on', row.watched); if (row.watched) { b.classList.add('pop'); b.onanimationend = () => b.classList.remove('pop'); }
      await api('/api/watch', { league: state.league, item: row.id, on: row.watched });
    });
    $('#tbl', main).replaceChildren(t);
  };
  searchBox($('#q', main), f, draw);
  $('#q', main).onkeydown = e => openFirst(e, main, draw);
  $('#cat', main).onchange = e => { f.category = e.target.value; draw(); };
  $('#minv', main).onchange = e => { f.minValue = +e.target.value || 0; draw(); };
  $('#wonly', main).onchange = e => { f.watched = e.target.checked; draw(); };
  draw();
}

// "±0.3%" after a fair value: how sure the model is of it (one standard deviation), not where trades will land.
const halfRange = r => r.fair_low == null || r.fair_high == null || !r.price ? null : (r.fair_high - r.fair_low) / 2 / r.price;
const plusMinus = h => `±${(h * 100).toFixed(h < 0.01 ? 2 : 1)}%`;
function fairRange(r) {
  if (r.fair_low == null || r.fair_high == null || !r.price) return '';
  const half = (r.fair_high - r.fair_low) / 2 / r.price, [low, m] = asUnit(r.fair_low), [high] = asUnit(r.fair_high);
  return `<span class="dim small" title="Model sure within ${fmt(low)} to ${fmt(high)} ${m.word}. How sure the model is about the value now. Not a forecast: single trades often land outside."> ${plusMinus(half)}</span>`;
}
// Facts the page states that are PoE 1's alone: its Gold fees in figures, its card sets and vendor
// recipes, poe.ninja's listings. A text that carries one is written without it for the other game.
const poe1 = () => game.realm === 'poe1';
// Whose page the Gold fee table was read from, as the desk's status credits it: "poedb.tw", "poe2db.tw".
const feeSite = () => (state.status?.fees?.credit || '').replace(/^Gold fees from /, '') || 'poedb.tw';
// Where each Gold fee came from, in words: your own records, the fee table from poedb.tw, or your assumption.
const feeSource = r => (r.gold_sources || []).map(x => x.source === 'your trades' ? `from your trades (${x.trades})` : x.source === 'fee table' ? 'fee table' : x.source === 'your assumption' ? 'your assumed fee' : 'unknown').filter((v, i, a) => a.indexOf(v) === i).join(', ');
// The fee's two parts and where they came from wait in the tooltip, so the wide tables stay narrow.
const goldCell = (r, value) => r.gold == null
  ? `<span class="dim cellnote" title="No Gold fee known for ${esc((r.gold_sources || []).filter(x => x.source === 'unknown').map(x => x.id).join(', '))}. The fee table from ${feeSite()} has not been fetched or does not list it. Record the Gold of an order in the Ledger, or enter an assumed fee on the Flips page.">Gold unknown</span>`
  : `<span title="${esc([r.gold_buy != null && r.gold_sell != null ? `One item: ${fmt(r.gold_buy)} Gold to buy it, ${fmt(r.gold_sell)} Gold to sell it.` : '', feeSource(r) ? `Fees: ${feeSource(r)}.` : ''].filter(Boolean).join(' '))}">${value}</span>`;
const flipCols = (mine = []) => [
  { h: 'Item', l: 1, f: r => itemCell(r, `${marketTag(r.kind)}${flipWarn(r)}`), s: r => r.name },
  { h: 'Buy order', f: r => tradedTitled(r, 'buy', order(r.buy_order, true)) + postedLine(r, 'buy', mine) + tradedLines(r, 'buy'), s: r => r.buy, title: 'Currency you pay, for how many items' },
  { h: 'Sell order', f: r => tradedTitled(r, 'sell', order(r.sell_order, false)) + postedLine(r, 'sell', mine) + tradedLines(r, 'sell'), s: r => r.sell, title: 'Items you give, for how much currency' },
  { h: 'Margin', f: r => pct(r.margin), s: r => r.margin },
  { h: 'Volume beyond', f: r => plainPct(r.reach), s: r => r.reach, title: 'Share of the last two days’ volume that traded in hours averaging at or beyond each order level' },
  { h: 'Units / hour', f: r => `<span title="${esc(shareTitle(r))}">${fmt(r.units_per_hour)}</span>`, s: r => r.units_per_hour },
  { h: 'One lot every', f: r => `<span class="${r.slow ? 'gold' : ''}" title="${esc(lotTitle(r))}">${dur(r.hours_per_lot)}</span>`, s: r => r.hours_per_lot, title: 'An order fills in multiples of its ratio: "7 for 3" fills three items at a time. How long your share of the trade takes to fill one lot of the bigger order' },
  { h: 'Est. / hour', f: r => money(r.profit_per_hour), s: r => r.profit_per_hour },
  { h: 'Last 7 days', f: r => replayCell(r.replay), s: r => r.replay?.vs_divine ?? r.replay?.return, title: replayTitle() },
  { h: 'Capital', f: r => money(r.capital), s: r => r.capital, title: 'Roughly six hours of buying held as inventory' },
  { h: 'Bid queue', f: r => dur(r.bid_queue_hours), s: r => r.bid_queue_hours, title: 'Resting bids already in the buy market, in hours of that market’s volume' },
  { h: 'Offer queue', f: r => dur(r.ask_queue_hours), s: r => r.ask_queue_hours, title: 'Items already on offer in the sell market, in hours of that market’s volume' },
  { h: 'Per 1,000 Gold', f: r => goldCell(r, money(r.chaos_per_1000_gold)), s: r => r.chaos_per_1000_gold, title: `${game.ref.plural} earned for every 1,000 Gold the orders cost. An order costs Gold for each thing it asks for: each item when you buy, each ${orList(game.order.map(m => m.word))} when you sell. Hover a figure for the two parts` },
  { h: 'Gold / hour', f: r => goldCell(r, fmt(r.gold_per_hour)), s: r => r.gold_per_hour, title: 'Gold the orders cost at the units per hour this plan expects' },
  { h: 'Minutes', f: r => `<span title="${r.orders} order${r.orders === 1 ? '' : 's'} to post">${mins(r.minutes)}</span>`, s: r => r.minutes, title: 'Your time to post this plan’s orders once, at the minutes per order you set. Hover a figure for how many orders' },
  { h: 'Per hour of your time', f: r => money(r.profit_per_own_hour), s: r => r.profit_per_own_hour, title: 'Est. / hour × 60 ÷ minutes: if you post one buy and one sell order for each hour the market runs' },
];
// Where a plan's share of the flow comes from: your recorded orders, or the share you set.
const shareTitle = r => r.share == null ? '' : `Assumes you get ${plainPct(r.share, 1)} of the flow: the share you set on this page`;
// A flip's last week, against holding Divines first: at a league start the Divine rises fast, so a
// gain in Chaos can be a loss next to it. Where amounts are counted in Divines the return says both,
// and is shown alone.
function replayCell(rp, sales = true) {
  if (!rp) return '<span class="dim">no fills</span>';
  const R = game.ref.plural, S = game.store.plural;
  const vs = !game.vsStore || rp.vs_divine == null ? '' : `${pct(rp.vs_divine, 0)} <span class="dim">vs ${S}</span>`;
  // The rest of the replay waits in the tooltip: the rate on the stake, the part sold, what Divines made.
  const signed0 = v => v == null ? '–' : `${v > 0 ? '+' : ''}${(v * 100).toFixed(0)}%`;
  const sold = rp.realized != null && rp.return != null && Math.abs(rp.realized - rp.return) > 0.005 ? `, ${signed0(rp.realized)} already sold` : '';
  const rate = plain(replayRate(rp));
  const detail = `${signed0(rp.return)} in ${R}${rate ? ` (${rate})` : ''}${sold}.${game.vsStore ? ` Holding ${S} made ${signed0(rp.divines)}.` : ''}${sales ? ` ${rp.sales} sale${rp.sales === 1 ? '' : 's'}.` : ''}`;
  // Where amounts are counted in Divines the return stands alone: a line under it could only repeat the
  // currency, which the column's title says, and with three markets the table has no room to spare.
  const under = vs ? `${pct(rp.return, 0)} in ${R}` : game.vsStore ? `${S} ${pct(rp.divines, 0)}` : '';
  return `<span title="${esc(detail)}">${vs || pct(rp.return, 0)}${under ? `<div class="muted small">${under}</div>` : ''}</span>`;
}
// The stake every replay is measured on: "1,000 Chaos", "5 Divine".
const replayStake = () => sized(1000).toLocaleString('en-US');
const replayTitle = () => {
  const R = game.ref, S = game.store.plural, stake = replayStake();
  return game.vsStore
    ? `This plan’s rule replayed over the last 7 days on a ${stake} ${R.word} stake, re-posting every 4 hours. First: its result against simply holding ${S} over the same hours, the one that counts; under it, its return in ${R.plural} (what is still held valued at fair value). Hover a figure for the rate per hour on the stake, the part already sold and what ${S} made. “Est. / hour” assumes as much capital as the markets absorb, so for a deep market it is far above the rate on ${stake} ${R.plural}`
    : `This plan’s rule replayed over the last 7 days on a ${stake} ${R.word} stake, re-posting every 4 hours: its return in ${R.plural} (what is still held valued at fair value). Hover a figure for the rate per hour on the stake and the part already sold. “Est. / hour” assumes as much capital as the markets absorb, so for a deep market it is far above the rate on ${stake} ${R.plural}`;
};
// A flip whose Divine market pays far more than its Chaos market: the order fills rarely.
// A flip whose one lot takes longer than a sitting to fill: slow, and it says how thin its market is.
const flipWarn = r => (r.two_prices ? ` <span class="gold" title="${esc(r.two_prices)}">⚠ two prices</span>` : '')
  + (r.warning ? ` <span class="gold" title="${esc(r.warning)}">⚠ rare fills</span>` : '')
  + (r.slow ? ` <span class="gold" title="${esc(r.slow)}">⚠ slow</span>` : '');
// One lot: the item count of the bigger of the plan's two orders, which fill in multiples of their ratio.
const lotTitle = r => r.lot_units == null ? '' : `One lot is ${r.lot_units.toLocaleString('en-US')} item${r.lot_units === 1 ? '' : 's'}, the item count of the bigger order. ${r.slow || ''}`.trim();
const RANK = { profit: 7, gold: 12, own: 15 };

async function viewFlips(main) {
  const f = state.filters;
  if (!state.summary) await loadDesk();
  const d = await api(withLeague('/api/flips', { share: state.share, min_margin: f.minMargin, kind: f.kind, ...bankQuery(), ...(f.goldBudget > 0 ? { gold_budget: +f.goldBudget } : {}) }));
  priced(d.summary); renderTop();
  const st = d.settings, R = game.ref, S = game.store.plural, crosses = game.crosses;
  main.innerHTML = `${pageHead('Flips', `<p>Buy low in one market and sell high in the same one or the other, with resting orders. Ranked by estimated profit per hour.</p>
      <ul><li>A plan rests a buy order where the market’s <b>hourly average</b> has dipped, and a sell order where it has risen: levels that a set share of the last two days’ volume traded beyond.</li>
      ${crosses.length === 1
        ? `<li><b>${kindName(crosses[0].kind)}</b> buys from players dumping loot for ${wordOf(crosses[0].buy)} and sells to players paying ${game.by[crosses[0].sell].plural}, who pay more.</li>`
        : `<li><b>Between markets</b> buys in the market of a cheaper currency and sells in a dearer one’s, where players pay more: ${andList(crosses.map(k => kindName(k.kind)))}.</li>`}
      <li>Estimates assume you get ${plainPct(state.share)} of each market’s flow and ignore who is ahead of you in the queue. “Last 7 days” does wait in line, behind the stock already on offer. Judge a plan by its last 7 days${game.vsStore ? ` against holding ${S}` : ''}; the estimate per hour is a ceiling. Check the in-game book before sizing up.</li>
      ${poe1() ? '' : '<li>A market has a price sellers get and a price buyers pay. Where the second is at least twice the first, the market’s hourly average is a price nobody traded at, and a plan’s orders, which are read off hourly averages, can be far from both and from the ratio the game shows. Such a plan is marked <b>two prices</b> and says both under its orders, in the order’s own currency. Hover any order for its market’s two prices.</li>'}</ul>
      ${poe1()
        ? '<p><b>Gold.</b> An order costs a fixed fee for each thing it asks for, whatever its price: buying 13 Stacked Decks costs 13 × 35 Gold, selling costs 15 Gold for every Chaos you ask for or 250 for every Divine. So cheap items bought in bulk cost the most Gold, and selling for Divines costs far less Gold than selling for Chaos. The selling fee is the same rule assumed: record a sell order’s Gold in the Ledger and the desk learns the real figure.</p>'
        : `<p><b>Gold.</b> An order costs a fixed fee for each thing it asks for, whatever its price: each item when you buy, each ${orList(game.order.map(m => m.word))} when you sell. So cheap items bought in bulk cost the most Gold. The rule was read off orders in Path of Exile and is assumed here: record an order’s Gold in the Ledger and the desk learns the real figure.</p>`}
      <p>Fees come from your recorded orders, then the fee table from ${feeSite()}, then the fee you assume here; otherwise the plan says “Gold unknown”. Hover a Gold figure for where its fee came from.</p>
      <p>Minutes assume ${+(+st.minutes_per_order).toFixed(2)} minute${st.minutes_per_order === 1 ? '' : 's'} per order: your guess, set here. Enter a bankroll for a session plan.</p>`)}
    <div class="bar">
      <div class="seg" id="kind">${flipKinds().map(k => `<button data-k="${k}" class="${f.kind === k ? 'on' : ''}">${k === 'all' ? 'All plans' : k === 'cross' && crosses.length > 1 ? 'Between markets' : kindName(k)}</button>`).join('')}</div>
      <label class="f" title="The share of each market’s volume at your price you expect to get. Every estimate on the desk uses it">Your share of the flow: <span id="shareL">${plainPct(state.share)}</span><input type="range" id="share" min="0.01" max="0.3" step="0.01" value="${state.share}"></label>
      <label class="f" title="Hide plans whose margin is below this">Min. margin (%)<input type="number" id="mm" value="${f.minMargin * 100}" min="0" step="1"></label>
      <label class="f" title="${R.plural} you can put to work. With it, plans are cut to orders you can post, and a session plan is built">My bankroll (${R.letter})<input type="number" id="cap" value="${f.capital}" placeholder="e.g. ${sized(5000)}" min="0" step="${sized(1000)}"></label>
      <label class="f" title="Gold is paid when you post an order. With a budget, the session plan picks the plans that earn the most ${R.plural} an hour while posting their orders once stays within it">Gold to spend this session<input type="number" id="gb" value="${f.goldBudget || ''}" placeholder="optional" min="0" step="1000"></label>
      <label class="f">Rank by<select id="rank">${[['profit', 'Est. / hour'], ['gold', `${R.plural} per 1,000 Gold`], ['own', 'Per hour of your time']].map(([k, l]) => `<option value="${k}" ${f.rankBy === k ? 'selected' : ''}>${l}</option>`).join('')}</select></label>
      <label class="f">Search<input type="search" id="q" value="${esc(f.q)}" placeholder="Item name"></label>
      <details class="fold" id="guess" ${stored('flipGuesses', '') === '1' ? 'open' : ''}>
        <summary title="Two guesses of yours that the Gold and time columns use. Click to change them">Your guesses: ${st.assumed_gold_fee == null ? 'no assumed fee' : `${fmt(+st.assumed_gold_fee)} Gold an item where the fee is unknown`}, ${mins(+st.minutes_per_order)} an order</summary>
        <div class="bar" style="margin:6px 0 0">
        <label class="f" title="Gold per item, used only where neither your records nor the fee table know an item’s fee. It never stands in for the ${orList(game.order.map(m => m.plural))} a sale asks for. Leave empty to say “unknown”">Assumed fee (Gold / item)<input type="number" id="fee" value="${st.assumed_gold_fee ?? ''}" placeholder="unknown" min="0" step="any"></label>
        <label class="f" title="Your guess of how long one order takes you to post. It sets the Minutes and Per hour of your time columns">Minutes per order<input type="number" id="mpo" value="${st.minutes_per_order}" min="0" step="0.5"></label>
        </div></details>
    </div><div id="plan"></div><section class="panel" id="tbl"></section>`;
  const cols = flipCols(d.orders);
  // The search changes the table alone, so only the table is drawn again while you type.
  const draw = () => {
    const q = f.q.toLowerCase();
    // "cross" is every plan that buys in one market and sells in another, as the desk's own filter reads it.
    const rows = d.flips.filter(r => (f.kind === 'all' || (f.kind === 'cross' ? r.buy_market !== r.sell_market : r.kind === f.kind)) && (!q || r.name.toLowerCase().includes(q)));
    $('#tbl', main).replaceChildren(table(cols, rows, { id: 'flips', sort: RANK[f.rankBy] ?? RANK.profit, onRow: r => openItem(r.id), empty: 'No plan clears these filters.', dense: true }));
  };
  const drawPlan = () => {
    // The session plan is built in Python (desk.session_plan) from the same plans, before the search filter.
    const bank = +f.capital, host = $('#plan', main), sp = d.session;
    host.replaceChildren();
    if (!(bank > 0) || !sp) return;
    const picks = sp.flips, total = sp.expected_per_hour;
    const p = panel(`Session plan for ${fmt(bank)}${CUR[R.letter]}`, '', '', `<p>The plans that would have done best with your bankroll${sp.gold_budget != null ? ' and Gold' : ''}, from those that sold at least twice last week and, at the stake they would get, ${game.vsStore ? `beat holding ${S}` : 'made a profit'}.</p>
      <ul><li>Each item gets a quarter of the bankroll. A plan whose one lot costs more is taken only if its markets fill a lot within 6 hours, and then says what share of your purse that lot is.</li>
      ${sp.gold_budget != null ? `<li>With a Gold budget, the plan picks what earns the most ${R.plural} an hour while posting every order once stays within it. Posting again later costs Gold again.</li>` : ''}
      <li><b>Promised</b> is what the plan expects if every order fills as estimated. It runs well ahead of last week’s replay, which is the figure to trust.</li></ul>`);
    p.style.marginBottom = '14px';
    // The plan's totals: figures that decide whether to run it, so they stay in view.
    p.insertAdjacentHTML('beforeend', `<div class="body small sptot">Last week ${game.vsStore ? `<b>${money(sp.replayed_vs_divine_per_hour)}</b> an hour against holding ${S}, ${money(sp.replayed_per_hour)} in ${R.plural}` : `<b>${money(sp.replayed_per_hour)}</b> an hour`} · promised ${money(total)} an hour · ${money(sp.deployed)} deployed${sp.gold_budget != null ? ` · ${fmt(sp.gold_used)} of ${fmt(sp.gold_budget)} Gold used` : ''} · about ${mins(sp.minutes)} to post</div>`);
    p.append(table([
      { h: 'Item', l: 1, f: r => itemCell(r, `${marketTag(r.kind)}${flipWarn(r)}`) },
      { h: 'Buy order', f: r => tradedTitled(r, 'buy', order(r.buy_order, true)) + postedLine(r, 'buy', d.orders) + tradedLines(r, 'buy') },
      { h: 'Sell order', f: r => tradedTitled(r, 'sell', order(r.sell_order, false)) + postedLine(r, 'sell', d.orders) + tradedLines(r, 'sell') },
      { h: 'Margin', f: r => pct(r.margin) }, { h: 'Stake', f: r => `${money(r.stake)}${r.lot_share != null ? `<div class="gold small cellnote">one lot is ${plainPct(r.lot_share)} of your purse</div>` : ''}`, title: `${R.plural} to keep working in this item: a quarter of the bankroll, or one whole lot if that is more` },
      { h: 'One lot costs', f: r => money(r.lot_cost), title: 'What it takes to post the buy order and to hold enough for one sell order' },
      ...(game.vsStore ? [{ h: `Last week vs ${S} / h`, f: r => money(r.replayed_vs_divine_per_hour), title: `What this plan made an hour over the last week at this stake, minus what the stake would have made held as ${S}` }] : []),
      { h: 'Last week / h', f: r => money(r.replayed_per_hour), title: `What this plan made an hour over the last week at this stake, in ${R.plural}` },
      { h: 'Promised / h', f: r => money(r.est), title: 'What the plan expects if every order fills as estimated; it runs well ahead of the replay' },
      { h: 'Per 1,000 Gold', f: r => r.chaos_per_1000_gold == null ? '<span class="dim cellnote">Gold unknown</span>' : `<span title="${esc(`Fees: ${feeSource(r)}`)}">${money(r.chaos_per_1000_gold)}</span>` },
      { h: 'Gold to post', f: r => r.gold_to_post == null ? '–' : fmt(r.gold_to_post), title: 'Gold to post this plan’s buy and sell orders once, at the size of its stake' },
      { h: 'Gold / hour', f: r => r.gold_per_hour == null ? '–' : fmt(r.gold_per_hour), title: 'Gold an hour at the fills this stake expects, if you keep re-posting' },
      { h: 'Minutes', f: r => mins(r.minutes) },
      { h: 'Last 7 days', f: r => replayCell(r.replay, false), title: replayTitle() },
    ], picks, { dense: true, onRow: r => openItem(r.id), empty: sp.trailing_divines ? `Nothing beat holding ${S} (${pct(sp.divines, 0)} over the last week): ${sp.trailing_divines} plan${sp.trailing_divines === 1 ? '' : 's'} made ${R.plural} but less than the ${game.store.word} rose.` : sp.gold_budget != null ? 'No plan with a known Gold fee fits this bankroll and Gold budget.' : 'No plan fits this bankroll with the current filters.' }));
    if (picks.length) {
      $('header', p).insertAdjacentHTML('beforeend', '<button class="btn" data-ss title="A search string for the game\'s search box that finds this plan\'s items">Copy search string</button>');
      $('[data-ss]', p).onclick = () => openSearchString([...new Set(picks.map(r => r.id))], 'this session plan');
    }
    if (sp.gold_unknown.length) p.insertAdjacentHTML('beforeend', `<div class="body"><p class="note" style="margin:0"><b>Gold unknown, left out:</b> ${sp.gold_unknown.map(r => esc(r.name)).join(', ')}. Record an order’s Gold in the Ledger, or enter an assumed fee, to include them.</p></div>`);
    host.append(p);
  };
  // The session plan is built on the server for one kind of plan, so a new kind asks again
  // (or reads the answer again, when you go back to a kind you looked at a moment ago).
  $('#kind', main).onclick = e => { const k = e.target.dataset.k; if (k && k !== f.kind) { f.kind = localStorage[gameKey('flipKind')] = k; route({ again: true }); } };
  $('#gb', main).onchange = e => { f.goldBudget = localStorage[gameKey('goldBudget')] = e.target.value; route(); };
  // A ranking chosen here wins over a column you clicked before.
  $('#rank', main).onchange = e => { f.rankBy = localStorage.flipRank = e.target.value; tableChoice.delete('flips'); draw(); };
  const setting = (key, value) => api('/api/settings', { [key]: value }).then(() => route(), err => toast(err.message, true));
  $('#guess', main).ontoggle = e => store('flipGuesses', e.target.open ? '1' : '');
  $('#fee', main).onchange = e => setting('assumed_gold_fee', e.target.value);
  $('#mpo', main).onchange = e => setting('minutes_per_order', e.target.value || 1);
  $('#share', main).oninput = e => { $('#shareL', main).textContent = plainPct(+e.target.value); };
  $('#share', main).onchange = e => { state.share = +e.target.value; localStorage.share = state.share; route(); };
  $('#mm', main).onchange = e => { f.minMargin = localStorage.flipMinMargin = (+e.target.value || 0) / 100; route(); };
  $('#cap', main).onchange = e => { f.capital = localStorage[gameKey('bankroll')] = e.target.value; route(); };
  searchBox($('#q', main), f, draw);
  $('#q', main).onkeydown = e => openFirst(e, main, draw);
  draw(); drawPlan();
}

const HOW = { set: 'Card set', vendor: 'Vendor 3-for-1', stack: 'Full stack', yours: 'Your recipe' };
// How a round trip moves from one item to the next.
const VIA = {
  swap: ['', 'Swap in the item-for-item market'],
  vendor: ['vendor', 'Buy from a vendor at the price you entered'],
};
// A stop at a currency is named by its market: sold for it in that market, and the next item bought with it.
const viaOf = how => { const m = game.by[how]; return m ? [m.word, `Sell for ${m.plural}, or buy with them, in the ${m.word} market`] : VIA[how] || VIA.swap; };
const viaArrow = how => { const [word, title] = viaOf(how); return ` <span class="dim" title="${title}">→${word ? `<span class="tag" style="margin-left:3px">${word}</span>` : ''}</span> `; };
// Whether a recipe or round trip worked when you tried it in game, with buttons to say so.
const CHECKED = { confirmed: '<span class="up">Worked</span>', failed: '<span class="down">Did not work</span>', unchecked: '<span class="dim">Not tried</span>' };
const checkCell = r => `<span title="${esc(r.check_note || (r.check === 'unchecked' ? 'Nobody has marked this as tried in game yet' : ''))}">${CHECKED[r.check] || CHECKED.unchecked}${r.check_note ? ' <span class="dim">✎</span>' : ''}</span>
  <button class="btn ghost" data-ck="${esc(r.recipe_key)}" data-st="confirmed" title="It worked in game">✓</button><button class="btn ghost" data-ck="${esc(r.recipe_key)}" data-st="failed" title="It did not work in game">✗</button>${r.check && r.check !== 'unchecked' ? `<button class="btn ghost" data-ck="${esc(r.recipe_key)}" data-st="clear" title="Marked by mistake? Clear the mark, so this reads as not tried">↺</button>` : ''}`;
// One click handler per panel, because the tables re-render on sort.
const onCheck = host => host.addEventListener('click', async e => {
  const b = e.target.closest('[data-ck]'); if (!b) return;
  if (b.dataset.st === 'clear') { try { await api('/api/recipe_check', { clear: b.dataset.ck }); route(); } catch (err) { toast(err.message, true); } return; }
  const note = await (b.dataset.st === 'confirmed' ? askLine('It worked in game', 'A note (optional)', '', { button: 'Save' }) : askLine('It did not work in game', 'What went wrong? (optional)', '', { button: 'Save' }));
  if (note === null) return;
  try { await api('/api/recipe_check', { key: b.dataset.ck, status: b.dataset.st, note }); route(); } catch (err) { toast(err.message, true); }
});
const fixedText = r => `${r.inputs.map(x => `${+x.units} ${esc(x.name)}`).join(' + ')} ${r.kind === 'vendor' ? '<span class="dim">buys</span>' : '<span class="dim">→</span>'} ${+r.gives} ${esc(r.output_name)}`;

// A round trip's smallest whole trip, as steps a player can follow.
const units = (n, name) => `${(+n).toLocaleString('en-US')} ${game.names[name] ? curWord(game.names[name].word) : esc(name)}`;
function tripSteps(r) {
  const t = r.trip, lots = s => `<span class="dim" title="The order’s ratio, and how many times it fills">(${s.give_n} for ${s.get_n}${s.lots > 1 ? `, ${s.lots} times` : ''})</span>`;
  const steps = t.steps.map((s, k) => {
    const give = units(s.give, s.give_name), get = units(s.get, s.get_name);
    const where = s.market ? ` in ${marketTag(s.market)}` : '';
    const stop = game.by[s.kind];  // a step at a currency stop: it buys when it gives that currency, and sells otherwise
    const text = s.kind === 'vendor' ? `Buy ${get} from the vendor for ${give}.`
      : s.kind === 'buy' || (stop && s.give_name === stop.name) ? `Buy ${get} for ${give}${where}.`
      : s.kind === 'sell' || stop ? `Sell ${give} for ${get}${where}.`
      : `Swap ${give} for ${get}.`;
    return `<li>${text} ${lots(s)}</li>`;
  }).join('');
  const left = t.leftovers.length ? t.leftovers.map(x => `${units(x.units, x.name)}${x.worth != null ? ` <span class="dim">(${money(x.worth)} at fair value)</span>` : ''}`).join(', ') : 'none';
  const smaller = r.for_budget ? '<div class="small gold">The smallest trip that pays, so that it fits your budget. A bigger one would leave nothing over and keep more of the edge.</div>' : '';
  const more = r.asks_more ? `<div class="small gold">${esc(asksMore(r))}</div>` : '';
  return `${smaller}${more}<ol class="trip">${steps}</ol><div class="small">Left over: ${left}</div>
    <div class="muted small">Buy at ${money(r.buy)}, sell at ${money(r.sell)} each · at the markets’ rates the edge is ${pct(r.edge, 1)}, after whole numbers ${pct(r.whole_edge, 1)} · the thinnest step traded in ${r.hours} of the last 24 hours</div>`;
}
// Orders rounded in the player's favour ask more than the markets' usual rates: they fill slower, and the
// estimate per hour counts only the usual rate (Desk.loops).
const asksMore = r => `These whole-number orders ask a little more than the markets’ usual rates (${pct(r.whole_edge, 1).replace(/<[^>]+>/g, '')} against ${pct(r.edge, 1).replace(/<[^>]+>/g, '')}), so they fill slower. The estimate per hour counts only the usual rate.`;
const edgeCell = r => `<span title="At the markets’ own rates, as if parts of an item could change hands: ${(r.edge * 100).toFixed(1)}%">${r.whole_edge > 3 ? `<span class="up">×${(1 + r.whole_edge).toFixed(1)}</span>` : pct(r.whole_edge, 0)}</span>`
  + (r.asks_more ? `<div class="gold small" title="${esc(asksMore(r))}">asks more</div>` : '');
// What a trip costs to start, in the currency its first purchase is paid in when that is not the one the desk counts in.
const startCell = r => (game.words[r.start_currency] && game.words[r.start_currency] !== game.ref
  ? `${r.start_units.toLocaleString('en-US')}${CUR[game.words[r.start_currency].letter]}<div class="muted small">${money(r.start_chaos, game.ref.key)}</div>`
  : money(r.start_chaos)) + (r.for_budget ? '<div class="gold small" title="A bigger trip leaves nothing over; this smaller one fits your budget">smaller trip</div>' : '');
// The round trip table. A click on a row opens its steps under it; the open rows stay open through a sort.
function tripTable(rows) {
  const open = new Set();
  const wrap = table([
    { h: 'Path', l: 1, f: r => `<div class="tpath"><span class="dim" data-trip="${esc(r.recipe_key)}" title="Click the row for the trip’s steps">▸</span> ` + r.path.map((x, k) => `${k ? viaArrow((r.via || [])[k - 1]) : ''}<span style="white-space:nowrap">${icon(x.id).replace('<img', '<img style="width:18px;height:18px;vertical-align:middle"')} ${esc(x.name)}</span>`).join('') + '</div>' },
    { h: 'To start', f: startCell, s: r => r.start_chaos, title: `What the first purchase of the smallest whole trip costs. ${game.markets.length === 2 ? `In ${game.markets[1].plural} when the trip buys in the ${game.markets[1].word} market` : `In ${orList(game.markets.slice(1).map(m => m.plural))} when the trip buys in that market`}` },
    { h: 'Gold', f: r => goldCell(r, fmt(r.gold)), s: r => r.gold, title: 'Gold for every order of one whole trip: buying the first item, each swap and selling the last. Each order pays for what it asks for, so a swap costs the fee of the item you receive. That is the rule as seen on buy and sell orders; no swap’s Gold was checked in game' },
    { h: 'Profit per trip', f: r => money(r.profit_per_trip), s: r => r.profit_per_trip, title: 'What the sale brings back, less what the start costs. Anything left over counts as nothing' },
    { h: 'Edge', f: edgeCell, s: r => r.whole_edge, title: 'Profit per trip over what it costs to start: the edge after whole-number orders. Hover a figure for the edge at the markets’ own rates' },
    { h: 'Est. / hour', f: r => money(r.profit_per_hour), s: r => r.profit_per_hour, title: `If you took ${plainPct(state.share)} of what went through the thinnest step in the last day, at the edge after whole numbers, or at the markets’ rates when that is lower` },
    { h: 'Per 1,000 Gold', f: r => goldCell(r, money(r.chaos_per_1000_gold)), s: r => r.chaos_per_1000_gold, title: 'Profit per trip for every 1,000 Gold the trip’s orders cost. Hover a figure for where the fees came from' },
    { h: 'Waiting now', f: r => r.resting_value > 0 ? money(r.resting_value) : '<span class="dim">nothing</span>', s: r => r.resting_value, title: 'Value of orders resting on the other side of the thinnest swap in the latest hour: what you could take at once. Nothing means you post an order and wait' },
    { h: 'Went through 24h', f: r => money(r.value_24h), s: r => r.value_24h, title: 'Value traded in the thinnest step of the path, counting the markets you buy and sell in' },
    { h: 'In game', l: 1, f: checkCell, s: r => r.check, title: 'Whether you marked this round trip as working when you tried it in game' },
  ], rows, { sort: 5, limit: 15, onRow: r => { open.has(r.recipe_key) ? open.delete(r.recipe_key) : open.add(r.recipe_key); unfold(); }, empty: 'No round trip fits these filters.' });
  const byKey = new Map(rows.map(r => [r.recipe_key, r]));
  const unfold = () => {
    wrap.querySelectorAll('tr.tripx').forEach(tr => tr.remove());
    wrap.querySelectorAll('[data-trip]').forEach(el => {
      const key = el.dataset.trip, on = open.has(key), tr = el.closest('tr');
      el.textContent = on ? '▾' : '▸';
      tr.setAttribute('aria-expanded', on);
      if (on) tr.insertAdjacentHTML('afterend', `<tr class="tripx"><td class="l" colspan="${tr.children.length}">${tripSteps(byKey.get(key))}</td></tr>`);
    });
  };
  wrap.addEventListener('rendered', unfold);
  return wrap;
}

async function viewArbitrage(main) {
  if (!state.summary) await loadDesk();
  const f = state.filters, purse = +f.capital > 0 ? +f.capital : 0, gold = +f.goldBudget > 0 ? +f.goldBudget : 0;
  f.swaps ??= +(localStorage.swaps || 3);
  // The round trips are filtered by the server, before it cuts the list; the tick box goes along.
  const d = await api(withLeague('/api/arbitrage', { share: state.share, swaps: f.swaps, ...bankQuery(), ...(gold ? { gold_budget: gold } : {}), ...(f.fit === false ? { fit: 0 } : {}) }));
  priced(d.summary); renderTop();
  const R = game.ref, names = [...new Set([R.name, ...state.market.map(r => r.name)])];
  main.innerHTML = `${pageHead('Arbitrage', `<p>Prices that disagree with each other: things that turn into something dearer, and round trips through item-for-item markets.</p>
      <p>Try one once in game before you buy in bulk, then mark it with ✓ or ✗; ↺ clears a mark set by mistake. Your bankroll and Gold to spend hide what you cannot start; a line under each table says how many they left out.</p>`)}
    <div class="bar">
      <label class="f" title="${R.plural} you can put to work. With “Only what my bankroll and Gold can start” ticked, dearer rows are hidden">My bankroll (${R.letter})<input type="number" id="cap" value="${f.capital}" placeholder="e.g. ${sized(40)}" min="0" step="${sized(10)}"></label>
      <label class="f" title="Gold is paid when you post an order. The same budget as on the Flips page">Gold to spend this session<input type="number" id="gb" value="${f.goldBudget || ''}" placeholder="optional" min="0" step="1000"></label>
      <label class="f" style="flex-direction:row;align-items:center;gap:6px;padding-bottom:6px" title="Hide what costs more ${R.plural} to start than your bankroll, or more Gold than your Gold budget. Rows whose Gold is unknown stay"><input type="checkbox" id="fit" ${f.fit !== false ? 'checked' : ''} ${purse || gold ? '' : 'disabled'}> Only what my bankroll and Gold can start</label>
      <label class="f" title="Hide conversions whose inputs or result traded less than this in the last 24 hours">Min. traded / 24h (${R.letter})<input type="number" id="liq" value="${f.arbLiquidity ?? sized(2000)}" min="0" step="${sized(500)}"></label>
      <div class="f ctl">Swaps per round trip<div class="seg" id="swaps">${[1, 2, 3].map(n => `<button type="button" data-n="${n}" class="${f.swaps === n ? 'on' : ''}" title="Round trips with up to ${n} swap${n === 1 ? '' : 's'}">up to ${n}</button>`).join('')}</div></div>
    </div><div class="grid" id="g"></div><datalist id="arbItems">${names.map(n => `<option value="${esc(n)}">`).join('')}</datalist>`;
  const fits = cost => !purse || f.fit === false || cost <= purse;
  const goldFits = g => !gold || f.fit === false || g == null || g <= gold;
  const liquid = f.arbLiquidity ?? sized(2000);
  const sets = panel('Conversions', 'c12', '', `<p>${poe1() ? 'Fixed recipes: a full set of divination cards for its reward, a full stack of shards or splinters for the item they form, and three essences or oils of one tier sold to a vendor for one of the next (up to three tiers in a row, shown as × 2 or × 3). Your own recipes from the bottom of the page join them.' : 'Fixed recipes: things that turn into something else at a known rate. The desk’s own, where it knows any for this game, and the recipes you add at the bottom of the page.'}</p>
    <ul><li><b>Margin</b> values both sides at fair value: what a patient trader gets.</li><li><b>In a hurry</b> buys the inputs in the dearer market and sells the result in the cheaper one.</li></ul>
    <p>Try a recipe once in game before buying in bulk, then mark it with ✓ or ✗.</p>`);
  sets.append(table([
    { h: 'Turn in', l: 1, f: r => itemCell(r, `${r.inputs?.length > 1 ? r.inputs.map(x => `${+x.units} ${esc(x.name)}`).join(' + ') : r.need} → ${r.gives} ${esc(r.reward)}`), s: r => r.name },
    { h: 'How', l: 1, f: r => `<span class="tag">${HOW[r.how] || r.how}${r.steps > 1 ? ` × ${r.steps}` : ''}</span>`, s: r => r.how, title: 'A number after × means the recipe is applied that many tiers in a row' },
    { h: 'Cost', f: r => money(r.cost), s: r => r.cost, title: 'Fair value of everything you need to buy for one conversion' },
    { h: 'Worth', f: r => money(r.proceeds), s: r => r.proceeds },
    { h: 'Margin', f: r => pct(r.margin), s: r => r.margin },
    { h: 'In a hurry', f: r => pct(r.margin_now), s: r => r.margin_now },
    { h: 'Est. / hour', f: r => money(r.profit_per_hour), s: r => r.profit_per_hour, title: `At ${plainPct(state.share)} of the input's traded volume` },
    { h: 'Input traded 24h', f: r => money(r.value_24h), s: r => r.value_24h },
    { h: 'Result traded 24h', f: r => money(r.reward_value_24h), s: r => r.reward_value_24h, title: 'How much of the result changes hands: can you sell it?' },
    { h: 'Gold', f: r => goldCell(r, fmt(r.gold)), s: r => r.gold, title: 'Gold to buy the inputs for one conversion and sell the result' },
    { h: 'Per 1,000 Gold', f: r => goldCell(r, money(r.chaos_per_1000_gold)), s: r => r.chaos_per_1000_gold, title: `${R.plural} earned for every 1,000 Gold the orders cost` },
    { h: 'In game', l: 1, f: checkCell, s: r => r.check, title: 'Whether you marked this as working when you tried it in game' },
  ], d.conversions.filter(r => fits(r.cost) && goldFits(r.gold) && (r.value_24h || 0) >= liquid && (r.reward_value_24h ?? Infinity) >= liquid),
  { sort: purse ? 4 : 6, limit: 15, onRow: r => openItem(r.id), empty: 'No conversion clears these filters.' }));
  onCheck(sets);
  // Card sets whose reward the exchange does not trade: the reward's price is a poe.ninja listing, kept apart.
  const nj = panel('Card sets for items not on the exchange', 'c12', `<span class="muted small">Reward ${esc(d.ninja_credit || 'prices from poe.ninja')} (stash listings, not the exchange)</span>`, `<p>These cards turn into a unique, a gem or a base type, which the exchange does not trade. The cards are priced from the exchange; the reward from poe.ninja’s stash listings.</p>
    <p>Listings are weaker evidence than trades, so there is no “in a hurry” figure, and these prices never enter fair value or round trips. Check what the reward really sells for before buying a set.</p>`);
  nj.append(table([
    { h: 'Turn in', l: 1, f: r => itemCell(r, `${r.need} → ${r.gives} ${esc(r.reward)}`), s: r => r.name },
    { h: 'Cost', f: r => money(r.cost), s: r => r.cost, title: 'Fair value of the cards for one set, from the exchange' },
    { h: 'Reward listed at', f: r => money(r.proceeds), s: r => r.proceeds, title: 'poe.ninja’s listing price for the reward' },
    { h: 'Margin', f: r => pct(r.margin), s: r => r.margin },
    { h: 'Est. / hour', f: r => money(r.profit_per_hour), s: r => r.profit_per_hour, title: `At ${plainPct(state.share)} of the cards' traded volume` },
    { h: 'Listings', f: r => r.reward_listings ?? '–', s: r => r.reward_listings, title: 'How many listings back the reward’s price' },
    { h: 'Price age', l: 1, f: r => `${r.reward_age_minutes == null ? '–' : dur(r.reward_age_minutes / 60)}${r.reward_stale ? ' <span class="gold" title="poe.ninja could not be reached; this is the last answer">stale</span>' : ''}`, s: r => r.reward_age_minutes },
    { h: 'Note', l: 1, f: r => r.reward_variant ? `<span class="muted small">${esc(r.reward_variant)}</span>` : '' },
    { h: 'In game', l: 1, f: checkCell, s: r => r.check },
  ], (d.ninja_conversions || []).filter(r => fits(r.cost)), { sort: 4, limit: 15, onRow: r => openItem(r.id), empty: state.status?.ninja?.on === false ? 'poe.ninja prices are turned off (python -m vaalstreet ninja on turns them back on).' : 'No card set for an item off the exchange is priced yet. The desk asks poe.ninja at most once an hour, from the background sync.' }));
  onCheck(nj);
  const loops = panel('Round trips through item-for-item markets', 'c12', '', `<p>Buy the first item${d.chaos_only ? ` for ${R.plural}` : ''}, move it along the path, and sell the last one${d.chaos_only ? ` for ${R.plural}` : ''}. A step is a swap in an item-for-item market, a trade through ${orList(game.markets.slice(1).map(m => m.plural))}, or a vendor price you entered.</p>
    <p>Each row is its <b>smallest whole trip</b>: whole-number orders a player can post, from the first purchase to the sale. Anything left over at a step counts as lost. Click a row for its steps.</p>
    <p>These markets are thin, and no swap’s Gold was checked in game. “Asks more” means its whole-number orders ask a little more than the markets’ usual rates, so they fill slower.</p>`);
  loops.append(tripTable(d.loops));
  const skipped = [d.loops_over_budget ? `${d.loops_over_budget} round trip${d.loops_over_budget === 1 ? '' : 's'} left out: more than your bankroll or Gold.` : '',
    d.loops_not_whole ? `<span title="No whole trip of ${d.loops_not_whole === 1 ? 'it' : 'them'} ends in a profit, or the smallest is bigger than its thinnest market trades in a day">${d.loops_not_whole} more path${d.loops_not_whole === 1 ? '' : 's'} pay only at the markets’ rates, not as whole trips.</span>` : ''].filter(Boolean);
  if (skipped.length) loops.insertAdjacentHTML('beforeend', `<div class="body" style="padding-top:6px"><span class="muted small">${skipped.join(' ')}</span></div>`);
  onCheck(loops);

  const mine = panel('Your recipes and vendor prices', 'c12', '', `<p>The desk cannot read recipes or vendor prices from the game, so add the ones you know. They are kept for every league.</p>
    <ul><li>A <b>recipe</b>: what goes in and what comes out, with any items the exchange knows. It is priced like the built-in ones, under Conversions.</li>
    <li>A <b>vendor price</b>: a vendor sells an item for a count of one currency, for example 1 Some Shard for 3 ${game.base.name}. It becomes a step in round trips.</li></ul>
    <p>Each starts as not tried in game. Changing a count makes a new entry.</p>`);
  const form = document.createElement('form'); form.className = 'body'; form.autocomplete = 'off';
  let kind = 'recipe';
  const itemInput = (cls, ph) => `<input type="text" class="${cls}" list="arbItems" placeholder="${ph}" style="width:200px">`;
  const inputRow = () => `<div class="bar" style="margin:0 0 6px" data-in><label class="f">Count<input type="number" class="n" min="0" step="any" value="1" style="width:70px"></label><label class="f">Item${itemInput('it', 'Start typing…')}</label></div>`;
  const drawForm = () => {
    form.innerHTML = `<div class="bar" style="margin-bottom:8px"><div class="seg" id="fk"><button type="button" data-k="recipe" class="${kind === 'recipe' ? 'on' : ''}" title="What goes in, and what comes out. Any item the exchange knows">Recipe</button><button type="button" data-k="vendor" class="${kind === 'vendor' ? 'on' : ''}" title="A vendor sells an item for a count of one currency, for example 1 Some Shard for 3 ${game.base.name}">Vendor price</button></div></div>
      <div class="muted small" style="margin-bottom:4px">${kind === 'recipe' ? 'Goes in' : 'The vendor asks'}</div><div id="ins">${inputRow()}</div>
      ${kind === 'recipe' ? '<button type="button" class="btn ghost" id="more" style="margin-bottom:8px">+ another input</button>' : ''}
      <div class="bar" style="margin:0"><label class="f">${kind === 'recipe' ? 'Comes out' : 'and gives'}<span style="display:flex;gap:6px"><input type="number" id="gv" min="0" step="any" value="1" style="width:70px">${itemInput('', 'Start typing…').replace('class=""', 'id="out"')}</span></label>
      <label class="f">Note<input type="text" id="fn" placeholder="optional" style="width:200px"></label>
      <button class="btn primary">Add</button></div>`;
    $('#fk', form).onclick = e => { const k = e.target.dataset.k; if (k) { kind = k; drawForm(); } };
    const more = $('#more', form); if (more) more.onclick = () => $('#ins', form).insertAdjacentHTML('beforeend', inputRow());
  };
  drawForm();
  form.onsubmit = async e => {
    e.preventDefault();
    const inputs = [...form.querySelectorAll('[data-in]')].map(r => [$('.it', r).value.trim(), +$('.n', r).value]).filter(([item]) => item);
    if (!inputs.length || !$('#out', form).value.trim()) return toast('Name what goes in and what comes out.', true);
    try { await api('/api/recipe', { kind, inputs, output: $('#out', form).value.trim(), gives: +$('#gv', form).value || 1, note: $('#fn', form).value }); toast('Added. It starts as not tried in game.'); route(); }
    catch (err) { toast(err.message, true); }
  };
  const ft = table([
    { h: 'Kind', l: 1, f: r => `<span class="tag">${r.kind === 'vendor' ? 'Vendor price' : 'Recipe'}</span>` },
    { h: 'What', l: 1, f: fixedText },
    { h: 'Note', l: 1, f: r => esc(r.note) },
    { h: 'In game', l: 1, f: checkCell },
    { h: '', f: r => `<button class="btn ghost" data-delfix="${r.id}" title="Delete this entry">✕</button>` },
  ], d.fixed, { empty: 'None yet. The desk cannot read recipes or vendor prices from the game, so add the ones you know.' });
  ft.addEventListener('click', async e => {
    const b = e.target.closest('[data-delfix]'); if (!b) return;
    try { await api('/api/recipe', { delete: +b.dataset.delfix }); route(); } catch (err) { toast(err.message, true); }
  });
  onCheck(ft);
  mine.append(form, ft);
  // The desk asks poe.ninja for PoE 1's card rewards only, so the other game has no such panel.
  $('#g', main).append(sets, ...(poe1() ? [nj] : []), loops, mine, await basketsPanel());
  $('#cap', main).onchange = e => { f.capital = localStorage[gameKey('bankroll')] = e.target.value; route(); };
  $('#fit', main).onchange = e => { f.fit = e.target.checked; route(); };
  $('#gb', main).onchange = e => { f.goldBudget = localStorage[gameKey('goldBudget')] = e.target.value; route(); };
  $('#liq', main).onchange = e => { f.arbLiquidity = +e.target.value || 0; route(); };
  $('#swaps', main).onclick = e => { const n = +e.target.dataset.n; if (n) { f.swaps = n; localStorage.swaps = n; route(); } };
}

// Baskets: named lists of items, what each costs now and how that cost has moved. Kept for every league and
// priced in the one being viewed. A pasted list is read first and shown; nothing is saved until Save is pressed.
const shortTime = t => new Date(t * 1000).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
async function basketsPanel() {
  const p = panel('Baskets', 'c12', '', `<p>A basket is a list of items with counts: what one map run uses, a crafting kit, what a character needs each day. Baskets are kept for every league and priced in the league you are viewing.</p>
    <ul><li><b>Cost now</b> prices every item at fair value.</li><li><b>In the cheaper market</b> buys each item in whichever of its ${andList(game.order.map(m => m.word))} markets sells it for less, counting only a market that trades steadily.</li></ul>
    <p>An item with no price in this league is named and left out of both. Click a basket for how its cost has moved. A pasted list is shown as it was read, and nothing is saved until you press Save.</p>`);
  let d;
  try { d = await api(withLeague('/api/baskets')); }
  catch (err) { p.insertAdjacentHTML('beforeend', `<div class="empty">${esc(err.message)}</div>`); return p; }
  const noPrice = b => b.unpriced.length ? `<span class="gold" title="Left out of the cost: ${esc(b.unpriced.join(', '))}">${b.unpriced.length} item${b.unpriced.length === 1 ? ' has' : 's have'} no price in this league</span>` : '';
  const detail = document.createElement('div'); detail.className = 'body';
  const show = b => {
    const s = b.series, y = inSeries(s.cost, s), L = seriesLetter(s);
    const each = r => r.value == null ? '<span class="gold">no price in this league</span>'
      : r.market ? `${marketTag(r.market)} ${money(r.market_price)} each` : r.currency ? '<span class="dim">it is the currency</span>' : `<span class="dim">${game.markets.length === 2 ? 'neither' : 'no'} market trades steadily: counted at fair value</span>`;
    detail.innerHTML = `<h2 style="margin:4px 0 6px">${esc(b.name)}</h2>
      <p class="muted small" style="margin:0 0 8px">${b.since ? `<span title="Every priced item has a price from then, so the line starts there">Cost at fair value each hour, from ${esc(shortTime(b.since))}.</span>` : 'No item of this basket has a price in this league, so there is nothing to chart.'}
      ${b.unpriced.length ? ` ${noPrice(b)} and ${b.unpriced.length === 1 ? 'is' : 'are'} left out.` : ''}${b.no_market ? ` ${b.no_market} item${b.no_market === 1 ? ' trades' : 's trade'} steadily in ${game.markets.length === 2 ? 'neither' : 'no'} market, so the cheaper-market cost counts ${b.no_market === 1 ? 'it' : 'them'} at fair value.` : ''}</p>
      <div id="bkc"></div><div id="bki" style="margin-top:10px"></div>`;
    if (s.t.length) drawChart($('#bkc', detail), { series: [{ label: 'Cost at fair value', color: css('--fair'), x: s.t, y, width: 2 }], yFormat: x => `${fmt(x)} ${L}`, tickFormat: tick(L), height: 240 });
    $('#bki', detail).append(table([
      { h: 'Item', l: 1, f: r => itemCell(r), s: r => r.name },
      { h: 'Units', f: r => itemCount(r.units), s: r => r.units },
      { h: 'Each', f: r => money(r.fair), s: r => r.fair, title: 'Fair value of one' },
      { h: 'Worth', f: r => money(r.value), s: r => r.value, title: 'Units at fair value' },
      { h: 'Cheaper market', l: 1, f: each, s: r => r.market_price },
      { h: 'Bought there', f: r => money(r.market_value), s: r => r.market_value },
    ], b.items, { sort: 3, onRow: r => r.value != null && !r.currency && openItem(r.id) }));
  };
  const tbl = table([
    { h: 'Basket', l: 1, f: b => `<b>${esc(b.name)}</b>${b.note ? ` <span class="muted small">${esc(b.note)}</span>` : ''}${b.unpriced.length ? `<br><span class="small">${noPrice(b)}</span>` : ''}`, s: b => b.name },
    { h: 'Items', f: b => b.items.length, s: b => b.items.length, title: 'How many different items the basket lists' },
    { h: 'Cost now', f: b => money(b.cost), s: b => b.cost, title: 'Every priced item at fair value' },
    { h: 'In the cheaper market', f: b => money(b.cheaper), s: b => b.cheaper, title: `Each item bought in whichever of its markets sells it for less now, among those trading steadily. ${game.markets.length === 2 ? `A ${game.markets[1].word}-market price is converted at the current ${game.markets[1].word} price` : `A price from the ${orList(game.markets.slice(1).map(m => m.word))} market is converted at that currency’s current price`}` },
    { h: '24h', f: b => pct(b.change_24h), s: b => b.change_24h, title: 'How the cost at fair value moved over the last 24 hours' },
    { h: '7d', f: b => pct(b.change_7d), s: b => b.change_7d, title: 'How the cost at fair value moved over the last 7 days' },
    { h: '', f: b => `<button class="btn ghost" data-delbk="${b.id}" title="Delete this basket">✕</button>` },
  ], d.baskets, { onRow: b => { state.basket = b.id; show(b); }, empty: 'No basket yet. Paste a list below to price one.' });
  tbl.addEventListener('click', async e => {
    const btn = e.target.closest('[data-delbk]'); if (!btn) return;
    const b = d.baskets.find(x => x.id === +btn.dataset.delbk);
    if (!confirm(`Delete the basket “${b ? b.name : ''}”?`)) return;
    try { await api('/api/basket', { delete: +btn.dataset.delbk }); route(); } catch (err) { toast(err.message, true); }
  });
  const shown = d.baskets.find(b => b.id === state.basket);
  if (shown) show(shown);

  const form = document.createElement('form'); form.className = 'body'; form.autocomplete = 'off';
  form.innerHTML = `<h2 style="margin:0 0 8px">Add a basket</h2>
    <div class="bar" style="margin:0 0 6px"><label class="f">Name<input type="text" name="name" maxlength="80" placeholder="e.g. One map run" style="width:200px"></label>
      <label class="f">Note<input type="text" name="note" maxlength="200" placeholder="optional" style="width:240px"></label></div>
    <textarea name="list" rows="6" spellcheck="false" placeholder="One item per line, the count and the name in either order:&#10;4 Orb of Alchemy&#10;Chaos Orb 6&#10;Rows copied from a spreadsheet or a CSV file work too."></textarea>
    <div class="bar" style="margin:6px 0 0"><button class="btn primary" title="Shows what each line was read as. Nothing is saved until you have seen it">Read the list</button></div>
    <div id="bkread"></div>`;
  const out = $('#bkread', form), stale = () => out.replaceChildren();
  form.elements.list.oninput = stale;
  const send = preview => api('/api/basket', { league: state.league, name: form.elements.name.value.trim(), note: form.elements.note.value.trim(), text: form.elements.list.value, preview });
  form.onsubmit = async e => {
    e.preventDefault();
    let r;
    try { r = await send(true); } catch (err) { return toast(err.message, true); }
    const rows = r.lines.map(x => `<tr><td class="l">${esc(x.name)}${x.lines.length > 1 ? ` <span class="dim small" title="Lines ${x.lines.join(', ')} of the list name this item. Their counts are added.">${x.lines.length} lines added</span>` : ''}</td><td class="num">${itemCount(x.units)}</td><td class="num">${x.value == null ? '<span class="gold">no price in this league</span>' : money(x.value)}</td></tr>`).join('');
    const nothing = !r.lines.length;
    out.innerHTML = `${rows ? `<div class="tw" style="margin-top:8px"><table><thead><tr><th class="l">Item</th><th>Units</th><th>Worth now</th></tr></thead><tbody>${rows}</tbody></table></div>
        <p class="muted small" style="margin:6px 0 0">Costs ${money(r.cost)} at fair value, ${money(r.cheaper)} in the cheaper market${r.unpriced.length ? `, without the ${r.unpriced.length} item${r.unpriced.length === 1 ? '' : 's'} with no price in this league, which ${r.unpriced.length === 1 ? 'is' : 'are'} kept in the basket for other leagues` : ''}.</p>` : ''}
      ${r.unread.length ? `<p class="note" style="margin:8px 0 0"><b>${r.unread.length} line${r.unread.length === 1 ? ' was' : 's were'} not read</b> and will be skipped:${r.unread.map(u => `<br>Line ${u.line}, “${esc(u.text)}”: ${esc(u.why)}`).join('')}</p>` : ''}
      <div class="bar" style="margin:8px 0 0"><button type="button" class="btn primary" data-save ${nothing ? 'disabled' : ''} title="Nothing is saved until you press this">Save the basket with ${r.lines.length} item${r.lines.length === 1 ? '' : 's'}</button>
        ${nothing ? '<span class="muted small" style="padding-bottom:7px">No line could be read.</span>' : ''}</div>`;
    $('[data-save]', out).onclick = async e2 => {
      e2.target.disabled = true;  // one save per list read
      try { const done = await send(false); state.basket = done.saved; toast(`Basket “${done.name}” saved.`); route(); }
      catch (err) { e2.target.disabled = false; toast(err.message, true); }
    };
  };
  p.append(tbl, detail, form);
  return p;
}

const unitOf = f => f(1).trim().split(' ').pop();
function leagueChart(host, curves, current, key, yFormat) {
  const names = Object.keys(curves).sort((a, b) => (a === current) - (b === current));
  let n = 0; const others = palette(), fair = css('--fair');
  const series = names.map(name => ({
    label: name, x: curves[name].map(p => p.day), y: curves[name].map(p => p[key]),
    color: name === current ? fair : others[n++ % others.length], width: name === current ? 2.4 : 1.3, alpha: name === current ? 1 : .8,
  }));
  drawChart(host, { series, xType: 'day', yFormat, tickFormat: tick(unitOf(yFormat)), log: true });
  return `<div class="legend">${series.slice().reverse().map(s => `<span><i style="background:${s.color}"></i>${esc(s.label)}</span>`).join('')}</div>`;
}

// A league family in words: "challenge league", "event", "Standard (Hardcore)".
function familyWord(f) {
  if (!f) return '';
  const [base, ...rest] = f.split('_');
  const head = { challenge: 'challenge league', event: 'event', private: 'private league', standard: 'Standard' }[base] || base;
  return rest.length ? `${head} (${rest.map(x => x[0].toUpperCase() + x.slice(1)).join(' ')})` : head;
}
const times = x => x == null ? '–' : `${+(+x).toFixed(x >= 10 ? 0 : 1)}×`;
const MOVE = { rise: '<span class="up">rose</span>', fall: '<span class="down">fell</span>', flat: '<span class="muted">flat</span>' };
const GAP = {
  structural: ['gold', 'Steady', 'Held on most days with the same sign, at least 3%: a real difference between the leagues'],
  noise: ['muted', 'Noise', 'Flips sign or closes from day to day: it will not hold'],
  none: ['dim', 'None', 'Within 3%: no real gap'],
};
// The League start sections added for launch day, Divine timing, meta shifts and other leagues.
async function leagueExtras(g, d) {
  const fam = familyWord(d.family);
  const L = d.launch;
  if (L) {
    const lp = panel(`Launch day: the first ${L.hours} hours of past ${esc(fam)}s`, 'c12', '', `<p>For each item: the hour its market first traded (“wakes up”), what it did first (rose or fell 5% from its first three traded hours, or stayed flat), and where it stood at hours ${L.checks.join(', ')} against its first-day value, in ${wordOf(L.unit)}.</p>
      <p>Medians over ${L.precedents.length ? esc(L.precedents.join(', ')) : 'no past league'}.</p>`);
    if (L.shortfall) lp.insertAdjacentHTML('beforeend', `<div class="body" style="padding-bottom:0"><p class="note" style="margin:0">${esc(L.shortfall)}</p></div>`);
    lp.append(table([
      { h: 'Item', l: 1, f: r => itemCell(r, esc(r.category)), s: r => r.name },
      { h: 'Wakes up', f: r => r.wake == null ? '–' : `hour ${r.wake}`, s: r => r.wake, title: 'Median hour after launch when its market first traded' },
      { h: 'First move', l: 1, f: r => MOVE[r.first] || esc(r.first), s: r => r.first },
      ...L.checks.map(h => ({ h: `At ${h} h`, f: r => pct(r.moves?.[h], 0), s: r => r.moves?.[h], title: `Against its first-day value, ${h} hours after launch` })),
      { h: 'Leagues agree', f: r => r.n ? `${Math.round(r.agree * r.n)} of ${r.n}` : '–', s: r => r.agree, title: 'How many past leagues made the same first move' },
    ], L.items || [], { sort: 2 + L.checks.length, limit: 30, onRow: r => openItem(r.id), empty: 'No past league’s first hours are on disk.' }));
    g.append(lp);
  }
  const dt = d.divine_timing;
  if (dt) {
    const tp = panel(`When to buy ${game.store.plural}`, 'c6');
    tp.insertAdjacentHTML('beforeend', `<div class="body"><p style="margin:0 0 10px">${esc(dt.advice || `No past ${fam} to learn from yet.`)}</p><div class="legend"><span><i style="background:var(--divine)"></i>How much dearer than its cheapest day the ${game.store.word} was, median over past leagues</span></div><div id="dtc"></div></div>`);
    g.append(tp);
    if (dt.curve?.length) drawChart($('#dtc', tp), { series: [{ label: 'Dearer than its cheapest day', color: css('--divine'), x: dt.curve.map(c => c.day), y: dt.curve.map(c => c.dearer), width: 2 }], xType: 'day', yFormat: x => `+${(x * 100).toFixed(0)}%`, height: 200 });
  }
  const m = d.meta;
  if (m) {
    const mp = panel('Meta shifts: demand growing faster than ever before', 'c6', '', `<p>Units traded in the last 24 hours against league day 1, next to the same hours in past ${esc(fam)}s. An item whose demand grew at least 1.5× and faster than in any past league may be used for something new.</p>`);
    if (m.note) mp.insertAdjacentHTML('beforeend', `<div class="body" style="padding-bottom:0"><p class="note" style="margin:0">${esc(m.note)}</p></div>`);
    mp.append(table([
      { h: 'Item', l: 1, f: r => itemCell(r, esc(r.category)), s: r => r.name },
      { h: 'Demand grew', f: r => times(r.growth), s: r => r.growth },
      { h: 'Past leagues', f: r => `${times(r.past_low)} <span class="dim">/</span> ${times(r.past_median)} <span class="dim">/</span> ${times(r.past_high)}`, title: 'Lowest / median / highest growth over the same hours in past leagues' },
      { h: 'Leagues', f: r => r.n, s: r => r.n },
    ], m.items || [], { sort: 1, onRow: r => openItem(r.id), empty: 'No item’s demand is growing faster than in past leagues.' }));
    g.append(mp);
  }
  // The panel is drawn once its answer is in, so its explanation can name the leagues and days it compares.
  let x = null, failed = null;
  try { x = await api(withLeague('/api/cross_league')); } catch (err) { failed = err; }
  const cp = panel('Other leagues’ prices', 'c12', '', `<p>The same item in the same hours, in each league’s own ${game.store.plural}${x ? `, over the last ${x.days} days, compared with ${x.others.map(esc).join(', ') || 'no other league'}` : ''}.</p>
    <ul><li><b>Steady</b> gaps held on most days with the same sign: trust them when you read prices from that league.</li><li><b>Noise</b> gaps flip or close. <b>None</b> is within 3%.</li></ul>
    <p>A gap is not a trade: items cannot move between leagues.</p>`);
  g.append(cp);
  if (failed) { cp.insertAdjacentHTML('beforeend', `<div class="empty">${esc(failed.message)}</div>`); return; }
  const rows = [...(x.divine || []), ...(x.items || [])];
  cp.append(table([
    { h: 'Item', l: 1, f: r => itemCell(r, marketTag(r.market)), s: r => r.name },
    { h: 'Other league', l: 1, f: r => `${esc(r.other)}<div class="muted small">${esc(familyWord(r.family))}</div>`, s: r => r.other },
    { h: 'There it costs', f: r => pct(r.gap, 0), s: r => r.gap, title: `How much more (or less) it costs in the other league, in that league’s ${game.store.plural}, typical day` },
    { h: 'Gap', l: 1, f: r => { const [c, w, t] = GAP[r.verdict] || ['dim', esc(r.verdict), '']; return `<span class="${c}" title="${t}">${w}</span>`; }, s: r => ({ structural: 2, noise: 1 })[r.verdict] || 0 },
    { h: 'Same sign', f: r => plainPct(r.same_sign), title: 'Share of days the gap kept the same direction' },
    { h: 'Days', f: r => r.days },
  ], rows, { sort: 3, limit: 40, onRow: r => openItem(r.id), empty: 'No other league traded these items in the same hours.' }));
}

async function viewLeague(main) {
  const v = state.league_view;
  const d = await api(withLeague('/api/league', { horizon: v.horizon, unit: v.unit }));
  if (!state.summary) await loadDesk();
  renderTop();
  const past = d.precedents, unitWord = wordOf(v.unit), S = game.store, B = game.base;
  const st0 = state.status, shallow = st0.first_hour > st0.archive_start + 86400;
  const fam = esc(familyWord(d.family));
  main.innerHTML = `${pageHead('League start', `<p>What past leagues did from today’s league day, and what is cheap or dear against them.</p>
      <p>Leagues are lined up by days since their first trade, and only against past leagues of the same family (here ${fam}s) that have ended, so a short event does not skew a challenge league. A league whose start is not on disk is left out.</p>
      <p>Moves are in ${S.word} unless you choose ${B.word}: ${B.word} loses value through a league, which flattens every return. You can also rehearse a past league here.</p>`,
      d.truncated ? `The archive does not reach back to the start of ${esc(d.league)}, so its league days cannot be counted yet.`
        : `Day ${d.day} of a ${fam}, against ${past.length ? past.map(esc).join(', ') : 'no ended ' + fam + ' yet'}.`)}
    ${shallow ? `<p class="note">History on disk starts ${new Date(st0.first_hour * 1000).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })}. <button class="btn" id="bf" ${st0.sync.backfill ? 'disabled' : ''} title="The exchange has published every hour since July 2024. The full archive is about 1.5 GB and takes one to two hours to download, in the background, newest first">${st0.sync.backfill ? 'Downloading…' : 'Download full history'}</button></p>` : ''}
    <div class="grid" id="g"></div>`;
  const g = $('#g', main);
  if ($('#bf', main)) $('#bf', main).onclick = async e => { e.target.disabled = true; e.target.textContent = 'Downloading…'; await api('/api/sync', { backfill: true }); toast('Downloading the full history in the background. Pages refresh as leagues arrive.'); };
  const dv = panel(`${S.name} in ${B.word}, by league day`, 'c12', `<div class="seg" id="dvf" title="Which leagues to draw"><button data-f="family" class="${v.allLeagues ? '' : 'on'}">Same family</button><button data-f="all" class="${v.allLeagues ? 'on' : ''}">All leagues</button></div>`);
  const outlook = d.truncated ? '' : (d.divine_outlook || []).map(o => `<span style="margin-right:18px">next ${o.horizon} days: <b class="num">${pct(o.median, 0)}</b> <span class="dim">(${(o.worst * 100).toFixed(0)}% to ${o.best > 0 ? '+' : ''}${(o.best * 100).toFixed(0)}%, ${o.n} league${o.n === 1 ? '' : 's'})</span></span>`).join('');
  dv.innerHTML += `<div class="body">${outlook ? `<div class="muted" style="margin-bottom:10px">From day ${d.day} in past leagues, a ${S.word} went on to cost — ${outlook}</div>` : ''}<div id="lg"></div><div id="dvc"></div></div>`;
  g.append(dv);
  const keep = new Set([d.league, ...past]);
  const curves = v.allLeagues ? d.divine : Object.fromEntries(Object.entries(d.divine).filter(([name]) => keep.has(name)));
  $('#lg', dv).innerHTML = leagueChart($('#dvc', dv), curves, d.league, 'price', x => `${fmt(x)} ${B.letter}`);
  $('#dvf', dv).onclick = e => { const f = e.target.dataset.f; if (f) { v.allLeagues = f === 'all'; route({ again: true }); } };

  const moneyU = x => x == null ? '–' : `${fmt(x)}${curOf(v.unit)}`;
  const controls = `<div class="seg" id="hz">${[3, 7, 14, 30].map(h => `<button data-h="${h}" class="${v.horizon === h ? 'on' : ''}">${h} days</button>`).join('')}</div>
    <div class="seg" id="lu" style="margin-left:8px">${[S, B].map(m => `<button data-u="${m.key}" class="${v.unit === m.key ? 'on' : ''}">in ${m.word}</button>`).join('')}</div>`;
  const pbCols = [
    { h: 'Item', l: 1, f: r => itemCell(r, esc(r.category)), s: r => r.name },
    { h: 'Typical move', f: r => pct(r.median, 0), s: r => r.median, title: 'Median across past leagues' },
    { h: 'Each league', l: 1, f: r => r.by_league.map(m => `<span class="chip ${m.move > 0 ? 'up' : 'down'}" title="${esc(m.league)}">${m.move > 0 ? '+' : ''}${(m.move * 100).toFixed(0)}%</span>`).join('') },
    { h: 'Price now', f: r => moneyU(r.price_now), s: r => r.price_now },
  ];
  const traded = d.playbook.items.filter(r => r.traded_now && (r.value_now || 0) >= sized(2000));
  const pbAbout = `<p>What happened in past leagues to items bought on day ${d.playbook.day}, over the next ${v.horizon} days, priced in ${unitWord}. Each chip is one league. Items that moved the same way in every league rank first.</p>`;
  const up = panel(`Rose over the next ${v.horizon} days`, 'c6', controls, pbAbout), down = panel(`Fell over the next ${v.horizon} days`, 'c6', '', pbAbout);
  if (past.length < 3) {
    const few = `<div class="body" style="padding-bottom:0"><p class="note" style="margin:0">Only ${past.length} earlier league${past.length === 1 ? '' : 's'} to learn from: read these as anecdotes, not odds.</p></div>`;
    up.innerHTML += few; down.innerHTML += few;
  }
  up.append(table(pbCols, traded.filter(r => r.median > 0), { onRow: r => openItem(r.id), limit: 25, empty: 'No earlier league traded these items on this day.' }));
  down.append(table(pbCols, traded.filter(r => r.median < 0).reverse(), { onRow: r => openItem(r.id), limit: 25, empty: 'No earlier league traded these items on this day.' }));
  g.append(up, down);

  const st = d.standing.items.filter(r => (r.value_now || 0) >= sized(5000));
  const stCols = [
    { h: 'Item', l: 1, f: r => itemCell(r, esc(r.category)), s: r => r.name },
    { h: 'Now', f: r => moneyU(r.price_now), s: r => r.price_now },
    { h: `Typical on day ${d.day}`, f: r => moneyU(r.typical), s: r => r.typical },
    { h: 'vs typical', f: r => pct(r.vs_typical, 0), s: r => r.vs_typical },
    { h: 'Leagues', f: r => r.n, s: r => r.n },
  ];
  const cheap = panel('Cheaper than usual for this day', 'c6'), rich = panel('Dearer than usual for this day', 'c6');
  cheap.append(table(stCols, st.filter(r => r.vs_typical < 0), { onRow: r => openItem(r.id), limit: 20, empty: 'No earlier league to compare with yet.' }));
  rich.append(table(stCols, st.filter(r => r.vs_typical > 0).reverse(), { onRow: r => openItem(r.id), limit: 20, empty: 'No earlier league to compare with yet.' }));
  g.append(cheap, rich);
  $('#hz', main).onclick = e => { const h = +e.target.dataset.h; if (h) { v.horizon = h; route({ again: true }); } };
  $('#lu', main).onclick = e => { const u = e.target.dataset.u; if (u) { v.unit = u; route({ again: true }); } };
  g.prepend(rehearsePanel());
  await leagueExtras(g, d);
}

// An empty field means "not recorded", which is not the same as zero.
const optional = v => (v === '' || v == null ? null : +v);

// One typed answer, asked on the page. The browser's own prompt() does not exist in the Windows app
// (its engine refuses it), so nothing that needs an answer may depend on it. Resolves with the text
// typed, or null when the form is closed. `number` asks for a count above zero.
let closeLine = null;  // closes the open askLine form with "no answer", so whoever asked is not left waiting
function askLine(title, label, value = '', { number = false, button = 'OK', note = '' } = {}) {
  closeLine?.(); $('.posted')?.remove();  // one form at a time: both sit at the same place on the page
  return new Promise(resolve => {
    const box = document.createElement('form'); box.className = 'panel pend posted askline'; box.autocomplete = 'off';
    box.innerHTML = `<header><h2>${esc(title)}</h2><span class="grow"></span><button type="button" class="btn ghost" data-x title="Close (Esc)">✕</button></header>
      <div class="body"><div class="bar" style="margin:0">
        <label class="f" style="flex:1">${esc(label)}<input name="answer" ${number ? 'type="number" min="0" step="any" required style="width:140px"' : 'type="text" style="width:100%"'} value="${esc(value)}"></label>
        <button class="btn primary">${esc(button)}</button></div>
        ${note ? `<p class="muted small" style="margin:8px 0 0">${esc(note)}</p>` : ''}</div>`;
    const done = answer => { closeLine = null; box.remove(); resolve(answer); };
    closeLine = () => done(null);
    box.onsubmit = e => { e.preventDefault(); done(box.elements.answer.value); };
    box.addEventListener('keydown', e => { if (e.key === 'Escape') { e.stopPropagation(); done(null); } });
    box.querySelector('[data-x]').onclick = () => done(null);
    document.body.append(box);
    box.elements.answer.select();
  });
}

// ---------------------------------------------------------- "I posted this"
// A plan carries the item, the side, the market and the ratio of each of its orders. So recording
// that you posted one needs only how many items, and the Gold if you want the desk to learn the fee;
// the ratio is filled in and can be changed.
// `mine` is the orders you recorded that are still on the exchange (`orders` from the server): a
// plan you posted already says so, which keeps a second click from recording it twice.
const itemCount = v => (+(+v).toFixed(2)).toLocaleString('en-US');  // 40, 1,250, 2.5: a count, not a price
function postedLine(r, side, mine = []) {
  const o = r[side + '_order'], market = (game.words[o.currency] || game.base).key;
  // The count the form starts from: whole multiples of the order's ratio, as many lots as the
  // session plan's stake pays for, and one lot where there is no stake. A buy rounds up, so it can
  // fill a whole sell order; a sell rounds down, so it never asks for more than was bought. You
  // correct the count to what you posted.
  const lot = r.lot_units || Math.max(r.buy_order.item_units, r.sell_order.item_units);
  const lots = r.stake > 0 && r.lot_cost > 0 ? Math.max(1, Math.floor(r.stake / r.lot_cost)) : 1;
  const round = side === 'buy' ? Math.ceil : Math.floor;
  const units = Math.max(1, round(lots * lot / o.item_units)) * o.item_units;
  const ask = { item: r.id, name: r.name, side, market, currency: o.currency, currency_units: o.currency_units, item_units: o.item_units, units };
  const open = mine.filter(x => x.item === r.id && x.side === side && x.market === market);
  const left = open.reduce((n, x) => n + x.units - x.filled, 0);
  const ratios = [...new Set(open.map(x => `${x.item_units} for ${x.currency_units}`))].join(', ');
  return `<div class="post">${open.length ? `<span class="muted small" title="You recorded ${open.length === 1 ? 'an order' : `${open.length} orders`} here (${esc(ratios)} ${esc(o.currency)}), with ${itemCount(left)} still to fill. The Ledger says whether to keep, re-price, cancel or collect.">✓ ${itemCount(left)} posted</span> ` : ''}<button class="btn ghost small" data-post="${esc(JSON.stringify(ask))}" title="Posted this order in game? Record it without typing the item or the market. The ratio and the count start from the plan's, and you can change both.">${open.length ? 'Posted more…' : 'Posted…'}</button></div>`;
}
// `o` is the order as the desk knows it: item, name, side, market, currency, currency_units, item_units
// and units. Optional: `lead` (a sentence shown first), `title` (the heading before the item's name),
// `editable` (the desk is not sure of the ratio: `units` may then be left out and must be typed, and
// typing starts at the count, or at the ratio when the count is known) and `extra` (fields added to the request, for a caller that
// records more than a plain new order).
// The ratio's two numbers can always be changed: a plan's ratio is the desk's proposal, and the order
// in game is often a step away from it. Under the fields the form says what the order comes to on the
// currency side, so both amounts of the game's window ("I want", "I have") can be checked at a glance.
// An order in the game's own terms: all the items on one side, all the currency on the other. Used by the
// "Posted…" form and the Ledger's record form, so both say it the same way.
function ratioSum(side, cu, iu, units, currency, name) {
  const lots = units / iu, total = `${itemCount(lots * cu)} ${curWord(currency)}`;
  if (!Number.isInteger(lots)) return `<span class="down">${itemCount(units)} is not a whole number of lots of ${iu}: an order at this ratio holds ${lots > 1 ? `${itemCount(Math.floor(lots) * iu)} or ` : ''}${itemCount(Math.ceil(lots) * iu)} items.</span>`;
  return side === 'buy' ? `In all: you pay ${total} for ${itemCount(units)} ${esc(name)}.` : `In all: you give ${itemCount(units)} ${esc(name)} for ${total}.`;
}
function askPosted(o) {
  closeLine?.(); $('.posted')?.remove();
  const box = document.createElement('form'); box.className = 'panel pend posted'; box.autocomplete = 'off';
  const heading = o.title || (o.lead ? 'The sell order for what you bought' : `${o.side === 'buy' ? 'Buy' : 'Sell'} order you posted`);
  const num = (name, value) => `<input type="number" name="${name}" min="1" step="1" value="${value ?? ''}" required style="width:74px">`;
  // The ratio as the game words it: what you pay for how many (buying), how many for what you get (selling).
  const ratio = o.side === 'buy'
    ? `${num('cu', o.currency_units)} ${curWord(o.currency)} <span class="dim">for</span> ${num('iu', o.item_units)}`
    : `${num('iu', o.item_units)} <span class="dim">for</span> ${num('cu', o.currency_units)} ${curWord(o.currency)}`;
  box.innerHTML = `<header><h2>${esc(heading)}: ${esc(o.name)}</h2><span class="grow"></span><button type="button" class="btn ghost" data-x title="Close (Esc)">✕</button></header>
    <div class="body">${o.lead ? `<p style="margin:0 0 10px">${esc(o.lead)}</p>` : ''}<div class="bar" style="margin:0">
      <div class="f ctl">Ratio<span class="num" style="display:flex;gap:6px;align-items:center;color:var(--text)">${ratio}</span></div>
      <label class="f">Items in all<input type="number" name="units" min="1" step="1" value="${o.units ?? ''}" required style="width:110px"></label>
      <label class="f" title="The Gold the order cost you. The desk learns each item's fee from these.">Gold paid<input type="number" name="gold" min="0" step="any" placeholder="optional" value="${o.gold ?? ''}" style="width:110px"></label>
      <button class="btn primary">Record</button></div>
      <p class="small" data-sum style="margin:8px 0 0;min-height:1.4em"></p>
      <p class="muted small" style="margin:4px 0 0" title="It writes the order to your Ledger, so the desk can say when to re-price, cancel or collect it">Change the ratio and the count to what you posted. Nothing is sent to the game.</p></div>`;
  const sum = () => {
    const cu = +box.elements.cu.value, iu = +box.elements.iu.value, units = +box.elements.units.value;
    box.querySelector('[data-sum]').innerHTML = cu > 0 && iu > 0 && units > 0 ? ratioSum(o.side, cu, iu, units, o.currency, o.name) : '';
  };
  box.addEventListener('input', sum); sum();
  box.onsubmit = async e => {
    e.preventDefault();
    if (box.dataset.busy) return;  // a second click or Enter while the first is on its way must not record twice
    box.dataset.busy = '1';
    const units = +box.elements.units.value;
    const currency_units = +box.elements.cu.value, item_units = +box.elements.iu.value;
    try {
      await api('/api/order', { league: state.league, item: o.item, side: o.side, market: o.market, currency_units, item_units, units, gold: optional(box.elements.gold.value), ...(o.extra || {}) });
    } catch (err) { delete box.dataset.busy; return toast(err.message, true); }
    box.remove();
    toast(o.extra?.repost
      ? `Recorded the re-post: ${o.side === 'buy' ? 'buying' : 'selling'} ${itemCount(units)} ${o.name} at ${ratioWords(o.side, item_units, currency_units, o.currency)}. The old order is marked cancelled.`
      : `Recorded: ${o.side === 'buy' ? 'buying' : 'selling'} ${itemCount(units)} ${o.name} at ${ratioWords(o.side, item_units, currency_units, o.currency)}. See it under Orders in the Ledger.`);
    // Draw the page again so the plan says it is posted, and the item's panel too when it shows this item.
    const drawer = $('#drawer');
    if (drawer && !drawer.hidden && drawer.dataset.item === o.item) openItem(o.item);
    route();
  };
  // Esc closes this form only, not the item panel under it.
  box.addEventListener('keydown', e => { if (e.key === 'Escape') { e.stopPropagation(); box.remove(); } });
  box.querySelector('[data-x]').onclick = () => box.remove();
  document.body.append(box);
  (o.editable && o.units != null ? box.elements[o.side === 'buy' ? 'cu' : 'iu'] : box.elements.units).select();
}
document.addEventListener('click', e => { const b = e.target.closest('[data-post]'); if (b) askPosted(JSON.parse(b.dataset.post)); });

// The sale of a whole stash: for each line, the market, the sell order to post and about how long it
// takes, at the flip plans' own sell levels. One control picks how patient the orders are, and a
// minimum leaves small lines out (always saying which). Both are remembered in this browser.
const stored = (key, fallback) => { try { return localStorage[key] ?? fallback; } catch { return fallback; } };
const store = (key, value) => { try { localStorage[key] = value; } catch { /* forgotten next visit; harmless */ } };
function sellPlan() {
  const box = document.createElement('details'); box.className = 'body sellplan';
  box.open = stored('sellPlanOpen', '0') === '1';
  box.innerHTML = `<summary title="The order to post for each line, in the market that brings in more, and about how long it takes"><b>How to sell it</b></summary><div data-in></div>`;
  const inner = $('[data-in]', box);
  const draw = async () => {
    const reach = stored('sellReach', '0.35'), min = stored(gameKey('sellMin'), '0');
    let d;
    try { d = await api(withLeague('/api/stash_plan', { reach, min_value: min || 0, share: state.share })); }
    catch (err) {
      inner.innerHTML = `<div class="empty"><span class="down">${esc(err.message)}</span> <button type="button" class="btn ghost small" data-reset>Use the defaults</button></div>`;
      $('[data-reset]', inner).onclick = () => { store('sellReach', '0.35'); store(gameKey('sellMin'), '0'); draw(); };
      return;
    }
    const t = d.total, sk = d.skipped;
    // Fastest first: a higher share of the volume traded at or above the price is a lower, quicker price.
    const steps = [...d.reaches].sort((a, b) => b - a);
    inner.innerHTML = `<div class="bar" style="margin:8px 0">
        <div class="f ctl">How patient<span style="display:flex;align-items:center;gap:8px"><span class="muted small">Sell faster</span><span class="seg" id="spr">${steps.map(r => `<button type="button" data-r="${r}" class="${r === d.reach ? 'on' : ''}" title="Ask a price that ${Math.round(r * 100)}% of the last two days' volume traded at or above">${Math.round(r * 100)}%</button>`).join('')}</span><span class="muted small">Hold out for more</span></span></div>
        <label class="f" title="Lines worth less than this at fair value are left out of the plan; the plan says how many and what they are worth">Skip lines worth less than (${game.ref.letter})<input type="number" id="spm" min="0" step="any" value="${esc(min)}" style="width:110px"></label>
        ${about('How to sell it', `<p>Each order asks a price that ${Math.round(d.reach * 100)}% of the last two days’ volume in that market traded at or above, the same levels the flip plans sell at, as a whole-number ratio that the units you hold can fill. Asking less sells faster.</p>
          <p>The time assumes you get your share of the trade at that price (${esc(plainPct(state.share))}, the share set on the Flips page). “Thin market” means that share would not sell it all within the two days the price was read from.</p>
          <p>With few items, whole numbers cannot always state the price: the order then asks a little less, never more, and says by how much. “Posted…” records the sell order in your Ledger.</p>
          ${poe1() ? '' : '<p>A line marked <b>two prices</b> has a market in which buyers pay at least twice what sellers get. An order there is read off hourly averages, which mix the two, so it can ask far less than buyers pay, and that market can lose to another one for that reason alone. Hover the mark for both prices, and compare with the game.</p>'}`)}</div>
      <div class="kpis" style="margin-bottom:10px">
        <div class="kpi" title="Each planned line sold whole lots at its order, in the market that brings in more"><span>The plan brings in</span><b>${money(t.plan)}</b></div>
        <div class="kpi" title="The planned lines at fair value"><span>Those lines at fair value</span><b>${money(t.planned_worth)}</b></div>
        <div class="kpi"><span>Whole stash at fair value</span><b>${money(t.worth)}</b></div>
      </div>
      ${sk.lines ? `<p class="note">${sk.lines} line${sk.lines === 1 ? '' : 's'} worth ${money(sk.value)} in all ${sk.lines === 1 ? 'is' : 'are'} under your minimum and not in the plan.</p>` : ''}`;
    const takes = m => m.thin ? `<span class="gold" title="Your share of the trade at this price would not sell it all within the two days the price was read from">thin market · ${dur(m.hours)}</span>` : dur(m.hours);
    // In a market with two prices the order is far from what buyers pay there, so the line says it.
    const asPlan = m => ({ buy_market: m.market, sell_market: m.market, traded: { [m.market]: m.traded } });
    const sale = m => m?.order ? tradedTitled(asPlan(m), 'sell', order(m.order, false)) : '';
    const other = r => {
      const m = r.other ? r[r.other] : game.markets.map(k => r[k.key]).find(x => x && x.market !== r.best);
      if (!m) return '';
      if (!m.order) return `${marketTag(m.market)} <span class="dim">${esc(m.why)}</span>`;
      return `${marketTag(m.market)} ${sale(m)}: ${money(m.value)} in ${takes(m)}${m.left ? ` <span class="dim">· ${itemCount(m.left)} left over</span>` : ''}${tradedLines(asPlan(m), 'sell')}`;
    };
    const best = r => r.best ? r[r.best] : null;
    inner.append(table([
      { h: 'Item', l: 1, f: r => itemCell(r, r.two_prices ? `<span class="gold" title="${esc(r.two_prices)}">⚠ two prices</span>` : ''), s: r => r.name },
      { h: 'Units', f: r => itemCount(r.units), s: r => r.units },
      { h: 'Sell in', l: 1, f: r => r.best ? marketTag(r.best) : `<div class="wrapcell dim">${esc(r.why)}</div>`, s: r => r.best },  // a reason is a sentence for each market: it wraps
      { h: 'Order', l: 1, f: r => { const m = best(r); return sale(m) + (m?.order ? tradedLines(asPlan(m), 'sell') : '') + (m && m.off_level < -0.02 ? `<div class="muted small" title="${esc(`The nearest your ${itemCount(r.units)} can state. With so few items, whole numbers cannot state the plan's price exactly. The order asks a little less, never more: an order above the price would not sell at the pace shown`)}">asks ${plainPct(-m.off_level)} under the plan’s price</div>` : ''); }, title: 'The sell order to post: how many items for how much' },
      { h: 'Post', f: r => { const m = best(r); return !m ? '' : `${itemCount(m.units)}${m.left ? `<div class="muted small">${itemCount(m.left)} left over</div>` : ''}`; }, s: r => best(r)?.units, title: 'Units in whole lots of the order; what does not make a whole lot is left over' },
      { h: 'Brings in', f: r => money(best(r)?.value), s: r => best(r)?.value },
      { h: 'Takes about', f: r => { const m = best(r); return m ? takes(m) : ''; }, s: r => best(r)?.hours, title: 'The units posted, at your share of the volume that trades at or above this price' },
      { h: game.markets.length === 2 ? 'Other market' : 'Next best market', l: 1, f: r => `<div class="wrapcell">${other(r)}</div>`, title: `What the ${game.markets.length === 2 ? 'other' : 'next best'} market would bring in, and how long it would take` },
      { h: '', f: r => { const m = best(r); return m ? postedLine({ id: r.id, name: r.name, sell_order: m.order, lot_units: m.units }, 'sell', d.orders) : ''; } },
    ], d.rows, { onRow: r => openItem(r.id), empty: sk.lines ? 'Every line is under your minimum.' : 'Nothing to sell.' }));
    $('#spr', inner).onclick = e => { const r = e.target.closest('[data-r]')?.dataset.r; if (r) { store('sellReach', r); draw(); } };
    $('#spm', inner).onchange = e => { store(gameKey('sellMin'), e.target.value); draw(); };
  };
  box.ontoggle = () => { store('sellPlanOpen', box.open ? '1' : '0'); if (box.open && !inner.childElementCount) draw(); };
  if (box.open) draw();
  return box;
}

// ------------------------------------------------------------------- stash
// The Stash page: what the stash is worth now, the count round, and your worth over time from the
// snapshots you take. The rule for the count round (counted since the last snapshot, or not) is the
// server's (`wealth.count_round`); the page only shows it and sends your answers.
const signedIn = (v, unit) => v == null ? '<span class="dim">–</span>' : `<span class="${v > 0 ? 'up' : v < 0 ? 'down' : 'muted'}">${v > 0 ? '+' : ''}${fmt(v)}${curOf(unit)}</span>`;
const perHour = (v, unit) => v == null ? '<span class="dim">–</span>' : `${signedIn(v, unit)}<span class="dim"> / h</span>`;
// An amount in Chaos and in Divines, the top bar's unit first. Where amounts are counted in Divines
// the two are one figure, and the second is empty.
const both = (c, d, f = signedIn) => !game.vsStore ? [f(c, game.ref.key), '']
  : state.unit === game.store.key ? [f(d, game.store.key), f(c, game.ref.key)] : [f(c, game.ref.key), f(d, game.store.key)];
const lineCount = n => `${n} line${n === 1 ? '' : 's'}`;
const staleList = (stale, max = 40) => stale.slice(0, max).map(r => `${esc(r.name)} <span class="dim">(${itemCount(r.units)})</span>`).join(', ') + (stale.length > max ? ` and ${stale.length - max} more` : '');
const STASH_EMPTY = `<p class="note" style="margin:0"><b>Your stash list is empty.</b> Open the hideout window, hover a stack in game and press Ctrl+C; or paste a list; or type a line below.</p>`;

// An answer for lines not recounted, from the Stash page or the hideout window: "unchanged" counts
// them at the units they hold, "remove" takes them off the list. The server acts only on lines still
// not recounted, so a stack copied in game a moment before is never undone; `done` says which it
// acted on.
// `round` is the snapshot the list was counted against, for an answer about "the rest": the desk
// refuses it when a snapshot was taken or deleted since, because the rest is then another list.
async function recountStash(how, items, words, round) {
  try {
    const out = await api('/api/stash', { league: state.league, recount: how, items, ...(round === undefined ? {} : { snapshot: round }) });
    const missed = items.length - out.done.length;
    toast(`${words(out.done.length)}${missed ? ` ${lineCount(missed)} counted again in the meantime ${missed === 1 ? 'was' : 'were'} left as ${missed === 1 ? 'it was' : 'they were'}.` : ''}`);
  } catch (err) { toast(err.message, true); }
}

// The Stash page's question before lines are removed outlives a draw of the page, as the hideout
// window's does (`hoAsking`): a stack copied in game is counted, the page is drawn again, and the
// question must still be there. It belongs to one count round of one league. The snapshot's own
// question is not kept: it goes with a note typed into the form, which a new draw does not have.
let stashAsking = null;
async function viewStash(main) {
  if (!state.summary) await loadDesk();
  let [d, snaps] = await Promise.all([api(withLeague('/api/stash')), api(withLeague('/api/snapshots'))]);
  priced(d); renderTop();
  const names = state.market.map(r => r.name);
  main.innerHTML = `${pageHead('Stash', `<p>What your stash is worth now, and over time. The list is what you say you hold: count it by copying stacks in game, pasting a list or typing a line, then take a snapshot. It is kept on this machine, per league.</p>
      <ul><li>After a snapshot, every line waits to be counted again: copy it in game, or answer <b>Still right</b>, <b>Gone</b> or <b>Edit</b> in the table. <b>The rest are unchanged</b> and <b>Remove the rest…</b> answer for every line left.</li>
      <li>A snapshot is your word that the list is right; the desk takes none by itself. With lines not recounted it asks first what to do with them.</li>
      <li>Recording a trade in the Ledger never changes the stash: only a count does. So loot and trades you did not record count too.</li></ul>`)}
    <div class="grid" id="g"></div><datalist id="stnames">${names.map(n => `<option value="${esc(n)}">`).join('')}</datalist>`;

  // 1. Worth now: valued at the latest hour on every load, so it is never stored.
  const wn = panel('Worth now', 'c12', '', `<p>Every line at the fair value of the latest hour the desk has, recounted on every visit and every new hour; nothing here is saved.</p>
    <ul><li><b>Range</b> adds up every line’s low and every line’s high, as if all prices were wrong the same way at once, so the true range is narrower.</li>
    <li><b>Since your last snapshot</b> runs from the worth that snapshot stored to the worth now.${game.vsStore ? ' In Divines each end uses its own Divine price, so the two can differ in sign.' : ''}</li></ul>`);
  const wnBody = document.createElement('div'); wnBody.className = 'body'; wn.append(wnBody);
  const drawWorth = () => {
    const t = d.total, s = d.since_last;
    const [chg, chg2] = s ? both(s.change, s.change_divine) : [];
    const [rate, rate2] = s ? both(s.per_hour, s.per_hour_divine, perHour) : [];
    wnBody.innerHTML = `<div class="kpis" style="margin:0">
        <div class="kpi"><span>Worth at fair value</span><b>${money(t.value)}</b></div>
        <div class="kpi" title="Every line's low added up, and every line's high: assumes all prices are wrong the same way at once, so the true range is narrower"><span>Range</span><b>${money(t.low)} <span class="dim">to</span> ${money(t.high)}</b></div>
        <div class="kpi" title="Each line sold in whichever market pays more for it, at that market's own price"><span>Sold in the better market</span><b>${money(t.best)}</b></div>
        <div class="kpi" title="From the worth your last snapshot stored to the worth now.${game.vsStore ? ' In Divines, each end at its own Divine price, so the two can differ in sign' : ''}"><span>Since your last snapshot</span>${s ? `<b>${chg}</b><div class="small">${chg2 ? `${chg2} ` : ''}<span class="muted">${chg2 ? '· ' : ''}taken ${dur(Math.max(0, s.hours))} ago</span></div>` : '<b class="dim">–</b><div class="muted small">no snapshot yet</div>'}</div>
        <div class="kpi" title="The change since your last snapshot, per hour since you took it, in ${game.vsStore ? 'Chaos and in Divines' : game.ref.plural}. None in its first quarter of an hour"><span>Per hour since then</span>${s && s.per_hour != null ? `<b>${rate}</b><div class="small">${rate2}</div>` : `<b class="dim">–</b><div class="muted small">${s ? 'after a quarter of an hour' : 'after your first snapshot'}</div>`}</div>
      </div>${d.unpriced ? `<p class="note" style="margin:10px 0 0">${d.unpriced} item${d.unpriced === 1 ? ' has' : 's have'} no price in this league and ${d.unpriced === 1 ? 'is' : 'are'} not counted.</p>` : ''}`;
  };

  // 2. The stash list and its count round.
  const sp = panel('Stash list', 'c12', exportLink('stash'), `<p>Each line shows its worth at fair value (hover for the low and high), what ${andList(game.order.map(m => `the ${m.word} market`))} would pay for it, which pays more and by how much, and how many hours of that market’s volume it is. Above three hours it says “thin market”: selling it all will push the price.</p>
    <p>Lines still to count come first. <b>How to sell it</b>, under the table, plans a sell order for every line. <b>Export</b> saves the list as a CSV file.</p>
    <p><b>Counting in game:</b> while the hideout window is open, hover a stack in game and press Ctrl+C. The game must be the window in front and run in English. A copy sets the item’s line to the count read; the same item copied again right after with a different count is another stack and adds. A count above a full stack is the pile in your currency tab and always sets the line.</p>`);
  const roundBox = document.createElement('div'); roundBox.className = 'body stround';
  // Shown by drawScreenNotes while no hideout window is open: Ctrl+C in game counts nothing then.
  const hoAsk = document.createElement('p'); hoAsk.className = 'hoask'; hoAsk.hidden = true;
  hoAsk.innerHTML = '<span class="gold">Counting with Ctrl+C works while the hideout window is open.</span> <button type="button" class="btn small" data-openho>Open hideout</button>';
  hoAsk.querySelector('[data-openho]').onclick = () => openHideout();
  // Only the tally is redrawn; the snapshot form beside it stays in place, so a note being typed keeps its focus.
  const tallyEl = document.createElement('div');
  const snapForm = document.createElement('form'); snapForm.className = 'bar'; snapForm.autocomplete = 'off'; snapForm.style.margin = '10px 0 0';
  snapForm.innerHTML = `<label class="f">Snapshot note<input type="text" name="note" maxlength="200" placeholder="optional, such as “before mapping”" style="width:230px"></label>
    <button class="btn primary" data-snap>Take a snapshot</button><span class="muted small" data-hint style="padding-bottom:7px"></span>`;
  const ask = document.createElement('div'); ask.className = 'ask'; ask.hidden = true;
  const formBox = document.createElement('div'); formBox.className = 'body'; formBox.style.paddingTop = '0';
  formBox.innerHTML = `<form class="bar" style="margin:0 0 4px" autocomplete="off" data-set>
      <label class="f">Item<input type="text" name="what" list="stnames" placeholder="Start typing…" style="width:240px"></label>
      <label class="f" title="0 units removes the line. Kept on this machine, per league">Units you hold<input type="number" name="units" min="0" step="any" title="0 units removes the line. Kept on this machine, per league"></label>
      <button class="btn primary">Set</button><button type="button" class="btn" data-paste title="Paste a list of what you hold, or read it from a file, instead of typing each line">Paste a list…</button><button type="button" class="btn ghost" data-clear>Clear the stash</button></form>
    <form id="stpaste" hidden autocomplete="off" style="margin:8px 0 4px">
      <textarea name="list" rows="7" spellcheck="false" placeholder="One item per line, the count and the name in either order:&#10;${poe1() ? '45 Screaming Essence of Greed' : '45 Exalted Orb'}&#10;Divine Orb 12&#10;Orb of Alchemy x300&#10;Rows copied from a spreadsheet or a CSV file work too."></textarea>
      <div class="bar" style="margin:6px 0 0">
        <button class="btn primary">Read the list</button>
        <label class="btn ghost" style="cursor:pointer" title="A text or CSV file. It is read by this page and goes nowhere else">…or choose a file<input type="file" name="file" accept=".txt,.csv,.tsv,text/plain,text/csv" hidden></label>
        <label class="f" style="flex-direction:row;align-items:center;gap:6px;padding-bottom:7px" title="Unticked, the list only sets the lines it names and every other line stays"><input type="checkbox" name="replace"> The list is my whole stash: remove every line it does not name</label>
      </div>
      <div id="stread"></div></form>`;
  const tableHost = document.createElement('div');
  sp.append(roundBox, formBox, tableHost, sellPlan());
  roundBox.after(ask); roundBox.append(hoAsk, tallyEl, snapForm);
  const setForm = $('[data-set]', formBox);
  const sameRound = () => stashAsking?.league === state.league && stashAsking.snapshot === d.round.snapshot;
  let only = stored('stashOnlyStale', '0') === '1', asking = sameRound() && d.round.not_recounted ? 'remove' : null;  // asking: null, 'snapshot' or 'remove'
  const setAsk = what => { asking = what; stashAsking = what === 'remove' ? { league: state.league, snapshot: d.round.snapshot } : null; };

  const drawRound = () => {
    const r = d.round, n = r.not_recounted, done = r.lines ? Math.round(r.counted / r.lines * 100) : 0;
    let head;
    if (!r.lines) head = d.last ? `<p class="note" style="margin:0">Your stash list is empty. A snapshot now records that you hold nothing.</p>` : STASH_EMPTY;
    else if (r.since == null) head = `<div class="tally"><b>No snapshot yet:</b> every line counts as counted. <span class="muted">Take one once the list holds everything you want to follow.</span></div>`;
    else head = `<div class="tally"><div><b>Counted since your last snapshot: ${r.counted} of ${lineCount(r.lines)}.</b> ${n ? `<span class="gold">${n} not recounted.</span>` : '<span class="up">Every line is counted.</span>'}
        <span class="muted small" title="Copy a stack in game, set a line, or answer “Still right” or “Gone”: each counts the line again. A line you did not count keeps its old units">Last snapshot ${agoSeconds(Math.max(0, Date.now() / 1000 - r.since))}.</span></div>
        <div class="tallybar" role="progressbar" aria-valuenow="${done}" aria-valuemin="0" aria-valuemax="100" title="${done}% of the lines counted since your last snapshot"><i style="width:${done}%"></i></div>
        ${n ? `<div class="bar" style="margin:8px 0 0;gap:8px">
          <label class="f" style="flex-direction:row;align-items:center;gap:6px" title="Show only the lines still to count"><input type="checkbox" data-only ${only ? 'checked' : ''}> Only not recounted</label>
          <button type="button" class="btn" data-rest="unchanged" title="Mark every line not recounted as counted, at the units it holds">The rest are unchanged</button>
          <button type="button" class="btn ghost" data-rest="remove" title="Remove every line not recounted from the list: for what you sold or used up">Remove the rest…</button></div>` : ''}</div>`;
    tallyEl.innerHTML = head + (r.paused ? '<p class="note" style="margin:10px 0 0">Snapshots pause while you practise: this is the practice stash. They are back when you stop.</p>' : '');
    snapForm.style.display = r.paused || (!r.lines && !d.last) ? 'none' : '';  // .bar sets display, which beats hidden
    $('[data-hint]', snapForm).textContent = r.paused ? '' : n ? `${lineCount(n)} not recounted: you will be asked what to do with them.` : r.since == null ? 'Your first snapshot: every line as it is.' : '';
  };

  const drawAsk = () => {
    const stale = d.round.stale;
    if (!asking) { ask.hidden = true; ask.innerHTML = ''; return; }
    ask.hidden = false;
    if (asking === 'remove') {
      // Nothing left to remove, or a snapshot taken or deleted elsewhere began another round.
      if (!stale.length || !sameRound()) { setAsk(null); return drawAsk(); }
      ask.innerHTML = `<p style="margin:0 0 6px"><b>Remove these ${lineCount(stale.length)} from your stash list?</b> <span class="muted">For what you sold or used up. A line counted again in the meantime is kept.</span></p>
        <p class="small" style="margin:0 0 8px">${staleList(stale)}</p>
        <div class="bar" style="margin:0"><button type="button" class="btn primary" data-confirm-remove>Remove ${lineCount(stale.length)}</button><button type="button" class="btn ghost" data-back>Cancel</button></div>`;
      return;
    }
    ask.innerHTML = stale.length ? `<p style="margin:0 0 6px"><b>${lineCount(stale.length)} ${stale.length === 1 ? 'was' : 'were'} not counted again since your last snapshot.</b> What should this snapshot do with ${stale.length === 1 ? 'it' : 'them'}?</p>
        <p class="small" style="margin:0 0 8px">${staleList(stale)}</p>
        <div class="bar" style="margin:0"><button type="button" class="btn" data-left="keep" title="The snapshot counts them at the units they hold and is marked with how many were not recounted">Keep them as they are</button>
          <button type="button" class="btn" data-left="remove" title="They leave your stash list first: for what you sold or used up">Remove them</button>
          <button type="button" class="btn ghost" data-back title="Copy them in game, or answer for each line in the table">Go back and count</button></div>`
      : `<p style="margin:0 0 8px"><b>Every line is counted now.</b></p><div class="bar" style="margin:0"><button type="button" class="btn primary" data-left="">Take the snapshot</button><button type="button" class="btn ghost" data-back>Cancel</button></div>`;
  };

  const drawTable = () => {
    const r = d.round, stale = r.not_recounted > 0, show = only && stale ? d.rows.filter(x => !x.counted) : d.rows;
    // The lines still to count come first while any remain, then the dearest.
    const rows = [...show].sort((a, b) => (a.counted - b.counted) || ((b.value ?? -1) - (a.value ?? -1)));
    const better = x => !x.best ? `<span class="dim">${game.markets.length === 2 ? 'neither' : 'none'} trades steadily</span>` : x.best_by == null ? `${marketTag(x.best)} <span class="dim">the only one trading steadily</span>` : `${marketTag(x.best)} pays ${plainPct(x.best_by, 1)} more`;
    // How many hours of the better market's volume the line is: selling it all at once pushes a thin market.
    const volume = x => x.value == null || !x.best ? '' : x.thin ? `<div class="small gold" title="More than three hours of that market's volume: selling it all will push the price">thin market${x.hours != null ? ` · ${dur(x.hours)} of volume` : ''}</div>` : `<div class="small muted" title="How many hours of the better market’s volume this holding is">${dur(x.hours)} of volume</div>`;
    const count = x => x.counted
      ? `<span class="muted" title="${r.since == null ? 'No snapshot yet, so every line counts' : 'Counted since your last snapshot'}">✓ ${x.counted_ago == null ? '' : agoSeconds(x.counted_ago)}</span>`
      : `<span class="gold" title="Set before your last snapshot and not counted since: its units may be old">● not recounted</span><div class="muted small">set ${x.counted_ago == null ? '' : agoSeconds(x.counted_ago)}</div>`;
    const acts = x => x.counted
      ? `<button class="btn ghost" data-edit="${esc(x.name)}" data-units="${x.units}" title="Change the units">Edit</button><button class="btn ghost" data-rm="${esc(x.name)}" title="Remove this line">✕</button>`
      : `<span class="stacts"><button class="btn small" data-still="${esc(x.id)}" title="You looked and the count is right: mark it counted, units unchanged">Still right</button><button class="btn ghost small" data-gone="${esc(x.id)}" data-name="${esc(x.name)}" title="Sold or used up: remove the line">Gone</button><button class="btn ghost small" data-edit="${esc(x.name)}" data-units="${x.units}" title="Change the units">Edit</button></span>`;
    tableHost.replaceChildren(table([
      { h: 'Item', l: 1, f: x => itemCell(x, x.note ? esc(x.note) : ''), s: x => x.name },
      { h: 'Units', f: x => fmt(x.units), s: x => x.units },
      { h: 'Counted', l: 1, f: count, s: x => (x.counted ? 1e12 : 0) + (x.counted_ago ?? 0), title: 'Counted since your last snapshot, and when you last set the line: typed, pasted, or copied in game with the stack check' },
      { h: 'Worth', f: x => x.value == null ? money(null) : `<span title="${esc(`Low ${fmt(x.low)} ${game.ref.letter} to high ${fmt(x.high)} ${game.ref.letter}: how sure the model is of the value now. Not what a sale will fetch`)}">${money(x.value)}</span>`, s: x => x.value, title: 'Units at fair value. Hover a value for its low and high' },
      ...game.order.map(m => ({ h: `${m.word} market`, f: x => money(x[m.key]?.value), s: x => x[m.key]?.value, title: `Units at the ${m.word} market’s own price${m === game.ref ? '' : `, converted at the current ${m.word} price`}` })),
      { h: 'Better market', l: 1, f: x => x.value == null ? '' : better(x) + volume(x), s: x => x.best_by, title: 'The market that pays more for the line, and how many hours of its volume the line is' },
      { h: '', f: acts },
    ], rows, { onRow: x => openItem(x.id), empty: d.rows.length ? 'No line left to count.' : 'Nothing in your stash list yet.' }));
  };

  const drawAll = () => { drawWorth(); drawRound(); drawAsk(); drawTable(); };
  let looking = false;
  const refresh = async () => {
    looking = true;
    try { d = await api(withLeague('/api/stash')); priced(d); drawAll(); }
    catch (err) { toast(err.message, true); } finally { looking = false; }
  };
  const recount = async (how, items, words, round) => { await recountStash(how, items, words, round); await refresh(); };
  const set = async (item, units) => { try { await api('/api/stash', { league: state.league, item, units }); } catch (err) { return toast(err.message, true); } await refresh(); return true; };

  setForm.onsubmit = async e => {
    e.preventDefault();
    const f = setForm.elements, item = f.what.value.trim();
    if (!item) return toast('Pick an item from the list.', true);
    if (await set(item, +f.units.value || 0)) { f.what.value = f.units.value = ''; f.what.focus(); }
  };
  $('[data-clear]', setForm).onclick = async () => {
    if (!confirm('Remove every line of your stash list?')) return;
    try { await api('/api/stash', { league: state.league, clear: true }); } catch (err) { toast(err.message, true); }
    refresh();
  };
  pasteStash($('#stpaste', formBox), $('[data-paste]', setForm));
  tableHost.addEventListener('click', e => {
    const b = e.target.closest('button'); if (!b) return;
    if (b.dataset.still) recount('unchanged', [b.dataset.still], () => 'Counted: the units stay as they were.');
    else if (b.dataset.gone) recount('remove', [b.dataset.gone], n => n ? `Removed ${b.dataset.name}.` : '');
    else if (b.dataset.rm) set(b.dataset.rm, 0);
    else if (b.dataset.edit) { const f = setForm.elements; f.what.value = b.dataset.edit; f.units.value = b.dataset.units; f.units.focus(); f.units.select(); }
  });
  roundBox.addEventListener('change', e => { if (e.target.matches('[data-only]')) { only = e.target.checked; store('stashOnlyStale', only ? '1' : '0'); drawTable(); } });
  roundBox.addEventListener('click', e => {
    const rest = e.target.closest('[data-rest]')?.dataset.rest;
    if (rest === 'unchanged') recount('unchanged', d.round.stale.map(r => r.id), n => `${lineCount(n)} counted as unchanged.`, d.round.snapshot);
    if (rest === 'remove') { setAsk('remove'); drawAsk(); ask.scrollIntoView({ block: 'nearest' }); }
  });
  const snap = async left => {
    try {
      await api('/api/snapshot', { league: state.league, note: snapForm.elements.note.value.trim(), ...(left ? { left } : {}) });
      toast(left === 'keep' ? 'Snapshot taken, with the lines not recounted kept as they were.' : left === 'remove' ? 'Snapshot taken, after removing the lines not recounted.' : 'Snapshot taken.');
      snapForm.elements.note.value = ''; setAsk(null); route();
    } catch (err) { toast(err.message, true); refresh(); }
  };
  snapForm.onsubmit = e => {
    e.preventDefault();
    // With lines not recounted the snapshot asks first; it never decides for you.
    if (d.round.not_recounted) { setAsk('snapshot'); drawAsk(); ask.scrollIntoView({ block: 'nearest' }); } else snap('');
  };
  ask.addEventListener('click', e => {
    const b = e.target.closest('button'); if (!b) return;
    if (b.dataset.back != null) { setAsk(null); drawAsk(); }
    else if (b.dataset.confirmRemove != null) { setAsk(null); drawAsk(); recount('remove', d.round.stale.map(r => r.id), n => `Removed ${lineCount(n)}.`, d.round.snapshot); }
    else if (b.dataset.left != null) snap(b.dataset.left);
  });
  drawAll();

  // A copy in game writes a line at any moment: look every three seconds, and draw again only when the
  // round's key changed. Only the tally, the table and the worth are redrawn, never the forms, so nothing
  // you are typing is lost.
  const timer = setInterval(async () => {
    if (!sp.isConnected) return clearInterval(timer);
    if (looking) return;
    looking = true;
    try { const r = await api(withLeague('/api/stash_round')); if (r.key !== d.round.key) { forget(); await refresh(); } }
    catch { /* the next look tries again */ } finally { looking = false; }
  }, 3000);

  $('#g', main).append(screenNote(), wn, sp, wealthPanel(snaps));
  drawScreenNotes();
}

// Your worth over time, from the snapshots you take. Each was valued at its own hour, so an amount in
// Divines uses that hour's Divine price; the rates between two come from the server (`wealth.chart_rows`).
const WEALTH_RANGES = [[24, '24 hours'], [168, '7 days'], [720, '30 days'], [0, 'All']];
// `bridge` is what one Divine was worth in the reference currency at the snapshot's hour, as the snapshot
// stored it. A worth is shown in the reference currency, or in Divines when the top bar says so; where the
// reference currency is the Divine there is only the one.
const inStore = () => game.vsStore && state.unit === game.store.key;
const atHour = (v, bridge) => v == null ? '<span class="dim">–</span>' : inStore() && bridge ? `${fmt(v / bridge)}${CUR[game.store.letter]}` : `${fmt(v)}${CUR[game.ref.letter]}`;
const carried = r => r.not_recounted == null ? '<span class="dim" title="Taken by an earlier version of the desk, which did not keep this">–</span>'
  : r.not_recounted ? `<span class="gold" title="Lines carried over from the snapshot before without being counted again: their units may be old">${r.not_recounted}</span>` : '<span class="muted">0</span>';
const snapLabel = r => `${new Date(r.t * 1000).toLocaleString()}${r.kind === 'auto' ? ' · automatic, older version' : ''}${r.note ? ' · ' + r.note : ''}`;
function wealthPanel(snaps) {
  const range = WEALTH_RANGES.some(([h]) => h === +stored('wealthRange', '')) ? +stored('wealthRange', '') : 0;
  const p = panel('Worth over time', 'c12', `<div class="seg" id="wrange">${WEALTH_RANGES.map(([h, l]) => `<button type="button" data-h="${h}" class="${h === range ? 'on' : ''}">${l}</button>`).join('')}</div>`, `<p>Your worth at each snapshot you took, valued once at its own hour and never again.${game.vsStore ? ' In Divines, each snapshot uses its own hour’s Divine price.' : ` It is counted in ${game.ref.plural}, whatever unit the top bar shows.`}</p>
    <ul>${game.vsStore ? `<li><b>Had you held Divines instead</b>: the worth at the first snapshot shown, turned into Divines at that hour and held.</li>
    <li><b>Gained per hour</b>: between each snapshot and the one before, green for a gain and red for a loss, in the top bar’s unit. When the Divine rises faster than your stash, the Chaos rate can be a gain and the Divine rate a loss; the table shows both.</li>`
      : '<li><b>Gained per hour</b>: between each snapshot and the one before, green for a gain and red for a loss.</li>'}
    <li>A gold dot marks a snapshot that carried lines over not recounted: their units may be old.</li></ul>
    <p>Tick two snapshots in the table to see what changed between them.</p>`);
  const out = document.createElement('div'); out.className = 'body'; p.append(out);
  $('#wrange', p).onclick = e => { const h = e.target.dataset.h; if (h != null) { store('wealthRange', h); route({ again: true }); } };
  if (snaps.paused) {
    out.innerHTML = '<p class="note" style="margin:0">Snapshots pause while you practise: practice has no wealth of yours to chart. They are back when you stop.</p>';
    return p;
  }
  const rows = snaps.rows, since = Date.now() / 1000 - range * 3600, shown = range ? rows.filter(r => r.t >= since) : rows;
  if (!rows.length) {
    out.innerHTML = '<p class="note" style="margin:0">No snapshot yet. Take one above once your stash is counted; the desk takes none by itself.</p>';
    return p;
  }
  if (!shown.length) {
    out.innerHTML = '<p class="note" style="margin:0">No snapshot in this range. Pick a longer one.</p>';
    return p;
  }
  const vs = game.vsStore, div = inStore(), inUnit = (v, bridge) => v == null || (div && !bridge) ? null : div ? v / bridge : v;
  const R = game.ref, S = game.store, U = div ? S : R;  // U: the currency this panel's amounts are shown in
  // "Had I held Divines instead": the worth at the first snapshot shown, turned into Divines at its Divine price.
  const first = shown[0], last = shown[shown.length - 1];
  const divines = first.value != null && first.bridge ? first.value / first.bridge : null;
  const held = r => divines == null || !r.bridge ? null : divines * r.bridge;
  const change = last.value != null && first.value != null ? inUnit(last.value, last.bridge) - inUnit(first.value, first.bridge) : null;
  const versus = held(last) == null || last.value == null ? null : inUnit(last.value - held(last), last.bridge);
  const signed = v => signedIn(v, U.key);
  const marked = shown.filter(r => r.not_recounted > 0);
  const rateKey = div ? 'per_hour_divine' : 'per_hour', rated = shown.filter(r => r[rateKey] != null);
  out.innerHTML = `<div class="kpis" style="margin-bottom:10px">
      <div class="kpi"><span>Worth at the last snapshot</span><b>${atHour(last.value, last.bridge)}</b></div>
      <div class="kpi" title="From the first snapshot in this range to the last, each valued at its own hour"><span>Change</span><b>${signed(change)}</b></div>
      ${vs ? `<div class="kpi" title="Against turning the worth at the first snapshot in this range into Divine Orbs and holding them"><span>Against holding Divines</span><b>${signed(versus)}</b></div>` : ''}
    </div>
    <h3 class="sub3">Worth</h3>
    <div class="legend"><span><i style="background:var(--fair)"></i>Your worth</span>${vs ? '<span><i style="background:var(--divine)"></i>Had you held Divines instead</span>' : ''}${marked.length ? '<span><i style="background:var(--gold);height:7px;width:7px;border-radius:50%"></i>Lines carried over not recounted</span>' : ''}</div>
    <div id="wchart"></div>
    <h3 class="sub3" title="Between each snapshot and the one before: the change in worth over the hours between them, green for a gain and red for a loss. ${div ? 'In Divines each end is turned at its own Divine price, so it can show a loss where the Chaos rate shows a gain. ' : ''}${vs ? 'The top bar switches between Chaos and Divines' : ''}">Gained per hour, between snapshots, in ${U.plural}</h3>
    <div id="wrate"></div>
    ${last.unpriced ? `<p class="note">${last.unpriced} item${last.unpriced === 1 ? ' had' : 's had'} no price at the last snapshot and ${last.unpriced === 1 ? 'is' : 'are'} not counted.</p>` : ''}
    <h3 class="sub3" style="margin-top:14px" title="Tick two to see what changed between them">Snapshots</h3>`;
  const yf = x => `${fmt(x)} ${U.letter}`;
  if (shown.length === 1) {
    // One point makes no line: say so rather than draw a dot on an empty time axis.
    $('.legend', out).remove();
    $('#wchart', out).outerHTML = '<p class="note">One snapshot in this range so far. The chart draws a line from the second one.</p>';
  } else drawChart($('#wchart', out), {
    series: [
      { label: 'Your worth', color: css('--fair'), x: shown.map(r => r.t), y: shown.map(r => inUnit(r.value, r.bridge)), width: 2 },
      ...(vs ? [{ label: 'Had you held Divines', color: css('--divine'), x: shown.map(r => r.t), y: shown.map(r => inUnit(held(r), r.bridge)), dash: [5, 4] }] : []),
      ...(marked.length ? [{ label: 'Not recounted', color: css('--gold'), x: marked.map(r => r.t), y: marked.map(r => inUnit(r.value, r.bridge)), dots: true, radius: 4.5 }] : []),
    ], yFormat: yf, tickFormat: tick(U.letter), height: 240,
  });
  // A step for each interval: flat from one snapshot to the next at the rate between them.
  if (!rated.length) {
    $('#wrate', out).previousElementSibling.remove();
    $('#wrate', out).outerHTML = '<p class="note">Rates appear between two snapshots taken at least a quarter of an hour apart.</p>';
  } else {
    const steps = key => {
      const x = [], y = [];
      shown.forEach((r, i) => { const prev = i ? shown[i - 1] : rows[rows.indexOf(r) - 1]; if (!prev) return; x.push(prev.t, r.t); y.push(r[key], r[key]); x.push(r.t); y.push(null); });
      return { x, y };
    };
    // One series, in the top bar's unit, as every other figure on the page; the table keeps both.
    const st = steps(rateKey), u = `${U.letter}/h`;
    drawChart($('#wrate', out), {
      series: [{ label: `${U.plural} per hour`, color: css('--muted'), signs: { up: css('--up'), down: css('--down') }, x: st.x, y: st.y, width: 2.5 }],
      yFormat: x => fmt(x) + ' ' + u, tickFormat: tick(u), zero: true, height: 200,
    });
  }
  // Two rows ticked make the comparison: the last two shown, unless you tick others.
  let picked = shown.slice(-2).map(r => r.id);
  const list = table([
    { h: 'When', l: 1, f: r => `${new Date(r.t * 1000).toLocaleString()}${r.kind === 'auto' ? '<div class="muted small" title="An earlier version of the desk took a snapshot each hour by itself">automatic, older version</div>' : ''}`, s: r => r.t },
    { h: 'Worth', f: r => atHour(r.value, r.bridge), s: r => r.value, title: `At fair value at the hour the snapshot was taken${vs ? ', and in Divines at that hour’s Divine price' : ''}` },
    { h: 'Change', f: r => signed(div ? r.change_divine : r.change), s: r => r.change, title: 'From the snapshot before, each at its own hour' },
    { h: `${R.word} / h`, f: r => perHour(r.per_hour, R.key), s: r => r.per_hour, title: `The change in ${R.plural} from the snapshot before, per hour between them. None under a quarter of an hour` },
    ...(vs ? [{ h: 'Divine / h', f: r => perHour(r.per_hour_divine, S.key), s: r => r.per_hour_divine, title: 'The change in Divines from the snapshot before, each end at its own Divine price, per hour between them' }] : []),
    { h: 'Not recounted', f: carried, s: r => r.not_recounted, title: 'Lines this snapshot carried over from the one before without a new count' },
    { h: 'Note', l: 1, f: r => esc(r.note) },
    { h: 'Compare', f: r => `<input type="checkbox" data-pick="${r.id}" ${picked.includes(r.id) ? 'checked' : ''} aria-label="Compare this snapshot">`, title: 'Tick two snapshots to see what changed between them' },
    { h: '', f: r => `<button class="btn ghost" data-del="${r.id}" title="Delete this snapshot">✕</button>` },
  ], [...shown].reverse(), { limit: 50 });
  const changes = document.createElement('div'); changes.style.marginTop = '16px';
  const compareNow = () => {
    list.querySelectorAll('[data-pick]').forEach(cb => { cb.checked = picked.includes(+cb.dataset.pick); });
    if (picked.length < 2) { changes.innerHTML = '<p class="note" style="margin:0">Tick two snapshots to see what changed between them.</p>'; return; }
    snapshotChanges(changes, picked[0], picked[1], signed, inUnit);
  };
  list.addEventListener('change', e => {
    const cb = e.target.closest('[data-pick]'); if (!cb) return;
    const id = +cb.dataset.pick;
    picked = picked.filter(x => x !== id);
    if (cb.checked) picked = [...picked, id].slice(-2);
    compareNow();
  });
  list.addEventListener('rendered', () => list.querySelectorAll('[data-pick]').forEach(cb => { cb.checked = picked.includes(+cb.dataset.pick); }));
  list.onclick = async e => {
    const b = e.target.closest('[data-del]'); if (!b) return;
    if (!confirm('Delete this snapshot? It cannot be taken again at its hour.')) return;
    try { await api('/api/snapshot', { delete: +b.dataset.del }); route(); } catch (err) { toast(err.message, true); }
  };
  out.append(list, changes);
  if (shown.length >= 2) compareNow(); else changes.remove();
  return p;
}

// What changed between two snapshots, item by item. Amounts are at the later snapshot's prices, and in
// Divines at its Divine price. The change in units splits into your recorded trades and everything else.
async function snapshotChanges(out, a, b, signed, inUnit) {
  out.innerHTML = '<h2 style="margin:0 0 8px">What changed</h2><div class="muted small">Loading…</div>';
  let r;
  try { r = await api(`/api/snapshot_diff?${new URLSearchParams({ a, b })}`); }
  catch (err) { out.innerHTML = `<div class="empty">${esc(err.message)}</div>`; return; }
  const later = r.now.bridge, at = v => signed(inUnit(v, later));
  const units = v => v == null ? `<span class="dim" title="A trade keeps its price in ${game.ref.plural}, not which currency paid, so the ${andList(game.order.map(m => m.name))} lines are not split">not split</span>` : v === 0 ? '<span class="dim">0</span>' : (v > 0 ? '+' : '') + itemCount(v);
  const cols = [
    { h: 'Item', l: 1, f: x => itemCell(x), s: x => x.name },
    { h: 'Then', f: x => itemCount(x.units_then), s: x => x.units_then }, { h: 'Now', f: x => itemCount(x.units_now), s: x => x.units_now },
    { h: 'Change', f: x => units(x.change), s: x => x.change },
    { h: 'Your trades', f: x => units(x.traded), s: x => x.traded, title: 'Bought minus sold in the trades you recorded between the two snapshots' },
    { h: 'Everything else', f: x => units(x.other), s: x => x.other, title: 'The rest of the change: loot, trades you did not record, things bought outside the exchange, items used' },
    { h: 'Worth', f: x => at(x.worth), s: x => Math.abs(x.worth), title: 'The change in units at the later snapshot’s price' },
  ];
  const side = (title, rows, total, empty) => {
    const el = document.createElement('div');
    el.innerHTML = `<h3 style="margin:0 0 6px;font-size:13px">${title} <span class="muted" style="font-weight:400">${rows.length ? at(total) : ''}</span></h3>`;
    el.append(table(cols, rows, { sort: 6, onRow: x => openItem(x.id), empty, limit: 50 }));
    return el;
  };
  const missing = { then: 'at the earlier snapshot', now: 'at the later snapshot', 'then and now': 'at either snapshot' };
  const carry = [r.then, r.now].filter(s => s.not_recounted > 0);
  out.innerHTML = `<div class="ttl" style="margin:0 0 8px"><h2>What changed <span class="muted small" style="font-weight:400">${esc(snapLabel(r.then))} → ${esc(snapLabel(r.now))}</span></h2>${about('What changed', `<p>Item by item, from the earlier snapshot to the later one, at the later snapshot’s prices${game.vsStore ? ' (and in Divines at its Divine price)' : ''}.</p>
      <ul><li><b>Prices moved</b>: the units you held then, times how far each price moved.</li><li><b>You hold more or less</b>: the change in units. It splits into <b>your recorded trades</b> (bought minus sold in the Ledger between the two), <b>everything else</b> (loot, trades you did not record, items used), and the ${andList(game.order.map(m => m.word))} Orbs, which are not split.</li></ul>
      <p>Recording a trade never changes your stash: only a count does. ${r.trades} recorded trade${r.trades === 1 ? '' : 's'} between the two.</p>`)}</div>
    <div class="kpis" style="margin-bottom:10px">
      <div class="kpi" title="From the earlier snapshot to the later one, over the items priced at both.${game.vsStore ? ' In Divines, every amount here uses the later snapshot’s Divine price, so it can differ from the chart’s change, which values each end at its own' : ''}"><span>Change in worth</span><b>${at(r.change)}</b>${r.per_hour != null ? `<div class="muted small">${at(r.per_hour)} an hour</div>` : ''}</div>
      <div class="kpi" title="The units you held at the earlier snapshot, times how far each price moved by the later one"><span>Prices moved</span><b>${at(r.prices_moved)}</b></div>
      <div class="kpi" title="The change in units, at the later snapshot’s prices: recorded trades, everything else, and the change in ${andList(game.order.map(m => m.word))} Orbs"><span>You hold more or less</span><b>${at(r.held_more)}</b></div>
      <div class="kpi" title="Bought minus sold in the ${r.trades} trade${r.trades === 1 ? '' : 's'} you recorded between the two, at the later prices"><span>Of it, your recorded trades</span><b>${at(r.traded_worth)}</b></div>
      <div class="kpi" title="Loot, trades you did not record, things bought outside the exchange, items used: what the recorded trades do not explain, at the later prices"><span>Of it, everything else</span><b>${at(r.other_worth)}</b></div>
      <div class="kpi" title="${andList(game.order.map(m => `${m.name}s`))} are not split: a trade keeps its price in ${game.ref.plural}, not which currency paid"><span>Of it, ${andList(game.order.map(m => m.word))} Orbs</span><b>${at(r.anchors_worth)}</b></div>
      <div class="kpi" title="Time between the two snapshots"><span>Time between</span><b>${dur(r.hours)}</b></div>
    </div>
    ${carry.length ? `<p class="note">${carry.map(s => `The ${s === r.then ? 'earlier' : 'later'} snapshot carried ${lineCount(s.not_recounted)} over not recounted`).join('; ')}: their units may be old, so part of this change may be missing.</p>` : ''}
    <div class="wchg"></div>
    ${r.traded_only.length ? `<p class="note" style="margin:10px 0 0">Traded and gone again, in neither snapshot: ${r.traded_only.map(x => `${esc(x.name)} (your trades ${units(x.traded)}, everything else ${units(x.other)}, ${at(x.other_worth)})`).join('; ')}.</p>` : ''}
    ${r.no_price.length ? `<p class="note" style="margin:10px 0 0">No price then, so not counted: ${r.no_price.map(x => `${esc(x.name)} (${itemCount(x.units_then)} → ${itemCount(x.units_now)}, no price ${missing[x.missing]})`).join('; ')}.</p>` : ''}`;
  $('.wchg', out).append(side('Gained', r.gained, r.gained_total, 'Nothing gained.'), side('Lost', r.lost, r.lost_total, 'Nothing lost.'));
}

// The hideout window's stash count: the tally, the next lines to count and "Take a snapshot". While
// lines are not recounted it says how many and offers the Stash page's two answers for the rest of
// them, so a count is finished in the window that sits over the game: "The rest are unchanged", and
// "Remove the rest…", which names the lines and asks first. It never decides for you. It looks every
// three seconds, so a Ctrl+C in game shows at once.
// The question before lines are removed outlives the panel that asks it: news from the desk draws the
// window again, and a stack copied in game to check one of the lines is such news. It belongs to one
// count round of one league, and ends when that round does.
let hoAsking = null;
function stashCountPanel() {
  const p = panel('Stash', '', '<span class="muted small" data-sum></span>', '<p>How many lines of your stash list you counted since your last snapshot, and the next ones still to count. A Ctrl+C over a stack in game shows here within a few seconds.</p><p>For the lines you did not copy: <b>The rest are unchanged</b> counts them at the units they hold, and <b>Remove the rest…</b> takes them off the list (for what you sold or used up) after showing you which. Once every line is counted, take a snapshot here.</p>');
  const body = document.createElement('div'); body.className = 'body small'; p.append(body);
  // `last` is the count as drawn; `wanted` is a look asked for while another was on its way.
  let key = null, busy = false, last = null, wanted = false;
  const draw = r => {
    last = r;
    $('[data-sum]', p).textContent = r.lines ? `${r.counted} of ${r.lines} counted` : '';
    const n = r.not_recounted, done = r.lines ? Math.round(r.counted / r.lines * 100) : 0;
    // The question ends when a copy in game counted the last of the lines, and when a snapshot taken
    // or deleted elsewhere began another round: the lines it named are not the rest any more.
    if (hoAsking && (!n || hoAsking.league !== r.league || hoAsking.snapshot !== r.snapshot)) hoAsking = null;
    const asking = !!hoAsking;
    if (!r.lines) { body.innerHTML = '<p class="muted" style="margin:0">Your stash list is empty. Hover a stack in game and press Ctrl+C.</p>'; return; }
    if (asking) {
      // Every line it would remove, by name, as the Stash page asks. Drawn again when the count changes.
      body.innerHTML = `<p style="margin:0 0 6px"><b>Remove these ${lineCount(n)} from your stash list?</b> <span class="muted">For what you sold or used up. A line counted again in the meantime is kept.</span></p>
        <p style="margin:0 0 8px">${staleList(r.stale)}</p>
        <div class="bar" style="margin:0"><button type="button" class="btn primary small" data-confirm-remove>Remove ${lineCount(n)}</button><button type="button" class="btn ghost small" data-back>Cancel</button></div>`;
      return;
    }
    const meter = r.since == null ? '' : `<div class="tallybar" title="${done}% counted since your last snapshot"><i style="width:${done}%"></i></div>`;
    const next = n ? `<div style="margin-top:6px"><span class="gold">${n} not recounted.</span> <span class="muted">Next:</span> ${staleList(r.stale, 5)}</div>
        <p class="muted" style="margin:6px 0 0">Copy them in game, or answer for the rest:</p>
        <div class="bar" style="margin:6px 0 0"><button type="button" class="btn small" data-rest="unchanged" title="Mark every line not recounted as counted, at the units it holds">The rest are unchanged</button><button type="button" class="btn ghost small" data-rest="remove" title="Remove every line not recounted from the list: for what you sold or used up. You see them first">Remove the rest…</button></div>` : '';
    const head = r.since == null ? `<b>No snapshot yet:</b> ${lineCount(r.lines)}, all counted.` : n ? `<b>Counted ${r.counted} of ${lineCount(r.lines)}</b> since your last snapshot.` : `<b>Every line is counted</b> <span class="muted">(${lineCount(r.lines)}).</span>`;
    body.innerHTML = `<div>${head}</div>${meter}${next}
      ${r.paused ? '<p class="muted" style="margin:6px 0 0">Snapshots pause while you practise.</p>' : n ? '' : '<div class="bar" style="margin:8px 0 0"><button type="button" class="btn small" data-snap>Take a snapshot</button></div>'}`;
  };
  const load = async force => {
    // A look after a click must not be lost to the timer's look that is still on its way: that one
    // may carry the count from before the click, and the button would stay off.
    if (busy) { wanted ||= !!force; return; }
    busy = true;
    try { const r = await api(withLeague('/api/stash_round')); if (force || r.key !== key) { key = r.key; draw(r); } }
    finally { busy = false; if (wanted) { wanted = false; load(true).catch(() => {}); } }
  };
  body.addEventListener('click', async e => {
    const b = e.target.closest('button'); if (!b || b.disabled) return;
    const rest = () => (last?.stale || []).map(x => x.id);
    if (b.dataset.snap != null) {
      b.disabled = true;
      try { await api('/api/snapshot', { league: state.league }); toast('Snapshot taken.'); } catch (err) { toast(err.message, true); }
    } else if (b.dataset.rest === 'unchanged') {
      b.disabled = true;
      await recountStash('unchanged', rest(), n => `${lineCount(n)} counted as unchanged.`, last.snapshot);
    } else if (b.dataset.rest === 'remove') { hoAsking = { league: last.league, snapshot: last.snapshot }; return draw(last); }
    else if (b.dataset.back != null) { hoAsking = null; return draw(last); }
    else if (b.dataset.confirmRemove != null) {
      b.disabled = true; hoAsking = null;
      await recountStash('remove', rest(), n => `Removed ${lineCount(n)}.`, last.snapshot);
    } else return;
    load(true).catch(() => {});
  });
  load(true).catch(err => { body.innerHTML = `<div class="down">${esc(err.message)}</div>`; });
  const timer = setInterval(() => { if (!p.isConnected) clearInterval(timer); else load().catch(() => {}); }, 3000);
  return p;
}

// A pasted list of holdings. It is read first and shown line by line with what it would replace;
// nothing is written until you press the second button, and a changed list has to be read again.
function pasteStash(form, opener) {
  const out = $('#stread', form), list = form.elements.list, n = v => (+(+v).toFixed(2)).toLocaleString('en-US');
  opener.onclick = () => { form.hidden = !form.hidden; if (!form.hidden) list.focus(); };
  const stale = () => { out.replaceChildren(); };
  list.oninput = stale; form.elements.replace.onchange = stale;
  form.elements.file.onchange = async e => {
    const file = e.target.files[0]; if (!file) return;
    if (file.size > 200000) return toast('That file is too long to read in one go.', true);
    list.value = await file.text(); e.target.value = ''; stale();
  };
  const send = write => api('/api/stash/paste', { league: state.league, text: list.value, replace: form.elements.replace.checked, write });
  form.onsubmit = async e => {
    e.preventDefault();
    let d;
    try { d = await send(false); } catch (err) { return toast(err.message, true); }
    const change = r => r.was == null ? '<span class="muted">new line</span>' : r.was === r.units ? '<span class="dim">unchanged</span>' : `<span class="muted">was ${n(r.was)}</span>`;
    const rows = d.lines.map(r => `<tr><td class="l">${esc(r.name)}${r.lines.length > 1 ? ` <span class="dim small" title="Lines ${r.lines.join(', ')} of the list name this item. Their counts are added.">${r.lines.length} lines added</span>` : ''}</td><td class="num">${n(r.units)}</td><td class="l">${change(r)}</td></tr>`).join('')
      + d.dropped.map(r => `<tr><td class="l">${esc(r.name)}</td><td class="num">–</td><td class="l"><span class="gold">removed: not in the list (was ${n(r.units)})</span></td></tr>`).join('');
    const blocked = d.replace && d.unread.length > 0, nothing = !d.lines.length;
    out.innerHTML = `${rows ? `<div class="tw" style="margin-top:8px"><table><thead><tr><th class="l">Item</th><th>Units</th><th class="l">In your stash now</th></tr></thead><tbody>${rows}</tbody></table></div>` : ''}
      ${d.unread.length ? `<p class="note" style="margin:8px 0 0"><b>${d.unread.length} line${d.unread.length === 1 ? ' was' : 's were'} not read</b> and will be skipped:${d.unread.map(u => `<br>Line ${u.line}, “${esc(u.text)}”: ${esc(u.why)}`).join('')}</p>` : ''}
      ${blocked ? '<p class="note" style="margin:8px 0 0">Fix or delete the lines that were not read before replacing your whole stash, or the items on those lines would be removed from it.</p>' : ''}
      <div class="bar" style="margin:8px 0 0"><button type="button" class="btn primary" data-write ${blocked || nothing ? 'disabled' : ''} title="Nothing is written until you press this">Write ${d.lines.length} line${d.lines.length === 1 ? '' : 's'}${d.dropped.length ? ` and remove ${d.dropped.length}` : ''}</button>
        ${nothing ? '<span class="muted small" style="padding-bottom:7px">No line could be read.</span>' : ''}</div>`;
    $('[data-write]', out).onclick = async e2 => {
      e2.target.disabled = true;  // one write per list read
      try { const done = await send(true); toast(`Stash updated: ${done.lines.length} line${done.lines.length === 1 ? '' : 's'} written${done.dropped.length ? `, ${done.dropped.length} removed` : ''}.`); route(); }
      catch (err) { e2.target.disabled = false; toast(err.message, true); }
    };
  };
}

// A ledger table as a CSV file for a spreadsheet: the same rows, all of them. Saved on this machine, never uploaded.
const exportLink = what => `<a href="${esc(withLeague('/api/export', { what }))}" download title="Save this table as a CSV file for a spreadsheet. It stays on this machine">Export</a>`;

// The Ledger is for a trading session: one form records an order you posted or a trade you made, then
// the orders still to deal with (the screen check's record key adds to them, see watchScreen). What is done (cancelled and
// collected orders, and the trades) waits behind "Show all", which this browser remembers.
// The item a typed name means: the name itself, the same name in other capitals, or the one item whose
// name starts with what was typed, or failing that contains it. That last kind is a guess (`guessed`):
// "Simulacrum" would find "Simulacrum Splinter" in a league where only the splinter trades, so the
// form shows the full name and records only when the player confirms it. Between two candidates the
// desk never guesses: it names them and asks for more of the name.
function findItem(text) {
  const rows = state.market || [], low = text.toLowerCase();
  const exact = rows.find(r => r.name === text) || rows.find(r => r.name.toLowerCase() === low);
  if (exact) return exact;
  if (low.length < 3) return { why: 'Pick an item from the list.' };
  for (const match of [r => r.name.toLowerCase().startsWith(low), r => r.name.toLowerCase().includes(low)]) {
    const hits = rows.filter(match);
    if (hits.length === 1) return { ...hits[0], guessed: true };
    if (hits.length > 1) return { why: `${hits.length} items match “${text}”: ${hits.slice(0, 3).map(r => r.name).join(', ')}${hits.length > 3 ? ', …' : ''}. Type more of the name.` };
  }
  return { why: `No item called “${text}” trades in this league. Pick one from the list.` };
}
// What you can record about an order, wherever it is listed: the Ledger's Orders table, the Desk page
// and the hideout window. Advice that says "collect" or "re-price" is acted on where it is read, not a
// page away. `d` is the ledger's answer (its orders and what you hold). Every button records what you
// did in game; nothing is sent to the game. `look` is the buttons' class: quiet text in a table row,
// and drawn as buttons in the hideout window, where they are what the panel is for.
function orderActions(d, look = 'btn ghost') {
  // `b` is the button that asked: it is off until the page is drawn again, so a double click in the
  // small hideout window records once. It comes back on only when the desk refused: after a recorded
  // answer the draw that follows replaces it, and that draw may still be on its way when `route`
  // returns, because a newer one took over.
  const post = async (path, body, b) => {
    if (b) { if (b.disabled) return; b.disabled = true; }
    try { await api(path, { league: state.league, ...body }); }
    catch (err) { toast(err.message, true); if (b?.isConnected) b.disabled = false; return; }
    await route();
  };
  // The second half of a flip. A buy order knows the sell order its plan pairs it with (`then_sell`).
  // What can go on offer is what the ledger holds of the item, less what your open sell orders already
  // offer, in whole multiples of the sell ratio. `extra` is a fill the page has not drawn yet.
  const sellAfter = (r, extra = 0) => {
    const s = r.then_sell; if (!s) return null;
    const held = (d.held[r.item] || 0) + extra;
    const offered = d.orders.filter(x => x.item === r.item && x.side === 'sell').reduce((n, x) => n + x.units - x.filled, 0);
    const free = Math.max(0, held - offered), units = Math.floor(free / s.item_units + 1e-9) * s.item_units;
    return { item: r.item, name: r.name, side: 'sell', market: s.market, currency: s.currency, currency_units: s.currency_units, item_units: s.item_units, units, free };
  };
  // Shown on a buy order while you hold items of it that no sell order offers yet.
  const sellButton = r => {
    const s = r.side === 'buy' && r.filled > 0 ? sellAfter(r) : null;
    if (!s || !(s.units > 0)) return '';
    const lead = `The plan sells what this order bought at ${s.item_units} for ${s.currency_units} ${s.currency}. You hold ${itemCount(s.free)} that no sell order offers yet.`;
    return `<button class="${look}" data-post="${esc(JSON.stringify({ ...s, lead }))}" title="Posted the plan's sell order for what this order bought? Record it without typing it">Sell order posted…</button>`;
  };
  // A re-posted order's past: the ratios it replaced, and the Gold every posting of it cost, since none is refunded.
  const repostLine = r => {
    if (!r.earlier?.length) return '';
    const steps = [...r.earlier.map(e => `${e.item_units} for ${e.currency_units}`), `now ${r.item_units} for ${r.currency_units}`].join(' → ');
    const gold = r.chain_gold == null ? 'not recorded' : `${r.chain_gold_known ? '' : 'at least '}${Math.round(r.chain_gold).toLocaleString('en-US')}${r.chain_gold_known ? ' in all' : ''}`;
    const why = `Gold is not refunded when you cancel, so every posting of this order paid it again.${r.chain_gold_known ? '' : ' Some postings have no Gold recorded, so the real sum is higher.'}`;
    const short = r.chain_gold == null ? 'Gold not recorded' : `${r.chain_gold_known ? '' : 'at least '}${Math.round(r.chain_gold).toLocaleString('en-US')} Gold${r.chain_gold_known ? ' in all' : ''}`;
    return `<div class="muted small">${steps} · <span title="${esc(`Gold on posting: ${gold}. ${why}`)}">${short}</span></div>`;
  };
  // The desk cannot see fills, but it can guess them: its share of what traded through the order's
  // price since it was posted, in whole lots. Only a proposal: "Filled…" starts from it, and you confirm.
  const proposedLine = r => {
    if (!(r.proposed_fill > 0)) return '';
    const why = `About ${itemCount(r.traded_through)} traded at or beyond your price since you posted this order. At ${plainPct(r.fill_share, 1)} of that (the share set on the Flips page), in whole lots of ${r.item_units}, about ${itemCount(r.likely_filled)} would have filled; you recorded ${itemCount(r.filled)}. The desk's prices are one to two hours behind the game, and it cannot see your fills: check the order in game before you record anything.`;
    return `<div class="muted small" title="${esc(why)}">≈ ${itemCount(r.proposed_fill)} more may have filled</div>`;
  };
  // Re-pricing is cancel and post again in game. This records both at once: the old order is marked
  // cancelled and the new one points back at it. The plan's ratio is filled in, but you may have posted another.
  const repostButton = r => {
    if (r.advice !== 're-price' || !r.suggest) return '';
    const currency = wordOf(r.market), left = r.units - r.filled;
    const ask = { item: r.item, name: r.name, side: r.side, market: r.market, currency, currency_units: r.suggest.currency_units, item_units: r.suggest.item_units, units: left, editable: true,
      title: 'Order you re-posted', extra: { repost: r.id },
      lead: `Recording this marks your order at ${ratioWords(r.side, r.item_units, r.currency_units, currency)} as cancelled, and records the new one in its place. Change the ratio if you posted another one.` };
    return `<button class="${look}" data-post="${esc(JSON.stringify(ask))}" title="Cancelled this order in game and posted it again? Record both in one step">Re-posted…</button>`;
  };
  const delButton = r => `<button class="${look}" data-delorder="${r.id}" title="Delete this order from the ledger, for one recorded by mistake. Its fills stay as trades">✕</button>`;
  // The buttons of one order. `full` adds ✕, which deletes an order recorded by mistake: the Ledger's own.
  const buttons = (r, full = true) => `<div class="acts">${r.status === 'filled'
    ? `<button class="${look}" data-close="${r.id}" title="You took the proceeds from the exchange">Collected</button>`
    : `<button class="${look}" data-fill="${r.id}" data-left="${r.proposed_fill > 0 ? r.proposed_fill : r.units - r.filled}" title="Record a fill; the matching trade is added">Filled…</button>${repostButton(r)}<button class="${look}" data-cancel="${r.id}" title="You cancelled it in game">Cancel</button>`}${sellButton(r)}${full ? delButton(r) : ''}</div>`;
  const onClick = async e => {
    const b = e.target.closest('button'); if (!b || b.dataset.why) return;
    if (b.dataset.close) post('/api/order', { id: +b.dataset.close, status: 'closed' }, b);
    if (b.dataset.cancel) post('/api/order', { id: +b.dataset.cancel, status: 'cancelled' }, b);
    if (b.dataset.delorder) post('/api/order', { delete: +b.dataset.delorder }, b);
    if (b.dataset.fill) {
      const row = d.orders.find(r => r.id === +b.dataset.fill);
      const n = await askLine(`Filled: ${row.name}`, 'How many items filled?', b.dataset.left, { number: true, button: 'Record',
        note: `Your order ${row.side === 'buy' ? 'buying' : 'selling'} at ${ratioWords(row.side, row.item_units, row.currency_units, wordOf(row.market))}. The matching trade is added to your Ledger.` });
      if (n != null && !(+n > 0)) toast('Nothing recorded: a fill needs a count above zero.', true);
      if (+n > 0) api('/api/order', { league: state.league, fill: +b.dataset.fill, units: +n }).then(a => {
        route();
        // A buy just filled: offer the plan's sell order for what is now held, ready to record.
        const s = row?.side === 'buy' && a.trade ? sellAfter(row, +n) : null;
        if (s && s.units > 0) askPosted({ ...s, lead: `Your buy order filled. The plan sells these at ${s.item_units} for ${s.currency_units} ${s.currency}: post that in game, then record it here. You hold ${itemCount(s.free)} that no sell order offers yet. Close this to decide later; the order keeps a "Sell order posted…" button.` });
        else if (s) toast(`The plan sells ${row.name} ${s.item_units} at a time, and you hold ${itemCount(s.free)} not yet on offer: not enough for one sell order.`);
      }, err => toast(err.message, true));
    }
  };
  return { post, buttons, onClick, repostLine, proposedLine, delButton };
}
// The orders that need something from you: the ones with advice to act on, and the ones the desk
// thinks have filled further, which you check in game and record. One rule for the Desk page and the
// hideout window, so neither calls an order fine that the Ledger marks "may have filled".
const needsYou = orders => orders.filter(r => r.advice !== 'keep' || r.proposed_fill > 0);

async function viewLedger(main) {
  if (!state.summary) await loadDesk();
  const d = await api(withLeague('/api/ledger', { share: state.share }));
  priced(d); renderTop();
  const names = state.market.map(r => r.name), R = game.ref, others = game.markets.slice(1);
  main.innerHTML = `${pageHead('Ledger', `<p>Record the orders you post and the trades you make, with the Gold they cost. The desk learns each item’s Gold fee from them, and says when an order should be re-priced, cancelled or collected. Everything is stored only on this machine.</p>
      <ul><li>Give the price as a price each, or as the order’s two amounts (“40 items for 3 Divine”); typing one fills the other. An order needs whole numbers on both sides, and the ratio helper under the form finds them.</li>
      <li>The ledger counts in ${R.plural}: a trade in the ${others.length === 1 ? `${others[0].word} market is stored at today’s ${others[0].word} price` : `${orList(others.map(m => m.word))} market is stored at that currency’s price today`}.</li>
      <li>“Show all” opens the finished orders and every trade; fix a trade with ✎. Recording a trade never changes your stash: count it on the Stash page.</li></ul>`)}
    <section class="panel" id="rform" style="margin-bottom:14px"><header><h2 id="rhead">Record an order or a trade</h2><span class="muted small" id="rlock" hidden></span></header>
      <form class="body" autocomplete="off" style="display:grid;gap:10px">
      <div class="bar" style="margin:0">
        <div class="seg" id="rkind" title="An order still on the exchange, or a trade that already happened">${[['order', 'Still open (an order)'], ['trade', 'Already done (a trade)']].map(([k, l]) => `<button type="button" data-k="${k}">${l}</button>`).join('')}</div>
        <label class="f">Item<input type="text" name="what" list="items" placeholder="Start typing…" style="width:240px"><datalist id="items">${names.map(n => `<option value="${esc(n)}">`).join('')}</datalist></label>
        <div class="seg" id="rside"><button type="button" data-s="buy"></button><button type="button" data-s="sell"></button></div>
        <div class="seg" id="rmkt" title="The market you trade in: the item's ${orList(game.order.map((m, i) => `${i ? 'its ' : ''}${m.word} market`))}, which pay different prices">${game.order.map(m => `<button type="button" data-m="${m.key}">${m.word}</button>`).join('')}</div></div>
      <div class="bar" style="margin:0">
        <label class="f" title="What one item costs, in the market's currency. The desk works out the whole-number ratio the exchange takes"><span>Price each<span data-cur></span></span><input type="number" name="price" min="0" step="any" style="width:110px"></label>
        <span class="muted small" style="align-self:center;padding-bottom:6px">or</span>
        <div class="f ctl" title="The order's two amounts as the exchange shows them: this many items for this much currency">Amounts<span class="num" style="display:flex;gap:6px;align-items:center;color:var(--text)"><input type="number" name="iu" min="0" step="any" style="width:74px"> <span class="dim">items for</span> <input type="number" name="cu" min="0" step="any" style="width:74px"> <span data-curword></span></span></div>
        <label class="f">Total items<input type="number" name="units" min="0" step="any" style="width:100px"></label>
        <label class="f" title="The Gold it cost you. The desk learns each item's fee from these">Gold paid<input type="number" name="gold" min="0" step="any" placeholder="optional" style="width:100px"></label>
        <label class="f" data-note>Note<input type="text" name="note" placeholder="optional" style="width:160px"></label>
        <button class="btn primary" data-go>Record</button><button type="button" class="btn" data-cancel hidden>Cancel</button></div>
      <p class="small" data-sum style="margin:0;min-height:1.4em"></p>
      </form><div class="body" style="padding-top:0">${ratioHelperHtml()}</div></section>
    <div class="grid" id="g"></div>`;
  // The item field is not named `item`: that is the form's own elements.item() method.
  const form = $('#rform form', main), f = form.elements, sum = $('[data-sum]', form);
  let kind = stored('ledgerKind', 'order') === 'trade' ? 'trade' : 'order', side = 'buy', market = game.base.key;
  let last = null;  // 'price' or 'amounts': whichever the player typed last decides the other
  let editing = null;  // the trade loaded into the form by its ✎ button
  let asked = 0, timer = null;  // the newest ratio question; an older answer arriving late is dropped
  const currency = () => wordOf(market);
  const draw = () => {
    main.querySelectorAll('#rkind button').forEach(b => b.classList.toggle('on', b.dataset.k === kind));
    main.querySelectorAll('#rside button').forEach(b => {
      b.classList.toggle('on', b.dataset.s === side);
      b.textContent = kind === 'order' ? (b.dataset.s === 'buy' ? 'Buying' : 'Selling') : (b.dataset.s === 'buy' ? 'Bought' : 'Sold');
    });
    main.querySelectorAll('#rmkt button').forEach(b => b.classList.toggle('on', b.dataset.m === market));
    $('[data-cur]', form).innerHTML = curOf(market);
    $('[data-curword]', form).innerHTML = curWord(currency());
    $('[data-note]', form).hidden = kind === 'order';  // an order keeps no note
    explain();
  };
  // What pressing Record writes, in plain words, with the order's whole currency side as the game shows it.
  const explain = () => {
    const units = +f.units.value, iu = +f.iu.value, cu = +f.cu.value, name = f.what.value.trim() || 'the item';
    const each = last === 'amounts' && iu > 0 && cu > 0 ? cu / iu : +f.price.value;
    const lines = [];
    if (kind === 'order') {
      if (iu > 0 && cu > 0 && Number.isInteger(iu) && Number.isInteger(cu)) {
        lines.push(`Records an order ${side === 'buy' ? 'buying' : 'selling'} at ${esc(ratioWords(side, iu, cu, currency()))}, ${fmt(cu / iu)}${curOf(market)} each.`);
        if (units > 0) lines.push(ratioSum(side, cu, iu, units, currency(), name));
      } else if (iu > 0 || cu > 0) lines.push('<span class="down">An order needs whole numbers on both sides: the exchange takes no fractions.</span>');
    } else if (each > 0) {
      // A trade is stored in the reference currency: one in another market at today's price of that market's currency.
      const rate = market === R.key ? 1 : rateOf(market) || 0, kept = each * rate;
      lines.push(market !== R.key
        ? `The ledger counts in ${R.plural}: ${fmt(each)}${curOf(market)} each is stored as ${fmt(kept)}${CUR[R.letter]} each, at today's ${wordOf(market)} price of ${fmt(rate || null)}${CUR[R.letter]}.`
        : `Stored as ${fmt(kept)}${CUR[R.letter]} each.`);
      if (units > 0) lines.push(`In all: ${side === 'buy' ? 'you paid' : 'you got'} ${fmt(each * units)}${curOf(market)} for ${itemCount(units)} ${esc(name)}.`);
    }
    sum.innerHTML = lines.join(' ');
  };
  // A price each becomes the whole-number ratio the exchange takes, by the server's rounding (/api/ratio), the
  // same that flip plans post with. Two amounts become a price each. The field being typed in is never touched.
  // Until the answer is in, the amounts are empty, so Record cannot write the ratio of an earlier price.
  const clearAmounts = () => { f.iu.value = ''; f.cu.value = ''; };
  const fromPrice = async () => {
    const price = f.price.value.trim(), id = ++asked;
    if (!(+price > 0)) { if (last === 'price') clearAmounts(); explain(); return; }
    try {
      const r = await api(`/api/ratio?${new URLSearchParams({ price, currency: market })}`);
      if (id !== asked || last !== 'price') return;
      f.iu.value = r.ratio ? r.ratio.item_units : ''; f.cu.value = r.ratio ? r.ratio.currency_units : '';
      explain();
      if (kind !== 'order') return;  // a trade keeps the price as typed and needs no whole-number ratio
      if (!r.ratio) sum.innerHTML = `<span class="down">${esc(r.note || 'No whole-number ratio near that price.')}</span>`;
      else if (Math.abs(r.ratio.error) >= 0.0005) sum.insertAdjacentHTML('beforeend', ` <span class="muted">The nearest ratio is ${(Math.abs(r.ratio.error) * 100).toFixed(1)}% ${r.ratio.error > 0 ? 'over' : 'under'} your price; change the amounts if you posted another.</span>`);
    } catch (err) {
      if (id !== asked || last !== 'price') return;
      clearAmounts(); explain();
      if (kind === 'order') sum.innerHTML = `<span class="down">${esc(err.message)}</span>`;
    }
  };
  const fromAmounts = () => {
    const iu = +f.iu.value, cu = +f.cu.value;
    f.price.value = iu > 0 && cu > 0 ? String(+(cu / iu).toPrecision(6)) : '';
    explain();
  };
  form.addEventListener('input', e => {
    const n = e.target.name;
    if (n === 'price') { last = 'price'; ++asked; clearAmounts(); clearTimeout(timer); timer = setTimeout(fromPrice, 250); explain(); }
    else if (n === 'iu' || n === 'cu') { last = 'amounts'; ++asked; fromAmounts(); }
    else explain();
  });
  // The market's fair value as a hint, never as a value: an order's price is what you posted.
  f.what.addEventListener('change', () => {
    const row = state.market.find(r => r.name === f.what.value);
    // In the everyday market only, and in that market's own currency, as the price is typed.
    const rate = rateOf(market);
    f.price.placeholder = row && market === game.base.key && row[market] != null && rate ? `market ${fmt(row[market] / rate)}` : '';
  });
  $('#rkind', main).onclick = e => { const k = e.target.dataset.k; if (k && !editing) { kind = k; store('ledgerKind', k); draw(); } };
  $('#rside', main).onclick = e => { const s = e.target.dataset.s; if (s && !e.target.disabled) { side = s; draw(); } };
  $('#rmkt', main).onclick = e => {
    const m = e.target.dataset.m; if (!m || editing) return;
    market = m; f.price.placeholder = '';
    if (last === 'price') { clearAmounts(); fromPrice(); }  // the same number is a different price in the other currency
    draw();
  };
  // A ratio chosen in the helper fills the two amounts and the market; the item, side and count stay yours.
  ratioHelper($('#rform .rh', main), r => {
    if (editing) return toast(`A trade being edited keeps its ${R.word} price: save or cancel it first.`, true);
    market = r.market; f.iu.value = r.item_units; f.cu.value = r.currency_units; last = 'amounts'; ++asked; fromAmounts(); draw();
    (f.what.value.trim() ? f.units : f.what).focus();
  });
  // ✎ loads a trade. A trade is stored in the reference currency each with no market, so it is edited as a price in it.
  const editTrade = tr => {
    editing = tr; kind = 'trade'; side = tr.side; market = R.key; last = 'price'; ++asked;
    $('#rhead', main).textContent = `Edit the trade from ${new Date(tr.t * 1000).toLocaleString()}`;
    f.what.value = tr.name; f.units.value = tr.units; f.price.value = tr.price; f.iu.value = ''; f.cu.value = '';
    f.gold.value = tr.gold ?? ''; f.note.value = tr.note || '';
    const fromOrder = tr.order_id != null;
    [f.what, f.units, f.gold, ...main.querySelectorAll('#rside button')].forEach(el => { el.disabled = fromOrder; });
    [f.iu, f.cu, ...main.querySelectorAll('#rkind button, #rmkt button')].forEach(el => { el.disabled = true; });
    $('#rlock', main).hidden = false;
    $('#rlock', main).textContent = fromOrder
      ? `Filled from an order: its item, side and units follow the order, and the order holds the Gold. The price is in ${R.plural} each.`
      : `The price is in ${R.plural} each, as the ledger stores it.`;
    $('[data-go]', form).textContent = 'Save changes'; $('[data-cancel]', form).hidden = false;
    draw();
    $('#rform', main).scrollIntoView({ block: 'start', behavior: 'smooth' });
    (fromOrder ? f.price : f.units).focus();
  };
  $('[data-cancel]', form).onclick = () => route({ again: true });
  form.onsubmit = async e => {
    e.preventDefault();
    if (form.dataset.busy) return;  // a second Enter while the first is on its way must not record twice
    const typed = f.what.value.trim();
    // An edited trade keeps its item without a lookup, so an item that no longer trades can still be corrected.
    const found = editing && typed === editing.name ? { id: editing.item, name: typed } : findItem(typed);
    if (!found.id) return toast(found.why, true);
    const item = found.id, name = found.name;
    f.what.value = name;  // what the desk took the typed name for
    // A guess is shown, not recorded: the full name is in the field now, and the next Enter records it.
    if (found.guessed) { f.what.focus(); return toast(`“${typed}” is ${name}? Press Enter again to record it.`); }
    const units = +f.units.value, iu = +f.iu.value, cu = +f.cu.value;
    const price = last === 'amounts' && iu > 0 && cu > 0 ? cu / iu : +f.price.value;
    let body, done;
    if (editing) {
      body = { edit: editing.id, price, note: f.note.value };
      if (editing.order_id == null) Object.assign(body, { item, side, units, gold: optional(f.gold.value) });
      done = () => toast('Trade updated.');
    } else if (kind === 'order') {
      if (!(iu > 0 && cu > 0)) return toast(last === 'price' && +f.price.value > 0 ? 'Wait a moment for the ratio, or type the two amounts.' : 'Type the price each, or the two amounts of the order.', true);
      body = { path: '/api/order', item, side, market, item_units: iu, currency_units: cu, units, gold: optional(f.gold.value) };
      done = () => toast(`Recorded: ${side === 'buy' ? 'buying' : 'selling'} ${itemCount(units)} ${name} at ${ratioWords(side, iu, cu, currency())}. See it under Orders.`);
    } else {
      if (!(price >= 0) || f.price.value === '' && !(iu > 0 && cu > 0)) return toast('Type the price each, or the two amounts.', true);
      body = { item, side, units, price, market, gold: optional(f.gold.value), note: f.note.value };
      done = a => toast(`Recorded: ${side === 'buy' ? 'bought' : 'sold'} ${itemCount(units)} ${name} at ${fmt(a.trade.price)} ${R.word} each${market !== R.key ? ` (${fmt(price)} ${wordOf(market)} each at today's ${wordOf(market)} price)` : ''}.`);
    }
    const path = body.path || '/api/trade'; delete body.path;
    // Enter in a field recorded this: the hands are on the keys, so the next record starts in the item
    // field of the emptied form. A click on the button leaves the focus alone, and with it the page's keys.
    const typing = !editing && form.contains(document.activeElement) && document.activeElement.matches('input');
    form.dataset.busy = '1';
    try {
      done(await api(path, { league: state.league, ...body }));
      await route();
      if (typing) $('#rform [name=what]')?.focus();
    }
    catch (err) { toast(err.message, true); }
    finally { delete form.dataset.busy; }
  };
  draw();

  const acts = orderActions(d), { post, delButton } = acts;
  const ord = panel('Orders', 'c12', '', `<p>The orders still on the exchange, newest first. Advice compares each with its own market’s price now and with where the flip plan would post it: <b>Keep</b>, <b>Re-price</b> (with the ratio to post instead), <b>Cancel</b> (it pays more, or asks less, than its market) or <b>Collect</b> once filled. Click the advice for its reason.</p>
    <ul><li><b>Filled…</b> records a fill and adds its trade, starting from what the desk guesses has filled. The desk cannot see your fills: check in game.</li>
    <li><b>Re-posted…</b> records a re-price in one step: the old order cancelled, the new one in its place.</li>
    <li>Gold is not refunded on cancel, so a re-post pays the fee again. When your fee is known, an order is re-priced only when it is more than 8% off the plan.</li>
    <li>✕ deletes an order recorded by mistake; its fills stay as trades.</li></ul>`);
  const ot = table([
    { h: 'Item', l: 1, f: r => esc(r.name) }, { h: 'Side', l: 1, f: r => r.side === 'buy' ? 'Buying' : 'Selling' },
    { h: 'Ratio', l: 1, f: r => `${r.item_units} for ${r.currency_units} ${curWord(wordOf(r.market))}${acts.repostLine(r)}` },
    { h: 'Age', f: r => `<span title="How long this order has stood at its ratio">${dur(r.age / 3600)}</span>${r.listed != null ? `<div class="muted small" title="Counted from the first order you re-posted into this one">listed ${dur(r.listed / 3600)} in all</div>` : ''}`, s: r => r.age, title: 'How long each order has stood at its ratio, by the desk’s clock. Click to put the oldest first' },
    { h: 'Each', f: r => money(r.price) }, { h: 'Filled', f: r => `${fmt(r.filled)} / ${fmt(r.units)}${acts.proposedLine(r)}` },
    { h: 'Gold', f: r => r.gold == null ? '–' : fmt(r.gold) },
    { h: 'Advice', l: 1, f: adviceCell },
    { h: '', f: r => acts.buttons(r) },
  ], d.orders, { empty: 'No order to deal with. Record the orders you post, and the desk says which to keep, re-price, cancel or collect.' });
  adviceRows(ot, d.orders);
  ord.addEventListener('click', acts.onClick);
  ord.append(ot);

  // History: what is done. Hidden until you ask for it, and remembered.
  const all = document.createElement('div'); all.className = 'c12';
  let hist = [];
  const showAll = open => {
    hist.forEach(p => { p.hidden = !open; }); store('ledgerAll', open ? '1' : '');
    all.innerHTML = `<button type="button" class="btn ghost" aria-expanded="${open}" title="Orders you cancelled or collected, and every trade">${open ? 'Hide the history' : `Show all: ${d.history.length} finished order${d.history.length === 1 ? '' : 's'} and ${d.trades.length}${d.trades.length >= 200 ? '+' : ''} trade${d.trades.length === 1 ? '' : 's'}`}</button>`;
  };
  all.onclick = e => { if (e.target.closest('button')) showAll(hist[0].hidden); };
  const STATUS = { cancelled: 'Cancelled', closed: 'Collected' };
  const done = panel('Finished orders', 'c12', exportLink('orders'));
  done.append(table([
    { h: 'Updated', l: 1, f: r => new Date(r.updated * 1000).toLocaleString(), s: r => r.updated }, { h: 'Item', l: 1, f: r => esc(r.name) },
    { h: 'Side', l: 1, f: r => r.side === 'buy' ? 'Buying' : 'Selling' },
    { h: 'Ratio', l: 1, f: r => `${r.item_units} for ${r.currency_units} ${curWord(wordOf(r.market))}` },
    { h: 'Filled', f: r => `${fmt(r.filled)} / ${fmt(r.units)}` }, { h: 'Gold', f: r => r.gold == null ? '–' : fmt(r.gold) },
    { h: 'Status', l: 1, f: r => STATUS[r.status] || esc(r.status) }, { h: '', f: delButton },
  ], d.history, { empty: 'No cancelled or collected order yet.' }));
  done.addEventListener('click', e => { const b = e.target.closest('[data-delorder]'); if (b) post('/api/order', { delete: +b.dataset.delorder }, b); });
  const tr = panel('Trades', 'c12', exportLink('trades'), `<p>Every trade you recorded, the newest first. ${game.ref === game.base ? `Prices are in ${R.plural} each, as the ledger stores them, also for a trade in the ${others[0].word} market.` : `The ledger stores every price in ${R.plural} each, also for a trade in another market. Shown in ${orList(others.map(m => m.word))}, a price is turned at today’s rate, so it moves with that currency.`} ✎ corrects a trade, ✕ deletes it. A trade that came from an order fill keeps the order’s item, side and units.</p>`);
  const tt = table([
    { h: 'When', l: 1, f: r => new Date(r.t * 1000).toLocaleString() }, { h: 'Item', l: 1, f: r => esc(r.name) },
    { h: 'Side', l: 1, f: r => r.side === 'buy' ? 'Bought' : 'Sold' }, { h: 'Units', f: r => fmt(r.units) }, { h: 'Price', f: r => money(r.price) },
    { h: 'Gold', f: r => r.gold == null ? '–' : fmt(r.gold) },
    { h: 'Note', l: 1, f: r => esc(r.note) },
    { h: '', f: r => `<button class="btn ghost" data-edit="${r.id}" title="Edit this trade">✎</button><button class="btn ghost" data-del="${r.id}" title="Delete this trade">✕</button>` },
  ], d.trades, { empty: 'Nothing recorded.' });
  tt.onclick = async e => {
    const ed = e.target.closest('[data-edit]');
    if (ed) return editTrade(d.trades.find(r => r.id === +ed.dataset.edit));
    const b = e.target.closest('[data-del]');
    if (!b) return;
    try { await api('/api/trade', { delete: +b.dataset.del }); route(); } catch (err) { toast(err.message, true); }
  };
  tr.append(tt);
  hist = [done, tr];
  showAll(stored('ledgerAll', '') === '1');
  $('#g', main).append(screenNote(), ord, all, done, tr);
}

// ------------------------------------------------------------------ drawer
let itemTurn = 0;
async function openItem(id, hours = 168) {
  const drawer = $('#drawer'), turn = ++itemTurn;
  // The same item over another range keeps its panel on screen until the new one is ready.
  const same = !drawer.hidden && drawer.dataset.item === id && drawer.childElementCount > 1;
  drawer.hidden = false;
  if (!same) drawer.innerHTML = '<div class="empty">Loading…</div>';
  let d, curve;
  try { [d, curve] = await Promise.all([api(withLeague('/api/item', { id, hours, share: state.share })), api(`/api/curve?id=${encodeURIComponent(id)}`)]); }
  catch (err) { if (turn === itemTurn) drawer.innerHTML = `<div class="empty">${esc(err.message)}</div>`; return; }
  if (turn !== itemTurn || drawer.hidden) return;  // another item was opened, or the panel closed, while this one loaded
  const s = d.series, row = (state.market || []).find(r => r.id === s.id) || {};
  drawer.dataset.item = s.id;  // so a recorded order knows whether this panel shows its item
  const conv = arr => inSeries(arr, s), L = seriesLetter(s), S = game.store, B = game.base;
  const yf = x => `${fmt(x)} ${L}`;
  // Past leagues' curves come in two currencies: in Divines when the top bar says so, and in the everyday one otherwise.
  const curveIn = state.unit === S.key ? S : B, curveKey = curveIn === S ? 'price_div' : 'price';
  drawer.innerHTML = `<button class="btn ghost close" title="Close (Esc)">✕</button>
    <div class="item" style="margin-bottom:4px">${icon(s.id)}<h1>${esc(s.name)}</h1>${about(s.name, `<p><b>Fair value</b> is the model’s estimate of the item’s price now. “Model sure within” says how sure it is of the value now; it is not a forecast, and single trades often land outside.</p>
      ${row.move != null ? `<p>The model reads this item as moving about ±${(row.move * 100).toFixed(1)}% an hour for real, with prints bouncing ±${(row.noise * 100).toFixed(1)}% around that.</p>` : ''}
      <p>${andList(game.order.map(m => `<b>vs ${m.word}</b>`))} are what its ${game.markets.length === 2 ? 'two' : game.markets.length} markets pay; the figure next to vs ${S.word} is how much more the ${S.word} market pays${game.markets.length === 2 ? '' : ` than the ${B.word} market`}. The chart shows each market’s hourly average and the value traded.</p>
      <p>Each flip plan shows the orders to post; “Posted…” records one in your Ledger. The last chart lines this league up with past leagues on the same league day.</p>`)}</div>
    <div class="muted" style="margin-bottom:12px">${esc(s.category)}${d.meta.set ? ` · ${d.meta.set.need} turn into ${d.meta.set.gives} ${esc(d.meta.set.reward)}` : ''}</div>
    <div class="kpis">
      <div class="kpi"><span>Fair value</span><b>${money(row.price)}</b><i>${pct(row.change_24h)}</i>${halfRange(row) != null ? `<div class="muted small" title="How sure the model is about the value now. Not a forecast: single trades often land outside. Range ${fmt(row.fair_low)} to ${fmt(row.fair_high)} ${game.ref.plural}.">model sure within ${plusMinus(halfRange(row))}</div>` : ''}</div>
      ${game.order.map(m => `<div class="kpi"><span>vs ${m.word}</span><b>${money(row[m.key])}</b>${m === S ? `<i>${pct(row.premium)}</i>` : ''}</div>`).join('\n      ')}
      <div class="kpi"><span>Traded 24h</span><b>${money(row.value_24h)}</b></div>
    </div>
    ${row.move != null && row.z != null && Math.abs(row.z) >= 2 ? `<p class="note">The latest print was ${Math.abs(row.z).toFixed(1)} deviations ${row.z > 0 ? 'above' : 'below'} what the model expected.</p>` : ''}
    <div class="bar"><div class="seg" id="rg">${[[48, '2 days'], [168, '7 days'], [720, '30 days']].map(([h, l]) => `<button data-h="${h}" class="${h === hours ? 'on' : ''}">${l}</button>`).join('')}</div>
      <span class="grow"></span><button class="btn" id="watchBtn">${row.watched ? '★ Watching' : '☆ Watch'}</button></div>
    <div class="legend"><span><i style="background:var(--fair)"></i>Fair value</span><span title="How sure the model is about the value now. Not a forecast: single trades often land outside."><i style="background:color-mix(in srgb,var(--fair) 25%,transparent);height:8px"></i>How sure the model is</span>${game.order.map(m => `<span><i style="background:var(--${m.key})"></i>${m.word} market, hourly average</span>`).join('')}<span><i style="background:color-mix(in srgb,var(--vol) 19%,transparent)"></i>Value traded</span></div>
    <div id="pc"></div>
    <h2 style="margin:18px 0 8px">Flip plans</h2><div class="orders" id="plans"></div>
    ${d.conversions.length ? `<h2 style="margin:18px 0 8px">Sets</h2><div class="orders">${d.conversions.map(c => `<div class="order"><b>${c.need} ${esc(c.name)}</b> → ${c.gives} ${esc(c.reward)}<div class="big">${pct(c.margin)}</div><span class="muted small">Costs ${money(c.cost)}, worth ${money(c.proceeds)}</span></div>`).join('')}</div>` : ''}
    <h2 style="margin:18px 0 8px">Same league day, past leagues <span class="muted" style="font-weight:400">(in ${curveIn.word})</span></h2><div id="lgl"></div><div id="lc"></div>`;
  drawChart($('#pc', drawer), {
    series: [
      { label: 'Fair value', color: css('--fair'), x: s.t, y: conv(s.fair), width: 2, bridge: true },
      ...game.order.map(m => ({ label: `${m.word} market`, color: css(`--${m.key}`), x: s.t, y: conv(s[m.key]), dots: true })),
    ], band: { label: 'Model sure within', x: s.t, lo: conv(s.fair_low), hi: conv(s.fair_high), color: css('--fair') + '26' },
    bars: { x: s.t, y: s.value }, yFormat: yf, tickFormat: tick(L), height: 300,
  });
  $('#plans', drawer).innerHTML = d.flips.length ? d.flips.map(p => `<div class="order">${marketTag(p.kind)}
      <div class="big">≈ ${money(p.profit_per_hour)} <span class="muted small">/ hour · ${pct(p.margin)} margin</span></div>
      <div class="num small plan-orders"><div>Buy: ${tradedTitled(p, 'buy', order(p.buy_order, true))}${postedLine(p, 'buy', d.orders)}</div><div>Sell: ${tradedTitled(p, 'sell', order(p.sell_order, false))}${postedLine(p, 'sell', d.orders)}</div></div>
      <div class="muted small" style="margin-top:5px">${plainPct(p.reach)} of recent volume traded beyond these levels · ${fmt(p.units_per_hour)} units/hour · one lot every ${dur(p.hours_per_lot)}<br>${p.replay ? `Replayed over the last 7 days: ${game.vsStore && p.replay.vs_divine != null ? `${pct(p.replay.vs_divine, 0)} against holding ${S.plural}, ` : ''}${pct(p.replay.return, 0)} in ${game.ref.plural}${replayRate(p.replay) ? ` (${replayRate(p.replay)})` : ''}, ${p.replay.sales} sale${p.replay.sales === 1 ? '' : 's'}` : 'Replayed over the last 7 days: no fills'}${p.two_prices ? `<br><span class="gold">⚠ ${esc(p.two_prices)}</span>` : ''}${p.warning ? `<br><span class="gold">⚠ ${esc(p.warning)}</span>` : ''}${p.slow ? `<br><span class="gold">⚠ ${esc(p.slow)}</span>` : ''}</div></div>`).join('')
    : '<div class="muted">Not enough steady two-sided trading to plan a flip.</div>';
  const cur = Object.keys(curve.curve);
  if (cur.length) $('#lgl', drawer).innerHTML = leagueChart($('#lc', drawer), curve.curve, state.league, curveKey, x => `${fmt(x)} ${curveIn.letter}`);
  else $('#lc', drawer).innerHTML = '<div class="muted">No league history for this item.</div>';
  $('.close', drawer).onclick = closeDrawer;
  $('#rg', drawer).onclick = e => { const h = +e.target.dataset.h; if (h) openItem(id, h); };
  $('#watchBtn', drawer).onclick = async () => { row.watched = !row.watched; await api('/api/watch', { league: state.league, item: s.id, on: row.watched }); $('#watchBtn', drawer).textContent = row.watched ? '★ Watching' : '☆ Watch'; };
}
function closeDrawer() { itemTurn++; $('#drawer').hidden = true; $('#drawer').innerHTML = ''; delete $('#drawer').dataset.item; }

// ------------------------------------------------------------- ratio helper
// The ratio helper: a price per item in, the whole-number ratio to type out. The rounding is the
// server's (/api/ratio), the same flip plans post with, so the page never searches ratios on its own.
// It is self-contained: ratioHelperHtml() is its markup, a folded <details>, and ratioHelper(box, onPick)
// wires it, calling onPick({ item_units, currency_units, market }) when the player chooses a ratio. Its
// fields are not form fields of the page around it, so Enter in them never submits anything.
function ratioHelperHtml() {
  const cur = (game.by[localStorage[gameKey('rhCur')]] || game.base).key;
  return `<details class="rh"${localStorage.rhOpen === '1' ? ' open' : ''}><summary>Ratio helper <span class="muted small">a price each → the ratio to type</span></summary>
    <div class="row"><label class="f">Price each<input type="number" name="rp" min="0" step="any" placeholder="9.5"></label>
      <div class="seg" data-rc title="The price is ${orList(game.order.map(m => `in ${m.plural}`))}">${game.order.map(m => `<button type="button" data-v="${m.key}" class="${cur === m.key ? 'on' : ''}">${m.word}</button>`).join('')}</div></div>
    <div class="row"><label class="f">I hold (optional)<input type="number" name="rh" min="1" step="1" placeholder="items"></label>
      <label class="f">I can pay (optional)<input type="number" name="rpay" min="1" step="1" placeholder="${game.by[cur].plural}"></label></div>
    <div data-rout></div></details>`;
}
function ratioHelper(box, onPick) {
  const out = $('[data-rout]', box);
  const field = name => $(`input[name="${name}"]`, box);
  let answer = null, choices = [], pick = null, lots = 1, asked = 0, timer = null;
  const cur = () => $('[data-rc] .on', box).dataset.v;
  const unit = () => curOf(cur());
  const off = e => Math.abs(e) < 0.0005 ? 'exactly what you typed' : `${(Math.abs(e) * 100).toFixed(1)}% ${e > 0 ? 'over' : 'under'} what you typed`;
  const render = () => {
    if (!answer) return;
    if (!pick) { out.innerHTML = `<p class="muted">${esc(answer.note)}</p>`; return; }
    const c = pick.currency_units * lots, n = pick.item_units * lots, o = { currency_units: c, item_units: n, currency: pick.currency };
    const most = pick.max_lots;
    const rate = cur() === game.ref.key ? null : rateOf(cur());
    const each = rate ? ` <span class="muted small">(about ${fmt(pick.price * rate)}${CUR[game.ref.letter]} at today’s ${wordOf(cur())} price)</span>` : '';
    out.innerHTML = `<div class="rhpair"><span><b>${c}</b> ${curWord(pick.currency)} <button type="button" class="btn ghost" data-copy="${c}" title="Copy ${c}">Copy</button></span>
        <span class="dim">for</span><span><b>${n}</b> items <button type="button" class="btn ghost" data-copy="${n}" title="Copy ${n}">Copy</button></span></div>
      <p class="small">Buying, type <b>${order(o, true)}</b>. Selling, type <b>${order(o, false)}</b>.</p>
      <p class="small muted">That is ${fmt(pick.price)}${unit()} each${each}, ${off(pick.error)}.</p>
      <div class="row rhlots"><span class="muted small">Lots</span><button type="button" class="btn" data-lot="-1" ${lots <= 1 ? 'disabled' : ''}>−</button><b>${lots}</b>
        <button type="button" class="btn" data-lot="1" ${most != null && lots >= most ? 'disabled' : ''}>+</button>
        ${most != null ? `<span class="muted small">up to ${most} with what you hold and can pay</span>` : ''}</div>
      ${choices.length > 1 ? `<div class="rhalt"><span class="muted small">Choices</span>${choices.map((a, k) => `<button type="button" class="btn ghost${a === pick ? ' on' : ''}" data-alt="${k}" title="${a.kind === 'posted' ? 'The ratio flip plans would post' : a.kind === 'rounder' ? 'Smaller lots, further off' : 'Closer, in bigger lots'}">${a.currency_units} for ${a.item_units} <span class="dim">${a.error > 0 ? '+' : ''}${(a.error * 100).toFixed(1)}%</span></button>`).join('')}</div>` : ''}
      <button type="button" class="btn" data-use title="Put this ratio and its market in the record form above">Use this ratio</button>`;
  };
  const ask = async () => {
    const price = field('rp').value.trim(), id = ++asked;
    if (!price) { answer = null; out.innerHTML = ''; return; }
    const q = { price, currency: cur() };
    if (field('rh').value.trim()) q.max_items = field('rh').value.trim();
    if (field('rpay').value.trim()) q.max_currency = field('rpay').value.trim();
    try {
      const r = await api(`/api/ratio?${new URLSearchParams(q)}`);
      if (id !== asked) return;  // a newer question is on its way
      // The posted ratio among the others, smallest lot first, as the server orders the others.
      answer = r; pick = r.ratio; lots = 1;
      choices = r.ratio ? [r.ratio, ...r.alternatives].sort((a, c) => Math.min(a.currency_units, a.item_units) - Math.min(c.currency_units, c.item_units)) : [];
      render();
    } catch (err) { if (id === asked) { answer = null; out.innerHTML = `<p class="down">${esc(err.message)}</p>`; } }
  };
  // The price field takes the focus only when the player opens the helper: drawn already open (it remembers),
  // it must not pull the page to it on every redraw, nor look to the poll like a field being typed in.
  let opening = false;
  $('summary', box).addEventListener('click', () => { opening = true; });
  box.addEventListener('toggle', () => { localStorage.rhOpen = box.open ? '1' : ''; if (box.open && opening) field('rp').focus(); opening = false; });
  box.oninput = () => { clearTimeout(timer); timer = setTimeout(ask, 250); };
  box.onkeydown = e => { if (e.key === 'Enter') e.preventDefault(); };
  box.onclick = e => {
    const b = e.target.closest('button'); if (!b) return;
    if (b.closest('[data-rc]')) {
      b.parentNode.querySelectorAll('button').forEach(x => x.classList.toggle('on', x === b));
      localStorage[gameKey('rhCur')] = b.dataset.v;
      field('rpay').placeholder = game.by[b.dataset.v].plural;
      ask();
    } else if (b.dataset.copy) {
      navigator.clipboard.writeText(b.dataset.copy).then(() => toast(`Copied ${b.dataset.copy}.`), () => toast('Could not copy: the browser refused.', true));
    } else if (b.dataset.lot) {
      lots = Math.max(1, lots + +b.dataset.lot); render();
    } else if (b.dataset.alt) {
      pick = choices[+b.dataset.alt];
      lots = 1; render();
    } else if (b.hasAttribute('data-use')) {
      onPick({ item_units: pick.item_units * lots, currency_units: pick.currency_units * lots, market: cur() });
    }
  };
}

// ----------------------------------------------------------- search string
// A string for the game's search box that finds the given items and no other (searchstring.py). The
// game takes this form and 200 characters (checked in game); longer is untested, so the limit is the player's to change.
function openSearchString(ids, what) {
  let host = $('#ss');
  if (!host) { host = document.createElement('aside'); host.id = 'ss'; host.setAttribute('aria-label', 'Search string'); document.body.append(host); }
  const limit = +localStorage.ssLimit || 200;
  host.hidden = false;
  host.innerHTML = `<header><h2>Search string</h2><span class="grow"></span><button type="button" class="btn ghost" data-x title="Close (Esc)">✕</button></header>
    <div class="body"><p class="small">For ${esc(what)}. Paste it into the search box in game. It works in the exchange's item picker and in the stash's search box.</p>
    <label class="f">Length limit<input type="number" name="limit" min="5" step="1" value="${limit}" title="A string of 200 characters worked in the game's search boxes; longer is untested"></label>
    <div data-out><p class="muted">Building…</p></div></div>`;
  const out = $('[data-out]', host);
  let asked = 0;
  const ask = async () => {
    const id = ++asked, n = $('[name=limit]', host).value.trim();
    try {
      const r = await api(withLeague('/api/search_string', { items: ids.join(','), limit: n }));
      if (id !== asked) return;
      localStorage.ssLimit = r.limit;
      out.innerHTML = r.strings.map(x => `<div class="ssrow"><code>${esc(x.text)}</code><span class="muted small">${x.length} characters</span><button type="button" class="btn ghost" data-copy="${esc(x.text)}">Copy</button>
          <div class="muted small">Finds ${x.items.map(esc).join(', ')}</div></div>`).join('')
        + (r.too_long.length ? `<p class="down small">Does not fit even alone in ${r.limit} characters: ${r.too_long.map(t => `${esc(t.name)} (needs ${t.length})`).join(', ')}.</p>` : '');
    } catch (err) { if (id === asked) out.innerHTML = `<p class="down">${esc(err.message)}</p>`; }
  };
  host.onclick = e => {
    if (e.target.closest('[data-x]')) return closeSearchString();
    const b = e.target.closest('[data-copy]');
    if (b) navigator.clipboard.writeText(b.dataset.copy).then(() => toast('Copied the search string.'), () => toast('Could not copy: the browser refused.', true));
  };
  host.oninput = () => ask();
  host.onkeydown = e => { if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeSearchString(); } };
  ask();
}
function closeSearchString() { const host = $('#ss'); if (host) host.hidden = true; }
const searchStringOpen = () => $('#ss') && !$('#ss').hidden;

// -------------------------------------------------------------------- tour
// A short first-visit walk through the pages. Each step opens the page it talks about, so the
// panel sits in a corner instead of covering the desk. Seen once, it stays away until `?` asks.
// The colour of the ring around each currency's orb, in a word (style.css draws the rings).
const RING = { c: 'copper', d: 'blue', ex: 'teal' };
const TOUR = [
  { title: 'Welcome to Vaal Street', body: `<p>A trading desk for the Currency Exchange, built from the hourly history GGG publishes. Everything runs on this machine.</p>
    <p>Two things to know before you trade:</p><ul>
    <li>The desk is one to two hours behind the game: an hour’s prices come out only after it ends. Check the live ratio in game before you commit.</li>
    <li>Flips are <b>resting orders</b>: you post a buy below the market and an offer above it, then wait for other players. A round usually takes hours, not minutes.</li></ul>` },
  { page: 'desk', title: 'Desk', body: () => `<p>The hour at a glance: the orders that need something from you, the best flips, ${poe1() ? 'sets worth completing' : 'conversions worth making'}, what moved, and your watchlist.</p>
    <p>The top bar shows the league, its day, and how old the latest hour is. Switch prices between ${andList(game.order.map(m => m.word))} there. Every price shows its orb: ${game.order.map(m => `a ${RING[m.letter]} ring is ${m.word}`).join(', ')}.</p>` },
  { page: 'markets', title: 'Markets', body: () => `<p>Every traded item with its fair value and how sure the model is (±%). Most items have ${andList(game.order.map(m => `${/^[AEIOU]/.test(m.word) ? 'an' : 'a'} ${m.word} market`))}, and they pay different prices.</p>
    <p>Click an item for its chart and its flip plans. Star it to put it on your watchlist and in the hideout window. Press <kbd>/</kbd> to search.</p>` },
  { page: 'flips', title: 'Flips', body: () => `<p>Ranked plans with the exact orders to post. Enter your purse to get a session plan.</p>
    <ul><li>Judge a plan by its <b>last 7 days${game.vsStore ? ` against holding ${game.store.plural}` : ''}</b>, not by its promised profit per hour, which is a ceiling.</li>
    <li>Gold is often the real limit: rank by ${game.ref.plural} per 1,000 Gold, or set a Gold budget.</li></ul>` },
  { page: 'arbitrage', title: 'Arbitrage', body: () => `<p>${poe1() ? 'Things that turn into something dearer: card sets, shards and splinters, three-for-one essence and oil upgrades, and round trips through item-for-item markets.' : 'Things that turn into something dearer, and round trips through item-for-item markets.'}</p>
    <p>Mark ✓ or ✗ once you tried one in game, and add your own recipes and vendor prices at the bottom.</p>` },
  { page: 'ledger', title: 'Ledger', body: `<p>Record the orders you post and the trades you make, with the Gold they cost, in one form: type a price each or the two amounts of the order. This is what makes the desk yours:</p>
    <ul><li>It learns each item’s Gold fee from your records.</li><li>It tells you when an order should be re-priced, cancelled or collected.</li></ul><p>Orders still to deal with stay on top. “Show all” opens the finished orders and every trade; fix a trade with ✎. Recording a trade never changes your stash: that is the next page.</p>` },
  { page: 'stash', title: 'Stash', body: `<p>What your stash is worth now and over time. Fill the list by opening the hideout window and pressing Ctrl+C over a stack in game, by pasting a list, or by typing a line.</p>
    <ul><li>After a snapshot, every line waits to be counted again: copy it, or answer “Still right” or “Gone”. The tally says how many are left.</li>
    <li>Take a snapshot when you have counted. The charts show your worth and what you gained per hour between snapshots.</li></ul>` },
  { page: 'league', title: 'Planning and practice', body: `<ul><li><b>League start</b> (this page): what past leagues did from today’s league day, and when Divines were cheapest. You can also <b>rehearse a past league</b> here, hour by hour, without touching your real ledger.</li></ul>` },
  { title: 'While you play', body: `<ul><li><kbd>H</kbd> opens the hideout window: Stash, Orders, Flips and Watchlist in a small window that stays on top in Chrome, Edge and the Windows app. Drag a section by its header to put them in your order; click a header to close it. Run the game in windowed or borderless mode to see it over the game.</li>
    <li>While the hideout window is open, <kbd>Ctrl</kbd>+<kbd>Alt</kbd>+<kbd>F10</kbd> in game reads the order you are posting and records it in the Ledger. The desk passes no judgement on an order: check it against the live order book in game.</li>
    <li>Also while it is open, <kbd>Ctrl</kbd>+<kbd>C</kbd> over a stack in game counts it into your stash list; the window’s “Stash” section shows what is left to count.</li>
    <li>A price in mind but the exchange wants whole numbers? Type it as the price each in the Ledger’s record form, or open the ratio helper under it, and the desk gives the ratio to type.</li>
    <li><kbd>?</kbd> brings this tour back.</li></ul>` },
];
let tourStep = 0;
const tourSeen = () => { try { return !!localStorage.tourSeen; } catch { return true; } };  // no storage: never nag
function openTour(step = 0) {
  let host = $('#tour');
  if (!host) { host = document.createElement('aside'); host.id = 'tour'; host.setAttribute('aria-label', 'Tour of the desk'); document.body.append(host); }
  tourStep = Math.max(0, Math.min(step, TOUR.length - 1));
  const s = TOUR[tourStep], last = tourStep === TOUR.length - 1;
  if (s.page && !location.hash.startsWith(`#/${s.page}`)) location.hash = `#/${s.page}`;
  host.hidden = false;
  host.innerHTML = `<header><h2>${esc(s.title)}</h2><span class="grow"></span><span class="muted small">${tourStep + 1} of ${TOUR.length}</span><button type="button" class="btn ghost" data-x title="Close (Esc)">✕</button></header>
    <div class="body">${typeof s.body === 'function' ? s.body() : s.body}</div>
    <footer>${tourStep ? '<button type="button" class="btn" data-back>Back</button>' : '<button type="button" class="btn ghost" data-x>Skip</button>'}<span class="grow"></span>
      <button type="button" class="btn primary" data-next>${last ? 'Done' : 'Next'}</button></footer>`;
  host.onclick = e => {
    if (e.target.closest('[data-x]')) closeTour();
    else if (e.target.closest('[data-back]')) openTour(tourStep - 1);
    else if (e.target.closest('[data-next]')) last ? closeTour() : openTour(tourStep + 1);
  };
  $('[data-next]', host).focus({ preventScroll: true });
}
function closeTour() {
  const host = $('#tour'); if (host) host.hidden = true;
  try { localStorage.tourSeen = '1'; } catch { /* the tour comes back next visit; harmless */ }
}
const tourOpen = () => $('#tour') && !$('#tour').hidden;

// --------------------------------------------------------------- rehearsal
// While a past league is replayed, every API answer carries `rehearsal`; the banner follows it, so
// practice can never pass for the live market.
// "Old day 3, 14:00": the hour within the league day, so the clock never runs backwards inside a day.
const practiceTime = b => `${b.league} day ${b.league_day}, ${String(b.league_hour % 24).padStart(2, '0')}:00`;
const practiceDate = b => new Date(b.hour * 1000).toLocaleString(undefined, { timeZone: 'UTC', weekday: 'short', day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' }) + ' UTC';
const SPEEDS = [[0, 'by hand'], [1, '1 game hour a minute'], [2, '2 game hours a minute'], [6, '6 game hours a minute'], [24, '24 game hours a minute']];
// A form field in use: focused, or holding text the player typed and has not sent.
function typing() {
  const a = document.activeElement;
  if (a && a.matches('input,select,textarea') && !a.closest('#practice')) return true;
  return [...document.querySelectorAll('#main input, #main textarea, #drawer input')]
    .some(i => !['checkbox', 'radio', 'range'].includes(i.type) && i.value !== i.defaultValue);
}
let practiceStale = false;
let practiceSeen = null, practiceResult = null, practiceTimer = null, practiceTimerSpeed = 0;
function practiceFrom(data) {
  if (!data || typeof data !== 'object' || Array.isArray(data)) return;
  const b = data.rehearsal || (data.running === true && data.hour ? data : null);
  const was = state.practice;
  state.practice = b || null;
  if (!b !== !was || (b && was && b.hour !== was.hour)) forget();  // another market, or another hour of it
  if (b && !was) { state.league = b.league; state.summary = null; }
  // Back to live: forget the practice league and let the server's live default fill it in again.
  if (!b && was) { state.league = null; state.summary = null; }
  drawPractice();
  // A new practice hour means new prices on every page.
  if (b && practiceSeen != null && b.hour !== practiceSeen) {
    practiceSeen = b.hour; refreshPracticeResult();
    // Never wipe what the player is typing: offer a refresh instead.
    if (typing()) { practiceStale = true; drawPractice(); } else setTimeout(route, 0);
  }
  practiceSeen = b ? b.hour : null;
  // With the clock running by itself, look in every 15 s so the pages follow it.
  const want = b && b.speed > 0 && !b.done ? b.speed : 0;
  if (want !== practiceTimerSpeed) {
    clearInterval(practiceTimer); practiceTimerSpeed = want;
    if (want) practiceTimer = setInterval(() => api('/api/rehearsal').catch(() => {}), 15000);
  }
}
async function refreshPracticeResult() {
  try { const r = await fetch('/api/rehearsal').then(x => x.json()); practiceResult = r.result || null; drawPractice(); } catch { /* next step tries again */ }
}
function resultLine(r) {
  if (!r) return '';
  const L = game.ref.letter;  // the banner stays plain text
  return `Practice profit <b class="${r.profit >= 0 ? 'up' : 'down'}">${fmt(r.profit)} ${L}</b> over ${r.hours} h`
    + (game.vsStore ? ` · holding ${game.store.plural} with ${fmt(r.bankroll)} ${L}: <b>${fmt(r.hold_divines)} ${L}</b> · you are <b class="${r.vs_divines >= 0 ? 'up' : 'down'}">${r.vs_divines >= 0 ? '+' : ''}${fmt(r.vs_divines)} ${L}</b> against it` : ` on a bankroll of ${fmt(r.bankroll)} ${L}`);
}
function drawPractice() {
  let bar = $('#practice');
  const b = state.practice;
  document.body.classList.toggle('practice', !!b);
  if (!b) { if (bar) bar.remove(); return; }
  if (!bar) { bar = document.createElement('div'); bar.id = 'practice'; bar.setAttribute('role', 'status'); document.body.prepend(bar); }
  bar.innerHTML = `<div class="pline"><b class="ptag">PRACTICE</b><span class="ptime" title="Hours since the league's first trade">${esc(practiceTime(b))}</span><span class="muted">${esc(practiceDate(b))}</span>
      <span class="muted">Not the live market.</span>${practiceStale ? '<button class="btn" id="pfresh" title="A new practice hour arrived while you were typing">New practice hour · refresh</button>' : ''}${b.done ? '<b class="gold">End of the data for this league.</b>' : ''}
      <span class="grow"></span>
      <span class="pbtns">${[1, 6, 24].map(h => `<button class="btn" data-step="${h}" ${b.done ? 'disabled' : ''}>+${h} h</button>`).join('')}</span>
      <select id="pspeed" title="How fast the practice clock runs">${SPEEDS.map(([v, l]) => `<option value="${v}" ${+b.speed === v ? 'selected' : ''}>${l}</option>`).join('')}${SPEEDS.some(([v]) => v === +b.speed) ? '' : `<option selected value="${b.speed}">${b.speed} game hours a minute</option>`}</select>
      <button class="btn" id="pstop">Stop</button></div>
    <div class="pline small"><span>${resultLine(practiceResult) || 'Practice profit appears after your first trade.'}</span><span class="grow"></span><span class="muted" title="Practice trades, orders and the stash go to a separate practice file, emptied when the next practice starts">Never your real ledger.</span></div>`;
  bar.onclick = async e => {
    const step = e.target.closest('[data-step]');
    if (step) { step.disabled = true; try { practiceFrom(await api('/api/rehearsal/step', { hours: +step.dataset.step })); } catch (err) { toast(err.message, true); } }
    if (e.target.id === 'pstop') stopPractice();
    if (e.target.id === 'pfresh') { practiceStale = false; drawPractice(); route(); }
  };
  $('#pspeed', bar).onchange = async e => { try { practiceFrom(await api('/api/rehearsal/step', { speed: +e.target.value })); } catch (err) { toast(err.message, true); } };
}
async function stopPractice() {
  try {
    const r = await api('/api/rehearsal', { stop: true });
    practiceFrom(r);
    practiceResult = null; showPracticeEnd(r.result); route();
  } catch (err) { toast(err.message, true); }
}
function showPracticeEnd(r) {
  if (!r) return;
  const box = document.createElement('div'); box.className = 'panel pend';
  const C = CUR[game.ref.letter], S = game.store.plural, vs = game.vsStore;
  box.innerHTML = `<header><h2>Practice over: ${esc(r.league)}, ${r.hours} hours</h2><span class="grow"></span><button class="btn ghost" data-x>✕</button></header>
    <div class="body"><div class="kpis" style="margin-bottom:8px">
      <div class="kpi"><span>Practice profit</span><b class="${r.profit >= 0 ? 'up' : 'down'}">${fmt(r.profit)}${C}</b><i class="muted">${pct(r.return)}</i></div>${vs ? `
      <div class="kpi"><span>Holding ${S} instead</span><b>${fmt(r.hold_divines)}${C}</b><i class="muted">${fmt(r.divine_then)} → ${fmt(r.divine_now)}${C}</i></div>
      <div class="kpi"><span>Against holding ${S}</span><b class="${r.vs_divines >= 0 ? 'up' : 'down'}">${r.vs_divines >= 0 ? '+' : ''}${fmt(r.vs_divines)}${C}</b></div>` : ''}</div>
      <p class="muted small" style="margin:0">${r.trades} practice trade${r.trades === 1 ? '' : 's'}; ${fmt(r.realized)}${C} realised, ${fmt(r.unrealized)}${C} in open positions at fair value. ${vs ? `Holding ${S} assumes a bankroll of ${fmt(r.bankroll)}${C}.` : `The return is on a bankroll of ${fmt(r.bankroll)}${C}.`} ${r.unbought ? `Sales of items you never bought in this practice (${fmt(r.unbought)}${C}) are not counted.` : ''} ${r.unpriced?.length ? `${r.unpriced.length} position${r.unpriced.length === 1 ? ' has' : 's have'} no price and ${r.unpriced.length === 1 ? 'is' : 'are'} counted at cost. ` : ''}Your real ledger was not touched. You are back on the live market.</p></div>`;
  box.querySelector('[data-x]').onclick = () => box.remove();
  document.body.append(box);
}
// The entry point, on League start.
function rehearsePanel() {
  const p = panel('Rehearse a past league', 'c12', '', `<p>Practise a league start: the desk plays a past league forward as if it were live, using only prices published by then. Every page shows what the desk would have shown at that hour, under a violet PRACTICE banner.</p>
    <p>The clock moves when you step it, or by itself at the speed you set. Practice trades, orders and the stash go to a separate file, emptied when the next practice starts; your real ledger is never touched.</p>
    <p>${game.vsStore ? `When you stop, the desk compares your practice profit with holding ${game.store.plural} worth the amount you set here.` : 'When you stop, the desk shows your practice profit, and what it comes to on the bankroll you set here.'}</p>`);
  const leagues = (state.status.leagues || []).filter(l => l.hours >= 24);
  const form = document.createElement('form'); form.className = 'body bar'; form.style.margin = '0'; form.autocomplete = 'off';
  form.innerHTML = `<label class="f">League<select name="league">${leagues.map(l => `<option value="${esc(l.league)}">${esc(l.league)}${l.family ? ` · ${esc(familyWord(l.family))}` : ''}</option>`).join('')}</select></label>
    <label class="f">Start on league day<input type="number" name="start_day" value="0" min="0" step="1"></label>
    <label class="f">Clock<select name="speed">${SPEEDS.map(([v, l]) => `<option value="${v}">${l}</option>`).join('')}</select></label>
    <label class="f" title="${game.vsStore ? `Only used to size the comparison with holding ${game.store.plural}` : 'Only used to say the practice profit as a return'}">${game.vsStore ? `Compare with holding ${game.store.plural} worth` : 'Bankroll'} (${game.ref.letter})<input type="number" name="bankroll" value="${sized(1000)}" min="${Math.min(1, sized(1))}" step="any"></label>
    <button class="btn primary" title="Your real ledger is never touched">Start practice</button>`;
  form.onsubmit = async e => {
    e.preventDefault();
    const v = k => form.elements[k].value;
    try {
      const r = await api('/api/rehearsal', { league: v('league'), start_day: +v('start_day') || 0, speed: +v('speed'), bankroll: +v('bankroll') || sized(1000) });
      if (r.previous) showPracticeEnd(r.previous);
      practiceResult = r.result; practiceFrom(r);
      toast(`Practice started: ${practiceTime(r)}.`);
      if (location.hash !== '#/desk') location.hash = '#/desk'; else route();
    } catch (err) { toast(err.message, true); }
  };
  p.append(form);
  return p;
}

// ----------------------------------------------------------------- hideout
// The screen check, heard from only when it did something or went wrong. Every window of the desk looks
// every three seconds for what came of the latest presses (`/api/readings`, from memory). A press that
// worked shows as a toast, and its result shows where it belongs: the order under Orders, the stack in
// the stash list. A press that failed says what to do: as a toast, and in the hideout window as a line
// that stays until the next press or until dismissed. A screen check that is not working shows one
// warning line on the Ledger, the Stash page and the hideout window; one that works shows nothing.
// With each look a hideout window also says it is open (a POST, which a web page elsewhere cannot send
// to the desk), and it says when it closes: while one is open, the screen check's two keys work (the
// record key, and a Ctrl+C in game that counts stacks into the stash list). The desk takes a window not heard from for HIDEOUT_SECONDS (15, in server.py) as closed.
const SCREEN_LOOK_MS = 3000;
const hideoutId = state.hideout ? Math.random().toString(36).slice(2, 12) : null;
const screenNews = { last: null, failed: null, warning: null, hideout: null };
let screenLooking = false;
async function watchScreen() {
  if (screenLooking) return;
  screenLooking = true;
  try {
    const q = new URLSearchParams();
    if (screenNews.last != null) q.set('since', screenNews.last);
    if (hideoutId) await api('/api/hideout', { id: hideoutId, open: true });
    const d = await api('/api/readings?' + q);
    // The first look only learns where the list stands; a desk started again counts from zero.
    const fresh = screenNews.last == null || d.last < screenNews.last ? [] : d.readings;
    screenNews.last = d.last; screenNews.warning = d.screen?.warning || null; screenNews.hideout = !!d.hideout;
    if (fresh.length) forget();  // an order was recorded or a stack counted: what this window holds is old
    for (const r of fresh) {
      if (r.ok || !state.hideout) toast(r.message, !r.ok);
      screenNews.failed = r.ok ? null : r;
    }
    drawScreenNotes();
    // A recorded order shows on the page now, not at the next look at the status.
    if (fresh.some(r => r.ok && r.kind === 'screen')) poll();
  } catch { /* the next look tries again */ } finally { screenLooking = false; }
}
if (hideoutId) {
  // Closing the window ends the screen check's keys at once; the desk's timeout is only the backstop.
  window.addEventListener('pagehide', () => { fetch('/api/hideout', { method: 'POST', keepalive: true, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: hideoutId, open: false }) }).catch(() => {}); });
  window.addEventListener('pageshow', e => { if (e.persisted) watchScreen(); });
}
// A place on a page for those lines; empty, and hidden, while there is nothing to say.
function screenNote() {
  const el = document.createElement('div'); el.className = 'scnote c12';
  drawScreenNotes(el);
  return el;
}
function drawScreenNotes(only) {
  const f = screenNews.failed, w = screenNews.warning;
  const html = (w ? `<p class="scline"><span class="gold">●</span> <span>${esc(w)}</span></p>` : '')
    + (state.hideout && f ? `<p class="scline" data-scfail><span class="down">${esc(f.message)}</span><button type="button" class="btn ghost small" data-scx title="Dismiss">✕</button></p>` : '');
  for (const el of only ? [only] : document.querySelectorAll('.scnote')) el.innerHTML = html;
  // The Stash page says why Ctrl+C counts nothing while no hideout window is open, and opens one.
  const ask = screenNews.hideout === false && !state.hideout;
  for (const el of document.querySelectorAll('.hoask')) el.hidden = !ask;
}
document.addEventListener('click', e => { if (e.target.closest('[data-scx]')) { screenNews.failed = null; drawScreenNotes(); } });
// A section of the hideout window. It closes to its header with a click, so the ones you do not need
// now take one line, and it moves: drag it by its header, or focus its grip and press the up or down
// arrow. Which are closed, and their order, are remembered in this browser.
const HO_SECTIONS = ['stash', 'orders', 'flips', 'watch'];
// The order the player put them in. A section this list does not know yet goes last.
const hoOrder = () => [...new Set([...(localStorage.hoOrder || '').split(',').filter(k => HO_SECTIONS.includes(k)), ...HO_SECTIONS])];
function fold(p, key, shut = false) {
  const head = p.querySelector('header'), stored = localStorage['hoShut_' + key];
  p.dataset.ho = key;
  p.classList.toggle('shut', stored == null ? shut : stored === '1');
  head.classList.add('fold'); head.title = 'Click to close or open. Drag to move.';
  head.insertAdjacentHTML('beforeend', '<button type="button" class="grip" data-move aria-label="Move this section" title="Drag to move this section, or press the up or down arrow key"></button>');
  const others = () => [...p.parentNode.querySelectorAll(':scope > .panel[data-ho]')].filter(x => x !== p);
  // Written at every move, not only at the drop: news from the desk may draw the window again while
  // a section is on its way, and that draw must show it where it is.
  const keep = () => { localStorage.hoOrder = [...p.parentNode.querySelectorAll(':scope > .panel[data-ho]')].map(x => x.dataset.ho).join(','); };
  let moved = false;  // the click that ends a drag must not close the section
  head.addEventListener('click', e => {
    if (moved) { moved = false; return; }
    if (e.target.closest('button,select,input,label,a')) return;
    localStorage['hoShut_' + key] = p.classList.toggle('shut') ? '1' : '0';
  });
  head.addEventListener('pointerdown', e => {
    if (e.button !== 0 || (e.target.closest('button,select,input,label,a') && !e.target.closest('[data-move]'))) return;
    const from = e.clientY; let moving = false;
    const move = ev => {
      // A release this window never heard of, because the game took the mouse: the drag ends here, or
      // the section would follow a pointer with no button held.
      if (ev.buttons === 0) return drop();
      if (!moving) {
        if (Math.abs(ev.clientY - from) < 6) return;  // a click with a shaky hand is still a click
        moving = true; p.classList.add('moving'); document.body.classList.add('moving-section');
      }
      if (!p.isConnected) return;
      // The section goes above the first other section whose middle the pointer is above.
      const rest = others(), next = rest.find(x => { const r = x.getBoundingClientRect(); return ev.clientY < r.top + r.height / 2; });
      if (next) { if (p.nextElementSibling !== next) { next.before(p); keep(); } }
      else if (rest.length && rest[rest.length - 1].nextElementSibling !== p) { rest[rest.length - 1].after(p); keep(); }
    };
    const drop = () => {
      for (const [name, fn] of [['pointermove', move], ['pointerup', drop], ['pointercancel', drop]]) document.removeEventListener(name, fn);
      window.removeEventListener('blur', drop);
      if (!moving) return;
      p.classList.remove('moving'); document.body.classList.remove('moving-section');
      moved = true; setTimeout(() => { moved = false; });  // only the click of this very release
      if (!p.isConnected) route();  // the window was drawn again under the drag
    };
    // On the document, not the header: the header moves with its section, and a pointer that leaves
    // the small window with the button held still reports here.
    document.addEventListener('pointermove', move); document.addEventListener('pointerup', drop); document.addEventListener('pointercancel', drop);
    window.addEventListener('blur', drop);  // Alt+Tab to the game with the button held
  });
  $('[data-move]', head).addEventListener('keydown', e => {
    if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') return;
    e.preventDefault();
    const to = e.key === 'ArrowUp' ? p.previousElementSibling : p.nextElementSibling;
    if (!to?.matches('.panel[data-ho]')) return;
    if (e.key === 'ArrowUp') to.before(p); else to.after(p);
    keep(); e.currentTarget.focus();
  });
  return p;
}
// The hideout window is for a trading session next to the game: the stash count, what your orders need,
// a short list of plans and the watchlist, as sections the player closes and puts in their own order. While it is open, Ctrl+C in game counts stacks (see watchScreen). Details live on the desk's own pages.
// How much a plan must turn over in an hour to be listed: the choices were set in PoE 1 Chaos, and are
// shown and compared in the game's own reference currency (`sized`). The choice itself is kept as the
// level it names, so it means the same in both games.
const HO_LIQUID = [0, 20, 100, 500];
async function viewHideout(main) {
  const [d, f, led] = await Promise.all([loadDesk(), api(withLeague('/api/flips', { share: state.share, ...bankQuery() })), api(withLeague('/api/ledger', { share: state.share }))]);
  const s = d.summary, watched = d.market.filter(r => r.watched);
  main.innerHTML = `<div class="hotop"><div class="kpi"><span>${esc(s.league)}${s.league_day == null ? '' : ' · day ' + s.league_day} · ${state.practice ? 'practice' : ago(s.as_of + 3600)}</span><b data-divfrac role="button" tabindex="0" title="Parts of a ${game.store.word} in ${game.base.word}, and a converter">${game.store.word} ${fmt(s.bridge)}${CUR[game.base.letter]}</b><i>${pct(s.bridge_change_24h)}</i></div></div>`;

  // Orders: the ones that need something from you first; the rest are counted, not listed.
  const orders = led.orders || [], act = needsYou(orders), fine = orders.length - act.length;
  const op = panel('Orders', '', `<span class="muted small">${orders.length ? `${act.length} to act on · ${fine} fine` : 'none recorded'}</span>`, '<p>The orders you recorded that need something from you: re-price, cancel or collect, or check in game because the desk thinks more of it has filled. Click the advice for its reason. The buttons record what you did in game (a fill, a re-price, a cancel, or that you collected); nothing is sent to the game. The orders that are fine are only counted.</p>');
  const acts = orderActions(led, 'btn small');
  op.insertAdjacentHTML('beforeend', `<div class="body small hoorders">${act.map(r => `<div class="hoo"><div><b>${esc(r.name)}</b> <span class="muted">${r.side === 'buy' ? 'buying' : 'selling'} ${esc(ratioWords(r.side, r.item_units, r.currency_units, wordOf(r.market)))} · ${itemCount(r.filled)} of ${itemCount(r.units)} filled</span></div>
      <div>${adviceWord(r)}${r.suggest ? ` <span class="muted">→ ${ratioWords(r.side, r.suggest.item_units, r.suggest.currency_units, curWord(wordOf(r.market)))}</span>` : ''}</div>
      <div class="muted why" hidden>${esc(adviceWhy(r))}</div>${acts.proposedLine(r)}${acts.buttons(r, false)}</div>`).join('')
    || `<p class="muted" style="margin:0">${orders.length ? 'Nothing to do: every order you recorded is fine where it is.' : 'Record an order with the screen check’s record key, or “Posted…” on a plan, and the desk says here when to re-price, cancel or collect it.'}</p>`}</div>`);
  op.addEventListener('click', e => {
    const b = e.target.closest('[data-why]'); if (!b) return;
    const why = b.closest('.hoo').querySelector('.why'), on = why.hidden;
    why.hidden = !on; b.setAttribute('aria-expanded', on); b.lastElementChild.textContent = on ? ' ▾' : ' ▸';
  });
  op.addEventListener('click', acts.onClick);

  // Flips: a short list, by margin unless you ask for Chaos an hour, and only plans with enough volume.
  const fp = panel('Flips', '');
  const opt = { sort: localStorage.hoSort === 'hour' ? 'hour' : 'margin', liquid: +(localStorage.hoLiquid ?? 100), rows: +(localStorage.hoRows || 6) };
  const bar = document.createElement('div'); bar.className = 'bar small hobar';
  bar.innerHTML = `<label title="Which plans come first">Sort <select data-ho="sort"><option value="margin">margin</option><option value="hour">per hour</option></select></label>
    <label title="${game.ref.plural} an hour: how much of the item, at the buy price, the plan expects you to turn over in an hour. Thin items look good on paper and then do not fill.">Volume <select data-ho="liquid">${HO_LIQUID.map(v => `<option value="${v}">${v ? `${sized(v)}+` : 'any'}</option>`).join('')}</select></label>
    <label title="How many plans to list">Show <select data-ho="rows">${[4, 6, 10].map(n => `<option value="${n}">${n}</option>`).join('')}</select></label>`;
  const list = document.createElement('div');
  const drawFlips = () => {
    const pass = f.flips.filter(r => (r.flow_value || 0) >= sized(opt.liquid));
    pass.sort((x, y) => opt.sort === 'margin' ? (y.margin || 0) - (x.margin || 0) : (y.profit_per_hour || 0) - (x.profit_per_hour || 0));
    list.replaceChildren(table([
      { h: 'Item', l: 1, f: r => `<b>${esc(r.name)}</b><span class="sub">Buy ${order(r.buy_order, true)}</span><span class="sub">Sell ${order(r.sell_order, false)}</span>` },
      { h: 'Margin', f: r => pct(r.margin, 0) }, { h: '/ hour', f: r => money(r.profit_per_hour) },
    ], pass.slice(0, opt.rows), { empty: 'No plan has that much volume. Choose a lower one.' }));
    if (pass.length > opt.rows) list.insertAdjacentHTML('beforeend', `<div class="muted small" style="padding:4px 8px">${pass.length - opt.rows} more on the Flips page.</div>`);
  };
  for (const sel of bar.querySelectorAll('select')) sel.value = String(opt[sel.dataset.ho]);
  bar.onchange = e => {
    const key = e.target.dataset.ho; if (!key) return;
    opt[key] = key === 'sort' ? e.target.value : +e.target.value;
    localStorage[{ sort: 'hoSort', liquid: 'hoLiquid', rows: 'hoRows' }[key]] = e.target.value;
    drawFlips();
  };
  fp.append(bar, list); drawFlips();

  const wp = panel('Watchlist', '', `<span class="muted small">${watched.length || 'no'} item${watched.length === 1 ? '' : 's'}</span>`);
  wp.append(table([{ h: 'Item', l: 1, f: r => esc(r.name) }, { h: 'Price', f: r => money(r.price) }, { h: '24h', f: r => pct(r.change_24h, 0) }], watched, { empty: 'Star items in Markets.' }));
  const sections = { stash: fold(stashCountPanel(), 'stash'), orders: fold(op, 'orders'), flips: fold(fp, 'flips'), watch: fold(wp, 'watch', !watched.length) };
  main.append(screenNote(), ...hoOrder().map(key => sections[key]));
}
async function openHideout() {
  const url = '/?hideout=1';
  // Inside the Windows app the shell opens the hideout as a window of its own and keeps it on top.
  if ('documentPictureInPicture' in window && !navigator.userAgent.includes('Electron')) {
    try {
      const pip = await window.documentPictureInPicture.requestWindow({ width: 400, height: 640 });
      pip.document.body.style.margin = '0';
      pip.document.body.innerHTML = `<iframe src="${url}" style="border:0;width:100vw;height:100vh;display:block"></iframe>`;
      return;
    } catch { /* fall through to a normal window */ }
  }
  window.open(url, 'vaal-hideout', 'width=400,height=640');
}

// ------------------------------------------------------------------- router
const VIEWS = { desk: viewDesk, markets: viewMarkets, flips: viewFlips, arbitrage: viewArbitrage, league: viewLeague, ledger: viewLedger, stash: viewStash };
let routing = 0, shownView = null;
// A page the player went to and that is not shown yet. It opens at its top and plays its entrance,
// also when news from the desk starts another draw before the first one is done. The first page of a
// window is one of them.
let arriving = true;
// Draw the page the address names. Each draw is a turn. A turn draws into an element that is not on the
// page yet, and takes the place of what is shown only if no newer turn began meanwhile: a slow answer
// for a page you already left can then never cover the page you went to, and what you see stays
// whole, and usable, until the next page is ready. `again` says the draw asks the desk nothing new, so
// answers this window already has are read again (see `answers`); `top` opens the page at its top.
async function route(opts) {
  const reuse = opts?.again === true;
  if (opts?.top === true) arriving = true;
  if (practiceStale) { practiceStale = false; drawPractice(); }
  const turn = ++routing;
  again = 0;
  if (!state.status?.ready) {
    const main = $('#main');
    document.body.classList.remove('busy');
    main.classList.remove('enter');  // this message is redrawn on every poll; it should not fade in each time
    const s = state.status;
    main.innerHTML = `<div class="empty"><h1 style="margin-bottom:8px">Fetching market history</h1>${esc(s?.sync?.error || s?.sync?.message || 'Starting…')}<br><span class="dim">The first sync downloads the last two weeks of exchange hours. This takes a few minutes.</span></div>`;
    // A game with no history yet has no league, price or unit to show: its bar holds the game switch
    // alone, so the player can go back to the other game while this one downloads.
    if (!state.hideout && game && topShown !== gameSwitch()) { topShown = gameSwitch(); $('#top').innerHTML = topShown; bindTop(); }
    return;
  }
  let view = viewHideout;
  if (state.hideout) { $('#main').classList.remove('enter'); document.body.classList.add('hideout'); }
  else {
    if (!tourSeen() && !$('#tour')) openTour();  // first visit, once the desk has data to show
    const page = (location.hash.replace('#/', '') || 'desk').split('?')[0];
    view = VIEWS[page] || viewDesk;
    renderNav(VIEWS[page] ? page : 'desk');
  }
  const stage = $('#main').cloneNode(false);
  again = reuse ? turn : 0;
  // Say that the desk is working only when it takes long enough to wonder.
  const slow = setTimeout(() => { if (turn === routing) document.body.classList.add('busy'); }, 250);
  try { await view(stage); }
  catch (err) { stage.innerHTML = `<div class="empty">${esc(err.message)}</div>`; }
  clearTimeout(slow);
  if (again === turn) again = 0;
  if (turn !== routing) return;  // a newer turn is on its way: this one is never shown
  document.body.classList.remove('busy');
  const toTop = arriving; arriving = false;
  const shown = $('#main'), scroll = toTop ? 0 : shown.scrollTop, at = document.activeElement;
  if (aboutFrom && shown.contains(aboutFrom)) closeAbout();  // its button is about to be replaced
  // The field you were in is drawn again; stay in it (a change of the bankroll redraws the page while you tab on).
  const field = view === shownView && at && at.id && shown.contains(at) && at.matches('input,select,textarea') ? at.id : null;
  shownView = view;
  stage.className = shown.className;
  // Only a page you went to plays its entrance: a redraw of the page you are on (news from the desk
  // within a moment of arriving) must not play it a second time.
  if (!toTop) stage.classList.remove('enter');
  shown.replaceWith(stage);
  stage.scrollTop = scroll;
  const back = field && stage.querySelector('#' + CSS.escape(field));
  if (back) {
    back.focus({ preventScroll: true });
    try { back.setSelectionRange(at.selectionStart, at.selectionEnd); } catch { /* a field with no caret: a list, a number */ }
  }
  drawScreenNotes();  // the page's own lines about the screen check were drawn before it was on the page
  // Elements made while "enter" is on play their entrance; drop it once this page has had time to.
  if (stage.classList.contains('enter')) setTimeout(() => { if (turn === routing) stage.classList.remove('enter'); }, 700);
}
async function poll(first) {
  try {
    // Which game the desk shows, and what its currencies are, before anything is drawn.
    if (!game) { setGame(await api('/api/game')); showIcons(); }
    const s = await api('/api/status');
    // The desk was switched to the other game in another window. The hideout window has no switch of
    // its own and follows the desk the same way.
    if (s.game && s.game !== game.realm) return leave();
    const changed = s.generation !== state.generation || s.ready !== state.status?.ready;
    // Something was recorded elsewhere: another window, or the screen check's record key. The page is
    // drawn again, but not under a form you are typing in; that waits for the next look. Only a field
    // that takes typing holds it back: a list or a tick box keeps the focus after a click, and the
    // window would then show nothing new until the next hour.
    const wrote = state.writes != null && s.writes !== state.writes;
    const at = document.activeElement;
    const field = at?.tagName === 'TEXTAREA' || (at?.tagName === 'INPUT' && !['checkbox', 'radio', 'range', 'button', 'submit', 'file', 'color'].includes(at.type));
    const typing = wrote && (!!$('form.pend') || field);
    if (!typing) state.writes = s.writes;
    // The hideout window has no league list of its own. It shows the league chosen in the main window,
    // which is also the league the screen check counts a copied stack into.
    const moved = state.hideout && !!s.league && !!state.league && s.league !== state.league;
    if (moved) { state.league = s.league; state.summary = null; }
    state.status = s; state.league ||= s.league; state.generation = s.generation;
    if (changed || wrote || moved) forget();
    if (changed) showIcons();
    if (first || changed || moved || (wrote && !typing)) await route(); else if (!state.hideout && state.summary) renderTop(true);
    else if (!s.ready) route();
  } catch (err) { if (first) $('#main').innerHTML = `<div class="empty">${esc(err.message)}</div>`; }
}
// A new page fades in; refreshes and actions re-render in place without replaying it (see route).
// The page still showing while the next one loads would replay its own entrance as soon as "enter"
// is set, so those entrances end at once and only what the new page draws fades in.
function enterPage() {
  const main = $('#main');
  main.classList.add('enter');
  for (const a of main.getAnimations({ subtree: true })) if (a.animationName === 'rise' || a.animationName === 'fade') a.finish();
}
window.addEventListener('hashchange', () => { closeDrawer(); if (!state.hideout) enterPage(); route({ top: true }); });
window.addEventListener('keydown', e => {
  // An open explanation closes first, and alone: the item panel or the form under it stays.
  if (e.key === 'Escape' && aboutOpen()) { e.preventDefault(); closeAbout(true); return; }
  if (e.target.matches('input,select,textarea')) { if (e.key === 'Escape') e.target.blur(); return; }
  if (e.key === 'Escape') { if (fractionsOpen()) closeFractions(); else if (searchStringOpen()) closeSearchString(); else if (tourOpen()) closeTour(); else closeDrawer(); }
  else if (e.ctrlKey || e.metaKey || e.altKey) return;
  else if (e.key === '?') { e.preventDefault(); if (!state.hideout) openTour(); }
  else if (e.key === 'h' || e.key === 'H') openHideout();
  else if (e.key === '/') { e.preventDefault(); if (!$('#q')) location.hash = '#/markets'; setTimeout(() => $('#q')?.focus(), 150); }
});
showIcons();
if (!state.hideout) enterPage();
poll(true);
setInterval(poll, 20000);
watchScreen();
setInterval(watchScreen, SCREEN_LOOK_MS);
if (windows) windows.onmessage = () => { forget(); poll(); };
