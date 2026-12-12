'use strict';
const MAX_CHAT_PARTNERS = 15;
const $ = (id) => document.getElementById(id);
const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
const paths = {
    undo: 'M9 5 4 10l5 5 M5 10h8a6 6 0 0 1 0 12',
    plus: 'M12 5v14 M5 12h14', chat: 'M20.5 11.7a8.5 8.5 0 0 1-8.8 8.2 10 10 0 0 1-3.7-.7L3.3 21l1.2-4.3a8 8 0 0 1-1.4-4.8 8.7 8.7 0 1 1 17.4-.2z',
    gallery: 'M6 3h13a2 2 0 0 1 2 2v12 M3 7h13a2 2 0 0 1 2 2v11H3z M4 18l4-5 3 3 2-2 4 5 M13.2 10.5h.1',
    image: 'M4 4h16v16H4z M4 17l5-6 4 5 3-3 4 4 M16 8h.01', send: 'm21 3-6.8 18-3.8-7.4L3 10z M10.4 13.6 21 3',
    sliders: 'M3 7h7m5 0h6M3 17h11m5 0h2 M10 4v6 M15 14v6', settings: 'M4 6h16 M4 12h16 M4 18h16 M8 4v4 M15 10v4 M10 16v4',
    close: 'm6 6 12 12 M18 6 6 18', menu: 'M3 6h18M3 12h18M3 18h18', panels: 'M3 4h18v16H3z M9 4v16',
    notebook: 'M5 3h13a2 2 0 0 1 2 2v15H6a2 2 0 0 1-2-2V5a2 2 0 0 1 1-2z M8 3v17 M11 8h5 M11 11h4',
    chevronRight: 'm9 5 7 7-7 7',
    edit: 'm14 5 5 5 M4 20l5-1 12-12-4-4L5 15z', download: 'M12 3v12m-5-5 5 5 5-5 M4 16v5h16v-5',
    star: 'm12 3 2.2 6.8L21 12l-6.8 2.2L12 21l-2.2-6.8L3 12l6.8-2.2z',
    trash: 'M4 7h16 M9 7V4h6v3 M6 7l1 13h10l1-13 M10 10v7 M14 10v7',
    fork: 'M7 16V8 M7 14c7 0 10-2 10-6 M7 4a2 2 0 1 0 0 4 2 2 0 0 0 0-4 M17 4a2 2 0 1 0 0 4 2 2 0 0 0 0-4 M7 16a2 2 0 1 0 0 4 2 2 0 0 0 0-4'
};
const icon = name => '<svg class="ico" aria-hidden="true" viewBox="0 0 24 24"><path d="' + paths[name] + '"/></svg>';
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const state = { ideasVersion: 0, ideas: [], ideasLoading: false, rooms: [], room: null, selected: '', notePerson: 'lead', page: 'chat', timer: 0, selecting: 0, sending: false, items: [], drafts: {}, targets: {}, backend: 'Abyss' };
const providers = { abyss: 'Abyss', comfy: 'ComfyUI', ollama: 'Ollama', compatible: 'OpenAI 互換 API' };
const modal = $('modal');
const timeFmt = new Intl.DateTimeFormat('ja-JP', { hour: '2-digit', minute: '2-digit' });
const dayFmt = new Intl.DateTimeFormat('ja-JP', { month: 'long', day: 'numeric', weekday: 'short' });
function fillIcons(root = document) { root.querySelectorAll('i[data-icon]').forEach(i => { i.innerHTML = icon(i.dataset.icon); }); }
async function api(path, method = 'GET', body, responseType = 'json') {
    const opts = { method };
    if (body) {
        opts.headers = { 'Content-Type': 'application/json' };
        opts.body = JSON.stringify(body);
    }
    const response = await fetch(path, opts);
    if (response.ok && responseType === 'image')
        return response.blob();
    const data = await response.json();
    if (!response.ok) {
        const error = new Error(data.error || '操作に失敗しました。');
        error.status = response.status;
        throw error;
    }
    return data;
}
function warn(msg = '') { $('notice').textContent = msg; $('notice').hidden = !msg; }
function showModal(title, content) {
    $('modalTitle').textContent = title;
    $('modalBody').innerHTML = '<div class="modal-content">' + content + '</div>';
    if (!modal.open)
        modal.showModal();
    modal.scrollTop = 0;
}
function cast(p) { return [{ ...p, id: 'lead' }, ...(p.companions || [])]; }
function avatar(room, person = null) {
    const who = person || room.profile;
    if (who.reference)
        return '<img class="avatar" alt="" src="/refs/' + esc(who.reference) + '.png">';
    return room.art === 'observatory' && (!who.id || who.id === 'lead') ? '<img class="avatar" alt="" src="/art/mio.webp">' :
        '<span class="avatar" aria-hidden="true">' + esc(Array.from(who.name)[0] || '✧') + '</span>';
}
function drawer(open) { document.body.classList.toggle('menu-open', open); $('scrim').hidden = !open; $('menu').setAttribute('aria-expanded', String(open)); }
function navigate(page) {
    state.page = page;
    drawer(false);
    $('chatView').hidden = page !== 'chat' || !state.selected;
    $('emptyChat').hidden = page !== 'chat' || Boolean(state.selected);
    $('galleryView').hidden = page !== 'gallery';
    $('chatNav').classList.toggle('active', page === 'chat');
    $('galleryNav').classList.toggle('active', page === 'gallery');
    $('pageTitle').textContent = page === 'chat' ? 'チャット' : 'ギャラリー';
}
function roomTitle(room) {
    return (room.fork_number ? '分岐 ' + room.fork_number + ' · ' : '') + (room.room_name || room.profile.title);
}
function listRooms() {
    $('rooms').innerHTML = state.rooms.map(r => '<div class="room-row"><button class="room-link ' + (r.id === state.selected ? 'current' : '') + '" data-room="' + r.id + '">' + avatar(r) + '<span><strong>' + esc(roomTitle(r)) + '</strong><small>' + esc(cast(r.profile).map(p => p.name).join('・')) + '</small></span></button>' +
        '<button class="icon-button" data-fork-room="' + r.id + '" aria-label="' + esc(roomTitle(r)) + 'を分岐" title="チャットを分岐">' + icon('fork') + '</button>' +
        '<button class="icon-button room-delete" data-delete-room="' + r.id + '" aria-label="' + esc(roomTitle(r)) + 'の履歴を削除" title="履歴を削除">' + icon('trash') + '</button></div>').join('');
}
const forkAttempts = new Map();
function renameRoom() {
    const room = state.room;
    if (!room) return;
    showModal('部屋名を変更', '<form id="renameRoomForm">' +
        field('room_name', '部屋名', room.room_name || room.profile.title, { limit: 80, placeholder: room.profile.title,
            hint: '空欄にすると舞台のタイトルを表示します。' }) + actions('変更を保存') + '</form>');
    onForm('renameRoomForm', async (form, fd) => {
        const name = fd.get('room_name').trim();
        await api('/api/rooms/' + room.id, 'PUT', { room_name: name });
        const entry = state.rooms.find(r => r.id === room.id);
        if (entry) entry.room_name = name;
        if (state.room?.id === room.id) {
            state.room.room_name = name;
            renderRoom();
        }
        listRooms();
        modal.close();
    });
}
async function forkRoom(button) {
    const rid = button.dataset.forkRoom || state.selected;
    if (!rid) return;
    const attempt = forkAttempts.get(rid) || { id: newId(), busy: false };
    if (attempt.busy) return;
    forkAttempts.set(rid, attempt);
    attempt.busy = true;
    button.disabled = true;
    const version = state.selecting;
    try {
        const room = await api('/api/rooms/' + rid + '/fork', 'POST', { fork_id: attempt.id });
        state.rooms = [room, ...state.rooms.filter(r => r.id !== room.id)];
        if (version === state.selecting)
            await selectRoom(room.id);
        else
            listRooms();
        forkAttempts.delete(rid);
    } finally {
        attempt.busy = false;
        button.disabled = false;
    }
}
function confirmDeleteRoom(rid) {
    const room = state.rooms.find(r => r.id === rid);
    if (!room)
        return;
    showModal('チャット履歴を削除', '<form id="deleteRoomForm"><p>「' + esc(roomTitle(room)) + '」の会話と人物・舞台設定を削除します。このチャットだけで使っている生成画像も削除されます。元に戻せません。</p>' +
        actions('削除する') + '</form>');
    const form = $('deleteRoomForm');
    form.querySelector('[data-dismiss]').focus();
    onForm('deleteRoomForm', async () => {
        try {
            await api('/api/rooms/' + rid, 'DELETE', {});
        } catch (err) {
            if (err.status !== 404)
                throw err;
        }
        state.rooms = state.rooms.filter(r => r.id !== rid);
        const galleryOpen = state.page === 'gallery';
        modal.close();
        if (state.selected === rid)
            await selectRoom(state.rooms[0]?.id || '');
        else
            listRooms();
        delete state.drafts[rid];
        delete state.targets[rid];
        if (galleryOpen)
            await showGallery();
    });
}
async function refreshRoomSelection(version) {
    const rooms = await api('/api/rooms');
    if (state.selecting !== version)
        return;
    state.rooms = rooms;
    const previous = state.selected;
    await selectRoom(rooms.find(r => r.id === previous)?.id || rooms[0]?.id || '');
    if (!rooms.some(r => r.id === previous)) {
        delete state.drafts[previous];
        delete state.targets[previous];
    }
}
async function selectRoom(rid, scrollToLatest = true) {
    clearIdeas();
    const ver = ++state.selecting;
    if (state.selected)
        state.drafts[state.selected] = $('message').value;
    clearTimeout(state.timer);
    if (rid !== state.selected) {
        state.notePerson = 'lead';
        $('speaker').replaceChildren();
        messageList.replaceChildren();
        document.title = 'Lunaria · キャラクターチャット';
    }
    state.selected = rid;
    state.room = null;
    $('message').value = state.drafts[rid] || '';
    $('profileCard').replaceChildren();
    navigate('chat');
    listRooms();
    updateComposer();
    if (!rid) {
        localStorage.removeItem('lunaria-room');
        return;
    }
    let r;
    try {
        r = await api('/api/rooms/' + rid);
    } catch (err) {
        if (err.status === 404)
            return refreshRoomSelection(ver);
        throw err;
    }
    if (ver !== state.selecting)
        return;
    state.room = r;
    localStorage.setItem('lunaria-room', rid);
    renderRoom();
    renderMessages(scrollToLatest);
    schedule();
}
function renderRoom() {
    const r = state.room, p = r.profile;
    const members = cast(p), target = state.targets[r.id];
    $('speakerWrap').hidden = members.length < 2;
    $('speaker').innerHTML = '<option value="auto">自動</option><option value="all">全員</option>' + members.map(c => '<option value="' + c.id + '">' + esc(c.name) + '</option>').join('');
    if (target === 'all' || members.some(c => c.id === target))
        $('speaker').value = target;
    else
        delete state.targets[r.id];
    renderNotebook();
    document.title = roomTitle(r) + ' · Lunaria';
}
const protagonistLabels = { name: '名前', role: '立場・肩書き', basics: '背景・プロフィール',
    personality: '性格', style: '話し方・一人称', appearance: '外見' };

function renderNotebook() {
    const room = state.room, profile = room.profile, members = cast(profile);
    const person = members.find(c => c.id === state.notePerson) || members[0];
    state.notePerson = person.id;
    const picker = members.length > 1 ? '<label class="field"><span>ノートを開く人物</span><select data-note-picker>' +
        members.map(c => '<option value="' + esc(c.id) + '"' + (c.id === person.id ? ' selected' : '') + '>' + esc(c.name) + '</option>').join('') + '</select></label>' : '';
    const fields = pairs => pairs.filter(([, value]) => value).map(([label, value]) =>
        '<div class="profile-field"><h3>' + label + '</h3><p>' + esc(value) + '</p></div>').join('');
    const personal = fields([['基本プロフィール', person.basics], ['性格', person.personality], ['話し方・一人称', person.style],
        ['あなたとの関係', person.relationship], ['外見', person.appearance], ['最初の台詞', person.greeting]]);
    const shared = fields([['場所', profile.location], ['世界観', profile.world], ['開始時の状況', profile.scenario], ['固定メモ', profile.memory]]);
    const protagonist = fields(Object.entries(protagonistLabels).map(([key, label]) => [label, profile.protagonist?.[key]]));
    const score = person.affinity && person.affinity.mode !== 'off' ? '<small>好感度 ' + esc(room.scores?.[person.id] ?? person.affinity.initial) + ' / 100</small>' : '';
    const params = (profile.parameters || []).map(p => '<div class="profile-field"><h3>' + esc(p.name) + '　' +
        esc(room.parameter_values?.[person.id]?.[p.id] ?? p.initial) + ' / 100</h3><p>' + esc(p.meaning) + '</p></div>').join('');
    const html = picker + '<div class="profile-identity">' + avatar(room, person) + '<div><strong>' + esc(person.name) + '</strong><small>' +
        esc(person.role) + '</small>' + score + '</div><button class="icon-button" type="button" data-action="edit-person" aria-label="' +
        esc(person.name) + 'の設定を編集">' + icon('edit') + '</button></div>' + params + personal +
        (protagonist ? '<details><summary>主人公（あなた）</summary><div class="details-body">' + protagonist + '</div></details>' : '') +
        '<section class="form-section"><h3>共通の舞台</h3>' + shared + '<button type="button" class="text-link" data-action="edit">主人公・舞台・登場人物を編集</button>' +
        '<button type="button" class="text-link" data-action="rename">部屋名を変更</button></section>';
    for (const card of document.querySelectorAll('[data-notebook]')) {
        const refocus = card.contains(document.activeElement) && document.activeElement.matches('[data-note-picker]');
        card.innerHTML = html;
        const select = card.querySelector('[data-note-picker]');
        if (select) {
            select.onchange = () => { state.notePerson = select.value; renderNotebook(); };
            if (refocus) select.focus({ preventScroll: true });
        }
    }
}
function openNotebook() {
    if (!state.room) return;
    showModal('設定ノート', '<div data-notebook></div>');
    renderNotebook();
}
function setNotebookCollapsed(collapsed) {
    $('profilePanel').hidden = collapsed;
    $('expandNotebook').hidden = !collapsed;
}
function toggleNotebookPanel() {
    const collapsed = !$('profilePanel').hidden;
    setNotebookCollapsed(collapsed);
    $(collapsed ? 'expandNotebook' : 'collapseNotebook').focus({ preventScroll: true });
    localStorage.setItem('lunaria-notebook-collapsed', String(collapsed));
}
function latestChatTurn() { return state.room?.messages.findLast(m => m.role === 'user' && m.kind !== 'request'); }
function pending() { return latestChatTurn()?.status === 'pending'; }
function updateComposer() {
    const blocked = !state.room || pending() || state.sending;
    $('send').hidden = Boolean(pending());
    $('cancelTurn').hidden = !pending();
    $('cancelTurn').disabled = state.sending;
    $('undoTurn').hidden = Boolean(pending()) || !latestChatTurn();
    $('undoTurn').disabled = state.sending;
    $('ideasButton').disabled = Boolean(blocked || state.ideasLoading);
    const continuing = !$('message').value.trim();
    $('send').disabled = blocked;
    $('send').querySelector('span').textContent = continuing ? '続きを描く' : '送信';
    $('send').setAttribute('aria-label', continuing ? '会話の続きを描く' : 'メッセージを送信');
    document.querySelectorAll('[data-action="image"], [data-image-scene], [data-image-turn], [data-regenerate], [data-edit-image-prompt]').forEach(b => b.disabled = !state.room || state.sending);
    document.querySelectorAll('[data-retry]').forEach(b => b.disabled = b.hasAttribute('data-image-retry') ? state.sending : blocked);
}
function messageText(message) {
    if (!message.parts)
        return esc(message.content);
    return message.parts.map((part, i) => i % 2 ? '<em class="narration">' + esc(part) + '</em>' : esc(part)).join('');
}
function replySegments(message) {
    if (message.segments) return message.segments;
    const sections = [];
    for (const [i, part] of (message.parts || [message.content]).entries()) {
        if (!part.trim()) continue;
        const kind = i % 2 === 1 ? 'narrator' : message.meta.protagonist ? 'protagonist' : 'speaker';
        if (sections.at(-1)?.kind === kind)
            sections.at(-1).text += '\n\n' + part.trim();
        else
            sections.push({ kind, text: part.trim() });
    }
    return sections;
}
function sectionSpeaker(room, message, kind) {
    if (kind === 'narrator') return 'ナレーション';
    if (kind === 'protagonist') {
        const name = message.meta.protagonist ? message.meta.speaker : room.profile.protagonist?.name;
        return name && name !== '主人公' ? name + '（主人公）' : '主人公';
    }
    return message.meta.speaker || cast(room.profile).find(p => p.id === (message.meta.speaker_id || 'lead'))?.name || '過去の登場人物';
}
function replySections(room, message) {
    const id = message.meta.speaker_id || 'lead';
    const who = { ...cast(room.profile).find(p => p.id === id), id, name: sectionSpeaker(room, message, 'speaker') };
    return replySegments(message).map(({ kind, text }, i) => '<div class="msg ' + ({narrator:'narrator', protagonist:'user', speaker:'assistant'}[kind]) + '">' +
        (kind === 'speaker' ? avatar(room, who) : '') + '<div class="msg-body"><div class="msg-meta"><strong>' +
        esc(sectionSpeaker(room, message, kind)) + '</strong>' +
        (i === 0 ? '<time>' + timeFmt.format(new Date(message.created)) + '</time>' : '') +
        '</div><div class="bubble' + (kind === 'narrator' ? ' narration' : '') + '">' + esc(text) + '</div></div></div>').join('');
}
function replyParameters(meta, expanded) {
    const rows = [...Object.values(meta.parameters || {}), ...(meta.unchanged_parameters || [])];
    const a = meta.affinity;
    if (a) rows.unshift({ name: '好感度', value: a.score, before: a.before, reason: a.reason, actions: a.actions });
    if (!rows.length) return '';
    const entries = rows.map(({ name, value, before, reason, actions }) => {
        const delta = value - (before ?? value);
        const score = delta ? esc(before) + ' → ' + esc(value) + '（' + (delta > 0 ? '+' : '') + esc(delta) + '）'
            : esc(value) + '（変化なし）';
        const rules = Object.entries(actions || {}).map(([action, minimum]) =>
            '<dd>' + esc(action) + ' · 必要 ' + esc(minimum) + '（' + (value >= minimum ? '条件達成' : '未達') + '）</dd>').join('');
        return '<div><dt>' + esc(name) + '</dt><dd><strong>' + score + '</strong></dd>' +
            (reason ? '<dd>' + esc(reason) + '</dd>' : '') + rules + '</div>';
    }).join('');
    return '<details class="reply-parameters"' + (expanded ? ' open' : '') + '><summary>パラメータ</summary><dl>' +
        entries + '</dl></details>';
}
const timeline = $('timeline'), messageList = $('messageList');
let followLatest = true, lastContentHeight = 0, lastViewportHeight = 0;
function syncTimelinePosition(forceBottom = false) {
    if (!timeline.clientHeight) return;
    const height = timeline.scrollHeight, viewport = timeline.clientHeight;
    const previousEnd = lastContentHeight - lastViewportHeight;
    if (forceBottom)
        followLatest = true;
    else if (timeline.scrollTop < Math.min(previousEnd, height - viewport) - 50)
        followLatest = false;
    lastContentHeight = height;
    lastViewportHeight = viewport;
    if (followLatest)
        timeline.scrollTop = lastContentHeight;
}
timeline.addEventListener('scroll', () => {
    // A resize or an arriving image can change the gap without the reader scrolling away.
    if (timeline.clientHeight && lastContentHeight === timeline.scrollHeight && lastViewportHeight === timeline.clientHeight)
        followLatest = timeline.scrollHeight - timeline.clientHeight - timeline.scrollTop < 50;
}, { passive: true });
const timelineResize = new ResizeObserver(() => syncTimelinePosition());
timelineResize.observe(timeline);
timelineResize.observe(messageList);

function sceneImageLayout(messages) {
    const textPositions = new Map(), sources = new Map(), children = new Map();
    for (const [index, m] of messages.entries()) {
        let parent, scene;
        if (m.kind === 'text') {
            textPositions.set(m.id, index);
        } else if (m.kind === 'request') {
            let last = -1;
            for (const id of m.meta.scene_message_ids || [])
                last = Math.max(last, textPositions.get(id) ?? -1);
            if (last >= 0) parent = scene = messages[last].id;
        } else if (m.kind === 'image') {
            parent = m.meta.reply_to;
            scene = sources.get(parent);
        }
        if (!scene) continue;
        sources.set(m.id, scene);
        if (!children.has(parent)) children.set(parent, []);
        children.get(parent).push(m);
    }
    const rows = [];
    for (const m of messages) {
        if (sources.has(m.id)) continue;
        rows.push(m);
        for (const request of children.get(m.id) || [])
            rows.push(request, ...(children.get(request.id) || []));
    }
    return { rows, sources };
}

function renderMessages(forceBottom = false, start = 0) {
    const r = state.room;
    const { rows, sources } = sceneImageLayout(r.messages);
    const latestUser = latestChatTurn();
    const failed = latestUser?.status === 'failed' ? latestUser : null;
    const retryAt = failed && (r.messages.findLast(m => m.meta.reply_to === failed.id) || failed);
    const expanded = new Set(Array.from(messageList.querySelectorAll('.reply-parameters[open]'),
        panel => panel.closest('[data-message]').dataset.message));
    function messageHtml(m) {
        const d = new Date(m.created), user = m.role === 'user';
        const drawScene = m.kind === 'text' && m.status === 'done' ? '<button type="button" class="text-link draw-scene" data-image-scene="' +
            esc(m.id) + '">' + icon('image') + 'この場面を画像にする</button>' : '';
        if (m.meta.narrator)
            return '<article class="story-opening" data-message="' + m.id + '"><h3>' + esc(m.meta.speaker || '物語の導入') +
                '</h3><p>' + messageText(m) + '</p>' + drawScene + '</article>';
        let content = '';
        if (m.status === 'pending') {
            const note = m.meta.auto_retry ? '返信を自動で再試行しています…（' + esc(m.meta.auto_retry) + '回目）' :
                m.meta.retried ? (m.kind === 'request' ? '画像生成を再試行しています…' : '返信を再試行しています…') :
                m.kind === 'request' ? '場面を描いています…' : m.kind === 'continue' ? '続きを描いています…' : '返事を書いています…';
            content += '<p class="msg-note" role="status">' + note + '</p>';
        }
        if (m.status === 'failed' && m !== failed)
            content += '<p class="msg-note error">' + esc(m.detail) + '</p>';
        if (m.kind === 'image' || m.kind === 'request') {
            const source = sources.get(m.id);
            if (m.kind === 'request' && !source && m.meta.scene_excerpt)
                content += '<p class="msg-note">' + esc(m.meta.scene_excerpt) + '</p>';
            if (source)
                content += '<button type="button" class="text-link" data-jump-scene="' + esc(source) + '">元の発言へ</button> ';
            if (m.kind === 'request') {
                if (m.status === 'failed')
                    content += '<button type="button" class="secondary" data-image-retry data-retry="' + esc(m.id) + '">画像生成を再試行</button> ';
                content += '<button type="button" class="text-link" data-image-turn="' + esc(m.id) + '">' +
                    (m.status === 'pending' ? '画像生成をキャンセル' : 'この画像生成を取り消す') + '</button>';
            }
        }
        if (m.status === 'interrupted') {
            const retrying = latestUser?.status === 'pending' && m.meta.reply_to === latestUser.id;
            content += retrying ? '<p class="msg-note" role="status">新しい返信を待っています…</p>' :
                '<p class="msg-note error">返信が途中で中断されました。</p>';
        }
        if (m === retryAt)
            content += '<p class="msg-note error">' + esc(failed.detail) + '</p><button type="button" class="secondary" data-retry="' +
                esc(failed.id) + '">返信を再試行</button>';
        content += drawScene;
        if (m.kind === 'continue')
            return '<div data-message="' + m.id + '"' + (content ? '' : ' hidden') + '>' + content + '</div>';
        if (!user && m.kind === 'text') {
            if (m.status === 'done') content += replyParameters(m.meta, expanded.has(m.id));
            return '<article data-message="' + m.id + '" class="reply-turn"><div data-reply-text>' +
                replySections(r, m) + '</div>' + (content ? '<div class="reply-notes">' + content + '</div>' : '') + '</article>';
        }
        const regenerate = m.kind === 'image' && m.status === 'done' && typeof m.meta.prompt === 'string' && m.meta.prompt.trim()
            ? '<div class="image-message-actions"><button type="button" class="text-link" data-regenerate="' + esc(m.id) + '">再生成</button>' +
                '<button type="button" class="text-link" data-edit-image-prompt="' + esc(m.id) + '">プロンプトを変更して再生成</button></div>'
            : '';
        const body = m.kind === 'image' ? '<button class="message-image" data-show="' + m.id + '" aria-label="生成画像を拡大"><img alt="' + esc(m.content) + '" src="' + esc(m.meta.url) + '"></button>' + regenerate :
            '<div class="bubble">' + (m.kind === 'request' ? '画像生成 · ' : '') + messageText(m) + '</div>';
        return '<article data-message="' + m.id + '" class="msg ' + (user ? 'user' : 'assistant') + '">' + (user ? '' : avatar(r)) + '<div class="msg-body"><div class="msg-meta"><strong>' + esc(user ? (r.profile.protagonist?.name || 'あなた') : 'ComfyUI') + '</strong><time>' + timeFmt.format(d) + '</time></div>' + body + content + '</div></article>';
    }

    // Progress arrives in storage order. Reuse unaffected DOM nodes even when a new image belongs far above the tail.
    const changed = start ? new Set(r.messages.slice(start).map(m => m.id)) : null;
    const existing = changed && new Map(Array.from(messageList.children, el => [el.dataset.message || 'day-' + el.dataset.dayFor, el]));
    let html = '', previous = null, lastDay = '';
    function place(key, markup) {
        if (!existing) {
            html += markup();
            return;
        }
        let el = existing.get(key);
        existing.delete(key);
        if (!el || changed.has(key)) {
            const template = document.createElement('template');
            template.innerHTML = markup();
            const replacement = template.content.firstElementChild;
            if (el) el.replaceWith(replacement);
            el = replacement;
        }
        const next = previous ? previous.nextElementSibling : messageList.firstElementChild;
        if (el !== next) messageList.insertBefore(el, next);
        previous = el;
    }
    for (const m of rows) {
        if (!sources.has(m.id)) {
            const day = dayFmt.format(new Date(m.created));
            if (day !== lastDay) {
                place('day-' + m.id, () => '<div class="date-line" data-day-for="' + esc(m.id) + '">' + day + '</div>');
                lastDay = day;
            }
        }
        place(m.id, () => messageHtml(m));
    }
    if (existing) existing.forEach(el => el.remove());
    else messageList.innerHTML = html;
    if (!rows.length) messageList.innerHTML = '<p class="empty">最初のひとことを送るか、「続きを描く」で物語を始めましょう。</p>';
    updateComposer();
    syncTimelinePosition(forceBottom);
}
function schedule() {
    clearTimeout(state.timer);
    const start = state.room?.messages.findIndex(m => m.status === 'pending') ?? -1;
    if (start < 0)
        return;
    const room = state.room, rid = state.selected, ver = state.selecting, job = room.messages[start];
    state.timer = setTimeout(async () => {
        try {
            const tail = await api('/api/rooms/' + rid + '/progress/' + job.id);
            if (ver !== state.selecting || room !== state.room)
                return;
            const messages = state.room.messages;
            if (messages[start]?.id !== job.id || messages[start].status !== 'pending')
                return;
            if (!tail.length)
                return await refreshRoomSelection(ver);
            const replacedImage = tail.some(m => m.status === 'done' && m.meta.replaces_image &&
                messages.some(old => old.id === m.meta.replaces_image));
            // A late provider rejection can roll back scores already shown during live streaming.
            const failedChat = tail.some(m => m.kind !== 'request' && m.status === 'failed' &&
                messages.some(old => old.id === m.id && old.status === 'pending'));
            if (replacedImage || failedChat) {
                const updated = await api('/api/rooms/' + rid);
                if (ver !== state.selecting || room !== state.room) return;
                state.room = updated;
                renderRoom();
                renderMessages(false);
                if (state.page === 'gallery') await showGallery();
                schedule();
                return;
            }
            const previous = messages.splice(start, messages.length - start, ...tail);
            for (const [i, m] of tail.entries()) {
                if (m.meta.parameters && m.status === 'done') {
                    state.room.parameter_values ??= {};
                    const values = state.room.parameter_values[m.meta.speaker_id] ??= {};
                    for (const [key, p] of Object.entries(m.meta.parameters)) values[key] = p.value;
                }
                if (m.meta.affinity && (previous[i]?.id !== m.id || previous[i].status !== 'done')) {
                    state.room.scores ??= {};
                    state.room.scores[m.meta.speaker_id] = m.meta.affinity.score;
                }
            }
            const changedStatus = (m, i) => m.id !== previous[i]?.id || m.status !== previous[i].status ||
                m.meta.auto_retry !== previous[i].meta.auto_retry;
            if (tail.length !== previous.length || tail.some(changedStatus)) {
                if (tail.some(m => m.meta.affinity || m.meta.parameters))
                    renderRoom();
                const changed = tail.findIndex((m, i) => changedStatus(m, i) || m.content !== previous[i].content);
                renderMessages(false, start + (changed < 0 ? tail.length : changed));
                if (state.page === 'gallery' && tail.some(m => m.kind === 'image'))
                    await showGallery();
            } else {
                for (const [i, m] of tail.entries()) {
                    if (m.content !== previous[i].content)
                        messageList.querySelector('[data-message="' + m.id + '"] [data-reply-text]').innerHTML = replySections(state.room, m);
                }
                syncTimelinePosition();
            }
        }
        catch (e) {
            if (ver === state.selecting)
                warn(e.message);
        }
        if (ver === state.selecting)
            schedule();
    }, pending() ? 220 : 1050);
}
async function postMessage(body) {
    const isImage = body.kind === 'request' || body.regenerate || (body.retry && state.room?.messages.find(m => m.id === body.retry)?.kind === 'request');
    if (!state.room || (!isImage && pending()) || state.sending)
        return;
    if (!isImage) clearIdeas();
    const rid = state.selected, ver = state.selecting;
    let submittedDraft = body.kind === 'text' ? $('message').value : null;
    const onDraftInput = () => { if (state.selected === rid) submittedDraft = null; };
    if (submittedDraft !== null) $('message').addEventListener('input', onDraftInput);
    state.sending = true;
    updateComposer();
    warn();
    try {
        await api('/api/rooms/' + rid + '/messages', 'POST', body);
        if (submittedDraft !== null) {
            if (state.selected === rid && $('message').value === submittedDraft)
                $('message').value = '';
            if (state.drafts[rid] === submittedDraft)
                delete state.drafts[rid];
        }
        if (state.selected !== rid)
            return;
        if (ver !== state.selecting)
            return await selectRoom(rid);
        const room = await api('/api/rooms/' + rid);
        if (ver !== state.selecting)
            return;
        state.room = room;
        renderRoom();
        renderMessages(!isImage);
        schedule();
    }
    finally {
        $('message').removeEventListener('input', onDraftInput);
        state.sending = false;
        updateComposer();
    }
}
async function rewindTurn(cancelling, turn = latestChatTurn()) {
    if (!turn || state.sending || cancelling !== (turn.status === 'pending'))
        return;
    const rid = state.selected, version = ++state.selecting;
    clearTimeout(state.timer);
    clearIdeas();
    state.sending = true;
    updateComposer();
    warn();
    try {
        await api('/api/rooms/' + rid + (cancelling ? '/cancel' : '/undo'), 'POST', { message: turn.id });
        if (turn.kind === 'text') {
            if (state.selected === rid && !$('message').value)
                $('message').value = turn.content;
            else if (state.selected !== rid && !state.drafts[rid])
                state.drafts[rid] = turn.content;
        }
    } catch (err) {
        warn(err.message);
    } finally {
        try {
            if (version === state.selecting)
                await selectRoom(rid, turn.kind !== 'request');
        } finally {
            state.sending = false;
            updateComposer();
        }
    }
}
function field(name, label, value = '', options = {}) {
    const id = 'f-' + name, required = options.required ? ' required' : '', limit = options.limit || 2000;
    const common = ' id="' + id + '" name="' + name + '" maxlength="' + limit + '"' + required + ' placeholder="' + esc(options.placeholder || '') + '"';
    const input = options.rows ? '<textarea rows="' + options.rows + '"' + common + '>' + esc(value) + '</textarea>' :
        '<input type="' + (options.type || 'text') + '"' + common + ' value="' + esc(value) + '" ' + (options.list ? 'list="' + options.list + '"' : '') + (options.type === 'password' ? ' autocomplete="new-password"' : '') + '>';
    return '<label class="field" for="' + id + '"><span>' + label + '</span>' + input + (options.hint ? '<small>' + esc(options.hint) + '</small>' : '') + '</label>';
}
function actions(label) { return '<p class="form-error" role="alert" id="formError"></p><div class="form-actions"><button type="button" class="secondary" data-dismiss>キャンセル</button><button class="primary" type="submit">' + label + '</button></div>'; }
function onForm(id, fn) {
    $(id).addEventListener('submit', async (e) => {
        e.preventDefault();
        const form = e.currentTarget, btn = form.querySelector('[type="submit"]'), error = form.querySelector('.form-error');
        btn.disabled = true;
        error.textContent = '';
        try {
            await fn(form, new FormData(form));
        }
        catch (err) {
            error.textContent = err.message;
        }
        finally {
            btn.disabled = false;
        }
    });
}
function imageDirectionsField() {
    return '<label class="field"><span>この画像への追加指示（任意）</span>' +
        '<textarea class="image-directions" rows="2" maxlength="4000" placeholder="例：水彩画風。夕暮れの光で、人物の全身が入る構図。"></textarea>' +
        '<small>この1枚では、ここで指定した内容を人物設定・参照画像・会話の描写より優先します。</small></label>';
}
function validReferenceFile(file) {
    return ['image/png', 'image/jpeg', 'image/webp'].includes(file.type) && file.size <= 12 * 1024 * 1024;
}
async function storeReferenceFile(file, preserveAlpha = false) {
    if (!validReferenceFile(file))
        throw new Error('12 MB以内の PNG・JPEG・WebP を選んでください。');
    const encoded = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onerror = () => reject(new Error('画像を読み取れません。'));
        reader.onload = () => resolve(reader.result.split(',')[1]);
        reader.readAsDataURL(file);
    });
    return (await api('/api/references', 'POST', { image: encoded, preserve_alpha: preserveAlpha })).id;
}

function mossReferencePicker(host, characters, required) {
    host.innerHTML = '<fieldset class="moss-refs"><legend>参照元</legend><p class="hint">同じ人物の画像を最大4枚使えます。</p>' +
        '<div class="moss-slots"></div><div class="form-tools"><button type="button" class="secondary">参照画像を追加</button>' +
        '<button type="button" class="text-link moss-history">ComfyUI の生成履歴を取得</button></div><small role="status"></small></fieldset>';
    const slots = host.querySelector('.moss-slots'), add = host.querySelector('button');
    const historyButton = host.querySelector('.moss-history'), status = host.querySelector('[role="status"]');
    const remote = new Map(), imports = new Map();
    let gallery = [], imageUrl, manuallyChosen = false;
    function galleryOptions(group) {
        group.replaceChildren(...gallery.map(item => new Option(item.name + ' · ' + item.caption, item.url)));
    }
    function remoteOptions(group) {
        group.replaceChildren(...[...remote].map(([key, item]) => new Option(item.name, key)));
    }
    async function importRemote(key) {
        if (!imports.has(key)) {
            const item = remote.get(key);
            imports.set(key, api('/api/references/comfy-history', 'POST', { image_url: imageUrl, job: item.job, index: item.index })
                .then(result => result.id).catch(error => { imports.delete(key); throw error; }));
        }
        return imports.get(key);
    }
    historyButton.onclick = async () => {
        historyButton.disabled = true; status.textContent = 'ComfyUI の生成履歴を取得中…';
        try {
            const history = await api('/api/references/comfy-history');
            imageUrl = history.image_url;
            for (const item of history.images) remote.set('remote-' + item.job + '-' + item.index, item);
            slots.querySelectorAll('[data-remote]').forEach(remoteOptions);
            status.textContent = remote.size ? '「参照画像」の ComfyUI の生成画像から選べます。' : 'ComfyUI の最近の生成履歴に画像がありません。';
            historyButton.hidden = remote.size > 0;
        } catch (error) { status.textContent = error.message; }
        finally { historyButton.disabled = false; }
    };
    function addSlot(first) {
        const row = document.createElement('div');
        row.className = 'moss-slot';
        row.innerHTML = '<label class="field"><span>参照画像</span><select></select></label>' +
            '<input type="file" accept="image/png,image/jpeg,image/webp" aria-label="参照画像をアップロード" hidden>' +
            '<img alt="選択した参照元" hidden><button type="button" class="text-link">外す</button>';
        const select = row.querySelector('select'), file = row.querySelector('input'), preview = row.querySelector('img');
        const people = document.createElement('optgroup'), images = document.createElement('optgroup'), outputs = document.createElement('optgroup');
        people.label = 'キャラクター画像'; images.label = 'ギャラリーの生成画像';
        images.dataset.galleryImages = ''; outputs.dataset.remote = ''; outputs.label = 'ComfyUI の生成画像';
        characters.forEach((person, i) => people.append(new Option(person.name, 'character-' + i)));
        select.append(new Option(required ? '画像を選択' : '参照画像なし', ''), people, new Option('ファイルをアップロード', 'file'), images, outputs);
        galleryOptions(images);
        remoteOptions(outputs);
        select.value = first && characters.length ? 'character-0' : '';
        const character = () => select.value.startsWith('character-') ? characters[Number(select.value.slice(10))] : null;
        row.character = character;
        let uploadedFile;
        function update() {
            const person = character();
            file.hidden = select.value !== 'file';
            const src = person?.url || (select.value.startsWith('/images/') ? select.value : '');
            preview.hidden = !src;
            if (src) preview.src = src;
            else preview.removeAttribute('src');
            if (remote.has(select.value)) {
                const key = select.value;
                importRemote(key).then(id => {
                    if (select.value === key) { preview.src = '/refs/' + id + '.png'; preview.hidden = false; }
                }).catch(error => { if (select.value === key) status.textContent = error.message; });
            }
            if (!file.hidden && uploadedFile && validReferenceFile(uploadedFile)) {
                const chosen = uploadedFile, reader = new FileReader();
                reader.onload = () => {
                    if (select.value === 'file' && uploadedFile === chosen) { preview.src = reader.result; preview.hidden = false; }
                };
                reader.readAsDataURL(chosen);
            }
        }
        select.onchange = () => { manuallyChosen = true; update(); };
        file.onchange = () => { manuallyChosen = true; uploadedFile = file.files[0]; update(); };
        row.onpaste = e => {
            const item = [...e.clipboardData.items].find(entry => entry.type.startsWith('image/'));
            if (!item) return;
            e.preventDefault();
            manuallyChosen = true;
            uploadedFile = item.getAsFile(); file.value = ''; select.value = 'file'; update();
        };
        row.querySelector('button').onclick = () => { manuallyChosen = true; row.remove(); add.disabled = false; if (!slots.children.length) addSlot(false); };
        row.selectDefault = (index, missingName) => {
            select.options[0].textContent = missingName ? missingName + 'の参照画像は未登録です' : '画像を選択';
            select.value = index >= 0 ? 'character-' + index : '';
            update();
        };
        row.readSource = async () => {
            const person = character();
            if (person) return person.file ? storeReferenceFile(person.file, true) : person.reference;
            if (remote.has(select.value)) return 'comfy:' + await importRemote(select.value);
            if (select.value !== 'file') return select.value;
            if (!uploadedFile) throw new Error('参照元に使う画像ファイルを選んでください。');
            return storeReferenceFile(uploadedFile, true);
        };
        slots.append(row); update();
        add.disabled = slots.children.length >= 4;
    }
    add.onclick = () => { manuallyChosen = true; addSlot(false); };
    addSlot(true);
    api('/api/gallery').then(items => {
        gallery = [...new Map(items.map(item => [item.url, item])).values()];
        slots.querySelectorAll('[data-gallery-images]').forEach(galleryOptions);
    }).catch(error => { host.querySelector('[role="status"]').textContent = 'ギャラリーの取得に失敗しました。' + error.message; });
    return {
        get personId() { return slots.firstElementChild.character()?.id || ''; },
        setDefault(index, missingName = '') {
            if (!manuallyChosen) slots.firstElementChild.selectDefault(index, missingName);
        },
        async read() {
            const sources = (await Promise.all([...slots.children].map(row => row.readSource()))).filter(Boolean);
            if (required && !sources.length) throw new Error('参照元に画像を1枚以上選んでください。');
            return sources;
        }
    };
}
function refBox(key, ident, prefix = '') {
    const img = ident ? '<img alt="登録済みの参照画像" src="/refs/' + esc(ident) + '.png">' : '';
    return '<div class="ref-box" data-refbox="' + esc(key) + '" data-prefix="' + esc(prefix) + '" tabindex="0" aria-label="この人物の参照画像の貼り付け先">' +
        '<div class="ref-preview">' + img + '</div><div class="ref-controls"><strong>キャラクターの参照画像</strong><small>ここを選んで Ctrl+V、または画像をドロップ</small>' +
        '<div class="ref-actions"><button type="button" class="secondary make-ref" aria-expanded="false">' + (ident ? '設定から再作成' : '設定から生成') + '</button>' +
        '<label class="file-label">ファイル選択<input type="file" accept="image/png,image/jpeg,image/webp"></label>' +
        '<button type="button" class="text-link clear-ref" ' + (!ident ? 'hidden' : '') + '>外す</button></div></div>' +
        '<fieldset class="ref-options" aria-label="参照画像の生成" hidden><div class="portrait-sources"></div>' + imageDirectionsField() +
        '<div class="ref-actions"><button type="button" class="secondary generate-ref">参照画像を生成</button>' +
        '<button type="button" class="text-link cancel-ref-options">閉じる</button></div></fieldset>' +
        '<div class="ref-status" role="status"></div><div class="ref-candidate" hidden><img alt="新しい参照画像の候補">' +
        '<div class="ref-actions"><button type="button" class="secondary use-ref">この画像を使う</button>' +
        '<button type="button" class="text-link discard-ref">候補を閉じる</button></div></div></div>';
}
function wireReferences(form, savedWorld = '') {
    const mossPickers = new WeakMap();
    const files = new Map(), removed = new Set(), urls = new Map(), candidates = new Map();
    const defaultKey = (form.querySelector('[data-refbox="lead"]') || form.querySelector('[data-refbox]')).dataset.refbox;
    let selected = defaultKey;
    const boxFor = key => [...form.querySelectorAll('[data-refbox]')].find(e => e.dataset.refbox === key);
    function mark(key) {
        selected = key;
        for (const el of form.querySelectorAll('[data-refbox]'))
            el.classList.toggle('ref-active', el.dataset.refbox === selected);
    }
    function updateLabel(el) {
        el.querySelector('.make-ref').textContent = candidates.has(el) || el.querySelector('.ref-preview img') ? '設定から再作成' : '設定から生成';
    }
    function discard(el) {
        const candidate = candidates.get(el);
        if (candidate) URL.revokeObjectURL(candidate.url);
        candidates.delete(el);
        el.querySelector('.ref-candidate img').removeAttribute('src');
        el.querySelector('.ref-candidate').hidden = true;
        el.querySelector('.ref-status').textContent = '';
        updateLabel(el);
    }
    function showOptions(el, open) {
        el.querySelector('.ref-options').hidden = !open;
        el.querySelector('.make-ref').setAttribute('aria-expanded', String(open));
        const input = el.querySelector('.image-directions');
        const panel = el.querySelector('.portrait-sources'), mount = document.createElement('div');
        panel.replaceChildren(mount);
        mossPickers.delete(el);
        if (!open) { input.value = ''; return; }
        input.focus();
        const prepare = async () => {
            const conf = await api('/api/settings');
            if (conf.image_engine !== 'moss' || !mount.isConnected) return null;
            const key = el.dataset.refbox, file = files.get(key), url = el.querySelector('.ref-preview img')?.getAttribute('src');
            const choices = url ? [{ name: 'この人物の画像', url, file, reference: url.split('/').pop().replace('.png', '') }] : [];
            return mossReferencePicker(mount, choices, false);
        };
        const ready = prepare();
        ready.catch(error => { if (mount.isConnected) el.querySelector('.ref-status').textContent = error.message; });
        mossPickers.set(el, ready);
    }
    async function generate(el) {
        const button = el.querySelector('.make-ref'), status = el.querySelector('.ref-status');
        const person = Object.fromEntries(Object.keys(protagonistLabels).map(key =>
            [key, form.elements.namedItem(el.dataset.prefix + key)?.value.trim() || '']));
        const input = el.querySelector('.image-directions'), directions = input.value.trim();
        if (!Object.values(person).some(Boolean) && !directions) {
            status.textContent = '人物設定か、この画像への追加指示を入力してください。';
            return;
        }
        button.disabled = true;
        const options = el.querySelector('.ref-options');
        options.disabled = true;
        status.textContent = '人物設定から参照画像を生成しています…';
        try {
            const world = form.elements.namedItem('world')?.value ?? savedWorld;
            const picker = await mossPickers.get(el);
            const params = { person, world, directions };
            if (picker) params.moss_references = await picker.read();
            const file = await api('/api/references/generate', 'POST', params, 'image');
            if (!modal.open || !el.isConnected) return;
            showOptions(el, false);
            discard(el);
            const url = URL.createObjectURL(file);
            candidates.set(el, { file, url });
            el.querySelector('.ref-candidate img').src = url;
            el.querySelector('.ref-candidate').hidden = false;
            status.textContent = '新しい候補です。使う画像を選んでから設定を保存してください。';
            updateLabel(el);
        } catch (error) {
            status.textContent = error.message;
        } finally {
            button.disabled = false;
            options.disabled = false;
        }
    }
    function setFile(el, file) {
        if (!el)
            return;
        const key = el.dataset.refbox;
        if (file && !validReferenceFile(file)) {
            $('formError').textContent = '12 MB以内の PNG・JPEG・WebP を選んでください。';
            return;
        }
        $('formError').textContent = '';
        showOptions(el, false);
        discard(el);
        if (urls.has(key)) {
            URL.revokeObjectURL(urls.get(key));
            urls.delete(key);
        }
        const preview = el.querySelector('.ref-preview');
        preview.replaceChildren();
        if (file) {
            files.set(key, file);
            removed.delete(key);
            const url = URL.createObjectURL(file);
            urls.set(key, url);
            const img = new Image();
            img.src = url;
            img.alt = '選択した参照画像';
            preview.append(img);
        }
        else {
            files.delete(key);
            removed.add(key);
            el.querySelector('input').value = '';
        }
        el.querySelector('.clear-ref').hidden = !file;
        updateLabel(el);
        mark(key);
    }
    function owner(target) { return target.closest('[data-refbox]')?.dataset.refbox || target.closest('[data-member]')?.dataset.member || (target.closest('[data-protagonist]') ? 'protagonist' : defaultKey); }
    form.addEventListener('focusin', e => mark(owner(e.target)));
    form.addEventListener('click', e => {
        const el = e.target.closest('[data-refbox]');
        if (!el)
            return;
        mark(el.dataset.refbox);
        if (e.target.closest('.clear-ref'))
            setFile(el, null);
        else if (e.target.closest('.make-ref'))
            showOptions(el, el.querySelector('.ref-options').hidden);
        else if (e.target.closest('.cancel-ref-options'))
            showOptions(el, false);
        else if (e.target.closest('.generate-ref'))
            generate(el);
        else if (e.target.closest('.use-ref') && candidates.has(el))
            setFile(el, candidates.get(el).file);
        else if (e.target.closest('.discard-ref'))
            discard(el);
    });
    form.addEventListener('change', e => { if (e.target.matches('.file-label input[type=file]') && e.target.files[0])
        setFile(e.target.closest('[data-refbox]'), e.target.files[0]); });
    form.addEventListener('dragover', e => { if (e.target.closest('[data-refbox]'))
        e.preventDefault(); });
    form.addEventListener('drop', e => { const el = e.target.closest('[data-refbox]'); if (el) {
        e.preventDefault();
        if (e.dataTransfer.files[0])
            setFile(el, e.dataTransfer.files[0]);
    } });
    const paste = e => {
        if (!modal.open || !form.isConnected || e.defaultPrevented)
            return;
        const item = [...e.clipboardData.items].find(v => v.type.startsWith('image/'));
        if (!item)
            return;
        e.preventDefault();
        const file = item.getAsFile();
        if (file)
            setFile(boxFor(selected) || boxFor(defaultKey), file);
    };
    document.addEventListener('paste', paste);
    modal.addEventListener('close', () => {
        document.removeEventListener('paste', paste);
        for (const url of urls.values()) URL.revokeObjectURL(url);
        for (const candidate of candidates.values()) URL.revokeObjectURL(candidate.url);
    }, { once: true });
    return async (key, previous) => {
        if (removed.has(key))
            return '';
        const file = files.get(key);
        if (!file)
            return previous || '';
        return storeReferenceFile(file);
    };
}
function affinityFields(id, person, defaultOn) {
    const cfg = person.affinity || {mode: defaultOn ? 'auto' : 'off', initial: 50, rules: {}};
    const modes = [['auto','会話で自動増減'], ['fixed','好感度を固定'], ['off','使わない']];
    const rules = Object.entries(cfg.rules || {}).map(([name, min]) => min + '：' + name).join('\n');
    return '<details data-affinity="' + esc(id) + '"><summary>好感度と行動条件</summary><div class="details-body"><div class="field-grid">' +
        '<label class="field"><span>好感度の判定</span><select>' + modes.map(([v,t]) => '<option value="' + v + '"' + (cfg.mode === v ? ' selected' : '') + '>' + t + '</option>').join('') + '</select></label>' +
        '<label class="field"><span>基準の好感度（0〜100）</span><input type="number" required min="0" max="100" step="1" value="' + esc(cfg.initial) + '"></label></div>' +
        '<label class="field"><span>手動で指定する行動条件（任意）</span><textarea rows="2" placeholder="70：将来の悩みを打ち明ける">' + esc(rules) +
        '</textarea><small>各行に「必要好感度：行動」を入力します。ほかの行動の必要値はモデルが判断します。基準値を変更すると現在の好感度もその値になります。</small></label></div></details>';
}
function readAffinity(form, id) {
    const box = form.querySelector('[data-affinity="' + id + '"]'), rules = Object.create(null);
    for (const line of box.querySelector('textarea').value.split('\n').filter(s => s.trim())) {
        const match = line.normalize('NFKC').match(/^\s*(\d{1,3})\s*:\s*(.+?)\s*$/);
        if (!match || Number(match[1]) > 100 || Object.hasOwn(rules, match[2]))
            throw new Error('行動条件は1行ずつ「70：悩みを打ち明ける」の形式で入力してください。');
        rules[match[2]] = Number(match[1]);
    }
    return {mode: box.querySelector('select').value, initial: box.querySelector('input').valueAsNumber, rules};
}
function parameterEditor(definitions) {
    const list = $('parameterList'), add = $('addParameter');
    function addRow(p = {}) {
        const row = document.createElement('fieldset');
        row.className = 'parameter-row';
        if (p.id) row.dataset.id = p.id;
        row.innerHTML = '<div class="field-grid"><label class="field"><span>名前</span><input data-name maxlength="40" required placeholder="例：警戒心" value="' + esc(p.name) + '"></label>' +
            '<label class="field"><span>初期値（0〜100）</span><input data-initial type="number" required min="0" max="100" step="1" value="' + esc(p.initial ?? 50) + '"></label></div>' +
            '<label class="field"><span>意味</span><textarea data-meaning rows="2" required maxlength="500" placeholder="例：相手に対し、どれほど身構えているか。">' + esc(p.meaning) + '</textarea></label>' +
            '<button type="button" class="text-link">このパラメータを外す</button>';
        row.querySelector('button').onclick = () => { row.remove(); add.disabled = false; };
        list.append(row);
        add.disabled = list.children.length >= 12;
        return row;
    }
    definitions.forEach(addRow);
    add.onclick = () => addRow().querySelector('input').focus();
    return () => Array.from(list.children, row => ({
        ...(row.dataset.id ? { id: row.dataset.id } : {}),
        name: row.querySelector('[data-name]').value.trim(), meaning: row.querySelector('[data-meaning]').value.trim(),
        initial: row.querySelector('[data-initial]').valueAsNumber
    }));
}
function personFields(person, prefix, greeting) {
    const labels = { name: 'キャラクター名（必須）', role: '肩書き', basics: '基本プロフィール', personality: '性格',
        style: '話し方・一人称', relationship: 'あなたとの関係', appearance: '外見' };
    if (greeting) labels.greeting = '最初の台詞';
    return Object.entries(labels).map(([key, label]) => {
        const short = key === 'name' || key === 'role';
        return field(prefix + key, label, person[key], { rows: short ? 0 : 2, required: key === 'name', limit: short ? 80 : 2000 });
    }).join('');
}
function editNotePerson() {
    const room = state.room;
    if (!room) return;
    const person = cast(room.profile).find(c => c.id === state.notePerson);
    if (!person) return;
    const fromDialog = modal.open && Boolean(modal.querySelector('[data-notebook]'));
    const greeting = !room.messages.some(m => m.role === 'user');
    showModal(person.name + 'の設定', '<form id="notePersonForm">' + personFields(person, '', greeting) +
        refBox(person.id, person.reference) + affinityFields(person.id, person, false) + actions('変更を保存') + '</form>');
    const saveReference = wireReferences($('notePersonForm'), room.profile.world);
    onForm('notePersonForm', async (form, fd) => {
        const character = { ...Object.fromEntries(fd), affinity: readAffinity(form, person.id),
            reference: await saveReference(person.id, person.reference) };
        await api('/api/rooms/' + room.id, 'PUT', { character_id: person.id, character });
        state.rooms = await api('/api/rooms');
        modal.close();
        await selectRoom(room.id);
        if (fromDialog && state.room?.id === room.id) openNotebook();
    });
}
function newChatForm(mode, seed = '', method = 'generate') {
    showModal('新しいチャット', '<form id="importForm">' +
        '<label class="field"><span>設定の作り方</span><select name="method"><option value="generate">アイデアからAIで作る</option><option value="classify">既存の設定文を自動分類</option></select></label>' +
        field('source', 'アイデア・設定文', seed, { rows: 6, limit: 64000 }) +
        '<p class="hint" id="methodHint"></p><p class="form-error" role="alert"></p><p class="hint" role="status" id="importStatus"></p><div class="form-actions"><button type="button" class="secondary" id="manualProfile">手入力で設定</button><button type="submit" class="primary" id="buildDraft"></button></div></form>');
    const picker = $('importForm').elements.namedItem('method'), input = $('f-source');
    function showMethod() {
        const generating = picker.value === 'generate';
        input.required = !generating;
        input.placeholder = generating ? '例：僕は夜行列車の新人車掌。終点のない路線で、地図をなくした旅人に出会う。' : '人物のプロフィール、世界観、導入などの設定文を貼り付けてください。';
        $('methodHint').textContent = generating ? '一言から主人公・会話相手・舞台・導入を補完します。空欄ですべておまかせにもできます。' :
            '主人公と、最大' + MAX_CHAT_PARTNERS + '人の会話相手の設定を資料から読み取ります。';
        $('buildDraft').textContent = generating ? 'AIで設定を作る' : '自動分類する';
    }
    picker.value = method;
    picker.onchange = showMethod;
    showMethod();
    $('manualProfile').onclick = () => characterForm(mode);
    onForm('importForm', async (form, fd) => {
        const source = fd.get('source'), method = fd.get('method'), status = $('importStatus');
        const version = state.selecting;
        input.readOnly = true;
        picker.disabled = true;
        status.textContent = method === 'generate' ? 'アイデアに合わせて設定を作っています…' : '設定文を分類しています…';
        try {
            const { profile } = await api('/api/profile-import', 'POST', { source, mode: method });
            if (modal.open && form.isConnected && version === state.selecting)
                characterForm(mode, profile, source, method);
        } finally {
            input.readOnly = false;
            picker.disabled = false;
            status.textContent = '';
        }
    });
}
function characterForm(mode, draft = null, source = '', method = 'classify') {
    if (!state.room && mode !== 'new')
        return;
    const editing = mode === 'edit', first = mode === 'first', r = state.room;
    const p = draft || (editing || first ? r.profile : {});
    const rid = r?.id;
    const short = (key, label, ph, required = false) => field(key, label, p[key], { limit: 80, placeholder: ph, required });
    const long = (key, label, ph, rows = 2) => field(key, label, p[key], { rows, placeholder: ph });
    const greeting = !editing || !r.messages.some(m => m.role === 'user');
    const playerFields = Object.entries(protagonistLabels).map(([key, label]) => {
        const short = key === 'name' || key === 'role';
        return field('protagonist_' + key, label, p.protagonist?.[key], { limit: short ? 80 : 2000, rows: short ? 0 : 2 });
    }).join('');
    showModal(draft ? (method === 'generate' ? 'AIが作った設定を確認' : '分類した設定を確認') : first ? '最初のキャラクター設定' : editing ? 'キャラクター設定' : '新しいチャット', (draft ? '<details><summary>元の入力を確認</summary><p class="details-body import-source">' + esc(source || 'おまかせ') + '</p></details><button type="button" id="reviseSeed" class="text-link">元の入力から作り直す</button>' : first ? '<div class="onboard-art"><strong>誰と、どこで話す？</strong><p>見本をもとに、新しいチャットを作れます。</p></div>' : '') +
        (draft ? '<p class="modal-intro">会話相手 ' + cast(p).length + '人 · ' + cast(p).map(c => esc(c.name || '名前未入力') +
            '（初期好感度 ' + esc(c.affinity?.initial ?? 50) + '）').join('、') +
            (p.rule_warnings?.length ? '<br>' + p.rule_warnings.map(esc).join('、') + 'の好感度ルールには読み込めない項目がありました。「好感度と行動条件」で確認・編集できます。' : '') +
            (p.other_characters?.length ? '<br>今回の参加者から外した候補：' + p.other_characters.map(esc).join('、') : '') + '</p>' : '') +
        '<form id="characterForm">' + (!editing ? field('room_name', '部屋名（任意）', '', { limit: 80, placeholder: '空欄の場合は舞台のタイトルを使用' }) : '') +
        '<details data-protagonist' + (draft && Object.keys(p.protagonist || {}).length ? ' open' : '') + '><summary>主人公（あなた）</summary><div class="details-body">' + playerFields + refBox('protagonist', p.protagonist?.reference, 'protagonist_') + '</div></details>' +
        '<h3>会話相手</h3>' +
        '<div class="field-grid">' + short('name', 'キャラクター名（必須）', '例：星乃 澪', true) + short('role', '肩書き', '例：天文台の星図師') + '</div>' +
        refBox('lead', p.reference) + long('basics', '基本プロフィール', '年齢・学年・身長・所属など') + long('personality', '性格', '例：穏やかで、天体の話には夢中になる。') +
        '<div class="field-grid">' + long('style', '話し方・一人称', '例：一人称は「私」。親しみのある口調。') + long('relationship', 'あなたとの関係', '例：幼なじみ。久しぶりに再会した。') + '</div>' +
        affinityFields('lead', p, mode !== 'edit') + '<div id="companions"></div><div class="cast-tools"><button type="button" class="secondary" id="addPerson">' + icon('plus') + '登場人物を追加</button><p id="castCount"></p></div>' +
        '<section class="form-section"><h3>会話パラメータ</h3><p class="hint">人物ごとに値を記録します。意味と現在値から、会話モデルが変化と台詞・行動への影響を判断します。</p>' +
        '<div id="parameterList"></div><button type="button" class="secondary" id="addParameter">' + icon('plus') + 'パラメータを追加</button></section>' +
        '<section class="form-section"><h3>舞台</h3><div class="field-grid">' + short('title', '舞台のタイトル', '例：星降る天文台') + field('location', '最初の場所', p.location, { placeholder: '例：天文台の観測テラス' }) + '</div>' +
        long('world', '世界観・時代', '例：星を読むことで、遠い街に手紙を送れる世界。') +
        long('scenario', 'シチュエーション', '物語が始まる時の状況や、誰が誰に話しかけるか。') +
        (greeting ? field('introduction', '導入文', p.introduction, { rows: 5, limit: 6000, hint: '人物名を1行に書き、続く段落に台詞を書くと、その人物の発言になります。空行を挟んで地の文に戻れます。' }) : '') + '</section>' +
        '<details><summary>外見・固定メモ・個別プロンプト' + (greeting ? '・最初の台詞' : '') + '</summary><div class="details-body">' + long('appearance', '外見（画像生成にも使用）', '髪、服装、持ち物など') +
        long('memory', '固定メモ', '会話が長くなっても覚えていてほしい出来事や約束') + long('room_system', 'このチャット専用のシステム指示', '例：雨音の変化で時間の経過を描く。') + (greeting ? long('greeting', '最初の台詞', '空欄なら、あなたから話しかけます。') : '') + '</div></details>' +
        actions(editing ? '変更を保存' : 'この設定で始める') + '</form>');
    const extra = $('companions'), saveReference = wireReferences($('characterForm'));
    if (draft) $('reviseSeed').onclick = () => newChatForm(mode, source, method);
    const readParameters = parameterEditor(p.parameters || []);
    function updateCount() {
        $('castCount').textContent = (1 + extra.children.length) + ' / ' + MAX_CHAT_PARTNERS + ' 人';
        $('addPerson').disabled = 1 + extra.children.length >= MAX_CHAT_PARTNERS;
    }
    function addPerson(person = {}, open = true) {
        if (1 + extra.children.length >= MAX_CHAT_PARTNERS)
            return;
        const id = person.id || newId();
        const el = document.createElement('details');
        el.className = 'cast-member';
        el.dataset.member = id;
        el.open = open;
        el.innerHTML = '<summary>' + esc(person.name || '追加の登場人物') + '</summary><div class="details-body">' + personFields(person, id + '_', greeting) + refBox(id, person.reference, id + '_') + affinityFields(id, person, mode !== 'edit' || !person.id) + '<button type="button" class="text-link remove-person">この人物を外す</button></div>';
        el.querySelector('.remove-person').onclick = () => { el.remove(); updateCount(); };
        el.querySelector('input').oninput = e => { el.querySelector('summary').textContent = e.target.value || '追加の登場人物'; };
        extra.append(el);
        updateCount();
    }
    (p.companions || []).forEach(c => addPerson(c, false));
    $('addPerson').onclick = () => { addPerson(); extra.lastElementChild?.querySelector('input')?.focus(); };
    updateCount();
    onForm('characterForm', async (form, fd) => {
        const profile = { ...p, affinity: readAffinity(form, 'lead'), parameters: readParameters() };
        profile.protagonist = Object.fromEntries(Object.keys(protagonistLabels).map(key => [key, fd.get('protagonist_' + key)]));
        delete profile.other_characters;
        delete profile.rule_warnings;
        for (const [key, v] of fd)
            if (!key.includes('_') || key === 'room_system')
                profile[key] = v;
        profile.companions = [...extra.children].map(el => {
            const id = el.dataset.member, previous = (p.companions || []).find(c => c.id === id);
            const person = { ...previous, id, affinity: readAffinity(form, id) };
            for (const [key, v] of fd)
                if (key.startsWith(id + '_'))
                    person[key.slice(id.length + 1)] = v;
            return person;
        });
        profile.reference = await saveReference('lead', p.reference);
        const playerRef = await saveReference('protagonist', p.protagonist?.reference);
        if (playerRef) profile.protagonist.reference = playerRef;
        for (const person of profile.companions)
            person.reference = await saveReference(person.id, person.reference);
        const body = fd.has('room_name') ? { profile, room_name: fd.get('room_name') } : { profile };
        const result = await api(editing ? '/api/rooms/' + rid : '/api/rooms', editing ? 'PUT' : 'POST', body);
        state.rooms = await api('/api/rooms');
        localStorage.setItem('lunaria-welcome', 'done');
        modal.close();
        await selectRoom(result.id);
    });
}
function latestExchange(messages) {
    const turns = [];
    for (let i = messages.length - 1; i >= 0 && turns.length < 4; i--) {
        const m = messages[i];
        if (m.kind === 'continue' && turns.length)
            break;
        if (m.kind !== 'text')
            continue;
        if (m.status === 'done')
            turns.unshift(m);
        if (m.role === 'user' && turns.length)
            break;
    }
    return turns;
}
function sceneReferencePerson(message, castMembers) {
    const meta = message.meta;
    if (message.role === 'user')
        return meta.target && !['auto', 'all'].includes(meta.target) ? meta.target : '';
    if (meta.protagonist) return 'protagonist';
    if (meta.narrator) return '';
    if (meta.speaker_id) return meta.speaker_id;
    const matches = meta.speaker ? castMembers.filter(p => p.name === meta.speaker) : castMembers;
    return matches.length === 1 ? matches[0].id : '';
}
async function imageForm(sceneId = '') {
    if (!state.room)
        return;
    const rid = state.selected, version = state.selecting, composerTarget = $('speaker').value;
    const conf = await api('/api/settings');
    if (version !== state.selecting || !state.room) return;
    const anima = conf.image_engine === 'anima';
    const moss = conf.image_engine === 'moss';
    const members = cast(state.room.profile);
    const recipient = members.some(p => p.id === composerTarget) ? composerTarget : '';
    const player = state.room.profile.protagonist;
    const people = [...members, { ...player, id: 'protagonist', name: '主人公（' + (player?.name || 'あなた') + '）' }];
    const refs = anima ? [] : people.filter(p => p.reference);
    if (!anima && !moss && !refs.length) {
        showModal('参照画像を登録', '<p class="modal-intro">描きたい人物の設定を開き、参照画像をアップロードするか「設定から生成」で作成してください。</p><button class="primary" id="registerRef">キャラクター設定を開く</button>');
        $('registerRef').onclick = () => characterForm('edit');
        return;
    }
    const turns = state.room.messages.filter(m => m.kind === 'text' && m.status === 'done');
    const recent = latestExchange(state.room.messages);
    if (sceneId && !turns.some(m => m.id === sceneId))
        throw Error('選んだ発言が見つかりません。場面を選び直してください。');
    const speaker = m => m.meta.narrator ? (m.meta.speaker || '物語の導入') : m.role === 'user' ? (state.room.profile.protagonist?.name || 'あなた') : m.meta.speaker || state.room.profile.name;
    const options = [...turns].reverse().map(m => {
        const line = Array.from((m.segments?.map(s => s.text).join(' ') ?? m.parts?.join('') ?? m.content).trim().replace(/\s+/g, ' '));
        const excerpt = line.slice(0, 28).join('') + (line.length > 28 ? '…' : '');
        const names = m.role === 'assistant' && !m.meta.narrator
            ? [...new Set(replySegments(m).map(s => sectionSpeaker(state.room, m, s.kind)))].join('・') : speaker(m);
        return '<option value="' + esc(m.id) + '">' + esc(names + ' · ' + excerpt) + '</option>';
    }).join('');
    const picker = turns.length ? '<label class="field"><span>描きたい場面</span><select id="sceneSource">' +
        (recent.length ? '<option value="recent">直前の会話を使う</option>' : '') +
        '<option value="manual">場面を自分で指定する</option><optgroup label="会話履歴（新しい順）">' + options +
        '</optgroup></select><small id="sceneContextHint"></small></label>' : '';
    const minimaxPicker = '<label class="field"><span>参照する人物</span><select id="minimaxReferencePerson">' +
        '<option value="">場面と宛先に合わせる</option><option value="all">全員の登録画像</option>' +
        refs.map(p => '<option value="' + esc(p.id) + '">' + esc(p.name) + '</option>').join('') + '</select></label>' +
        '<div id="minimaxManifest" class="ref-manifest" aria-live="polite"></div>';
    const imageInfo = anima ? 'Anima · ' + (conf.anima_lora_enabled ? 'LoRA ' + esc(conf.anima_lora) + '（強度 ' + esc(conf.anima_strength) + '）' : 'LoRA なし') :
        moss ? 'SnapRef Moss' : 'MiniMax H3 Image';
    showModal('場面を画像にする', '<p class="modal-intro">' + imageInfo + '</p><form id="imageForm">' + picker +
        (moss ? '<div id="mossSources"></div>' : anima ? '' : minimaxPicker) +
        field('content', '場面の説明', '', { rows: 3, limit: 4000, placeholder: '例：天文台で望遠鏡をのぞいている澪。' }) +
        imageDirectionsField() +
        '<fieldset class="size-picks"><legend class="size-label">画像の比率</legend><div class="radio-row">' + [['square', '正方形'], ['wide', '横長'], ['tall', '縦長']].map(([v, t], i) => '<label><input type="radio" name="size" value="' + v + '" ' + (!i ? 'checked' : '') + '><span>' + t + '</span></label>').join('') + '</div></fieldset>' +
        actions('画像を生成') + '</form>');
    const source = $('sceneSource');
    const minimaxPerson = $('minimaxReferencePerson');
    const mossPicker = moss ? mossReferencePicker($('mossSources'), refs.map(c => ({
        id: c.id, name: c.name, reference: c.reference, url: '/refs/' + c.reference + '.png'
    })), true) : null;
    function chosenTurns() {
        return source?.value === 'recent' ? recent : turns.filter(m => m.id === source?.value);
    }
    function referencePerson() {
        if (minimaxPerson?.value) return minimaxPerson.value;
        const selected = chosenTurns();
        if (source?.value === 'recent' && recipient) return recipient;
        const ids = new Set(selected.map(m => sceneReferencePerson(m, members)).filter(Boolean));
        if (ids.size === 1) return [...ids][0];
        if (recipient) return recipient;
        return !ids.size && members.length === 1 ? members[0].id : '';
    }
    function updateScene() {
        const manual = !source || source.value === 'manual', input = $('f-content');
        input.required = manual;
        input.disabled = !manual;
        input.labels[0].hidden = !manual;
        if (source)
            $('sceneContextHint').textContent = manual ? '依頼時点までの会話から、場面の説明にない情景を補います。' :
                'この場面までの会話を遡って、その時点の服装・持ち物・場所を読み取ります。';
        if (anima) return;
        const id = referencePerson(), person = people.find(p => p.id === id);
        const focused = id && id !== 'all', name = person?.name || '選んだ人物';
        if (mossPicker) {
            const index = focused ? refs.findIndex(p => p.id === id) : (refs.length ? 0 : -1);
            mossPicker.setDefault(index, focused && index < 0 ? name : '');
        } else {
            const chosen = focused ? refs.filter(p => p.id === id) : refs;
            $('minimaxManifest').innerHTML = chosen.length ? chosen.map((p, i) =>
                '<div><img alt="" src="/refs/' + esc(p.reference) + '.png"><span>&lt;Picture ' + (i + 1) + '&gt; · ' + esc(p.name) + '</span></div>').join('') :
                '<small>' + esc(name) + 'の参照画像は未登録です。人物設定で登録するか、参照する人物を選んでください。</small>';
            $('imageForm').querySelector('[type="submit"]').disabled = !chosen.length;
        }
    }
    if (minimaxPerson) minimaxPerson.onchange = updateScene;
    if (source) {
        if (sceneId) source.value = sceneId;
        source.onchange = updateScene;
    }
    updateScene();
    onForm('imageForm', async (form, fd) => {
        const body = { kind: 'request', content: fd.get('content') || '', size: fd.get('size'),
            directions: form.querySelector('.image-directions').value.trim(), scene_message_ids: chosenTurns().map(m => m.id) };
        if (!anima) {
            const personId = mossPicker?.personId || referencePerson();
            if (personId && (personId === 'all' || people.some(p => p.id === personId))) body.reference_person_id = personId;
            if (mossPicker) body.moss_references = await mossPicker.read();
        }
        if (!form.isConnected || !modal.open || rid !== state.selected) return;
        await postMessage(body);
        modal.close();
        navigate('chat');
    });
}
function editImagePrompt(imageId) {
    const image = state.room?.messages.find(m => m.id === imageId);
    if (!image) return;
    const rid = state.selected;
    showModal('プロンプトを変更して再生成', '<form id="editImagePromptForm"><label class="field">' +
        '<span>画像プロンプト</span><textarea name="prompt" rows="8" required></textarea></label>' +
        '<button type="button" class="secondary" id="remakePrompt">LLMでプロンプトを再作成</button>' +
        actions('再生成') + '</form>');
    const input = $('editImagePromptForm').elements.prompt;
    input.value = image.meta.prompt;
    const initial = input.value;
    const form = input.form, remake = $('remakePrompt'), submit = form.querySelector('[type="submit"]');
    remake.onclick = async () => {
        if (submit.disabled) return;
        remake.disabled = submit.disabled = input.readOnly = true;
        remake.textContent = 'プロンプトを作成中…';
        const error = form.querySelector('.form-error');
        error.textContent = '';
        try {
            const result = await api('/api/rooms/' + rid + '/image-prompt', 'POST', { image: imageId, prompt: input.value });
            if (form.isConnected && modal.open && rid === state.selected) input.value = result.prompt;
        } catch (err) {
            error.textContent = err.message;
        } finally {
            remake.disabled = submit.disabled = input.readOnly = false;
            remake.textContent = 'LLMでプロンプトを再作成';
        }
    };
    onForm('editImagePromptForm', async (form, fd) => {
        const prompt = fd.get('prompt');
        if (!form.isConnected || !modal.open || rid !== state.selected || state.sending || remake.disabled) return;
        if (!prompt.trim()) throw new Error('画像プロンプトを入力してください。');
        await postMessage(prompt === initial ? { regenerate: imageId } : { regenerate: imageId, prompt });
        if (form.isConnected && modal.open) modal.close();
    });
}
async function showGallery() {
    navigate('gallery');
    const items = await api('/api/gallery');
    state.items = items;
    $('galleryItems').innerHTML = items.length ? '<div class="gallery-grid">' + items.map((x, i) => '<button class="gallery-item" data-gallery="' + i + '"><img loading="lazy" alt="' + esc(x.caption) + '" src="' + esc(x.url) + '"><div><strong>' + esc(x.caption) + '</strong><small>' + esc(x.name) + '</small></div></button>').join('') + '</div>' :
        '<div class="empty"><i data-icon="gallery">' + icon('gallery') + '</i><strong>まだ画像がありません</strong><p>チャットで生成した場面がここに並びます。</p></div>';
    updateComposer();
}
function lightbox(x) {
    showModal('生成した画像', '<img class="modal-img" src="' + esc(x.url) + '" alt="' + esc(x.caption) + '"><div class="lightbox-footer"><p>' + esc(x.caption) + '</p><a class="secondary" download="lunaria-scene.png" href="' + esc(x.url) + '">' + icon('download') + '保存</a></div><section class="image-prompt"><h3>画像プロンプト</h3><p>' + esc(x.prompt) + '</p></section>');
}
function clearIdeas() {
    state.ideasVersion++;
    state.ideas = [];
    state.ideasLoading = false;
    $('ideasPanel').hidden = true;
    $('ideasPanel').replaceChildren();
    $('ideasButton').setAttribute('aria-expanded', 'false');
}
async function getIdeas() {
    if (!state.room || pending() || state.ideasLoading)
        return;
    const id = ++state.ideasVersion;
    state.ideasLoading = true;
    state.ideas = [];
    const panel = $('ideasPanel');
    panel.hidden = false;
    $('ideasButton').setAttribute('aria-expanded', 'true');
    const head = '<div class="ideas-head"><strong>主人公の返信候補</strong><button type="button" class="icon-button" aria-label="候補を閉じる" data-close-ideas>' + icon('close') + '</button></div>';
    panel.innerHTML = head + '<p>会話に合わせて3つの候補を考えています…</p>';
    updateComposer();
    try {
        const request = { target: $('speaker').value || 'auto' };
        const directions = $('message').value.trim();
        if (directions) request.directions = directions;
        const result = await api('/api/rooms/' + state.selected + '/suggestions', 'POST', request);
        if (id !== state.ideasVersion)
            return;
        state.ideas = result.suggestions;
        const choices = state.ideas.map((text, i) => {
            const preview = esc(text).replace(/^\*([^*\n]+)\*\n/, '<em class="narration">$1</em><br>');
            return '<button type="button" class="idea-item" data-idea="' + i + '">' + preview + '</button>';
        });
        panel.innerHTML = head + choices.join('') + '<button class="text-link" data-refresh-ideas>別の候補を考える</button>';
    }
    catch (e) {
        if (id === state.ideasVersion)
            panel.innerHTML = head + '<p class="form-error">' + esc(e.message) + '</p><button class="text-link" data-refresh-ideas>もう一度試す</button>';
    }
    finally {
        if (id === state.ideasVersion) {
            state.ideasLoading = false;
            updateComposer();
        }
    }
}
$('ideasButton').onclick = () => { if (!$('ideasPanel').hidden) {
    clearIdeas();
    updateComposer();
}
else
    getIdeas(); };
$('speaker').onchange = () => {
    state.targets[state.selected] = $('speaker').value;
    clearIdeas();
    updateComposer();
};
async function promptForm() {
    const conf = await api('/api/settings');
    const sections = [['system', 'キャラチャット', '人物設定・場所・話者は送信時に自動で加わります。'],
        ['suggest_system', '返信候補', '短い状況補足と主人公の台詞を組み合わせた3案を作ります。'],
        ['image_system', 'MiniMaxImage 用の画像指示', '会話モデルが情景から画像プロンプトを書くときに使います。参照番号と人物の対応は自動で加わります。'],
        ['anima_system', 'Anima 用の画像指示', '会話モデルが外見や場面を文章で描写します。LoRA のトリガーワードはアプリが加えます。'],
        ['moss_system', 'SnapRef Moss 用の画像指示', '同じ人物の参照画像を使い、会話モデルがポーズや背景などの場面を記述します。']];
    showModal('プロンプト設定', '<form id="promptForm">' + sections.map(([k, label, hint], i) => '<details ' + (i === 0 ? 'open' : '') + '><summary>' + label + '</summary><div class="details-body">' + field(k, 'システムプロンプト', conf[k], { rows: i === 0 ? 8 : 6, limit: 8000, required: true, hint }) + '<button type="button" class="secondary" data-reset="' + k + '">標準に戻す</button></div></details>').join('') + actions('変更を保存') + '</form>');
    const form = $('promptForm');
    form.querySelectorAll('[data-reset]').forEach(b => { b.onclick = () => { form.elements[b.dataset.reset].value = conf['default_' + b.dataset.reset]; }; });
    onForm('promptForm', async (form, fd) => { await api('/api/settings', 'PUT', Object.fromEntries(fd)); clearIdeas(); updateComposer(); modal.close(); });
}
async function connectionForm() {
    const saved = await api('/api/settings');
    const preset = {
        abyss: { url: 'http://127.0.0.1:8082/v1', model: '' },
        comfy: { url: saved.image_url, model: saved.default_model },
        ollama: { url: 'http://127.0.0.1:11434', model: '' },
        compatible: { url: 'http://127.0.0.1:1234/v1', model: '' }
    };
    const effortLevels = { server: 'サーバーに任せる', none: 'オフ', low: '低', medium: '中', high: '高' };
    function comfyFileField(name, folder, label, hint) {
        return '<div data-comfy-folder="' + folder + '">' +
            field(name, label + 'のファイル名', saved[name], { required: true, limit: 512, hint }) +
            '<button type="button" class="secondary">' + label + '一覧を取得</button>' +
            '<p class="hint" role="status"></p><label class="field" hidden><span>' + label + '一覧</span><select></select></label></div>';
    }
    const effortOptions = selected => Object.entries(effortLevels).map(([value, label]) =>
        '<option value="' + value + '"' + (value === selected ? ' selected' : '') + '>' + label + '</option>').join('');
    const individualEfforts = ['abyss', 'compatible'].map(provider => {
        const fields = [['reply', 'キャラクターの返信'], ['aux', '補助処理']].map(([purpose, label]) => {
            const key = provider + '_' + purpose + '_effort';
            return '<label class="field"><span>' + label + '</span><select data-effort name="' + key + '">' + effortOptions(saved[key]) + '</select></label>';
        }).join('');
        return '<fieldset class="effort-group"><legend>' + providers[provider] + '</legend><div class="field-grid">' + fields + '</div></fieldset>';
    }).join('');
    showModal('接続設定', '<form id="connectionForm"><div class="form-section first-section"><h3>キャラチャット</h3>' +
        '<label class="field"><span>会話バックエンド</span><select name="provider" id="provider">' + Object.entries(providers).map(([v, n]) => '<option value="' + v + '" ' + (v === saved.provider ? ' selected' : '') + '>' + n + '</option>').join('') + '</select></label>' +
        field('chat_url', '会話 API のベース URL', saved.chat_url, { required: true, type: 'url', limit: 2048 }) +
        field('chat_timeout_seconds', '会話モデルのタイムアウト（秒）', saved.chat_timeout_seconds ?? '', {
            type: 'number', hint: '1800 秒で 30 分です。ストリーミングでは次のデータが届くまで、ComfyUI ではジョブの完了を待つ時間です。' }) +
        field('chat_decode_retries', '応答の自動リトライ回数', saved.chat_decode_retries ?? '', {
            type: 'number', placeholder: '空欄で ' + saved.default_chat_decode_retries + ' 回',
            hint: 'チャットの応答を読み取れなかったときに再試行します。0 回でオフになります。' }) +
        field('model', 'モデル名', saved.model, { limit: 250, list: 'models' }) + '<datalist id="models"></datalist><div class="form-tools"><button type="button" class="secondary" id="modelList">モデル一覧を取得</button><span class="hint" id="modelHint"></span></div>' +
        field('deepseek_reply_repetition_penalty', 'DeepSeek V4.1 Flash のリピートペナルティ（返信）',
            saved.deepseek_reply_repetition_penalty ?? '', { type: 'number', placeholder: '空欄でサーバーに任せる',
                hint: '1 は中立です。1 より大きい値（例 1.05）で反復を抑えます。数値が効かない Abyss の版でも、反復を避ける指示を返信に加えます。' }) +
        '<div class="key-field" id="keyField">' + field('api_key', 'API キー（任意）', '', { type: 'password', limit: 4096, placeholder: saved.has_key ? '登録済み（同じ接続先では空欄で維持）' : '認証を使う場合のみ入力' }) +
        (saved.has_key ? '<label class="check"><input type="checkbox" name="clear_key">保存しているキーを消去</label>' : '') + '</div></div>' +
        '<div class="form-section" id="reasoningSection"><h3>思考強度（thinking）</h3>' +
        '<label class="field"><span>Abyss・OpenAI 互換 API の一括設定</span><select id="bulkEffort"><option value="" disabled>個別設定中</option>' + effortOptions() +
        '</select><small>選んだ強度を、両方の接続先の返信と補助処理に適用します。</small></label>' +
        '<details><summary>接続先・用途ごとに設定</summary><div class="details-body"><p class="modal-intro">複数人の会話や会話パラメータを使う場合は、好感度・行動・パラメータの判定にも返信の強度を使います。補助処理は、1人で好感度だけを使う場合の判定、人物設定の自動分類、返信候補、画像プロンプトの作成に適用します。</p>' + individualEfforts + '</div></details></div>' +
        '<div class="form-section"><h3>画像生成</h3>' + field('image_url', 'ComfyUI のベース URL', saved.image_url, { required: true, type: 'url', limit: 2048 }) +
        '<label class="field"><span>画像モデル</span><select name="image_engine"><option value="minimax">MiniMax H3 Image（参照画像）</option><option value="anima">Anima（テキスト・LoRA）</option><option value="moss">SnapRef Moss（人物参照）</option></select></label>' +
        '<fieldset class="anima-settings" id="animaSettings"><legend>Anima の設定</legend>' +
        comfyFileField('anima_model', 'diffusion_models', '画像モデル', '接続先の一覧から Anima 互換モデルを選ぶか、diffusion_models 内のファイル名を入力してください。') +
        '<details><summary>テキストエンコーダーと VAE</summary><div class="details-body">' +
        comfyFileField('anima_text_encoder', 'text_encoders', 'テキストエンコーダー', 'Anima 用の Qwen3 0.6B テキストエンコーダーを指定してください。') +
        comfyFileField('anima_vae', 'vae', 'VAE', 'Anima 用の Qwen Image VAE を指定してください。') + '</div></details>' +
        '<label class="check"><input type="checkbox" name="anima_lora_enabled"' + (saved.anima_lora_enabled ? ' checked' : '') + '>LoRA を使用する</label>' +
        '<fieldset class="anima-settings" id="animaLoraSettings" aria-label="LoRA の設定">' +
        comfyFileField('anima_lora', 'loras', 'LoRA', '接続先の一覧から Anima 用 LoRA を選ぶか、loras 内のファイル名を入力してください。') +
        field('anima_strength', 'LoRA の強度', saved.anima_strength, { required: true, type: 'number' }) +
        field('anima_trigger', 'トリガーワード（任意）', saved.anima_trigger, { limit: 500, hint: 'LoRA を使用するとき、画像プロンプトに加えます。' }) + '</fieldset></fieldset></div>' +
        '<div class="form-section"><h3>通信ログ</h3><label class="check"><input type="checkbox" name="log_mode"' + (saved.log_mode ? ' checked' : '') + '>ログモードを有効にする</label><p class="hint">有効な間、モデルに送った会話や生の応答を data/logs/ に保存します。</p></div>' +
        '<details id="ruleSection"><summary>キャラチャットのシステムプロンプト</summary><div class="details-body">' + field('system', '全チャット共通の会話ルール', saved.system, { rows: 9, limit: 8000, required: true, hint: '人物設定・場所・世界観・今回の話者は、毎回このルールに追加されます。' }) +
        '<button type="button" class="secondary" id="restoreRules">標準のプロンプトに戻す</button></div></details>' +
        '<div class="form-tools"><button type="button" class="secondary" id="testConnection">接続を確認</button></div><p id="testResult" class="test-result" role="status"></p>' + actions('設定を保存') + '</form>');
    const form = $('connectionForm'), prov = $('provider');
    const timeoutInput = form.elements.chat_timeout_seconds;
    Object.assign(timeoutInput, { min: '1', max: String(saved.max_timeout_seconds), step: '1' });
    const retryInput = form.elements.chat_decode_retries;
    Object.assign(retryInput, { min: '0', max: String(saved.max_chat_decode_retries), step: '1' });
    const penaltyInput = form.elements.deepseek_reply_repetition_penalty;
    Object.assign(penaltyInput, { min: '0', step: 'any' });
    penaltyInput.oninput = () => penaltyInput.setCustomValidity(
        penaltyInput.value !== '' && penaltyInput.valueAsNumber <= 0 ? '0 より大きい値を入力してください。' : '');
    form.elements.image_engine.value = saved.image_engine;
    Object.assign(form.elements.anima_strength, { min: '-100', max: '100', step: 'any' });
    function imageSettings() {
        const hide = form.elements.image_engine.value !== 'anima';
        $('animaSettings').hidden = hide;
        $('animaSettings').disabled = hide;
        const useLora = form.elements.anima_lora_enabled.checked;
        $('animaLoraSettings').hidden = !useLora;
        $('animaLoraSettings').disabled = !useLora;
    }
    imageSettings();
    form.elements.image_engine.onchange = imageSettings;
    form.elements.anima_lora_enabled.onchange = imageSettings;
    const collect = () => {
        const data = Object.fromEntries(new FormData(form));
        data.chat_timeout_seconds = timeoutInput.value === '' ? null : timeoutInput.valueAsNumber;
        data.chat_decode_retries = retryInput.value === '' ? null : retryInput.valueAsNumber;
        if (!penaltyInput.disabled) data.deepseek_reply_repetition_penalty = penaltyInput.value === '' ? null : penaltyInput.valueAsNumber;
        if (data.image_engine === 'anima') data.anima_lora_enabled = form.elements.anima_lora_enabled.checked;
        if ('anima_strength' in data) data.anima_strength = form.elements.anima_strength.valueAsNumber;
        return { ...data, log_mode: form.elements.log_mode.checked, clear_key: form.elements.clear_key?.checked || false };
    };
    for (const group of form.querySelectorAll('[data-comfy-folder]')) {
        const folder = group.dataset.comfyFolder, input = group.querySelector('input'), button = group.querySelector('button');
        const picker = group.querySelector('select'), status = group.querySelector('[role="status"]');
        let revision = 0;
        function clearList() {
            revision++;
            picker.replaceChildren();
            picker.parentElement.hidden = true;
            status.textContent = '';
            button.disabled = false;
        }
        form.elements.image_url.addEventListener('input', clearList);
        picker.onchange = () => { if (picker.value) input.value = picker.value; };
        input.addEventListener('input', () => { picker.value = input.value; });
        button.onclick = async () => {
            clearList();
            const current = revision;
            button.disabled = true;
            status.textContent = '取得中…';
            try {
                const result = await api('/api/settings/' + folder, 'POST', { image_url: form.elements.image_url.value });
                if (current !== revision || !form.isConnected) return;
                const names = result[folder];
                if (!names.length) {
                    status.textContent = 'この接続先の ' + folder + ' にファイルがありません。';
                    return;
                }
                const placeholder = new Option('ファイルを選択', '');
                placeholder.disabled = true;
                picker.replaceChildren(placeholder, ...names.map(name => new Option(name, name)));
                picker.value = names.includes(input.value) ? input.value : '';
                picker.parentElement.hidden = false;
                status.textContent = names.length + '件取得しました。';
                picker.focus();
            } catch (error) {
                if (current === revision) status.textContent = error.message;
            } finally {
                if (current === revision) button.disabled = false;
            }
        };
    }
    const bulkEffort = $('bulkEffort'), effortFields = Array.from(form.querySelectorAll('[data-effort]'));
    function syncBulkEffort() {
        const first = effortFields[0].value;
        bulkEffort.value = effortFields.every(field => field.value === first) ? first : '';
    }
    bulkEffort.onchange = () => { effortFields.forEach(field => { field.value = bulkEffort.value; }); };
    effortFields.forEach(field => { field.onchange = syncBulkEffort; });
    syncBulkEffort();
    function requirements() {
        const defaultTimeout = prov.value === 'comfy' ? saved.default_comfy_timeout_seconds : saved.default_chat_timeout_seconds;
        timeoutInput.placeholder = '空欄で ' + defaultTimeout + ' 秒';
        penaltyInput.disabled = prov.value !== 'abyss';
        penaltyInput.closest('label').hidden = penaltyInput.disabled;
        $('keyField').hidden = !['compatible', 'abyss'].includes(prov.value);
        $('reasoningSection').hidden = $('keyField').hidden;
        $('modelHint').textContent = prov.value === 'abyss' ? '空欄で Abyss の起動中モデルを使用します。' : '使用するモデル名を入力してください。';
        $('f-model').required = prov.value !== 'abyss';
        $('f-model').placeholder = prov.value === 'abyss' ? '自動（起動中のモデル）' : '接続先のモデル名';
    }
    requirements();
    prov.onchange = () => { const same = prov.value === saved.provider; $('f-chat_url').value = same ? saved.chat_url : preset[prov.value].url; $('f-model').value = same ? saved.model : preset[prov.value].model; $('f-api_key').value = ''; $('models').replaceChildren(); $('testResult').textContent = ''; requirements(); };
    $('restoreRules').onclick = () => { $('f-system').value = saved.default_system; };
    async function check(button, fn) { button.disabled = true; $('testResult').textContent = '確認中…'; try {
        await fn();
    }
    catch (e) {
        $('testResult').textContent = e.message;
    }
    finally {
        button.disabled = false;
    } }
    $('testConnection').onclick = e => check(e.currentTarget, async () => {
        const s = await api('/api/settings/test', 'POST', collect());
        $('testResult').textContent = '会話（' + providers[prov.value] + '）　' + (s.chat ? '接続済み' : '未接続') + '\n画像（ComfyUI）　' + (s.image ? '接続済み' : '未接続');
    });
    $('modelList').onclick = e => check(e.currentTarget, async () => {
        const data = collect();
        if (!data.model && prov.value !== 'abyss')
            data.model = 'list';
        const { models } = await api('/api/settings/models', 'POST', data);
        $('models').innerHTML = models.map(m => '<option value="' + esc(m) + '"></option>').join('');
        if (models.length === 1 && !$('f-model').value)
            $('f-model').value = models[0];
        $('testResult').textContent = models.length ? models.length + ' 件のモデルを取得しました。モデル名の欄で選択できます。' : '利用可能なモデルがありません。';
    });
    onForm('connectionForm', async () => {
        await api('/api/settings', 'PUT', collect());
        modal.close();
        await refreshStatus();
    });
}
async function refreshStatus() {
    try {
        const info = await api('/api/status');
        state.backend = providers[info.provider] || '会話 API';
        $('dot').className = 'dot ' + (info.chat ? 'online' : 'offline');
        $('statusText').textContent = state.backend + ' ' + (info.chat ? '接続済み' : '未接続');
        $('statusText').parentElement.title = '会話：' + (info.chat ? '接続済み' : '未接続') + ' / 画像：' + (info.image ? '接続済み' : '未接続');
    }
    catch {
        $('dot').className = 'dot offline';
        $('statusText').textContent = '接続を確認できません';
    }
}
function dispatch(action) {
    switch (action) {
        case 'rename': return renameRoom();
        case 'new':
            drawer(false);
            return newChatForm('new');
        case 'edit': return characterForm('edit');
        case 'notebook': return openNotebook();
        case 'edit-person': return editNotePerson();
        case 'chat': return navigate('chat');
        case 'gallery': return showGallery();
        case 'prompts':
            drawer(false);
            return promptForm();
        case 'connection':
            drawer(false);
            return connectionForm();
        case 'image': return imageForm();
    }
}
document.addEventListener('click', async (e) => {
    const b = e.target.closest('button,a');
    if (!b)
        return;
    try {
        if (b.hasAttribute('data-dismiss'))
            return modal.close();
        if (b.dataset.action)
            return await dispatch(b.dataset.action);
        if (b.dataset.room)
            return await selectRoom(b.dataset.room);
        if (b.hasAttribute('data-fork-room'))
            return await forkRoom(b);
        if (b.dataset.deleteRoom)
            return confirmDeleteRoom(b.dataset.deleteRoom);
        if (b.dataset.idea !== undefined) {
            $('message').value = state.ideas[Number(b.dataset.idea)];
            clearIdeas();
            updateComposer();
            $('message').focus();
            return;
        }
        if (b.hasAttribute('data-close-ideas')) {
            clearIdeas();
            updateComposer();
            return;
        }
        if (b.hasAttribute('data-refresh-ideas'))
            return await getIdeas();
        if (b.dataset.retry)
            return await postMessage({ retry: b.dataset.retry });
        if (b.dataset.regenerate)
            return await postMessage({ regenerate: b.dataset.regenerate });
        if (b.dataset.editImagePrompt)
            return editImagePrompt(b.dataset.editImagePrompt);
        if (b.dataset.imageScene)
            return await imageForm(b.dataset.imageScene);
        if (b.dataset.jumpScene)
            return messageList.querySelector('[data-message="' + b.dataset.jumpScene + '"]')?.scrollIntoView({ block: 'center' });
        if (b.dataset.imageTurn) {
            const turn = state.room?.messages.find(m => m.id === b.dataset.imageTurn);
            if (turn) await rewindTurn(turn.status === 'pending', turn);
            return;
        }
        if (b.dataset.show) {
            const m = state.room.messages.find(x => x.id === b.dataset.show);
            return lightbox({ caption: m.content, ...m.meta });
        }
        if (b.dataset.gallery !== undefined)
            return lightbox(state.items[Number(b.dataset.gallery)]);
    }
    catch (err) {
        warn(err.message);
    }
});
$('closeModal').onclick = () => modal.close();
modal.addEventListener('click', () => {
    if (modal.open && modal.querySelector('.modal-img'))
        modal.close();
});
modal.addEventListener('close', () => { if (state.room)
    localStorage.setItem('lunaria-welcome', 'done'); });
$('menu').onclick = () => drawer(true);
$('collapseNotebook').onclick = $('expandNotebook').onclick = toggleNotebookPanel;
$('scrim').onclick = () => drawer(false);
document.addEventListener('keydown', e => { if (e.key === 'Escape')
    drawer(false); });
$('message').addEventListener('input', updateComposer);
$('cancelTurn').onclick = () => rewindTurn(true).catch(err => warn(err.message));
$('undoTurn').onclick = () => rewindTurn(false).catch(err => warn(err.message));
$('message').addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
        e.preventDefault();
        if (!e.repeat && !$('send').disabled)
            $('composer').requestSubmit();
    }
});
$('composer').addEventListener('submit', async (e) => {
    e.preventDefault();
    if ($('send').disabled)
        return;
    try {
        await postMessage({ kind: 'text', content: $('message').value.trim(), target: $('speaker')?.value || 'auto' });
    }
    catch (err) {
        warn(err.message);
    }
});
async function boot() {
    setNotebookCollapsed(localStorage.getItem('lunaria-notebook-collapsed') === 'true');
    fillIcons();
    refreshStatus();
    setInterval(() => { if (!document.hidden)
        refreshStatus(); }, 30000);
    state.rooms = await api('/api/rooms');
    const saved = localStorage.getItem('lunaria-room');
    await selectRoom(state.rooms.find(r => r.id === saved)?.id || state.rooms[0]?.id || '');
    if (state.rooms.length === 1 && state.room?.art === 'observatory' && !state.room.fork_number &&
            !localStorage.getItem('lunaria-welcome') && !state.room.messages.some(m => m.role === 'user'))
        newChatForm('first');
}
boot().catch(err => warn(err.message));
