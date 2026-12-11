const { invoke, convertFileSrc } = window.__TAURI__.core;
const { listen } = window.__TAURI__.event;
let appStatus = null, selectedIds = new Set(), offlinePosts = [];
const esc = s => String(s || '').replace(/[&<>"']/g, c => ({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;' }[c]));
function appendLog(l){const b=document.getElementById('logBox');b.textContent=(b.textContent==='Ready.'?'':b.textContent+'\n')+l;b.scrollTop=b.scrollHeight;}
function clearLog(){document.getElementById('logBox').textContent='Ready.';}
function showErr(e){const msg='Error: '+e;appendLog(msg);const el=document.getElementById('igLoginStatus');if(el){el.textContent=msg;el.style.color='#fca5a5';}}
function showView(n){['connect','download','library','telegram'].forEach(v=>document.getElementById('view-'+v).classList.toggle('hidden',v!==n));document.querySelectorAll('.nav-item').forEach(b=>b.classList.toggle('active',b.dataset.view===n));if(n==='library')loadLibrary();}
function setPreset(k){['safe','balanced','continuous'].forEach(p=>document.getElementById('preset-'+p).classList.toggle('active',p===k));const m={safe:[150,0,3.5],balanced:[300,15,2.0],continuous:[0,0,1.5]}[k];['optBatchLimit','optCooldown','optDelay'].forEach((id,i)=>document.getElementById(id).value=m[i]);}
async function refreshStatus(){
  appStatus = await invoke('get_status');
  document.getElementById('sidebarArchivePath').textContent = appStatus.archive_dir;
  document.getElementById('archiveDirInput').value = appStatus.archive_dir;
  document.getElementById('navBadgeIg').className = 'dot ' + (appStatus.instagram_connected ? 'ok' : 'warn');
  document.getElementById('igLoginStatus').textContent = appStatus.instagram_connected ? `Connected (user ID: ${appStatus.instagram_user_id || 'saved'}).` : 'Not connected yet — click "Log in with Instagram".';
  document.getElementById('navBadgeTg').className = 'dot ' + (appStatus.telegram_connected ? 'ok' : '');
  document.getElementById('tgConnectedBanner').textContent = appStatus.telegram_connected ? `Connected to "${appStatus.telegram_chat_title}" via @${appStatus.telegram_bot_username} (${appStatus.telegram_uploaded_count} uploaded).` : 'Optional: connect your Telegram bot & private Forum group below.';
  document.getElementById('navBadgeCols').textContent = String((appStatus.collections || []).length);
  const rb = document.getElementById('runStateBadge'); rb.textContent = appStatus.running ? 'Running...' : 'Idle'; rb.className = 'pill-badge ' + (appStatus.running ? 'prog' : '');
  if (!selectedIds.size && (appStatus.collections || []).length) { const hasNew = (appStatus.collections || []).some(c => c.id !== 'ALL_MEDIA_AUTO_COLLECTION' && (c.synced_media_count || 0) > 0 && (c.media_count || 0) > (c.synced_media_count || 0)); selectCollections(hasNew ? 'new' : 'incomplete'); } else renderCollections();
}
async function openIgLogin(){try{await invoke('open_ig_login_window');document.getElementById('igLoginStatus').textContent='Login window opened — sign in there, then click Finish Login.';}catch(e){showErr(e);}}
async function finishIgLogin(){try{await invoke('capture_ig_login_cookies');appendLog('Instagram login captured!');await refreshCollections();showView('download');}catch(e){showErr(e);}}
async function savePastedCookies(){const raw=document.getElementById('pasteCookiesInput').value.trim();if(!raw)return alert('Paste cookies first.');try{await invoke('save_pasted_cookies',{rawCookies:raw});document.getElementById('pasteCookiesInput').value='';appendLog('Cookies saved.');await refreshCollections();showView('download');}catch(e){showErr(e);}}
async function saveArchiveDir(){try{await invoke('set_archive_dir',{dir:document.getElementById('archiveDirInput').value.trim()});await refreshStatus();}catch(e){showErr(e);}}
async function refreshCollections(){try{await invoke('refresh_collections');selectedIds.clear();await refreshStatus();}catch(e){appendLog('Error: '+e);showErr(e);}}
function newCount(c){if(c.id==='ALL_MEDIA_AUTO_COLLECTION')return 0;const s=c.synced_media_count||0,t=c.media_count||0;return s>0&&t>s?t-s:0;}
function selectCollections(m){selectedIds.clear();(appStatus?.collections||[]).forEach(c=>{const n=c.id!=='ALL_MEDIA_AUTO_COLLECTION'&&(c.media_count||0)>0,nc=newCount(c);if(m==='new'&&nc>0)selectedIds.add(c.id);if(m==='named'&&n)selectedIds.add(c.id);if(m==='incomplete'&&n&&(!c.done||nc>0))selectedIds.add(c.id);});renderCollections();}
function toggleCol(id){selectedIds.has(id)?selectedIds.delete(id):selectedIds.add(id);updateBadge();}
function updateBadge(){let l=0,nw=0;(appStatus?.collections||[]).forEach(c=>{if(selectedIds.has(c.id)){const nc=newCount(c);nw+=nc;l+=nc>0?nc:Math.max(0,(c.media_count||0)-(c.downloaded_ids||[]).length);}});document.getElementById('colSelectionBadge').textContent=nw>0?`${selectedIds.size} selected (+${nw.toLocaleString()} new)`:`${selectedIds.size} selected (~${l.toLocaleString()} left)`;} 
function renderCollections(){
  const tb=document.getElementById('collectionsTbody'),q=(document.getElementById('colSearch').value||'').toLowerCase(),cols=(appStatus?.collections||[]).filter(c=>(c.name||'').toLowerCase().includes(q));
  if(!cols.length){tb.innerHTML='<tr><td colspan="4" class="muted">No collections loaded yet.</td></tr>';updateBadge();return;}
  tb.innerHTML=cols.map(c=>{const s=(c.downloaded_ids||[]).length,t=c.media_count||0,nc=newCount(c),p=t>0?Math.min(100,Math.round(s/t*100)):(c.done?100:0),st=nc>0?`<span class="pill-badge ok">+${nc} new</span>`:(c.done?'<span class="pill-badge ok">Up to date ✓</span>':(s>0||c.cursor?'<span class="pill-badge prog">Resumable</span>':(t===0?'<span class="pill-badge">Empty</span>':'<span class="pill-badge">Pending</span>')));return `<tr><td><input type="checkbox" ${selectedIds.has(c.id)?'checked':''} onchange="toggleCol('${esc(c.id)}')" /></td><td>${esc(c.name)}${nc>0?` <span class="pill-badge ok">+${nc} new</span>`:''}${c.id==='ALL_MEDIA_AUTO_COLLECTION'?' <span class="pill-badge warn">All posts (skip)</span>':''}</td><td><span class="pbar ${c.done&&nc===0?'done':''}"><span style="width:${p}%"></span></span><span class="muted" style="font-size:12px;">${s.toLocaleString()} / ${t.toLocaleString()}</span></td><td>${st}</td></tr>`;}).join('');
  updateBadge();
}
async function startBatchDownload(){if(!selectedIds.size)return alert('Select at least one collection.');const opts={collection_ids:Array.from(selectedIds),batch_limit:parseInt(document.getElementById('optBatchLimit').value||'0',10),cooldown_minutes:parseInt(document.getElementById('optCooldown').value||'0',10),base_delay_secs:parseFloat(document.getElementById('optDelay').value||'3.5'),skip_done:document.getElementById('optSkipDone').checked,new_only:document.getElementById('optNewOnly').checked};try{const s=await invoke('start_batch_download',{opts});appendLog(`Done: downloaded=${s.downloaded_new}, skipped=${s.skipped_existing}, broken=${s.skipped_broken} (${s.stopped_reason})`);}catch(e){appendLog('Error: '+e);showErr(e);}finally{await refreshStatus();}}
async function stopRunningTask(){await invoke('stop_task');appendLog('Stopping safely...');}
async function openFolder(){try{await invoke('open_archive_folder');}catch(e){showErr(e);}}
async function loadLibrary(){offlinePosts=await invoke('list_offline_posts');const s=document.getElementById('libCollectionFilter'),names=Array.from(new Set(offlinePosts.map(p=>p.collection_name))).sort();s.innerHTML=`<option value="">All Collections (${offlinePosts.length})</option>`+names.map(n=>`<option value="${esc(n)}">${esc(n)}</option>`).join('');renderLibrary();}
function renderLibrary(){
  const g=document.getElementById('libraryGrid'),col=document.getElementById('libCollectionFilter').value,q=(document.getElementById('libSearch').value||'').toLowerCase(),list=offlinePosts.filter(p=>(!col||p.collection_name===col)&&(!q||(p.caption||'').toLowerCase().includes(q)||(p.username||'').toLowerCase().includes(q))).slice(0,120);
  if(!list.length){g.innerHTML='<div class="muted">No offline posts yet. Download a batch in Step 2!</div>';return;}
  g.innerHTML=list.map(p=>{const f=p.media[0],src=convertFileSrc(f.path),tag=f.media_type==='video'?`<video src="${src}" controls preload="metadata"></video>`:`<img src="${src}" loading="lazy" alt="" />`;return `<div class="media-card">${tag}<div class="media-body"><div class="media-meta"><span>@${esc(p.username||'instagram')}${p.media.length>1?' · '+p.media.length+' slides':''}</span><span>${esc(p.collection_name)}</span></div><div class="media-caption">${esc(p.caption||'(No caption)')}</div></div></div>`;}).join('');
}
async function verifyTelegramBot(){const t=document.getElementById('tgBotToken').value.trim();if(!t)return alert('Paste token first.');try{const i=await invoke('verify_telegram_bot',{botToken:t});appendLog('Verified @'+i.username);await refreshStatus();}catch(e){showErr(e);}}
async function discoverTelegramGroup(){try{const g=await invoke('discover_telegram_group',{setupCode:document.getElementById('tgSetupCode').value.trim()});appendLog(`Linked "${g.chat_title}"`);await refreshStatus();}catch(e){showErr(e);}}
async function startTelegramUpload(){try{await invoke('start_telegram_upload',{opts:{collection_ids:Array.from(selectedIds),delay_secs:1.5}});}catch(e){appendLog('Telegram error: '+e);showErr(e);}finally{await refreshStatus();}}
(async()=>{document.getElementById('tgSetupCode').value='/igarchive_setup_'+Math.random().toString(16).slice(2,10);await listen('app-log',e=>appendLog(e.payload));await listen('state-updated',()=>refreshStatus());await refreshStatus();})();
