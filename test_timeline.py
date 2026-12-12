"""Browser regressions for the chat timeline."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


STATIC = Path(__file__).parent / "static"
BROWSER = shutil.which("google-chrome") or shutil.which("chromium")


@unittest.skipUnless(BROWSER and os.getenv("LUNARIA_BROWSER_TEST") == "1", "requires headless Chrome")
class TimelineTest(unittest.TestCase):
    def test_first_visit_keeps_existing_rooms(self):
        self.run_timeline_check("""
        async function check() {
            const rooms = [{id:'saved', art:'stars', profile:{name:'既存の人物'}, messages:[]}];
            const created = {name:'新しい人物', introduction:'新しい導入'};
            const writes = [];
            window.fetch = async (path, options) => {
                let result;
                if (path === '/api/status') result = {};
                else if (path === '/api/profile-import') result = {profile:created};
                else if (path === '/api/rooms' && options.method === 'POST') {
                    writes.push(path);
                    rooms.push({id:'new', profile:JSON.parse(options.body).profile, art:'stars', messages:[]});
                    result = {id:'new'};
                } else if (options.method !== 'GET') throw Error('Unexpected write ' + path);
                else if (path === '/api/rooms') result = rooms;
                else result = rooms.find(room => path === '/api/rooms/' + room.id);
                return {ok:true, json:async () => structuredClone(result)};
            };
            await boot();
            if (modal.open || state.selected !== 'saved') throw Error('onboarding opened over a saved room');
            rooms[0] = {id:'sample', art:'observatory', profile:{name:'見本'}, messages:[]};
            localStorage.clear();
            await boot();
            if (!$('importForm') || !modal.open) throw Error('initial setup unavailable');
            const settle = () => new Promise(resolve => setTimeout(resolve, 0));
            $('importForm').requestSubmit();
            await settle();
            rooms[0].profile.name = '他の端末による編集';
            $('characterForm').requestSubmit();
            await settle();
            if (writes.length !== 1 || state.selected !== 'new' || rooms[0].profile.name !== '他の端末による編集' ||
                    rooms[1].profile.introduction !== created.introduction) throw Error('initial setup did not create its own room');
        }
        check().then(() => document.body.textContent = 'TIMELINE PASS')
            .catch(e => document.body.textContent = 'TIMELINE FAIL ' + e.message);
        """)

    def test_sending_preserves_new_drafts_across_room_switches(self):
        self.run_timeline_check("""
        async function check() {
            const rooms = ['a','b'].map(id => ({id, profile:{name:id}, messages:[]}));
            let acknowledge;
            window.fetch = async (path, options) => {
                if (options.method === 'POST') await new Promise(resolve => acknowledge = resolve);
                const room = rooms.find(r => path === '/api/rooms/' + r.id);
                return {ok:true, json:async () => room || {id:'sent'}};
            };
            state.rooms = rooms;
            const field = $('message');
            await selectRoom('a');
            const send = () => postMessage({kind:'text', content:field.value.trim()});
            field.value = '  最初の入力 ';
            let request = send();
            acknowledge();
            await request;
            if (field.value) throw Error('accepted text remained in composer');

            field.value = '送信する文';
            request = send();
            field.value = '書きかけの次の文';
            acknowledge();
            await request;
            if (field.value !== '書きかけの次の文') throw Error('next draft lost');

            request = send();
            field.value = '戻ってから書きたい文';
            await selectRoom('b');
            field.value = '別の部屋の下書き';
            acknowledge();
            await request;
            if (field.value !== '別の部屋の下書き') throw Error('other composer overwritten');
            await selectRoom('a');
            if (field.value !== '戻ってから書きたい文') throw Error('offscreen draft lost');

            request = send();
            await selectRoom('b');
            await selectRoom('a');
            acknowledge();
            await request;
            if (field.value) throw Error('submitted text reappeared after switching back');

            field.value = 'はい';
            request = send();
            field.value = '';
            field.dispatchEvent(new Event('input'));
            field.value = 'はい';
            field.dispatchEvent(new Event('input'));
            acknowledge();
            await request;
            if (field.value !== 'はい') throw Error('newly retyped identical draft lost');
        }
        check().then(() => document.body.textContent = 'TIMELINE PASS')
            .catch(e => document.body.textContent = 'TIMELINE FAIL ' + e.message);
        """)

    def test_progress_keeps_latest_visible_and_respects_reading_history(self):
        check = """
        async function checkTimeline() {
            const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
            const tl = $('timeline');
            const row = (id, role, content, status = 'done') => ({
                id, role, content, status, kind: 'text', created: '2026-12-04T11:00:00Z', meta: {}
            });
            const history = Array.from({length: 60}, (_, i) => row('old' + i, 'assistant', '以前の会話。'));
            const sent = row('sent', 'user', '今の質問', 'pending');
            const answer = row('answer', 'assistant', '新しい返信');
            const gap = () => tl.scrollHeight - tl.clientHeight - tl.scrollTop;
            for (const reading of [false, true]) {
                const room = { id: 'room', profile: { name: '空' }, messages: [...history, sent] };
                state.selected = room.id;
                state.room = room;
                tl.style.maxHeight = '300px';
                renderMessages(true);
                const original = tl.querySelector('[data-message="old20"]');
                if (reading) tl.scrollTop = 30;
                await wait(60);
                tl.style.maxHeight = '140px';
                const oldTop = tl.scrollTop;
                window.fetch = async () => ({ ok: true, json: async () => [{...sent, status: 'done'}, answer] });
                schedule();
                for (let i = 0; i < 80 && pending(); ++i) await wait(20);
                const latest = tl.querySelector('[data-message="answer"]');
                if (!latest || !tl.querySelector('[data-message="sent"]') || !original.isConnected)
                    throw Error('message nodes missing or history replaced');
                if (reading) {
                    if (Math.abs(tl.scrollTop - oldTop) > 2) throw Error('moved the reader: ' + oldTop + ' to ' + tl.scrollTop);
                } else if (gap() > 2 || latest.getBoundingClientRect().top >= tl.getBoundingClientRect().bottom) {
                    throw Error('latest reply outside the viewport');
                }
            }
        }
        checkTimeline().then(() => document.body.textContent = 'TIMELINE PASS')
            .catch(e => document.body.textContent = 'TIMELINE FAIL ' + e.message);
        """
        self.run_timeline_check(check)

    def test_changing_rooms_keeps_the_history_suggestions_and_recipient_separate(self):
        self.run_timeline_check("""
        async function check() {
            const rooms = ['a','b'].map(id => ({
                id, profile:{name:'主役' + id, companions:[{id:'shared', name:'同席者' + id}]},
                messages:[{id:'turn' + id, role:'assistant', kind:'text', status:'done', content:'会話' + id,
                    created:'2026-12-04T11:00:00Z', meta:{speaker_id:'shared'}}]
            }));
            const sends = [];
            let loadB, giveIdeas;
            let firstB = true;
            window.fetch = async (path, options) => {
                let result;
                if (path.endsWith('/suggestions')) {
                    if (path !== '/api/rooms/a/suggestions' || JSON.parse(options.body).target !== 'shared')
                        throw Error('Suggestions addressed to another room or person');
                    await new Promise(resolve => giveIdeas = resolve);
                    result = {suggestions:['部屋aの返信候補']};
                } else if (path.endsWith('/messages')) {
                    sends.push([path, JSON.parse(options.body)]);
                    result = {id:'sent'};
                } else {
                    result = rooms.find(room => path === '/api/rooms/' + room.id);
                    if (result.id === 'b' && firstB) {
                        firstB = false;
                        await new Promise(resolve => loadB = resolve);
                    }
                }
                return {ok:true, json:async () => structuredClone(result)};
            };
            state.rooms = rooms;
            const pick = id => {
                $('speaker').value = id;
                $('speaker').dispatchEvent(new Event('change'));
            };
            await selectRoom('a');
            pick('shared');
            $('message').value = '部屋aの同席者への一言';
            const hints = getIdeas();
            const loading = selectRoom('b');
            if (messageList.textContent.includes('会話a') || $('message').value || !$('send').disabled)
                throw Error('Old room still displayed or could send while the next room loads');
            loadB();
            await loading;
            giveIdeas();
            await hints;
            if (!messageList.textContent.includes('会話b') || !$('ideasPanel').hidden || $('speaker').value !== 'auto')
                throw Error('Other room inherited the old history, suggestions or target');
            pick('lead');
            $('message').value = '部屋bの主役への一言';
            $('composer').requestSubmit();
            await new Promise(resolve => setTimeout(resolve, 0));
            await selectRoom('a');
            if ($('speaker').value !== 'shared' || $('message').value !== '部屋aの同席者への一言')
                throw Error('Returning changed the draft or its recipient');
            $('composer').requestSubmit();
            await new Promise(resolve => setTimeout(resolve, 0));
            const observed = sends.map(([path,b]) => [path,b.content,b.target].join(' '));
            if (observed.join('|') !== '/api/rooms/b/messages 部屋bの主役への一言 lead|/api/rooms/a/messages 部屋aの同席者への一言 shared')
                throw Error('Wrong send ' + observed);
        }
        check().then(() => document.body.textContent = 'TIMELINE PASS')
            .catch(e => document.body.textContent = 'TIMELINE FAIL ' + e.message);
        """)

    def test_legacy_reply_labels_use_speaker_ids_and_preserve_recorded_names(self):
        self.run_timeline_check("""
        try {
            const room = {id:'room', profile:{name:'主役', companions:[{id:'companion',name:'今の名前'}]}};
            const row = (id, meta) => ({id, meta, role:'assistant', kind:'text', status:'done', content:id,
                created:'2026-12-04T11:00:00Z'});
            room.messages = [row('lead',{}), row('live',{speaker_id:'companion'}),
                row('renamed',{speaker_id:'companion',speaker:'以前の名前'}), row('removed',{speaker_id:'deleted'})];
            state.room = room;
            renderMessages();
            const names = [...messageList.querySelectorAll('.msg-meta strong')].map(el => el.textContent);
            if (names.join() !== '主役,今の名前,以前の名前,過去の登場人物') throw Error('Incorrect labels ' + names);
            document.body.textContent = 'TIMELINE PASS';
        } catch(e) { document.body.textContent = 'TIMELINE FAIL ' + e.message; }
        """)

    def test_empty_enter_and_narrator_during_streaming(self):
        self.run_timeline_check(r"""
        async function check() {
            const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
            const room = {id:'room', profile:{name:'澪'}, messages:[]};
            state.selected = room.id;
            state.room = room;
            renderRoom();
            renderMessages();
            const sent = {id:'turn', kind:'continue', role:'user', status:'pending', content:'',
                created:'2026-12-04T11:00:00Z', meta:{}};
            const reply = {id:'answer', kind:'text', role:'assistant', status:'streaming', content:'*雨が',
                parts:['','雨が',''], created:sent.created, meta:{speaker:'澪', speaker_id:'lead', reply_to:sent.id}};
            const parts = ['', '雨が降る。', '「走ろう」', '二人の前に橋が見えた。', ''];
            const expanded = {...reply, content:'*雨が降る。*「走ろう」*二人の前に橋が見えた。*', parts};
            let posted = 0, finish = false;
            window.fetch = async (path, options) => {
                let result;
                if (path.endsWith('/messages')) {
                    const body = JSON.parse(options.body);
                    if (body.content !== '' || body.kind !== 'text') throw Error('unexpected send');
                    ++posted;
                    result = {id:sent.id};
                } else if (path.endsWith('/progress/turn')) {
                    result = finish ? [{...sent, status:'done'}, {...expanded, status:'done',
                        meta:{...expanded.meta, affinity:{score:50, before:50}}}] : [sent, expanded];
                } else if (path.endsWith('/room')) result = {...room, messages:[sent, reply]};
                else throw Error(path);
                return {ok:true, json:async () => result};
            };
            const send = $('send'), area = $('message');
            if (send.disabled || !send.textContent.includes('続きを描く')) throw Error('empty send unavailable');
            const enter = extra => area.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', cancelable:true, ...extra}));
            enter({isComposing:true});
            enter({shiftKey:true});
            enter({repeat:true});
            if (posted) throw Error('accidental continuation');
            enter({});
            await wait(0);
            const labels = () => Array.from(messageList.querySelectorAll('[data-message="answer"] .msg-meta strong'), e => e.textContent);
            const anchor = () => messageList.querySelector('[data-message="turn"]');
            if (posted !== 1 || !send.hidden || anchor().querySelector('.bubble') || labels().join() !== 'ナレーション')
                throw Error('incorrect pending turn');
            for (let i = 0; labels().length < 3 && i < 60; ++i) await wait(20);
            if (labels().join() !== 'ナレーション,澪,ナレーション') throw Error('streamed speaker order: ' + labels());
            const bubbles = Array.from(messageList.querySelectorAll('[data-message="answer"] .bubble'), e => e.textContent);
            if (bubbles.join() !== parts.filter(Boolean).join()) throw Error('incorrect narration text: ' + bubbles);
            finish = true;
            for (let i = 0; pending() && i < 60; ++i) await wait(20);
            if (pending() || !anchor().hidden || messageList.querySelectorAll('.reply-parameters').length !== 1 ||
                $('undoTurn').hidden || send.disabled || send.hidden) throw Error('incorrect completed turn');
            area.value = 'うん。';
            area.dispatchEvent(new Event('input'));
            if (send.textContent.trim() !== '送信') throw Error('typed send label');
        }
        check().then(() => document.body.textContent = 'TIMELINE PASS')
            .catch(e => document.body.textContent = 'TIMELINE FAIL ' + e.message);
        """)

    def test_rejected_live_reply_refreshes_notebook_and_history(self):
        self.run_timeline_check("""
        async function check() {
            const sent = {id:'turn', kind:'text', role:'user', status:'pending', content:'聞こえる？',
                created:'2026-12-04T11:00:00Z', meta:{}};
            const reply = {...sent, id:'reply', role:'assistant', status:'done', content:'破棄する本文',
                meta:{speaker:'澪', speaker_id:'lead', reply_to:sent.id, affinity:{score:43, before:40}}};
            const room = {id:'room', profile:{name:'澪'}, messages:[sent, reply],
                scores:{lead:43}, parameter_values:{lead:{wary:45}}};
            const failed = {...sent, status:'failed', detail:'応答が停止しました'};
            state.selected = room.id;
            state.room = room;
            renderRoom();
            renderMessages();
            window.fetch = async path => {
                if (path.endsWith('/progress/turn')) return {ok:true, json:async () => [failed]};
                if (path.endsWith('/room')) return {ok:true, json:async () => ({...room, messages:[failed],
                    scores:{lead:40}, parameter_values:{lead:{wary:60}}})};
                throw Error(path);
            };
            schedule();
            for (let i=0; i<80 && pending(); ++i) await new Promise(resolve => setTimeout(resolve, 20));
            if (messageList.textContent.includes('破棄する本文') || !messageList.textContent.includes(failed.detail))
                throw Error('rejected reply in timeline');
            if (state.room.scores.lead !== 40 || state.room.parameter_values.lead.wary !== 60)
                throw Error('stale notebook values');
        }
        check().then(() => document.body.textContent = 'TIMELINE PASS')
            .catch(e => document.body.textContent = 'TIMELINE FAIL ' + e.message);
        """)

    def test_generated_player_line_in_timeline_and_scene_picker(self):
        self.run_timeline_check(r"""
        async function check() {
            const room = {id:'room', profile:{name:'澪', protagonist:{name:'透'}}, messages:[{
                id:'reply', role:'assistant', kind:'text', status:'done', created:'2026-12-04T11:00:00Z',
                content:'「来たよ」\n【主人公】「次の列車？」\n*ベルが鳴る。*',
                segments:[{kind:'speaker',text:'「来たよ」'}, {kind:'protagonist',text:'次の列車？'},
                          {kind:'narrator',text:'ベルが鳴る。'}], meta:{speaker:'澪'}
            }]};
            state.selected = room.id;
            state.room = room;
            renderMessages();
            const labels = root => [...root.querySelectorAll('strong')].map(s => s.textContent).join(',');
            const turn = messageList.querySelector('[data-message="reply"]');
            if (labels(turn) !== '澪,透（主人公）,ナレーション' || turn.textContent.includes('【主人公】') ||
                turn.querySelector('.user .bubble')?.textContent !== '次の列車？' || latestChatTurn())
                throw Error('incorrect protagonist display or user turn');
            window.fetch = async () => ({ok:true, json:async () => ({image_engine:'anima'})});
            await imageForm('reply');
            const choice = $('sceneSource').selectedOptions[0].textContent;
            if ($('scenePreview') || !choice.startsWith('澪・透（主人公）・ナレーション') || choice.includes('【主人公】'))
                throw Error('incorrect protagonist in scene selection');
        }
        check().then(() => document.body.textContent = 'TIMELINE PASS')
            .catch(e => document.body.textContent = 'TIMELINE FAIL ' + e.message);
        """)

    def test_draw_from_old_message_and_chat_while_image_is_pending(self):
        self.run_timeline_check("""
        async function check() {
            const wait = () => new Promise(resolve => setTimeout(resolve, 10));
            const row = (id, role, content, kind='text', status='done', meta={}) => ({
                id, role, content, kind, status, meta, created:'2026-12-04T11:00:00Z'
            });
            const history = Array.from({length: 15}, (_, i) => row('old' + i, i % 2 ? 'user' : 'assistant', '昔の場面' + i));
            const image = row('job', 'user', '選んだ会話の場面', 'request', 'pending', {scene_message_ids:['old2']});
            const chat = row('chat', 'user', '次の駅へ', 'text', 'pending');
            let messages = [...history], imagePosts = 0, chatPosts = 0;
            const room = {id:'room', profile:{name:'澪',companions:[]}, messages};
            state.selected = room.id;
            state.room = room;
            window.fetch = async (path, options) => {
                let result;
                if (path === '/api/settings') result = {image_engine:'anima'};
                else if (path.endsWith('/messages')) {
                    const body = JSON.parse(options.body);
                    if (body.kind === 'request') {
                        if (body.scene_message_ids.join() !== 'old2') throw Error('wrong image source');
                        imagePosts++;
                        messages = [...messages, image];
                    } else {
                        if (body.content !== '次の駅へ') throw Error('wrong chat');
                        chatPosts++;
                        messages = [...messages, chat];
                    }
                    result = {id: messages.at(-1).id};
                } else if (path.endsWith('/room')) result = {...room, messages:[...messages]};
                else if (path.endsWith('/progress/job')) result = messages.slice(history.length);
                else throw Error(path);
                return {ok:true, json:async () => result};
            };
            renderMessages();
            const open = async id => {
                messageList.querySelector('[data-image-scene="' + id + '"]').click();
                for (let i=0; !modal.open && i<15; i++) await wait();
            };
            $('message').value = '次の駅へ';
            await open('old2');
            if ($('sceneSource').value !== 'old2' || !$('sceneSource').selectedOptions[0].textContent.includes('昔の場面2') ||
                !$('sceneSource').querySelector('[value="old0"]')) throw Error('old messages not selectable');
            $('imageForm').requestSubmit();
            for (let i=0; modal.open && i<15; i++) await wait();
            if (imagePosts !== 1 || $('send').disabled || $('ideasButton').disabled || $('message').value !== '次の駅へ' ||
                !messageList.querySelector('[data-image-turn="job"]')) throw Error('image blocked chat or lost draft');
            $('composer').requestSubmit();
            for (let i=0; !pending() && i<15; i++) await wait();
            if (chatPosts !== 1 || $('cancelTurn').hidden || document.querySelector('[data-action="image"]').disabled)
                throw Error('chat did not start independently');
            await open('old0');
            if ($('sceneSource').value !== 'old0') throw Error('cannot choose scene during reply');
            clearTimeout(state.timer);
        }
        check().then(() => document.body.textContent = 'TIMELINE PASS')
            .catch(e => document.body.textContent = 'TIMELINE FAIL ' + e.message);
        """)

    def test_scene_images_follow_selected_messages_during_progress_and_reload(self):
        self.run_timeline_check("""
        async function check() {
            const make = (id, kind='text', role='user', status='done', meta={}) =>
                ({id, kind, role, status, meta, content:id, created:'2026-12-04T11:00:00Z'});
            const request = (id, ids, status) => make(id, 'request', 'user', status, {scene_message_ids:ids});
            const image = (id, job) => make(id, 'image', 'assistant', 'done', {reply_to:job, url:'/images/' + id + '.png'});
            let messages = [
                make('opening'), make('sourceA', 'text', 'assistant'), make('sourceB'), make('later'),
                request('first', ['opening', 'sourceA'], 'pending'), request('second', ['sourceA', 'opening'], 'pending'),
                request('other', ['sourceB'], 'done'), request('manual', [], 'done'), make('lastText'),
                image('manualImage', 'manual'), image('otherImage', 'other')
            ];
            const ids = rows => rows.map(m => m.id).join(' ');
            const room = {id:'room', profile:{name:'澪'}};
            window.fetch = async path => {
                let result;
                if (path === '/api/rooms/room') result = {...room, messages};
                else if (path.startsWith('/api/rooms/room/progress/')) {
                    const start = messages.findIndex(m => m.id === path.split('/').pop());
                    if (start < 0) throw Error('Unknown job in progress query ' + path);
                    result = messages.slice(start);
                } else throw Error(path);
                return {ok:true, json:async () => structuredClone(result)};
            };
            const assertOrder = expected => {
                const visible = [...messageList.querySelectorAll('[data-message]')].map(el => el.dataset.message).join(' ');
                if (visible !== expected) throw Error('Displayed ' + visible + ', expected ' + expected);
                if (ids(state.room.messages) !== ids(messages)) throw Error('Chronological history was reordered');
            };
            const finishJob = async (id, resultId) => {
                messages = messages.map(m => m.id === id ? {...m, status:'done'} : m);
                messages.push(image(resultId, id));
                for (let i = 0; i < 75 && !messageList.querySelector('[data-message="' + resultId + '"]'); i++)
                    await new Promise(resolve => setTimeout(resolve, 20));
            };
            state.rooms = [room];
            await selectRoom(room.id);
            const suffix = 'sourceB other otherImage later manual lastText manualImage';
            assertOrder('opening sourceA first second ' + suffix);
            await finishJob('second', 'secondImage');
            assertOrder('opening sourceA first second secondImage ' + suffix);
            await finishJob('first', 'firstImage');
            const finished = 'opening sourceA first firstImage second secondImage ' + suffix;
            assertOrder(finished);
            await selectRoom(room.id);
            assertOrder(finished);

            // A retry or undo can leave a saved image with none of its selected messages.
            messages = [make('kept'), make('next'), request('orphan', ['removed'], 'done'), image('orphanImage', 'orphan')];
            await selectRoom(room.id);
            assertOrder('kept next orphan orphanImage');
            if (messageList.querySelector('[data-jump-scene="removed"]')) throw Error('Dangling scene link');
        }
        check().then(() => document.body.textContent = 'TIMELINE PASS')
            .catch(e => document.body.textContent = 'TIMELINE FAIL ' + e.message);
        """)

    def test_image_reference_follows_the_selected_scene_or_composer_recipient(self):
        self.run_timeline_check("""
        async function check() {
            const people = [
                {id:'lead', name:'空', reference:'a'.repeat(64)},
                {id:'b'.repeat(32), name:'澪', reference:'b'.repeat(64)},
                {id:'c'.repeat(32), name:'栞', reference:'c'.repeat(64)}
            ];
            const [lead, speaker, recipient] = people;
            const missing = {id:'d'.repeat(32), name:'楓'}, protagonist = {id:'protagonist', name:'透', reference:'e'.repeat(64)};
            const row = (id, role, meta) => ({
                id, role, kind:'text', status:'done', content:id, created:'2026-12-04T11:00:00Z', meta
            });
            const room = {id:'room', profile:{...lead, companions:[speaker, recipient, missing], protagonist}, messages:[
                row('player', 'assistant', {protagonist:true, speaker:protagonist.name}),
                row('unregistered', 'assistant', {speaker_id:missing.id, speaker:missing.name}),
                row('ask', 'user', {target:lead.id}), row('reply', 'assistant', {speaker_id:speaker.id, speaker:speaker.name})
            ]};
            const galleryUrl = '/images/' + 'd'.repeat(32) + '.png';
            const posts = [];
            let model;
            window.fetch = async (path, options) => {
                let result;
                if (path === '/api/settings') result = {image_engine:model};
                else if (path === '/api/gallery') result = [{name:'別の画像',caption:'別の参照元',url:galleryUrl}];
                else if (path === '/api/rooms/room/messages') {
                    posts.push(JSON.parse(options.body));
                    result = {id:'job'};
                } else if (path === '/api/rooms/room') result = room;
                else throw Error(path);
                return {ok:true, json:async () => structuredClone(result)};
            };
            state.selected = room.id;
            state.room = room;
            renderRoom();
            renderMessages();
            const choose = (select, value) => {
                select.value = value;
                if (select.value !== value) throw Error('Missing option ' + value);
                select.dispatchEvent(new Event('change', {bubbles:true}));
            };
            choose($('speaker'), recipient.id);
            const checkDefault = person => {
                if (model === 'moss') {
                    const preview = modal.querySelector('.moss-slot img');
                    if (preview?.getAttribute('src') !== '/refs/' + person.reference + '.png')
                        throw Error('Wrong MOSS default for ' + person.name);
                } else {
                    const images = [...$('minimaxManifest').querySelectorAll('img')];
                    if (images.length !== 1 || images[0].getAttribute('src') !== '/refs/' + person.reference + '.png')
                        throw Error('Wrong MiniMax reference in preview for ' + person.name);
                }
            };
            const submit = async (person, ids, expectedRef = person.reference) => {
                const index = posts.length;
                $('imageForm').requestSubmit();
                for (let i=0; modal.open && i<30; i++) await new Promise(r => setTimeout(r, 10));
                const body = posts[index];
                if (modal.open || !body || body.scene_message_ids.join() !== ids.join()) throw Error('Wrong scene ' + JSON.stringify(body));
                if (model === 'moss' && body.moss_references?.join() !== expectedRef) throw Error('Wrong MOSS reference in request');
                if (model === 'minimax' && body.reference_person_id !== person.id) throw Error('Wrong MiniMax reference person');
            };
            for (model of ['moss','minimax']) {
                await imageForm('player');
                checkDefault(protagonist);
                await submit(protagonist, ['player']);
                await imageForm('reply');
                checkDefault(speaker);
                await submit(speaker, ['reply']);

                await imageForm('reply');
                choose($('sceneSource'), 'ask');
                checkDefault(lead);
                await submit(lead, ['ask']);

                await imageForm();
                checkDefault(recipient);
                await submit(recipient, ['ask','reply']);

                await imageForm('ask');
                choose($('sceneSource'), 'manual');
                $('f-content').value = '夕方の駅前で手を振る';
                checkDefault(recipient);
                await submit(recipient, []);
            }
            model = 'moss';
            await imageForm('unregistered');
            const ref = modal.querySelector('.moss-slot select');
            if (ref.value || !modal.querySelector('.moss-slot img').hidden) throw Error('Used another reference for an unregistered speaker');
            for (let i=0; ![...ref.options].some(o => o.value === galleryUrl) && i<20; i++)
                await new Promise(r => setTimeout(r, 10));
            choose(ref, galleryUrl);
            choose($('sceneSource'), 'reply');
            if (ref.value !== galleryUrl) throw Error('Scene change lost the manual MOSS reference');
            await submit(speaker, ['reply'], galleryUrl);
            model = 'minimax';
            await imageForm('unregistered');
            if (!$('imageForm').querySelector('[type="submit"]').disabled || $('minimaxManifest').querySelector('img'))
                throw Error('Unregistered speaker inherited a MiniMax reference');
            choose($('minimaxReferencePerson'), recipient.id);
            checkDefault(recipient);
            await submit(recipient, ['unregistered']);
            await imageForm('reply');
            choose($('minimaxReferencePerson'), 'all');
            await submit({id:'all'}, ['reply']);
            choose($('speaker'), 'auto');
            await imageForm();
            if ($('minimaxManifest').querySelectorAll('img').length !== 4) throw Error('Ambiguous recent group scene selected one person');
            await submit({}, ['ask','reply']);
        }
        check().then(() => document.body.textContent = 'TIMELINE PASS')
            .catch(e => document.body.textContent = 'TIMELINE FAIL ' + e.message);
        """)

    def test_reply_parameters_are_collapsed_and_specific_to_the_message(self):
        self.run_timeline_check("""
        try {
            const row = (id, meta) => ({id, role:'assistant', kind:'text', status:'done', content:'おかえり。',
                created:'2026-12-04T11:00:00Z', meta});
            const lead = row('first', {speaker:'空', speaker_id:'lead',
                affinity:{before:50, score:53, reason:'約束を守った', actions:{相談:40}},
                parameters:{x:{name:'緊張', before:20, value:15, reason:'安心した'}},
                unchanged_parameters:[{name:'疲労', value:0}]});
            const other = row('second', {speaker:'葵', speaker_id:'second',
                parameters:{x:{name:'緊張', before:30, value:31, reason:'声を聞いた'}}});
            state.room = {profile:{name:'空'}, messages:[lead, other, row('greeting', {})]};
            const panel = id => document.querySelector('[data-message="' + id + '"] details');
            renderMessages();
            if (panel('first').open || panel('second').open || panel('greeting') ||
                panel('first').querySelector('summary').textContent !== 'パラメータ')
                throw Error('unexpected default disclosure');
            panel('first').querySelector('summary').click();
            for (const text of ['好感度', '50 → 53（+3）', '約束を守った', '相談 · 必要 40（条件達成）',
                    '緊張', '20 → 15（-5）', '安心した', '疲労', '0（変化なし）'])
                if (!panel('first').innerText.includes(text)) throw Error('missing ' + text);
            renderMessages();
            if (!panel('first').open || panel('second').open) throw Error('disclosure lost on redraw');
            panel('second').querySelector('summary').click();
            if (!panel('second').innerText.includes('30 → 31') || panel('second').innerText.includes('好感度'))
                throw Error('wrong historical speaker values');
            panel('first').querySelector('summary').click();
            if (panel('first').open || !panel('second').open) throw Error('disclosures not independent');
            document.body.textContent = 'TIMELINE PASS';
        } catch (error) { document.body.textContent = 'TIMELINE FAIL ' + error.message; }
        """)

    def test_review_all_fifteen_classified_partners_and_save_edits(self):
        self.run_timeline_check("""
        async function checkCast() {
            const people = Array.from({length:15}, (_, i) => ({name:'部員' + (i + 1)}));
            const draft = {...people[0], companions:people.slice(1), protagonist:{name:'泉'}, other_characters:['監督']};
            let room;
            window.fetch = async (path, options) => {
                let result;
                if (path === '/api/profile-import') {
                    if (JSON.parse(options.body).mode !== 'classify') throw Error('wrong import mode');
                    result = {profile:draft};
                } else if (path === '/api/rooms' && options.method === 'POST') {
                    room = {id:'room', profile:JSON.parse(options.body).profile, messages:[]};
                    result = {id:room.id};
                } else if (path === '/api/rooms') result = [room];
                else if (path === '/api/rooms/room') result = room;
                else throw Error('unexpected API call ' + path);
                return {ok:true, json:async () => result};
            };
            const settle = () => new Promise(resolve => setTimeout(resolve, 0));
            newChatForm('new', '部員と話したい。', 'classify');
            $('importForm').requestSubmit();
            await settle();
            if ($('castCount').textContent !== '15 / 15 人' || !$('addPerson').disabled ||
                    !$('modalBody').textContent.includes('外した候補：監督')) throw Error('incomplete review');
            const last = $('companions').lastElementChild, id = last.dataset.member;
            last.open = true;
            $('characterForm').elements.namedItem(id + '_name').value = '蘭';
            $('characterForm').requestSubmit();
            await settle();
            if (!room || modal.open || room.profile.companions.length !== 14 || room.profile.protagonist.name !== '泉')
                throw Error('room did not save');
            if (!Array.from($('speaker').options).some(o => o.value === id && o.text === '蘭'))
                throw Error('last partner missing from chat');
            const picker = document.querySelector('[data-note-picker]');
            picker.value = id;
            picker.dispatchEvent(new Event('change'));
            if (state.notePerson !== id || picker.options.length !== 15) throw Error('last notebook missing');
        }
        checkCast().then(() => document.body.textContent = 'TIMELINE PASS')
            .catch(e => document.body.textContent = 'TIMELINE FAIL ' + e.message);
        """)

    def test_suggestion_preview_and_selection_include_both_lines(self):
        self.run_timeline_check(r"""
        async function checkIdeas() {
            state.selected = 'room';
            state.room = {id:'room', messages:[], profile:{name:'葵'}};
            const choices = ['*雨が屋根を打つ。*\n待とうか？', '*傘を開く。*\n一緒に行こう', '*空を見る。*\n晴れそうだね'];
            const suggestions = [];
            let sent;
            window.fetch = async (path, options) => {
                let result = state.room;
                if (path.endsWith('/suggestions')) {
                    suggestions.push(JSON.parse(options.body));
                    result = {suggestions:choices};
                }
                if (path.endsWith('/messages')) {
                    sent = JSON.parse(options.body).content;
                    result = {id:'turn'};
                }
                return {ok:true, json:async () => result};
            };
            const settle = () => new Promise(resolve => setTimeout(resolve, 0));
            if (!$('ideasButton').title.includes('メッセージ欄')) throw Error('missing directions tooltip');
            $('message').value = '  優しく傘を勧めたい  ';
            $('ideasButton').click();
            await settle();
            if (suggestions[0].directions !== '優しく傘を勧めたい' || $('message').value !== '  優しく傘を勧めたい  ')
                throw Error('draft was changed or not used for suggestions');
            $('message').value = '少し冗談を交えて';
            $('ideasPanel').querySelector('[data-refresh-ideas]').click();
            await settle();
            if (suggestions[1].directions !== '少し冗談を交えて') throw Error('refresh used stale directions');
            $('message').value = '  ';
            $('ideasPanel').querySelector('[data-refresh-ideas]').click();
            await settle();
            if ('directions' in suggestions[2] || sent !== undefined) throw Error('blank input became directions or a sent turn');
            const buttons = $('ideasPanel').querySelectorAll('[data-idea]');
            if (buttons.length !== 3 || buttons[1].querySelector('em').textContent !== '傘を開く。' ||
                buttons[1].lastChild.textContent !== '一緒に行こう') throw Error('incorrect dialogue in preview');
            buttons[1].click();
            if ($('message').value !== choices[1] || !$('ideasPanel').hidden || sent !== undefined ||
                $('message').readOnly || $('send').disabled) throw Error('selection did not produce an editable draft');
            $('send').click();
            await new Promise(resolve => setTimeout(resolve, 0));
            if (sent !== choices[1]) throw Error('sent dialogue changed');
        }
        checkIdeas().then(() => document.body.textContent = 'TIMELINE PASS')
            .catch(e => document.body.textContent = 'TIMELINE FAIL ' + e.message);
        """)

    def test_notebook_collapse_and_mobile_dialog(self):
        check = """
        async function checkNotebook() {
            const room = {id:'room', messages:[], profile:{name:'澪', companions:[{id:'second', name:'灯'}]}};
            room.profile.memory = '舞台の設定を確認する。'.repeat(300);
            window.fetch = async path => ({ok:true, json:async () => path === '/api/rooms' ? [room] : room});
            localStorage.setItem('lunaria-welcome', 'done');
            const mobile = matchMedia('(max-width:920px)').matches;
            if (mobile) localStorage.setItem('lunaria-notebook-collapsed', 'true');
            await boot();
            const panel = $('profilePanel'), expand = $('expandNotebook'), collapse = $('collapseNotebook');
            const dialogButton = document.querySelector('.mobile-profile');
            if (mobile) {
                if (panel.offsetWidth || expand.offsetWidth || !dialogButton.offsetWidth) throw Error('wrong mobile controls');
                dialogButton.click();
                if (!modal.open || modal.querySelector('[data-note-picker]').options.length !== 2) throw Error('missing mobile notebook');
                modal.scrollTop = modal.scrollHeight;
                if (!modal.scrollTop) throw Error('mobile notebook did not scroll');
                return;
            }
            const chat = document.querySelector('.conversation'), originalWidth = chat.offsetWidth;
            if (!panel.offsetWidth || expand.offsetWidth || dialogButton.offsetWidth) throw Error('initial desktop state');
            const card = $('profileCard'), headerTop = collapse.getBoundingClientRect().top;
            card.scrollTop = card.scrollHeight;
            if (!card.scrollTop || collapse.getBoundingClientRect().top !== headerTop ||
                card.querySelector('[data-action="rename"]').getBoundingClientRect().bottom > innerHeight)
                throw Error('cannot reach the end of the notebook independently');
            const picker = panel.querySelector('[data-note-picker]');
            picker.value = 'second';
            picker.dispatchEvent(new Event('change'));
            collapse.click();
            if (panel.offsetWidth || chat.offsetWidth <= originalWidth || document.activeElement !== expand)
                throw Error('chat did not expand or opening control lost focus');
            expand.click();
            if (chat.offsetWidth !== originalWidth || panel.querySelector('[data-note-picker]').value !== 'second' ||
                document.activeElement !== collapse) throw Error('notebook did not reopen at the selected person');
            collapse.click();
            setNotebookCollapsed(false);
            await boot();
            if (panel.offsetWidth || !expand.offsetWidth) throw Error('collapsed preference lost on startup');
        }
        checkNotebook().then(() => document.body.textContent = 'TIMELINE PASS')
            .catch(e => document.body.textContent = 'TIMELINE FAIL ' + e.message);
        """
        for width in (1200, 980, 600):
            with self.subTest(width=width):
                self.run_timeline_check(check, width=width)

    def run_timeline_check(self, check, width=1200):
        html = (STATIC / "index.html").read_text()
        html = html.replace('<link rel="stylesheet" href="/style.css">', '<style>' + (STATIC / "style.css").read_text() + '</style>')
        script = (STATIC / "app.js").read_text().split('boot().catch')[0] + check
        html = html.replace('<script src="/app.js" defer></script>', '<script>' + script + '</script>')
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / "index.html"
            page.write_text(html)
            result = subprocess.run([BROWSER, "--headless", "--disable-gpu", "--disable-background-networking",
                                     "--no-first-run", "--user-data-dir=" + tmp + "/profile", f"--window-size={width},850",
                                     "--virtual-time-budget=6000", "--dump-dom", page.as_uri()],
                                    check=True, capture_output=True, text=True, timeout=25)
            self.assertRegex(result.stdout, r"<body>TIMELINE PASS\s*</body>", result.stdout[-350:])
