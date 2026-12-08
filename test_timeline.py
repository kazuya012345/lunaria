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
            if ($('sceneSource').value !== 'old2' || !$('scenePreview').textContent.includes('昔の場面2') ||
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
            let calls = 0, sent;
            window.fetch = async (path, options) => {
                ++calls;
                let result = state.room;
                if (path.endsWith('/suggestions')) result = {suggestions:choices};
                if (path.endsWith('/messages')) {
                    sent = JSON.parse(options.body).content;
                    result = {id:'turn'};
                }
                return {ok:true, json:async () => result};
            };
            $('ideasButton').click();
            await new Promise(resolve => setTimeout(resolve, 0));
            const buttons = $('ideasPanel').querySelectorAll('[data-idea]');
            if (buttons.length !== 3 || buttons[1].querySelector('em').textContent !== '傘を開く。' ||
                buttons[1].lastChild.textContent !== '一緒に行こう') throw Error('incorrect dialogue in preview');
            buttons[1].click();
            if ($('message').value !== choices[1] || !$('ideasPanel').hidden || calls !== 1 ||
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
                return;
            }
            const chat = document.querySelector('.conversation'), originalWidth = chat.offsetWidth;
            if (!panel.offsetWidth || expand.offsetWidth || dialogButton.offsetWidth) throw Error('initial desktop state');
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
