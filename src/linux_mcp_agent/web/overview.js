import { McpClient } from './mcp-client.mjs';
import { beginLogin, clearAuthSession, completeLoginRedirect, getAccessToken } from './keycloak-auth.mjs';
const REFRESH_INTERVAL_MS=5000;
const HISTORY_LIMIT=60;
const $=id=>document.getElementById(id);
const requiredTools=['get_system_metrics','get_disk_usage','list_processes','read_allowed_log','get_network_stats','get_service_status','check_port','get_system_alerts','get_active_incidents'];
const state={connected:false,connecting:false,busy:false,tools:[],history:[],networkSamples:new Map(),incidentDetailsOpen:new Map(),incidentRenderSignature:null,incidentActionState:new Map(),serviceDeniedUnit:null,timer:null};
const client=new McpClient('/mcp',event=>{if(event.ok)$('last-updated').textContent='MCP phản hồi gần nhất: '+new Date().toLocaleTimeString('vi-VN');},getAccessToken);
function setConnection(value,label){$('connection-state').dataset.state=value;$('connection-state').lastElementChild.textContent=label;$('side-status').textContent=label;$('side-host').textContent=location.host||'/mcp';$('tool-count').textContent=state.connected?state.tools.length+' tools':'Chưa kết nối';$('refresh-button').disabled=!state.connected||state.busy;}
function banner(message){$('banner').textContent=message||'';$('banner').hidden=!message;}
function errorText(error){return error&&error.message?error.message:'Yêu cầu MCP thất bại.';}
function clampPercent(value){const n=Number(value);return Number.isFinite(n)?Math.max(0,Math.min(100,n)):0;}
function formatBytes(value){const bytes=Number(value);if(!Number.isFinite(bytes)||bytes<0)return '—';if(bytes<1024)return bytes+' B';const units=['KB','MB','GB','TB','PB'];let amount=bytes,index=-1;do{amount/=1024;index+=1;}while(amount>=1024&&index<units.length-1);return amount.toFixed(amount>=100?0:amount>=10?1:2)+' '+units[index];}
function formatRate(value){if(value===null||!Number.isFinite(value)||value<0)return 'Đang đo…';if(value<1024)return value.toFixed(0)+' B/s';const units=['KB/s','MB/s','GB/s'];let amount=value/1024,index=0;while(amount>=1024&&index<units.length-1){amount/=1024;index+=1;}return amount.toFixed(amount>=100?0:amount>=10?1:2)+' '+units[index];}
function duration(seconds){let n=Math.max(0,Math.floor(Number(seconds)||0));const days=Math.floor(n/86400);n%=86400;const hours=Math.floor(n/3600);n%=3600;return(days?days+'d ':'')+(hours?hours+'h ':'')+Math.floor(n/60)+'m';}
function addCell(row,value){const cell=document.createElement('td');cell.textContent=String(value??'—');row.append(cell);}
function meterClass(value){return value>=95?'danger':value>=80?'warn':'';}
function setMeter(valueId,meterId,value){const p=clampPercent(value);$(valueId).textContent=p.toFixed(1);const meter=$(meterId);meter.style.width=p+'%';meter.className=meterClass(p);}
function renderChart(){const cpu=state.history.map(x=>x.cpu),memory=state.history.map(x=>x.memory);const path=values=>values.length?'M'+values.map((v,i)=>(42+(values.length===1?0:i*662/(values.length-1))).toFixed(1)+','+(172-clampPercent(v)*1.52).toFixed(1)).join(' L'):'';$('cpu-line').setAttribute('d',path(cpu));$('ram-line').setAttribute('d',path(memory));}
function renderMetrics(data){setMeter('cpu-value','cpu-meter',data.cpuUsagePercent);$('cpu-meta').textContent=(data.cpuLogicalCores||'—')+' logical cores · load '+(Array.isArray(data.loadAverage1m5m15m)?data.loadAverage1m5m15m.map(v=>Number(v).toFixed(2)).join(' / '):'n/a');setMeter('memory-value','memory-meter',data.memoryUsagePercent);$('memory-meta').textContent=formatBytes(data.memoryUsedBytes)+' used / '+formatBytes(data.memoryTotalBytes);$('uptime-value').textContent=duration(data.uptimeSeconds);$('cores-value').textContent=String(data.cpuLogicalCores??'—');state.history.push({cpu:Number(data.cpuUsagePercent)||0,memory:Number(data.memoryUsagePercent)||0});if(state.history.length>HISTORY_LIMIT)state.history.shift();renderChart();}
function renderDisk(data){const list=$('disk-list');list.replaceChildren();for(const disk of data.filesystems||[]){const value=clampPercent(disk.usagePercent),item=document.createElement('div');item.className='disk-item';const head=document.createElement('div');head.className='disk-head';const path=document.createElement('strong');path.textContent=disk.mountPoint;const percent=document.createElement('span');percent.textContent=value.toFixed(1)+'%';head.append(path,percent);const meter=document.createElement('div');meter.className='disk-meter';const fill=document.createElement('i');fill.style.width=value+'%';fill.className=meterClass(value);meter.append(fill);const sub=document.createElement('div');sub.className='disk-sub';const used=document.createElement('span');used.textContent=formatBytes(disk.usedBytes)+' used';const free=document.createElement('span');free.textContent=formatBytes(disk.availableBytes)+' available';sub.append(used,free);item.append(head,meter,sub);list.append(item);}if(!list.children.length)list.textContent='Server không trả về filesystem nào.';}
function renderAlerts(data){const summary=$('alert-summary'),list=$('alert-list');list.replaceChildren();const alerts=data.alerts||[];summary.textContent=alerts.length?alerts.length+' cảnh báo · cần xem xét':'Không có cảnh báo theo ngưỡng hiện tại';summary.className=alerts.length?'alert-summary warning':'alert-summary';for(const alert of alerts){const row=document.createElement('div');row.className='alert-row';const dot=document.createElement('i'),content=document.createElement('span'),mount=alert.mountPoint?' ('+alert.mountPoint+')':'';content.textContent=(alert.metric||'system')+mount+': '+Number(alert.currentPercent).toFixed(1)+'% / ngưỡng '+Number(alert.thresholdPercent).toFixed(1)+'%. '+(alert.message||'');row.append(dot,content);list.append(row);}if(!alerts.length){const note=document.createElement('p');note.className='empty';note.textContent='Ngưỡng CPU '+data.thresholds.cpuUsagePercent+'%, RAM '+data.thresholds.memoryUsagePercent+'%, disk '+data.thresholds.diskUsagePercent+'%.';list.append(note);}}
function renderNetwork(data){const list=$('network-list');list.replaceChildren();const sampledAt=performance.now();for(const item of data.interfaces||[]){const rxBytes=Number(item.bytesReceived),txBytes=Number(item.bytesSent),previous=state.networkSamples.get(item.name);let rxRate=null,txRate=null;if(previous){const elapsed=(sampledAt-previous.sampledAt)/1000;if(elapsed>0&&rxBytes>=previous.rxBytes&&txBytes>=previous.txBytes){rxRate=(rxBytes-previous.rxBytes)/elapsed;txRate=(txBytes-previous.txBytes)/elapsed;}}state.networkSamples.set(item.name,{rxBytes,txBytes,sampledAt});const card=document.createElement('article');card.className='network-item';const top=document.createElement('div');top.className='network-top';const name=document.createElement('span');name.textContent=item.name;const link=document.createElement('span');link.textContent=item.isUp?'● UP':'● DOWN';if(!item.isUp)link.className='down';top.append(name,link);const counters=document.createElement('div');counters.className='network-counters';const rx=document.createElement('div'),rxLabel=document.createElement('small'),rxValue=document.createElement('strong'),rxTotal=document.createElement('small');rxLabel.textContent='RX rate';rxValue.textContent=formatRate(rxRate);rxTotal.textContent='Tổng: '+formatBytes(rxBytes);rx.append(rxLabel,rxValue,rxTotal);const tx=document.createElement('div'),txLabel=document.createElement('small'),txValue=document.createElement('strong'),txTotal=document.createElement('small');txLabel.textContent='TX rate';txValue.textContent=formatRate(txRate);txTotal.textContent='Tổng: '+formatBytes(txBytes);tx.append(txLabel,txValue,txTotal);counters.append(rx,tx);card.append(top,counters);list.append(card);}for(const name of state.networkSamples.keys()){if(!(data.interfaces||[]).some(item=>item.name===name))state.networkSamples.delete(name);}if(!list.children.length)list.textContent='Không có network interface khả dụng.';}
function renderProcesses(data){const body=$('process-rows');body.replaceChildren();$('process-description').textContent='Top '+(data.processes||[]).length+' process · sắp xếp theo '+($('process-sort').value==='memory'?'RAM':'CPU')+' · mẫu '+(data.sampleWindowMs??'—')+' ms';for(const process of data.processes||[]){const row=document.createElement('tr');addCell(row,process.name);addCell(row,process.pid);addCell(row,Number(process.cpuPercent).toFixed(1)+'%');addCell(row,Number(process.memoryPercent).toFixed(2)+'%');addCell(row,formatBytes(process.rssBytes));body.append(row);}if(!body.children.length){const row=document.createElement('tr'),cell=document.createElement('td');cell.colSpan=5;cell.className='empty';cell.textContent='Không có process hoặc dữ liệu không khả dụng.';row.append(cell);body.append(row);}}
function restoreIncidentDetails(details,incidentId,kind){
const key=String(incidentId||'unknown')+':'+kind;
details.dataset.incidentKey=key;
details.open=state.incidentDetailsOpen.get(key)??false;
details.addEventListener('toggle',()=>state.incidentDetailsOpen.set(key,details.open));
}
function renderIncidents(data){
const summary=$('incident-summary'),list=$('incident-list');
const incidents=Array.isArray(data.incidents)?data.incidents:[];
const signature=JSON.stringify(incidents);
if(signature===state.incidentRenderSignature)return;
for(const details of list.querySelectorAll('details[data-incident-key]')){
state.incidentDetailsOpen.set(details.dataset.incidentKey,details.open);
}
state.incidentRenderSignature=signature;
list.replaceChildren();
summary.textContent=incidents.length?incidents.length+' sự cố đang active':'Không có sự cố active theo các nguồn monitor hiện tại';
summary.className=incidents.length?'alert-summary warning':'alert-summary';
for(const incident of incidents){
const row=document.createElement('article');row.className='incident-row';
const head=document.createElement('div');head.className='incident-head';
const title=document.createElement('strong');title.textContent=incident.title||incident.category||'System incident';
const severity=document.createElement('span');severity.className='incident-severity '+(incident.severity==='critical'?'critical':'warning');severity.textContent=incident.severity==='critical'?'CRITICAL':'WARNING';
head.append(title,severity);
const message=document.createElement('p');message.textContent=incident.summary||'Monitor ghi nhận trạng thái cần kiểm tra.';
const meta=document.createElement('small');
const first=incident.firstSeenAt?new Date(incident.firstSeenAt).toLocaleString('vi-VN'):'không rõ';
meta.textContent='Phát hiện: '+first+' · Lặp lại: '+Number(incident.occurrences||1)+' lần';
row.append(head,message,meta);
const ai=incident.autoAnalysis;
if(ai&&ai.status==='complete'&&typeof ai.analysis==='string'){
const details=document.createElement('details');details.className='incident-ai';restoreIncidentDetails(details,incident.incidentId,'analysis');
const summary=document.createElement('summary');summary.textContent='AI tự động phân tích · '+String(ai.provider||'AI')+' / '+String(ai.model||'');
const analysis=document.createElement('p');analysis.textContent=ai.analysis;
details.append(summary,analysis);row.append(details);
if(typeof ai.proposedScript==='string'&&ai.proposedScript.trim()){
const proposal=document.createElement('details');proposal.className='incident-ai';restoreIncidentDetails(proposal,incident.incidentId,'proposal');
const proposalTitle=document.createElement('summary');proposalTitle.textContent=ai.proposalKind==='diagnostic'?'Command chẩn đoán chỉ đọc · chưa thực thi':'AI đề xuất command/script · chưa thực thi';
const code=document.createElement('pre');code.textContent=ai.proposedScript;code.style.whiteSpace='pre-wrap';code.style.overflowX='auto';
const requestButton=document.createElement('button');requestButton.type='button';requestButton.className='button primary incident-execute-button';requestButton.textContent=ai.proposalKind==='diagnostic'?'Duyệt và chạy command chẩn đoán':'Duyệt và thực thi bằng quyền root';
const requestStatus=document.createElement('small');requestStatus.className='incident-execution-status';
const actionKey=String(incident.incidentId||'unknown')+':'+ai.proposedScript;
const rememberedAction=state.incidentActionState.get(actionKey);
const proposalAlreadyExecuted=typeof ai.lastExecutedScript==='string'&&ai.lastExecutedScript===ai.proposedScript;
if(proposalAlreadyExecuted){requestButton.disabled=true;requestButton.textContent='Command đã chạy · không chạy lại';requestStatus.textContent=ai.followupStatus==='failed'?'AI chưa tạo được phương án tiếp theo: '+String(ai.followupError||'Lỗi không xác định')+'. Command cũ đã bị khóa để tránh chạy lại.':ai.followupStatus==='running'?'AI đang phân tích kết quả thực thi.':'Command này đã được thực thi.';}
const executionOutput=document.createElement('pre');executionOutput.className='incident-execution-output';executionOutput.hidden=true;
const retryButton=document.createElement('button');retryButton.type='button';retryButton.className='button secondary incident-retry-button';retryButton.textContent='Yêu cầu AI phân tích lại';const remediationLimitReached=Number(ai.remediationIteration||0)>=6;
const hasSavedExecutionResult=Boolean((ai.lastExecutionResult&&typeof ai.lastExecutionResult==='object'&&typeof ai.lastExecutionResult.status==='string'&&typeof ai.lastExecutionResult.stdout==='string'&&typeof ai.lastExecutionResult.stderr==='string')||(typeof ai.lastExecutionSummary==='string'&&ai.lastExecutionSummary.length>0&&typeof ai.lastExecutionStatus==='string'));
retryButton.hidden=!(proposalAlreadyExecuted&&ai.followupStatus==='failed'&&!remediationLimitReached&&hasSavedExecutionResult);
if(proposalAlreadyExecuted&&ai.followupStatus==='failed'&&remediationLimitReached){requestStatus.textContent='Đã dùng hết 6 vòng xử lý tự động. Cần operator kiểm tra thủ công; command cũ vẫn bị khóa.';}
else if(proposalAlreadyExecuted&&ai.followupStatus==='failed'&&!hasSavedExecutionResult){requestStatus.textContent='Incident này chưa lưu được kết quả thực thi; không thể phân tích lại an toàn. Command cũ vẫn bị khóa.';}else if(proposalAlreadyExecuted&&ai.followupStatus==='failed'&&!ai.lastExecutionResult){requestStatus.textContent='Bản cũ chỉ còn tóm tắt thực thi đã rút gọn; AI sẽ phân tích dựa trên phần dữ liệu còn lại.';}
let retryRequestId=typeof ai.lastExecutionRequestId==='string'?ai.lastExecutionRequestId:'';
retryButton.addEventListener('click',async()=>{
if(retryButton.disabled||!retryRequestId)return;
retryButton.disabled=true;
requestStatus.textContent='AI đang phân tích lại kết quả lệnh đã chạy…';
try{
const token=await getAccessToken();if(!token)throw new Error('Phiên đăng nhập đã hết hạn. Hãy đăng nhập lại.');
const response=await fetch('/agent/remediation/followup/retry',{method:'POST',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},body:JSON.stringify({incident_id:incident.incidentId,request_id:retryRequestId}),cache:'no-store',credentials:'same-origin',redirect:'error'});
const next=await response.json().catch(()=>({}));
if(!response.ok)throw new Error(String(next.error||'AI follow-up retry HTTP '+response.status));
requestStatus.textContent=next.status==='proposal_ready'?'AI đã tạo phương án mới. Đang cập nhật incident…':'Incident đã được giải quyết.';
await refresh();
}catch(error){
retryButton.disabled=false;
requestStatus.textContent='AI chưa tạo được phương án: '+errorText(error);
}
});
const applyRememberedAction=()=>{
const saved=state.incidentActionState.get(actionKey);
if(!saved)return;
requestButton.disabled=Boolean(saved.disabled);
requestButton.classList.toggle('is-running',Boolean(saved.running));
if(typeof saved.buttonText==='string')requestButton.textContent=saved.buttonText;
if(typeof saved.statusText==='string')requestStatus.textContent=saved.statusText;
if(typeof saved.output==='string'&&saved.output){executionOutput.hidden=false;executionOutput.textContent=saved.output;}
};
const saveActionState=(patch)=>{
const saved={...(state.incidentActionState.get(actionKey)||{}),...patch};
state.incidentActionState.set(actionKey,saved);
applyRememberedAction();
return saved;
};
if(!proposalAlreadyExecuted)applyRememberedAction();
requestButton.addEventListener('click',async()=>{
const saved=state.incidentActionState.get(actionKey);
if(proposalAlreadyExecuted||saved?.running||saved?.locked)return;
if(!window.confirm('Xác nhận chạy chính xác nội dung command/script đang hiển thị bằng quyền root? Hãy đọc toàn bộ lệnh trước khi tiếp tục. Lệnh có thể thay đổi hoặc phá hỏng hệ thống.'))return;
let executed=false;
const busy=(label)=>saveActionState({disabled:true,running:true,buttonText:label,statusText:label});
busy('Đang tạo yêu cầu…');
try{
let result=state.incidentActionState.get(actionKey)?.request||null;
if(!result){
result=await client.callTool('request_shell_remediation',{script:ai.proposedScript,reason:'AI đề xuất xử lý sự cố: '+String(incident.title||incident.category||'Linux incident').slice(0,300)});
saveActionState({request:result});
}
const token=await getAccessToken();if(!token)throw new Error('Phiên đăng nhập đã hết hạn. Hãy đăng nhập lại.');
busy('Đang thực thi bằng quyền root…');
const response=await fetch('/dashboard/api/remediation/approve',{method:'POST',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},body:JSON.stringify({request_id:result.requestId,script_sha256:result.scriptSha256}),cache:'no-store',credentials:'same-origin',redirect:'error'});
const execution=await response.json().catch(()=>({}));
if(!response.ok)throw new Error(String(execution.error||'HTTP '+response.status));
executed=true;
retryRequestId=String(execution.requestId||result.requestId||'');
requestButton.classList.remove('is-running');
requestButton.disabled=true;
const executionOk=execution.status==='completed'&&execution.exitCode===0;
requestButton.textContent=executionOk?'Đã thực thi':'Thực thi thất bại';
requestStatus.textContent='Kết quả: '+String(execution.status||'unknown')+' · exit code '+String(execution.exitCode??'n/a')+' · Request '+String(execution.requestId||result.requestId);
const outputParts=[];
if(execution.stdout)outputParts.push('STDOUT\n'+String(execution.stdout).slice(0,5000));
if(execution.stderr)outputParts.push('STDERR\n'+String(execution.stderr).slice(0,5000));
if(outputParts.length){executionOutput.hidden=false;executionOutput.textContent=outputParts.join('\n\n');}
busy('AI đang đánh giá kết quả…');
const followup=await fetch('/agent/remediation/followup',{method:'POST',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},body:JSON.stringify({incident_id:incident.incidentId,request_id:execution.requestId||result.requestId,status:execution.status,exit_code:execution.exitCode??null,stdout:String(execution.stdout||'').slice(0,12000),stderr:String(execution.stderr||'').slice(0,12000)}),cache:'no-store',credentials:'same-origin',redirect:'error'});
const next=await followup.json().catch(()=>({}));
if(!followup.ok)throw new Error(String(next.error||'AI follow-up HTTP '+followup.status));
const successText=next.status==='proposal_ready'?'AI đã tạo phương án tiếp theo':'Incident đã được giải quyết';
const successStatus=next.status==='proposal_ready'?'AI đã phân tích kết quả và tạo command/script tiếp theo. Phương án mới đã tải lên bên dưới; phải duyệt riêng trước khi chạy.':'Monitor xác nhận incident không còn active.';
saveActionState({disabled:true,running:false,locked:true,buttonText:successText,statusText:successStatus});
await refresh();
}catch(error){
const failureText='Không hoàn tất được luồng thực thi: '+errorText(error);
saveActionState({disabled:executed,running:false,locked:executed,buttonText:executed?'Lệnh đã chạy · bước tiếp theo chưa hoàn tất':'Thử lại bước thực thi',statusText:failureText});
if(executed){retryButton.hidden=false;retryButton.disabled=false;}
}
});
proposal.append(proposalTitle,code,requestButton,requestStatus,executionOutput,retryButton);row.append(proposal);
}
}else if(ai&&ai.status==='failed'){
const note=document.createElement('small');note.className='incident-ai-error';
note.textContent='AI chưa phân tích được · '+String(ai.error||'đang chờ lần thử lại');
row.append(note);
}
list.append(row);
}
if(!incidents.length){const note=document.createElement('p');note.className='empty';note.textContent='CPU, RAM, disk đang nằm dưới ngưỡng cảnh báo và không có service được monitor báo lỗi.';list.append(note);}
}
async function refresh({forceService=false}={}){if(!state.connected||state.busy)return;state.busy=true;$('refresh-button').disabled=true;const serviceUnit=$('service-unit').value.trim();const serviceCached=!forceService&&state.serviceDeniedUnit===serviceUnit;const jobs=[['metrics','get_system_metrics',{}],['disk','get_disk_usage',{}],['processes','list_processes',{limit:10,sort_by:$('process-sort').value,...($('process-filter').value.trim()?{name_contains:$('process-filter').value.trim()}:{})}],['network','get_network_stats',{}],['alerts','get_system_alerts',{}],['incidents','get_active_incidents',{status:'active',limit:20}],['port','check_port',{port:Number($('port-number').value)}]];if(!serviceCached&&serviceUnit)jobs.push(['service','get_service_status',{unit:serviceUnit}]);const results={};if(serviceCached)results.service={value:{status:'not_allowlisted',unit:serviceUnit,cached:true}};else if(!serviceUnit)results.service={value:{status:'not_selected',unit:''}};await Promise.all(jobs.map(async job=>{try{results[job[0]]={value:await client.callTool(job[1],job[2])};}catch(error){results[job[0]]={error:errorText(error),status:error?.status??-1};}}));if(state.connected){if(results.metrics.value)renderMetrics(results.metrics.value);else $('cpu-meta').textContent='Lỗi metrics: '+results.metrics.error;if(results.disk.value)renderDisk(results.disk.value);else $('disk-list').textContent='Lỗi disk: '+results.disk.error;if(results.processes.value)renderProcesses(results.processes.value);else $('process-rows').textContent='Lỗi processes: '+results.processes.error;if(results.network.value)renderNetwork(results.network.value);else $('network-list').textContent='Lỗi network: '+results.network.error;if(results.alerts.value)renderAlerts(results.alerts.value);else $('alert-list').textContent='Lỗi alerts: '+results.alerts.error;if(results.incidents.value)renderIncidents(results.incidents.value);else $('incident-list').textContent='Lỗi incident monitor: '+results.incidents.error;const service=results.service.value;if(service?.status==='not_allowlisted')state.serviceDeniedUnit=serviceUnit;else if(service&&service.status!=='not_selected')state.serviceDeniedUnit=null;$('service-result').textContent=service?.status==='not_allowlisted'?'Unit '+serviceUnit+' không nằm trong ALLOWED_SYSTEMD_UNITS. Đã tạm dừng truy vấn định kỳ cho unit này; sửa unit hoặc nhấn Kiểm tra để thử lại.':service?.status==='not_selected'?'Nhập tên systemd unit đã được quản trị viên allowlist.':service?service.unit+' · '+service.activeState+' / '+service.subState+' · load '+service.loadState+' · PID '+service.mainPid:'Không đọc được service: '+results.service.error+' (kiểm tra allowlist ALLOWED_SYSTEMD_UNITS).';$('port-result').textContent=results.port.value?'127.0.0.1:'+results.port.value.port+' / TCP · '+results.port.value.state:'Không kiểm tra được port: '+results.port.error;const errorItems=Object.values(results).filter(item=>item.error),errors=errorItems.length,authError=errorItems.find(item=>item.status===401||item.status===403);banner(errors?errors+' / 8 mục giám sát chưa lấy được dữ liệu. Chi tiết nằm trong từng mục.':'');const stamp=results.metrics.value&&results.metrics.value.timestamp;$('last-updated').textContent='Dữ liệu gần nhất: '+(stamp||new Date().toISOString());if(authError){state.connected=false;state.tools=[];state.networkSamples.clear();if(state.timer)clearInterval(state.timer);state.timer=null;await client.disconnect();setConnection('offline','Phiên xác thực hết hạn');$('connection-error').textContent='Phiên đăng nhập Keycloak hết hạn hoặc thiếu scope. Hãy đăng nhập lại bằng Keycloak.';openDialog();}else if(errors){setConnection('degraded',errors+' mục giám sát lỗi');}else{setConnection('online','Đã kết nối');}}state.busy=false;$('refresh-button').disabled=!state.connected;}
function openDialog(){$('endpoint-display').value=location.origin+'/mcp';if(!$('connection-dialog').open)$('connection-dialog').showModal();}
async function connect(){if(state.connecting)return;state.connecting=true;setConnection('checking','Đang kết nối');banner('');$('connection-error').textContent='';try{const token=await getAccessToken();if(!token)throw Object.assign(new Error('Chưa đăng nhập Keycloak hoặc phiên đã hết hạn. Hãy đăng nhập lại.'),{status:401});await client.connect(token);state.tools=await client.list('tools/list');const names=new Set(state.tools.map(item=>item.name)),missing=requiredTools.filter(name=>!names.has(name));if(missing.length)throw new Error('Server chưa công bố đủ công cụ cần thiết: '+missing.join(', '));state.connected=true;state.networkSamples.clear();$('connection-dialog').close();setConnection('online','Đã kết nối');await refresh();if(state.connected){if(state.timer)clearInterval(state.timer);state.timer=setInterval(()=>{void refresh();},REFRESH_INTERVAL_MS);}}catch(error){state.connected=false;setConnection('offline','Chưa kết nối');$('connection-error').textContent=errorText(error);banner(errorText(error));if(error&&(error.status===401||error.status===403))openDialog();}finally{state.connecting=false;$('refresh-button').disabled=!state.connected;}}
$('connection-open').addEventListener('click',openDialog);$('close-dialog').addEventListener('click',()=>$('connection-dialog').close());
$('login-keycloak').addEventListener('click',async()=>{$('connection-error').textContent='Đang chuyển đến Keycloak…';try{await beginLogin();}catch(error){$('connection-error').textContent=errorText(error);}});
$('disconnect').addEventListener('click',async()=>{if(state.timer)clearInterval(state.timer);state.timer=null;state.connected=false;state.tools=[];state.networkSamples.clear();await client.disconnect();clearAuthSession();setConnection('offline','Đã ngắt kết nối');$('connection-dialog').close();banner('Đã ngắt phiên MCP.');});
$('refresh-button').addEventListener('click',()=>void refresh());$('check-service').addEventListener('click',()=>void refresh({forceService:true}));$('check-port').addEventListener('click',()=>void refresh());$('filter-processes').addEventListener('click',()=>void refresh());$('process-filter').addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();void refresh();}});$('process-sort').addEventListener('change',()=>void refresh());
$('load-logs').addEventListener('click',async()=>{if(!state.connected){$('log-output').textContent='Hãy kết nối MCP trước.';return;}const alias=$('log-alias').value.trim(),lines=Number($('log-lines').value);if(!alias||alias.length>64||!Number.isInteger(lines)||lines<1||lines>200){$('log-output').textContent='Alias hoặc số dòng không hợp lệ.';return;}$('log-output').textContent='Đang đọc log theo yêu cầu của bạn…';try{const result=await client.callTool('read_allowed_log',{alias,lines});$('log-output').textContent=JSON.stringify(result,null,2);}catch(error){$('log-output').textContent='Không đọc được log: '+errorText(error)+'. Cần alias nằm trong cấu hình và scope mcp.logs.read.';}});
$('analyze-logs').addEventListener('click',()=>{if(!state.connected){$('log-output').textContent='Hãy kết nối MCP trước.';return;}const alias=$('log-alias').value.trim(),lines=Number($('log-lines').value);if(!alias||alias.length>64||!Number.isInteger(lines)||lines<1||lines>200){$('log-output').textContent='Alias hoặc số dòng không hợp lệ.';return;}const accepted=window.confirm('Bạn đang yêu cầu AI phân tích alias “'+alias+'” trong '+lines+' dòng gần nhất. Log phù hợp sẽ được gửi tới AI provider đã chọn trong Trợ lý AI. Tiếp tục chỉ khi bạn đồng ý chia sẻ dữ liệu log này. Yêu cầu vẫn cần scope mcp.logs.read.');if(!accepted)return;try{sessionStorage.setItem('linux-observatory.pending-log-analysis',JSON.stringify({alias,lines,createdAt:Date.now()}));window.location.assign('/assistant');}catch(error){$('log-output').textContent='Không thể chuyển yêu cầu sang Trợ lý AI: '+errorText(error);}});
async function initialize(){try{await completeLoginRedirect();if(await getAccessToken())await connect();else{setConnection('offline','Cần đăng nhập Keycloak');openDialog();}}catch(error){const message=errorText(error);banner(message);$('connection-error').textContent=message;setConnection('offline','Cần đăng nhập Keycloak');openDialog();}}
setConnection('checking','Đang kiểm tra phiên đăng nhập');void initialize();
