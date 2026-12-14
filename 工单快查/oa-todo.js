(() => {
  'use strict';
  const HOUR = 3600000, LIST_PAGE = 20;
  const text = value => typeof value === 'string' ? value : '';
  const timestamp = row => Date.parse(text(row.arrivedAt));
  const ageHours = (row, now) => {
    const at = timestamp(row);
    return Number.isFinite(at) ? Math.max(0, Math.floor((now - at) / HOUR)) : null;
  };
  const isAged = (row, now) => ageHours(row, now) > 48;
  const summary = (rows, now) => rows.reduce(({aged, longest}, row) => {
    const hours = ageHours(row, now);
    return {aged: aged + (hours > 48 ? 1 : 0), longest: hours === null ? longest : Math.max(hours, longest ?? 0)};
  }, {aged:0, longest:null});
  function matchRows(rows, {query='', system='', aged=false, sort='oldest', now=Date.now()} = {}) {
    const search = query.trim().toLocaleLowerCase('zh-CN');
    return rows.filter(row => {
      if ((system && row.system !== system) || (aged && !isAged(row, now))) return false;
      return !search || [row.title,row.number,row.sender,row.org,row.system,row.type]
        .map(text).join(' ').toLocaleLowerCase('zh-CN').includes(search);
    }).sort((a, b) => {
      const x = timestamp(a), y = timestamp(b);
      if (!Number.isFinite(x)) return Number.isFinite(y) ? 1 : 0;
      if (!Number.isFinite(y)) return -1;
      return sort === 'newest' ? y - x : x - y;
    });
  }

  if (typeof module === 'object' && module.exports) module.exports = {ageHours, summary, matchRows};
  if (typeof window === 'undefined') return;
  const $ = id => document.getElementById(id);
  if (!$('viewOaTodo')) return;
  const dt = new Intl.DateTimeFormat('zh-CN', {
    timeZone:'Asia/Shanghai', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hourCycle:'h23',
  });
  const formatAt = value => Number.isFinite(Date.parse(value)) ? dt.format(new Date(value)) : '';
  const hourLabel = hours => hours === null ? '—' : hours === 0 ? '<1 小时' : `${hours} 小时`;
  const set = (id, value) => { $(id).textContent = value; };
  const unit = (tag, css, value='') => {
    const node = document.createElement(tag);
    if (css) node.className = css;
    node.textContent = value;
    return node;
  };
  let live = false, request = null, data = null, error = '', aged = false, page = 1;

  function rowNode(row, now) {
    const item = unit('li', `oa-row${isAged(row, now) ? ' is-aged' : ''}`);
    const subject = unit('div', '');
    const title = unit('strong', 'oa-subject');
    if (row.type) title.append(unit('span', 'oa-type', row.type));
    title.append(document.createTextNode(row.title));
    subject.append(title);
    if (row.number) {
      const id = unit('span', 'oa-flow');
      const copy = unit('button', 'oa-copy', row.number);
      copy.type = 'button';
      copy.title = '复制流程编号';
      copy.setAttribute('aria-label', `复制流程编号 ${row.number}`);
      copy.addEventListener('click', async () => {
        try { await navigator.clipboard.writeText(row.number); copy.textContent = '已复制'; }
        catch { copy.textContent = '复制失败'; }
        setTimeout(() => { copy.textContent = row.number; }, 1800);
      });
      id.append(copy);
      subject.append(id);
    }
    const from = unit('div', '');
    from.append(unit('span', 'oa-sender', row.sender || '—'));
    if (row.org) from.append(unit('span', 'oa-org', row.org));
    const arrived = unit('div', 'oa-time', formatAt(row.arrivedAt) || '—');
    const duration = unit('div', 'oa-duration');
    duration.append(unit('span', 'oa-badge', hourLabel(ageHours(row, now))));
    const system = unit('div', 'oa-system');
    system.append(unit('span', 'oa-badge', row.system || '—'));
    item.append(subject,from,arrived,duration,system);
    return item;
  }

  function status(phase, title, body) {
    $('oaState').hidden = false;
    $('oaState').dataset.phase = phase;
    set('oaStateTitle', title);
    set('oaStateBody', body);
  }

  function render() {
    const now = Date.now(), busy = !!request;
    const available = !!data;
    const counts = available ? summary(data.rows, now) : {aged:'—', longest:null};
    set('oaTotal', available ? data.total : '—');
    set('oaAgedCount', counts.aged);
    set('oaLongest', hourLabel(counts.longest));
    const checkedAt = available ? formatAt(data.fetchedAt) : '';
    set('oaFetched', checkedAt ? `更新于 ${checkedAt}` : '尚未获取数据');
    $('oaTodoReload').disabled = busy;
    set('oaTodoReload', busy ? '刷新中…' : '刷新待办');
    for (const id of ['oaSearch','oaSystem','oaSort','oaAll','oaAged']) $(id).disabled = !available;
    $('oaAll').setAttribute('aria-pressed', String(!aged));
    $('oaAged').setAttribute('aria-pressed', String(aged));
    $('oaResults').hidden = true;
    $('oaRows').replaceChildren();
    $('oaState').hidden = true;
    if (!available) {
      set('oaListCount', '来自公司 OA 接口 · 只读');
      if (busy) return status('idle', '正在读取 OA 待办', '正在从公司 OA 请求当前账号的待办事项。');
      if (error === 'oa_not_configured') return status('setup', '尚未配置 OA 接口授权', '需要为工单快查开通当前账号的 OA 待办只读权限。网页中已登录，也不等于此接口已经授权。');
      if (error === 'oa_auth_required') return status('setup', 'OA 接口授权无效或已过期', '请确认或更新接口授权，再点「刷新待办」。');
      if (error === 'oa_bad_response') return status('error', 'OA 返回的数据不完整', '没有显示不完整的列表，请刷新待办重试。');
      return status('error', '暂时无法获取 OA 待办', '请确认本机服务与 OA 网络连接正常，再刷新待办。');
    }
    const options = {query:$('oaSearch').value, system:$('oaSystem').value, sort:$('oaSort').value, aged, now};
    const matches = matchRows(data.rows, options);
    const inScope = data.total > data.rows.length ? `仅载入 ${data.rows.length} / ${data.total} 条 · ` : '';
    const filtered = aged || options.query.trim() || options.system;
    set('oaListCount', `${inScope}${filtered ? '筛选结果' : '当前'}：${matches.length} 条${inScope ? '（概览中的时长以已载入记录计）' : ''}`);
    if (!data.total) return status('empty', '没有待办事项', 'OA 接口返回了空列表。可以随时刷新查看最新待办。');
    if (!matches.length) return status('empty', '没有符合条件的待办', '试试更换搜索关键词或筛选条件。');
    const pages = Math.ceil(matches.length / LIST_PAGE);
    page = Math.min(page, pages);
    const slice = matches.slice((page - 1) * LIST_PAGE, page * LIST_PAGE);
    $('oaRows').replaceChildren(...slice.map(row => rowNode(row, now)));
    $('oaPager').hidden = pages <= 1;
    $('oaPrev').disabled = page <= 1;
    $('oaNext').disabled = page >= pages;
    set('oaPage', `第 ${page} / ${pages} 页`);
    $('oaResults').hidden = false;
  }

  function syncSystems(rows) {
    const filter = $('oaSystem'), before = filter.value;
    const systems = [...new Set(rows.map(row => text(row.system)).filter(Boolean))].sort((a,b) => a.localeCompare(b, 'zh-CN'));
    filter.replaceChildren(new Option('全部系统', ''), ...systems.map(name => new Option(name, name)));
    filter.value = systems.includes(before) ? before : '';
  }

  function valid(payload) {
    return payload?.ok === true && Number.isSafeInteger(payload.total) && Array.isArray(payload.rows)
      && payload.total >= payload.rows.length && (payload.total === 0 || payload.rows.length > 0)
      && payload.rows.every(row => row && typeof row.title === 'string');
  }

  async function read(fresh=false) {
    request?.abort();
    const controller = new AbortController();
    request = controller;
    data = null;
    error = '';
    render();
    try {
      const response = await fetch(`/api/oa-todos${fresh ? '?fresh=1' : ''}`, {cache:'no-store', signal:controller.signal});
      const payload = await response.json().catch(() => null);
      if (request !== controller) return;
      if (response.ok && valid(payload)) {
        data = payload;
        syncSystems(data.rows);
      } else {
        error = text(payload?.code);
      }
    } catch {
      if (request === controller) error = 'oa_unreachable';
    } finally {
      if (request === controller) {
        request = null;
        render();
      }
    }
  }

  const refilter = () => { page = 1; render(); };
  $('oaTodoReload').addEventListener('click', () => read(true));
  $('oaSearch').addEventListener('input', refilter);
  for (const id of ['oaSystem','oaSort']) $(id).addEventListener('change', refilter);
  $('oaAll').addEventListener('click', () => { aged = false; refilter(); });
  $('oaAged').addEventListener('click', () => { aged = !aged; refilter(); });
  $('oaPrev').addEventListener('click', () => { if (page > 1) { page--; render(); } });
  $('oaNext').addEventListener('click', () => { page++; render(); });
  window.WorkdeskOaTodo = Object.freeze({
    setActive(active) {
      if (live === active) return;
      live = active;
      if (active) read();
      else {
        request?.abort();
        request = null;
      }
    }
  });
})();
