/* Independent, same-origin readout for the original Eudic study page. */
(() => {
  'use strict';
  const root = document.getElementById('eudicStrip');
  if(!root) return;
  const byId = id => document.getElementById(id);
  const view = byId('viewOrders'), card = byId('eudicCard');
  const text = byId('eudicText'), phonetic = byId('eudicPhonetic'), meta = byId('eudicMeta');
  const buttons = Array.from(root.querySelectorAll('[data-eudic]'));
  const buttonsByAction = new Map(buttons.map(button=>[button.dataset.eudic,button]));
  const control = new Set(['connect','reconnect','configure','studySettings']);
  const preferenceKey = 'workdesk.eudic.open';
  const statusTimeout = 3500, actionTimeout = 11000, confirmationTimeout = 17000;
  let open = false, generation = 0, state = null, display = 0, timer = null, loading = null, sending = false;
  let pendingSince = null, confirmationTimer = null;
  let lostAnswer = false, hint = '';
  let pageAvailable = false, wantsOpen = true;
  try{ wantsOpen = window.sessionStorage.getItem(preferenceKey)!=='0'; }catch{}
  const setText = (el, value) => { if(el.textContent!==value) el.textContent = value; };
  const line = value => typeof value==='string' ? value.replace(/\s+/g,' ').trim() : '';
  const confirmationExpired = () => pendingSince!==null && Date.now()-pendingSince>=confirmationTimeout;
  const needsCheck = () => lostAnswer || state?.record==='unknown' || confirmationExpired();

  function pages(){
    if(!state?.word || !['question','review','loading'].includes(state.phase)) return [];
    const meaning = line(state.meaning);
    const screens = [{face:'word', text:line(state.word), phonetic:line(state.phonetic)}];
    if(meaning) screens.push({face:'meaning', text:meaning});
    (state.choices || []).forEach((choice,i)=>screens.push({face:'choice', text:`${'ABCD'[i]}. ${line(choice)}`}));
    return screens;
  }
  function status(){
    if(lostAnswer) return '答题结果未确认 · 请核对进度';
    if(state?.record==='unknown') return state.message || '答题结果未确认 · 请核对进度';
    if(confirmationExpired()) return hint || '确认超时 · 答题结果未确认';
    if(pendingSince!==null) return '等待欧路确认…';
    if(hint) return hint;
    if(!state) return '正在查看欧路状态…';
    if(state.message) return state.message;
    if(state.phase==='settings') return '欧路浮窗已打开';
    if(state.phase==='loading') return '正在连接欧路…';
    if(state.phase==='idle') return '点「连接欧路」接续学习';
    if(state.phase==='configuring') return '请在本机窗口完成连接';
    if(state.phase==='home') return '欧路学习 · 待开始';
    if(state.phase==='done') return '本轮欧路学习已完成';
    if(state.phase==='attention') return '欧路页面需要确认';
    if(state.phase==='error') return '欧路暂未连上 · 可重试';
    return '欧路未提供可用词卡';
  }
  function render(){
    if(!open) return;
    const screens = lostAnswer ? [] : pages();
    if(display>=screens.length) display = 0;
    const check = needsCheck(), waiting = pendingSince!==null && !check;
    const important = check || hint || state?.message || waiting;
    const face = (!important && screens[display]) || {face:'status', text:status()};
    card.setAttribute('data-face', face.face);
    setText(text, face.text);
    setText(phonetic, face.phonetic || '');
    phonetic.hidden = !face.phonetic;
    card.disabled = !!important || screens.length<2;
    let detail = '';
    if(sending) detail = '处理中…';
    else if(state?.phase!=='settings'){
      if(state?.sessionOnly) detail = '仅本次登录有效';
      else if(state?.phase==='review') detail = '待继续确认';
      else if(state?.record==='saved' && !['loading','error','attention'].includes(state.phase)) detail = ['已同步',line(state.progress)].filter(Boolean).join(' · ');
      else if(state?.progress) detail = line(state.progress);
    }
    setText(meta, detail);
    const phase = check ? 'error' : state?.phase;
    for(const button of buttons){
      const action = button.dataset.eudic;
      const available = action==='studySettings' ? true
        : action==='connect' ? phase==='idle'
        : action==='reconnect' ? !waiting && ['error','attention','done'].includes(phase)
        : action==='configure' ? !check && !waiting && ['configuring','error','attention'].includes(phase)
        : phase!=='settings' && !check && !waiting && (state?.actions || []).includes(action);
      button.hidden = !available;
      button.disabled = sending || (action==='studySettings' && (check || waiting));
      if(action==='studySettings'){
        const popup = state?.phase==='settings';
        button.setAttribute('aria-expanded', String(popup));
        button.setAttribute('title', popup ? '将已打开的欧路浮窗带到前面'
          : phase==='idle' ? '请先点「连接欧路」' : '在浮窗中打开欧路原网页，可改每日词量、查看学习记录');
      }
      if(action==='reconnect') setText(button, check ? '核对进度' : '重连');
      if(action==='next'){
        setText(button, phase==='home' ? '开始' : '继续');
        button.setAttribute('aria-keyshortcuts', phase==='home' ? 'Enter' : 'Enter ArrowRight');
      }
      if(action.startsWith('choice')){
        const i = Number(action.slice(-1));
        button.setAttribute('aria-label', `选项 ${'ABCD'[i-1]}${state?.choices?.[i-1] ? `：${line(state.choices[i-1])}` : ''}`);
      }
    }
  }
  function watchConfirmation(){
    clearTimeout(confirmationTimer);
    confirmationTimer = null;
    if(!open || document.hidden || pendingSince===null) return;
    const remaining = confirmationTimeout - (Date.now()-pendingSince);
    if(remaining>0) confirmationTimer = setTimeout(()=>{
      watchConfirmation();
      render();
    }, remaining);
  }
  function apply(next, {manualCheck=false}={}){
    if(next.record==='pending') pendingSince ??= Date.now();
    else {
      if(!manualCheck && (pendingSince!==null || state?.record==='unknown') &&
          (next.phase==='idle' || (next.phase==='error' && !next.record))){
        // A restarted helper cannot tell us the result of its last write.
        lostAnswer = true;
      }
      pendingSince = null;
    }
    if(state?.word!==next.word || (next.phase==='question' && state?.phase!=='question')) display = 0;
    state = next;
    hint = '';
    watchConfirmation();
    render();
  }
  function stopRead(){
    clearTimeout(timer);
    timer = null;
    loading?.abort();
    loading = null;
  }
  function schedule(delay){
    clearTimeout(timer);
    if(open && !document.hidden && !lostAnswer) timer = setTimeout(read, delay);
  }
  async function exchange({signal, ...options}={}){
    const request = new AbortController();
    const abort = ()=>request.abort();
    if(signal?.aborted) abort();
    else signal?.addEventListener('abort', abort, {once:true});
    const deadline = setTimeout(abort, options.method==='POST' ? actionTimeout : statusTimeout);
    try{
      const response = await fetch('/api/eudic', {cache:'no-store', ...options, signal:request.signal});
      if(response.status===409) return null;
      const data = await response.json();
      if(!response.ok || data?.ok!==true || typeof data.phase!=='string') throw new Error('invalid response');
      return data;
    }finally{
      clearTimeout(deadline);
      signal?.removeEventListener('abort', abort);
    }
  }
  async function read(){
    if(!open || document.hidden || sending || loading || lostAnswer) return;
    const request = loading = new AbortController(), current = generation;
    const active = ()=>open && current===generation && !request.signal.aborted;
    try{
      // Showing or refreshing the strip only observes the existing session.
      const result = await exchange({signal:request.signal});
      if(result && active()) apply(result);
    }catch{
      if(active() && pendingSince===null && !needsCheck()){
        apply({phase:'error',message:'欧路连接助手暂不可用'});
      }
    }finally{
      if(loading===request){
        loading = null;
        schedule(['loading','configuring'].includes(state?.phase) ? 550 : 2300);
      }
    }
  }
  function canSend(action){
    if(!action || !open || sending) return false;
    const button = buttonsByAction.get(action);
    if(button && (button.hidden || button.disabled)) return false;
    if(control.has(action)) return !!button;
    return !needsCheck() && pendingSince===null && state?.phase!=='settings' && !!state?.revision && state.actions?.includes(action);
  }
  async function send(action, {focus=true}={}){
    if(!canSend(action)) return;
    const study = !control.has(action);
    const checkFirst = action==='reconnect' && needsCheck() && !lostAnswer;
    const command = study ? {action,revision:state.revision} : {action};
    const current = generation;
    // Clicking a temporary button keeps focus in the strip; page shortcuts don't move it.
    if(focus) root.focus({preventScroll:true});
    stopRead();
    sending = true;
    hint = '';
    render();
    try{
      let result;
      if(checkFirst){
        // A late confirmation may already be available. Don't interrupt a
        // pending write or reopen a session with a newly confirmed result.
        try{
          const latest = await exchange();
          if(latest?.record==='saved' || latest?.record==='pending') result = latest;
        }catch{}
        if(current!==generation || !open) return;
      }
      result ??= await exchange({method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(command)});
      if(result && action!=='studySettings') lostAnswer = false;
      if(current===generation && open){
        if(result){
          apply(result, {manualCheck:action==='reconnect'});
          if(checkFirst && result.record==='pending'){
            hint = '欧路还没确认 · 可稍后再核对';
          }
        }
        else hint = '欧路正在处理，请稍候';
      }
    }catch{
      if(study && action!=='pronounce') lostAnswer = true; // 此时可能已写到欧路，不能再提交一次。
      if(current===generation && open){
        if(action==='pronounce') hint = '本词未能发音';
        else if(action==='studySettings') hint = '无法打开欧路浮窗 · 请稍后重试';
        else if(!study){
          if(needsCheck()) hint = '暂时无法核对 · 请稍后重试';
          else apply({phase:'error',message:'无法连接欧路助手'});
        }
      }
    }finally{
      sending = false;
      if(open){ render(); schedule(260); }
    }
  }
  function setOpen(value, {remember=false}={}){
    if(open===value) return;
    if(remember){
      wantsOpen = value;
      try{ window.sessionStorage.setItem(preferenceKey,value ? '1' : '0'); }catch{}
    }
    open = value;
    generation++;
    stopRead();
    root.hidden = !open;
    display = 0; state = null; hint = '';
    if(open) readWhenVisible();
    else { watchConfirmation(); setText(text,''); setText(phonetic,''); phonetic.hidden = true; setText(meta,''); }
  }
  card.onclick = ()=>{
    if(card.disabled || !open) return;
    display = (display+1)%pages().length;
    render();
  };
  buttons.forEach(button=>{
    button.onclick = event=>{
      const action = button.dataset.eudic;
      // Only a real button activation (including by keyboard) can request Keychain access.
      if(action==='connect' && event?.isTrusted!==true) return;
      return send(action);
    };
  });
  function keyboardAction(key){
    const phase = state?.phase;
    switch(key){
      case 'ArrowRight': return phase==='review' ? 'next' : phase==='question' && !state.choices?.length ? 'known' : '';
      case 'ArrowLeft': return 'unknown';
      case 'ArrowDown': return phase==='question' && !state.choices?.length ? 'fuzzy' : '';
      case 'ArrowUp': return 'mastered';
      case 'Enter': return ['review','home'].includes(phase) ? 'next' : '';
      default: {
        const i = /^[a-d]$/.test(key) ? 'abcd'.indexOf(key) : /^[1-4]$/.test(key) ? Number(key)-1 : -1;
        if(i<0 || phase!=='question') return '';
        return state.choices?.length ? `choice${i+1}` : ['known','unknown','fuzzy'][i];
      }
    }
  }
  function handleKey(e){
    const target = e.target;
    if(!pageAvailable || document.hidden || e.defaultPrevented || e.isComposing || e.keyCode===229 ||
       e.ctrlKey || e.metaKey || e.shiftKey || target?.isContentEditable ||
       target?.closest?.('input,textarea,select,.toolbar,[role="textbox"],[role="searchbox"],[role="combobox"],[role="listbox"],[role="menu"],[role="tablist"]')) return;
    const key = e.key.length===1 ? e.key.toLowerCase() : e.key;
    const inside = !!target && root.contains(target);
    const activator = target?.closest?.('button,a[href],summary,[role="button"],[role="tab"],[role="switch"]');
    if(!e.altKey && open && key==='Escape'){
      e.preventDefault();
      if(!e.repeat){ setOpen(false,{remember:true}); if(inside) view.focus({preventScroll:true}); }
      return;
    }
    if(!e.altKey && (key===' ' || key==='Spacebar')){
      if(activator && activator!==card) return;
      e.preventDefault();
      if(e.repeat) return;
      if(!open) setOpen(true,{remember:true});
      else if(['question','review'].includes(state?.phase) && line(state.meaning) && !card.disabled){
        display = display===1 ? 0 : 1;
        render();
      }
      return;
    }
    // Do not rate an unseen card or take Enter away from a focused control.
    if(!open || (!e.altKey && key==='Enter' && activator)) return;
    // macOS Option changes the typed character; match the physical key instead.
    const option = /^Key[A-Z]$/.test(e.code) ? e.code.slice(-1).toLowerCase() : key;
    const action = e.altKey ? ({z:'undo',r:'pronounce'}[option]) : keyboardAction(key);
    if(canSend(action)){
      e.preventDefault();
      if(!e.repeat) send(action,{focus:inside});
    }
  }
  function readWhenVisible(){
    if(!open || document.hidden) return;
    watchConfirmation();
    render();
    read();
  }
  document.addEventListener('visibilitychange', ()=>{
    if(document.hidden){ stopRead(); watchConfirmation(); }
    else readWhenVisible();
  });
  for(const event of ['focus','pageshow','online']) window.addEventListener(event, readWhenVisible);
  window.WorkdeskEudic = {handleKey,setAvailable(available){
    pageAvailable = available;
    setOpen(available && wantsOpen);
  }};
})();
