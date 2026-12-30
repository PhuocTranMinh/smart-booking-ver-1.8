const API='/api', $=s=>document.querySelector(s);const ROOM_PHOTOS={1:'/static/images/campus-center.jpg',2:'/static/images/campus-overview.jpg',3:'/static/images/campus-network-lab.png',4:'/static/images/campus-workshop.jpg'};let token=localStorage.getItem('room-token')||'',identity=null,authMode='login',chatSession='demo-'+Math.random().toString(36).slice(2),adminTimer=null,userTimer=null,adminRooms=[],adminAmenities=[],editorDirty=false,amenityAssignDirty=false,currentAmenityRoom='',availableRooms=[],availableAmenities=[],bookingPolicy={allowed_durations_minutes:[1,2,...Array.from({length:12},(_,i)=>(i+1)*60)]},bookingPolicyDirty=false;const today=new Date(Date.now()+7*3600000).toISOString().slice(0,10);$('#date').value=today;$('#date').min=today;
['edit-name','edit-capacity','edit-rate'].forEach(id=>document.getElementById(id).addEventListener('input',()=>editorDirty=true));
function populateStartTimes() {
  const step = bookingPolicy.start_step_minutes || 30;
  const current = $('#time');
  if (current.dataset.step === String(step)) return;
  const value = current.value || '14:00';
  if (step === 1) {
    const input = document.createElement('input');
    Object.assign(input, { id: 'time', type: 'time', required: true, step: '60', value });
    input.dataset.step = '1';
    current.replaceWith(input);
    return;
  }
  const select = document.createElement('select');
  select.id = 'time';
  select.required = true;
  select.dataset.step = '30';
  current.replaceWith(select);
  for (let hour = 0; hour < 24; hour++) {
    for (const minute of ['00', '30']) {
      const value = String(hour).padStart(2, '0') + ':' + minute;
      const label = (hour % 12 || 12) + ':' + minute + (hour < 12 ? ' AM' : ' PM');
      select.add(new Option(label, value));
    }
  }
  select.value = /:(00|30)$/.test(value) ? value : '';
}
populateStartTimes();
function times(){const s=new Date(`${$('#date').value}T${$('#time').value}:00+07:00`);return {start:s.toISOString(),end:new Date(s.getTime()+Number($('#duration').value)*60000).toISOString()}}
async function req(url,options={}){const headers={'Content-Type':'application/json',...(token?{Authorization:`Bearer ${token}`} :{}),...(options.headers||{})};const r=await fetch(API+url,{...options,headers});const d=r.headers.get('content-type')?.includes('json')?await r.json():null;if(!r.ok)throw Error(d?.detail||'Có lỗi xảy ra');return d}
function toast(s){const t=$('#toast');t.textContent=s;t.classList.add('show');setTimeout(()=>t.classList.remove('show'),2500)}
function toggleChat(force){const panel=$('#chat-panel');const open=typeof force==='boolean'?force:panel.hidden;panel.hidden=!open;$('#chat-toggle').classList.toggle('is-open',open);$('#chat-toggle').setAttribute('aria-label',open?'Đóng trợ lý đặt phòng':'Mở trợ lý đặt phòng');if(open)setTimeout(()=>$('#chat-input').focus(),80)}
function setPasswordVisible(visible) {
  const toggle = $('#password-toggle');
  $('#password').type = visible ? 'text' : 'password';
  toggle.textContent = visible ? 'Ẩn' : 'Hiện';
  toggle.setAttribute('aria-label', visible ? 'Ẩn mật khẩu' : 'Hiện mật khẩu');
}
$('#password-toggle').addEventListener('click', () => setPasswordVisible($('#password').type === 'password'));

function setAuthMode(mode){setPasswordVisible(false);authMode=mode;const registering=mode==='register';$('#auth-title').textContent=registering?'Tạo tài khoản':'Đăng nhập';$('#auth-description').textContent=registering?'Tạo tài khoản người dùng để đặt phòng HCMUTE.':'Đăng nhập để khám phá hệ thống đặt phòng HCMUTE.';$('#auth-name-label').hidden=!registering;$('#auth-submit').textContent=registering?'Tạo tài khoản →':'Đăng nhập →';$('#auth-switch').textContent=registering?'Đã có tài khoản? Đăng nhập':'Chưa có tài khoản? Tạo tài khoản';$('#password').autocomplete=registering?'new-password':'current-password';$('#login-error').textContent=''}
function toggleAuthMode(){const next=authMode==='login'?'register':'login';setAuthMode(next);if(next==='register'){if(['user','admin'].includes($('#username').value.trim().toLowerCase()))$('#username').value='';$('#password').value='';$('#auth-name').focus()}}
async function submitAuth(){const error=$('#login-error');error.textContent='';const username=$('#username').value.trim(),password=$('#password').value;if(authMode==='register'){const name=$('#auth-name').value.trim();if(name.length<2){error.textContent='Nhập họ tên gồm ít nhất 2 ký tự.';return}if(!/^[A-Za-z0-9_.-]{3,24}$/.test(username)){error.textContent='Tên tài khoản cần 3–24 ký tự: chữ, số, dấu chấm, gạch dưới hoặc gạch ngang.';return}if(password.length<8){error.textContent='Mật khẩu cần ít nhất 8 ký tự.';return}try{const result=await req('/auth/register',{method:'POST',body:JSON.stringify({username,name,password})});acceptLogin(result)}catch(e){error.textContent=e.message}return}try{const result=await req('/auth/login',{method:'POST',body:JSON.stringify({username,password})});acceptLogin(result)}catch(e){error.textContent=e.message}}
function login(){setAuthMode('login');submitAuth()}
function acceptLogin(result){token=result.token;identity=result.user;localStorage.setItem('room-token',token);showApp()}
function showApp(){if(!identity)return;$('#login').hidden=true;$('#app').hidden=false;$('#signed-user').textContent=`${identity.name} · ${identity.role==='admin'?'Administrator':'User'}`;$('#role-caption').textContent=identity.role==='admin'?'Bảng điều khiển quản trị':'Đặt phòng học thông minh';$('#user-app').hidden=identity.role==='admin';$('#admin-app').hidden=identity.role!=='admin';if(identity.role==='admin'){if(userTimer)clearInterval(userTimer);if(adminTimer)clearInterval(adminTimer);loadAdmin();loadAdminBookingPolicy();adminTimer=setInterval(()=>{loadAdmin();loadAdminBookingPolicy()},30000)}else{if(adminTimer)clearInterval(adminTimer);if(userTimer)clearInterval(userTimer);loadAmenities();loadBookingPolicy().then(loadRooms).catch(e=>toast(e.message));userTimer=setInterval(()=>{loadBookings().catch(()=>{});loadBookingPolicy().catch(()=>{})},30000)}}
async function restoreSession(){if(!token)return;try{identity=await req('/auth/me');showApp()}catch{localStorage.removeItem('room-token');token=''}}
function logout(){recentBookings=[];renderRecentBookings();setRemoteRooms([]);if(adminTimer)clearInterval(adminTimer);if(userTimer)clearInterval(userTimer);localStorage.removeItem('room-token');token='';identity=null;$('#app').hidden=true;$('#login').hidden=false;setAuthMode('login')}
async function loadRooms(){try{const session=token;const all=await req('/rooms');if(token!==session)return;setRemoteRooms(all);$('#count').textContent=all.length;await loadBookings();if(!$('#duration').value){$('#room-list').innerHTML='<p class="empty">Chọn ngày, giờ và thời lượng rồi bấm “Tìm phòng” để xem phòng còn trống.</p>';return}const t=times();if(new Date(t.start)<=new Date()){toast('Ngày và giờ bắt đầu phải ở trong tương lai.');return}availableRooms=await req(`/availability?start=${encodeURIComponent(t.start)}&end=${encodeURIComponent(t.end)}&people=${$('#people').value}`);renderAvailableRooms()}catch(e){toast(e.message)}}
function durationChoices(){return [1,2,...Array.from({length:12},(_,i)=>(i+1)*60)]}
function durationLabel(minutes){return minutes<60?`${minutes} phút (test)`: `${minutes/60} tiếng`}
function bookingDurationLabel(booking) {
  const start = Date.parse(booking.start);
  const end = Date.parse(booking.end);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return '—';
  const totalMinutes = Math.round((end - start) / 60000);
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  return [hours ? hours + ' giờ' : '', minutes ? minutes + ' phút' : ''].filter(Boolean).join(' ') || 'Dưới 1 phút';
}

function renderDurationOptions(){const select=$('#duration'),old=Number(select.value),values=(bookingPolicy.allowed_durations_minutes||durationChoices()).map(Number);select.innerHTML='<option value="" selected disabled>Chọn thời lượng</option>'+values.map(minutes=>`<option value="${minutes}">${durationLabel(minutes)}</option>`).join('');if(values.includes(old))select.value=String(old)}
async function loadBookingPolicy(){bookingPolicy=await req('/booking-policy');populateStartTimes();renderDurationOptions();return bookingPolicy}
function renderAvailableRooms(){const rooms=availableRooms;$('#room-list').innerHTML=rooms.length?rooms.map(r=>`<article class="room"><div class="room-art"><img src="${ROOM_PHOTOS[r.id]||ROOM_PHOTOS[1]}" alt="Ảnh phòng ${escapeHtml(r.name)}" onerror="this.onerror=null;this.src='/static/images/room-${r.id}.svg'"><span>● CÒN TRỐNG</span></div><h3>${escapeHtml(r.name)}</h3><small>${r.capacity} chỗ ngồi</small><div class="room-bottom"><b>${Number(r.hourly_rate).toLocaleString('vi-VN')}₫<small> / giờ</small></b><button onclick="book(${r.id},'${escapeHtml(r.name)}')">Đặt phòng →</button></div></article>`).join(''):'<p class="empty">Không có phòng phù hợp với sức chứa và thời gian đã chọn.</p>'}
async function loadAmenities(){try{availableAmenities=await req('/amenities')}catch(e){availableAmenities=[];toast(e.message)}}
async function book(id,name){if(!availableAmenities.length)await loadAmenities();const room=availableRooms.find(item=>Number(item.id)===Number(id));const roomAmenityIds=new Set((room?.amenity_ids||[]).map(String));const choices=availableAmenities.filter(item=>roomAmenityIds.has(String(item.id)));const slot=times(),durationHours=(new Date(slot.end)-new Date(slot.start))/3600000,roomCost=Math.round(Number(room?.hourly_rate||0)*durationHours);const m=document.createElement('div');m.className='modal';m.innerHTML=`<section class="modal-card amenity-picker"><button class="close" aria-label="Đóng">×</button><small class="eyebrow">BƯỚC CUỐI</small><h2>Tiện ích cho ${escapeHtml(name)}</h2><p>Phí tiện ích tính theo giờ sử dụng. Có thể bỏ qua.</p><div class="booking-amenity-list">${choices.length?choices.map(item=>`<label class="booking-amenity-option"><input type="checkbox" value="${escapeHtml(item.id)}"><span class="amenity-card-icon">${amenityIcon(item)}</span><span><b>${escapeHtml(item.name)}</b><small>${Number(item.hourly_rate||0).toLocaleString('vi-VN')}₫/giờ · lượt này ${Math.round(Number(item.hourly_rate||0)*durationHours).toLocaleString('vi-VN')}₫</small></span></label>`).join(''):'<p class="empty">Phòng này chưa được gán tiện ích.</p>'}</div><div class="amenity-cost-summary" id="amenity-cost-summary"></div><button class="primary amenity-confirm">Xác nhận đặt phòng</button><button class="amenity-skip">Đặt phòng không dùng tiện ích</button></section>`;const close=()=>m.remove();m.querySelector('.close').addEventListener('click',close);m.addEventListener('click',event=>{if(event.target===m)close()});const updateEstimate=()=>{const utilityCost=[...m.querySelectorAll('input:checked')].reduce((sum,input)=>{const item=choices.find(choice=>String(choice.id)===input.value);return sum+Math.round(Number(item?.hourly_rate||0)*durationHours)},0);m.querySelector('#amenity-cost-summary').textContent=`Tiền phòng ${roomCost.toLocaleString('vi-VN')}₫ + tiện ích ${utilityCost.toLocaleString('vi-VN')}₫ = tổng ${ (roomCost+utilityCost).toLocaleString('vi-VN')}₫`};m.querySelectorAll('input[type=checkbox]').forEach(input=>input.addEventListener('change',updateEstimate));updateEstimate();m.querySelector('.amenity-confirm').addEventListener('click',()=>completeBooking(id,name,[...m.querySelectorAll('input:checked')].map(input=>input.value),m));m.querySelector('.amenity-skip').addEventListener('click',()=>completeBooking(id,name,[],m));document.body.append(m)}
async function completeBooking(id,name,amenity_ids,modal){const confirm=modal.querySelector('.amenity-confirm');confirm.disabled=true;confirm.textContent='Đang đặt…';try{const b=await req('/bookings',{method:'POST',body:JSON.stringify({room_id:id,...times(),people:+$('#people').value,amenity_ids,user_id:'demo-user',idempotency_key:crypto.randomUUID()})});modal.remove();toast(`Đã đặt ${name} · tổng ${Number(b.cost).toLocaleString('vi-VN')}₫`);showQR(b);await loadRooms()}catch(e){confirm.disabled=false;confirm.textContent='Xác nhận đặt phòng';toast(e.message)}}
let qrDialog = null;
let bookingExpiryTimer;
let recentBookings = [];

function canViewQR(b) {
  return Boolean(b.qr_token) && ['CONFIRMED', 'CHECKED_IN'].includes(b.status) && Date.now() < Date.parse(b.end);
}

function showQR(b) {
  if (!canViewQR(b)) {
    renderRecentBookings();
    return;
  }
  qrDialog?.close();
  const dialog = document.createElement('dialog');
  dialog.className = 'qr-viewer';
  dialog.setAttribute('aria-labelledby', 'qr-title');
  dialog.innerHTML = `<div class="qr-content"><h2 id="qr-title">Mã QR phòng đã đặt</h2>
    <button type="button" class="close" aria-label="Đóng">×</button>
    <img class="qr-large" alt="Mã QR của lượt đặt phòng">
    <a class="primary qr-download">Tải mã QR</a></div>`;
  const url = API + '/qr/image?token=' + encodeURIComponent(b.qr_token);
  dialog.querySelector('img').src = url;
  const download = dialog.querySelector('.qr-download');
  download.href = url;
  download.download = 'check-in-' + b.id + '.png';
  dialog.querySelector('.close').onclick = () => dialog.close();
  dialog.onclick = e => { if (e.target === dialog) dialog.close(); };
  let timer;
  function checkExpiry() {
    const remaining = Date.parse(b.end) - Date.now();
    if (remaining <= 0) dialog.close();
    else timer = setTimeout(checkExpiry, Math.min(remaining, 2147483647));
  }
  dialog.addEventListener('close', () => {
    clearTimeout(timer);
    dialog.remove();
    if (qrDialog === dialog) qrDialog = null;
  }, {once:true});
  dialog.dataset.booking = b.id;
  document.body.append(dialog);
  qrDialog = dialog;
  dialog.showModal();
  checkExpiry();
}
async function checkin(token,room,button){try{await req('/qr/validate',{method:'POST',body:JSON.stringify({token,room_id:room})});button.textContent='Đã check-in · Thiết bị đã bật';button.disabled=true;loadRooms()}catch(e){toast(e.message)}}
function bookingCreatedLabel(booking) {
  const created = booking.created_vn || booking.created;
  return created ? new Date(created).toLocaleString('vi-VN', {timeZone:'Asia/Ho_Chi_Minh'}) : '—';
}
async function loadBookings() {
  const request = ++bookingRequest;
  const session = token;
  const bookings = await req('/bookings');
  if (token !== session || request !== bookingRequest) return;
  recentBookings = bookings;
  renderRecentBookings();
}

function renderRecentBookings() {
  clearTimeout(bookingExpiryTimer);
  const eligible = recentBookings.filter(canViewQR);
  if (qrDialog && !eligible.some(b => b.id === qrDialog.dataset.booking)) qrDialog.close();
  if (eligible.length) {
    const nextEnd = Math.min(...eligible.map(b => Date.parse(b.end)));
    bookingExpiryTimer = setTimeout(renderRecentBookings, Math.min(nextEnd - Date.now(), 2147483647));
  }
  const visible = recentBookings.filter((b, index) => index < 4 || canViewQR(b));
  $('#booking-list').innerHTML=visible.length?visible.map(b=>`<div class="booking"><div><b>${escapeHtml(b.room_name || 'Chưa có tên phòng')}</b><small>Đặt lúc ${bookingCreatedLabel(b)}</small><small>Giờ thuê ${new Date(b.start).toLocaleString('vi-VN',{timeZone:'Asia/Ho_Chi_Minh',hour:'2-digit',minute:'2-digit',day:'2-digit',month:'short'})} · tổng ${Number(b.cost).toLocaleString('vi-VN')}₫</small><small>Thời lượng thuê: ${bookingDurationLabel(b)}</small><small>Phòng ${Number(b.room_cost||b.cost).toLocaleString('vi-VN')}₫ + tiện ích ${Number(b.amenity_cost||0).toLocaleString('vi-VN')}₫</small><small class="booking-amenities">Tiện ích: ${bookingAmenitySummary(b)||'Không chọn'}</small></div><span>${b.status}</span>${canViewQR(b)?`<button type="button" class="qr-open" data-booking="${escapeHtml(b.id)}">Xem QR</button>`:''}${b.status==='CONFIRMED' && Date.now()<Date.parse(b.end)?`<button class="cancel" onclick="cancelBooking('${b.id}')">Hủy</button>`:''}</div>`).join(''):'<p class="empty">Chưa có booking.</p>'}
$('#booking-list').addEventListener('click', event => {
  const button = event.target.closest('button[data-booking]');
  if (!button) return;
  const booking = recentBookings.find(b => b.id === button.dataset.booking);
  if (booking) showQR(booking);
});
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && identity && identity.role !== 'admin') loadBookings().catch(() => {});
});
async function cancelBooking(id){try{await req(`/bookings/${id}/cancel`,{method:'POST'});toast('Đã hủy booking');loadRooms()}catch(e){toast(e.message)}}
function addMsg(text,who){const d=document.createElement('div');d.className='msg '+who;d.textContent=text;$('#messages').append(d);$('#messages').scrollTop=$('#messages').scrollHeight}
function sendQuick(text){$('#chat-scenarios').hidden=true;$('#chat-input').value=text;sendChat()}
async function sendChat(){const i=$('#chat-input'),text=i.value.trim();if(!text)return;$('#chat-scenarios').hidden=true;i.value='';addMsg(text,'usermsg');try{const r=await req('/chat',{method:'POST',body:JSON.stringify({message:text,session_id:chatSession})});addMsg(r.reply,'botmsg');if(r.booking){showQR(r.booking);loadRooms()}}catch(e){addMsg(e.message,'botmsg')}}
async function toggleDevice(id,device,state){try{const result=await req(`/admin/rooms/${id}/devices`,{method:'POST',body:JSON.stringify({devices:{[device]:!state}})});toast(result.transport==='mqtt'?`Đã gửi lệnh MQTT: ${result.topic}`:'Đã lưu lệnh điều khiển, chờ thiết bị đồng bộ');await loadAdmin()}catch(e){toast(e.message)}}
async function loadAdmin(){try{const [rooms,bookings,audit,devices,amenities]=await Promise.all([req('/rooms'),req('/admin/bookings'),req('/admin/audit'),req('/admin/devices'),req('/admin/amenities')]);adminRooms=rooms;adminAmenities=amenities;const selected=$('#edit-room').value;const selectionValid=selected&&rooms.some(r=>String(r.id)===selected);$('#edit-room').innerHTML=rooms.map(r=>`<option value="${r.id}">${r.name}</option>`).join('');if(selectionValid)$('#edit-room').value=selected;else if(rooms.length)$('#edit-room').value=rooms[0].id;if(!editorDirty||!selectionValid)fillRoomEditor();renderAdminAmenities();const oldAmenityRoom=$('#amenity-room').value;$('#amenity-room').innerHTML=rooms.map(r=>`<option value="${r.id}">${r.name}</option>`).join('');if(rooms.some(r=>String(r.id)===oldAmenityRoom))$('#amenity-room').value=oldAmenityRoom;else if(rooms.length)$('#amenity-room').value=rooms[0].id;$('#room-amenities-select').innerHTML=amenities.map(a=>`<option value="${a.id}">${escapeHtml(a.name)}${a.enabled?'':' (đã tắt)'}</option>`).join('');fillRoomAmenities();const active=bookings.filter(b=>['CONFIRMED','CHECKED_IN'].includes(b.status));$('#a-rooms').textContent=rooms.length;$('#a-occupied').textContent=rooms.filter(r=>r.occupied).length;$('#a-bookings').textContent=active.length;$('#a-online').textContent=`${rooms.filter(r=>r.online).length}/${rooms.length}`;$('#admin-rooms').innerHTML=rooms.map(r=>`<tr><td><b>${r.name}</b></td><td>${r.capacity} chỗ</td><td><span class="state ${r.occupied?'busy':'free'}">${r.occupied?'Đang sử dụng':'Đang trống'}</span></td><td><span class="state ${r.online?'free':'offline'}">${r.online?'Online':'Offline'}</span></td><td>${['lamp','fan','speaker'].map(d=>{const on=!!r[{lamp:'light_on',fan:'fan_on',speaker:'speaker_on'}[d]],cfg=devices.find(x=>Number(x.room_id)===Number(r.id)&&x.device===d),label=cfg?.name||({lamp:'Đèn',fan:'Quạt',speaker:'Loa'}[d]);return `<button class="qr-open" onclick="toggleDevice(${r.id},'${d}',${on})" ${cfg&&!cfg.enabled?'disabled':''}>${label} ${on?'Bật':'Tắt'}</button><button class="qr-open" onclick="toggleDeviceConfig(${r.id},'${d}',${!(cfg?.enabled??true)})">${cfg?.enabled===false?'Mở':'Khóa'}</button>`}).join(' ')}</td></tr>`).join('');$('#admin-bookings').innerHTML=bookings.length?bookings.slice(0,12).map(b=>`<tr><td>${escapeHtml(b.room_name || 'Chưa có tên phòng')}</td><td>${b.user_id}</td><td>${bookingCreatedLabel(b)}</td><td>${new Date(b.start).toLocaleString('vi-VN',{timeZone:'Asia/Ho_Chi_Minh'})}</td><td>${bookingDurationLabel(b)}</td><td>${b.status}</td><td>${bookingAmenitySummary(b)||'Không chọn'}</td><td>${Number(b.cost).toLocaleString('vi-VN')}₫<small> · tiện ích ${Number(b.amenity_cost||0).toLocaleString('vi-VN')}₫</small></td></tr>`).join(''):'<tr><td colspan="8">Chưa có booking</td></tr>';$('#admin-audit').innerHTML=audit.length?audit.slice(0,12).map(a=>`<tr><td>${new Date(a.at).toLocaleString('vi-VN',{timeZone:'Asia/Ho_Chi_Minh'})}</td><td>${a.actor}</td><td>${a.action}</td><td>${a.detail}</td></tr>`).join(''):'<tr><td colspan="4">Chưa có hoạt động</td></tr>';$('#updated-at').textContent='Cập nhật '+new Date().toLocaleTimeString('vi-VN')}catch(e){toast(e.message)}}
async function loadAdminBookingPolicy(){try{bookingPolicy=await req('/booking-policy');if(!bookingPolicyDirty)renderAdminDurationOptions()}catch(e){toast(e.message)}}
function renderAdminDurationOptions(){$('#policy-step').value=String(bookingPolicy.start_step_minutes||30);const chosen=new Set((bookingPolicy.allowed_durations_minutes||durationChoices()).map(Number));$('#policy-duration-options').innerHTML=durationChoices().map(minutes=>`<label class="policy-duration-option"><input type="checkbox" value="${minutes}" ${chosen.has(minutes)?'checked':''} onchange="bookingPolicyDirty=true"><span>${durationLabel(minutes)}</span></label>`).join('')}
async function saveBookingPolicy(){const allowed_durations_minutes=[...$('#policy-duration-options').querySelectorAll('input:checked')].map(input=>Number(input.value));if(!allowed_durations_minutes.length){toast('Chọn ít nhất một thời lượng thuê.');return}try{bookingPolicy=await req('/admin/booking-policy',{method:'PATCH',body:JSON.stringify({allowed_durations_minutes,start_step_minutes:Number($('#policy-step').value)})});bookingPolicyDirty=false;renderAdminDurationOptions();renderDurationOptions();toast('Đã lưu các thời lượng thuê')}catch(e){toast(e.message)}}
function fillRoomEditor(){const r=adminRooms.find(x=>String(x.id)===$('#edit-room').value);if(!r)return;editorDirty=false;$('#edit-name').value=r.name;$('#edit-capacity').value=r.capacity;$('#edit-rate').value=r.hourly_rate}
async function saveRoom(){const id=$('#edit-room').value;try{await req(`/admin/rooms/${id}`,{method:'PATCH',body:JSON.stringify({name:$('#edit-name').value.trim(),capacity:Number($('#edit-capacity').value),hourly_rate:Number($('#edit-rate').value)})});editorDirty=false;toast('Đã cập nhật thông tin phòng');await loadAdmin()}catch(e){toast(e.message)}}


async function toggleDeviceConfig(room,device,enabled){try{await req(`/admin/devices/${room}/${device}`,{method:'PATCH',body:JSON.stringify({enabled})});toast(enabled?'Đã mở thiết bị':'Đã khóa thiết bị');await loadAdmin()}catch(e){toast(e.message)}}

function fillRoomAmenities(){const roomId=$('#amenity-room').value;if(roomId!==currentAmenityRoom){currentAmenityRoom=roomId;amenityAssignDirty=false}else if(amenityAssignDirty)return;const r=adminRooms.find(x=>String(x.id)===roomId);const selected=new Set((r?.amenity_ids||[]).map(String));[...$('#room-amenities-select').options].forEach(o=>o.selected=selected.has(o.value))}
$('#room-amenities-select').addEventListener('change',()=>amenityAssignDirty=true);
async function saveRoomAmenities(){const id=$('#amenity-room').value;try{await req('/admin/rooms/'+id+'/amenities',{method:'PUT',body:JSON.stringify({amenity_ids:[...$('#room-amenities-select').selectedOptions].map(o=>o.value)})});amenityAssignDirty=false;toast('Đã cập nhật tiện ích của phòng');await loadAdmin()}catch(e){toast(e.message)}}
function escapeHtml(value){return String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function amenityIcon(item){return ({Đèn:'💡',Quạt:'🌀',Loa:'🔊'})[item.name]||'●'}
function bookingAmenitySummary(b){const charges=Array.isArray(b.amenity_charges)?b.amenity_charges:[];if(charges.length)return charges.map(item=>`${escapeHtml(item.name)} ${Number(item.cost||0).toLocaleString('vi-VN')}₫`).join(' · ');return (Array.isArray(b.amenities)?b.amenities:[]).map(escapeHtml).join(' · ')}
function renderAdminAmenities(){const root=$('#amenity-admin-list');root.innerHTML=adminAmenities.length?adminAmenities.map(a=>'<div class="amenity-admin-item"><span class="amenity-admin-icon">'+amenityIcon(a)+'</span><div class="amenity-admin-copy"><b>'+escapeHtml(a.name)+'</b><small>'+escapeHtml(a.description||'')+'</small><span class="amenity-status">'+(a.enabled?'Đang bật':'Đã tắt')+'</span></div><label class="amenity-rate-field">Giá / giờ (₫)<input id="amenity-rate-'+escapeHtml(a.id)+'" type="number" min="0" step="500" value="'+Number(a.hourly_rate||0)+'"></label><button class="qr-open" onclick="saveAmenityRate(\''+a.id+'\')">Lưu giá</button><button class="qr-open" onclick="toggleAmenity(\''+a.id+'\','+(!a.enabled)+')">'+(a.enabled?'Tắt':'Bật')+'</button></div>').join(''):'<p class="empty">Danh mục thiết bị chưa sẵn sàng.</p>'}
async function saveAmenityRate(id){const input=$('#amenity-rate-'+CSS.escape(id)),hourly_rate=Number(input.value);if(!Number.isSafeInteger(hourly_rate)||hourly_rate<0){toast('Nhập giá nguyên không âm.');return}try{await req('/admin/amenities/'+encodeURIComponent(id),{method:'PATCH',body:JSON.stringify({hourly_rate})});toast('Đã lưu giá tiện ích');await loadAdmin()}catch(e){toast(e.message)}}
async function toggleAmenity(id,enabled){try{await req('/admin/amenities/'+encodeURIComponent(id),{method:'PATCH',body:JSON.stringify({enabled})});toast(enabled?'Đã bật tiện ích':'Đã tắt tiện ích');await loadAdmin()}catch(e){toast(e.message)}}

let bookingRequest = 0;
let remoteRooms = [];
const remotePicker = $('#remote-room');
const remoteFeedback = $('#remote-feedback');
const remoteDevices = $('#remote-devices');
const remoteNames = {lamp: 'Đèn', fan: 'Quạt', speaker: 'Loa'};
const pendingCommands = new Set();
let remoteRevision = 0;
let refreshingRemote = false;

async function refreshRemote() {
  if (refreshingRemote || document.hidden || !token || identity?.role !== 'user' || pendingCommands.size) return;
  const session = token;
  const revision = remoteRevision;
  refreshingRemote = true;
  try {
    const rooms = await req('/rooms');
    if (session !== token || revision !== remoteRevision || pendingCommands.size) return;
    const selected = rooms.find(room => String(room.id) === remotePicker.value);
    const previous = remoteRooms.find(room => String(room.id) === remotePicker.value);
    remoteRooms = rooms;
    if (selected && Object.keys(remoteNames).some(key => selected.devices[key] !== previous?.devices[key])) drawRemote();
  } catch {
    // Retry on the next poll.
  } finally {
    refreshingRemote = false;
  }
}
setInterval(refreshRemote, 3000);

function setRemoteRooms(rooms) {
  const selected = remotePicker.value;
  remoteRooms = rooms;
  remotePicker.replaceChildren(...rooms.map(room => new Option(room.name, room.id)));
  if (rooms.some(room => String(room.id) === selected)) remotePicker.value = selected;
  if (!rooms.length) remotePicker.add(new Option('Chưa có phòng', ''));
  drawRemote();
}

function drawRemote() {
  const room = remoteRooms.find(item => String(item.id) === remotePicker.value);
  remoteFeedback.textContent = '';
  remoteDevices.replaceChildren();
  if (!room) return;
  for (const [key, name] of Object.entries(remoteNames)) {
    const button = document.createElement('button');
    const commandKey = JSON.stringify([token, room.id, key]);
    const on = !!room.devices[key];
    button.type = 'button';
    button.setAttribute('role', 'switch');
    button.setAttribute('aria-checked', String(on));
    button.setAttribute('aria-label', name + ' · ' + room.name);
    button.innerHTML = '<span><b></b><small></small></span><i aria-hidden="true"></i>';
    button.querySelector('b').textContent = name;
    button.disabled = pendingCommands.has(commandKey);
    button.querySelector('small').textContent = button.disabled ? 'Đang gửi…' : on ? 'Đang bật' : 'Đang tắt';
    button.onclick = async () => {
      const session = token;
      ++remoteRevision;
      pendingCommands.add(commandKey);
      button.disabled = true;
      button.querySelector('small').textContent = 'Đang gửi…';
      remoteFeedback.textContent = '';
      let message;
      try {
        const result = await req('/rooms/' + encodeURIComponent(room.id) + '/remote', {
          method:'POST', body:JSON.stringify({devices:{[key]:!on}})
        });
        const current = remoteRooms.find(item => item.id === room.id);
        if (token === session && current) current.devices[key] = result.devices[key];
        message = 'Bạn có quyền điều khiển. Đã gửi lệnh ' + (on ? 'tắt ' : 'bật ') + name.toLowerCase() + '.';
      } catch (error) {
        message = error.message;
      } finally {
        pendingCommands.delete(commandKey);
        if (session === token && remotePicker.value === String(room.id)) {
          drawRemote();
          remoteFeedback.textContent = message;
          toast(message);
        }
      }
    };
    remoteDevices.append(button);
  }
}
remotePicker.addEventListener('change', drawRemote);
restoreSession();
